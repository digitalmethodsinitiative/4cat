"""
Centralized HTTP client for communicating with an OpenAI compatible server.

This includes vLLM and LM Studio. And LiteLLM, technically, but LiteLLM has
some useful API endpoints exclusive to it that we can benefit from, so use
the dedicated class for tht instead.
"""
import requests

from common.lib.exceptions import LLMRequestRefusedException, LLMServerException, LLMServerUnavailableException
from common.lib.llm.llm_client import LLMServerClient, get_request_error


class OpenAICompatibleClient(LLMServerClient):
    type = "openai-like"

    # LM Studio uses /api/v1/models, which includes a display
    # name, the type of model and whether it can read images.
    # https://lmstudio.ai/docs/developer/rest
    _models_info_path = "/api/v1/models"
    # vLLM and any strict OpenAI-compatible server expose the standard
    # /v1/models, returning {"object": "list", "data": [{"id": ...}]}. 
    _openai_models_path = "/v1/models"
    # Use _models_info_path first, since it has more information and 
    # _openai_models_path is a fallback for servers that don't have the extra info.

    _models_info_key = "models"
    _model_id_key = "key"    

    def get_status(self) -> bool | int:
        """
        Check whether the server is reachable.

        Tries the same two paths as `list_models()`, since a working server may
        only have one of them.

        :return:  `200` if either path answers, else the last status code seen,
          or `False` if the server could not be reached at all.
        """
        last_status = False
        for path in (self._models_info_path, self._openai_models_path):
            try:
                response = self._session.get(
                    f"{self.base_url}{path}", headers=self._headers, timeout=self.timeout)
                if response.status_code == 200:
                    return 200
                last_status = response.status_code
            except requests.RequestException as e:
                if self.log:
                    self.log.warning(f"{self.__class__.__name__}: server not available at {self.base_url}{path}: {e}")

        return last_status

    def list_models(self) -> list[dict]:
        """
        List available models

        Tries the more detailed `/api/v1/models` first, then `/v1/models`.

        :return list[dict]:  List of models available, or `[]` on failure.
        """
        # where to look, and what the list and the model ID are called there
        sources = (
            (self._models_info_path, self._models_info_key, self._model_id_key),
            (self._openai_models_path, "data", "id"),
        )

        problems = []
        for path, list_key, id_key in sources:
            try:
                response = self._session.get(f"{self.base_url}{path}", headers=self._headers, timeout=self.timeout)
                if response.status_code != 200:
                    problems.append(f"{path} returned status code {response.status_code}")
                    continue

                models = response.json().get(list_key)
            except (requests.RequestException, ValueError) as e:
                problems.append(f"{path} could not be read ({e})")
                continue

            if models:
                # other methods expect the ID under the same name for every model
                return [{**model, self._model_id_key: model[id_key]} for model in models]

            problems.append(f"{path} listed no models")

        if self.log:
            self.log.warning(
                f"{self.__class__.__name__}: failed to list models from {self.base_url}: {'; '.join(problems)}")

        return []

    @classmethod
    def can_embed_media(cls, model: dict, media_type: str) -> bool:
        """
        Check whether a model can embed images, video or audio.

        These servers do not report this for embedding models, so this is always
        possible. A model that cannot do it returns an error when it is used.

        :param dict model:  A single `llm.available_models` entry.
        :param str media_type:  `"image"`, `"video"` or `"audio"`.
        :return bool:  Always True
        """
        return True

    def embed(self, model_id: str, inputs: list, media: list | None = None, timeout: int = 300,
              instruction: str | None = None, dimensions: int | None = None,
              cut_long_texts: bool = False) -> list[list[float]]:
        """
        Embed via the server's OpenAI-compatible `/v1/embeddings` endpoint.

        Two request shapes because the OpenAI only handles text embeddings for now
        (and hasn't released a multimodal embedding model yet)
        todo: keep track of when this changes

        * text only -> `{"input": [...]}`, the standard batched form, one vector
          per input.
        * with media -> `{"messages": [...]}`, vLLM's format, where the
          content parts carry the media. A conversation is a single input, so
          this embeds exactly one item per request; `inputs` and `media` are
          paired by index and each pair becomes its own call. The conversation
          ends in an empty assistant turn left open with
          `continue_final_message`, as in vLLM's Qwen3-VL-Embedding example,
          so the prompt ends where such models take their vector.

        A server that is not running a pooling/embedding model has no
        `/v1/embeddings` route at all and answers 404.

        :param str model_id:  Model ID within this server's context.
        :param list inputs:  Texts to embed. With media, `inputs[i]` is the text
          accompanying `media[i]` and may be an empty string.
        :param list media:  Optional media descriptors, one per input - see
          `LLMServerClient.embed`.
        :param int timeout:  Request timeout in seconds.
        :param str instruction:  Sent as a system message with each item, as e.g.
          Qwen3-VL-Embedding expects. Only supported with media, since the
          request for text has no place for it.
        :param bool cut_long_texts:  Embed only the beginning of a text that is
          too long for the model, instead of raising an exception. Only works
          with vLLM. Not used for media.
        :returns list[list[float]]:  One vector per input, in input order.
        :raises LLMServerException:  On transport failure, an error response, or
          a vector count that does not match the input count.
        """
        if not inputs and not media:
            return []

        if media and len(media) != len(inputs):
            raise LLMServerException(
                f"Got {len(media)} media items for {len(inputs)} inputs; each input needs exactly one media entry "
                f"(use an empty string as the text if there is none)")

        if instruction and not media:
            raise LLMServerException(
                "A separate prompt or instruction is only supported when embedding media. For text, add it to the "
                "text itself, in the format the model expects.")

        if not media:
            if cut_long_texts:
                inputs = [self.cut_text(model_id, text, timeout) for text in inputs]

            payload = {"model": model_id, "input": list(inputs)}
            if dimensions:
                payload["dimensions"] = dimensions
            return self._post_embeddings(payload, timeout, len(inputs))

        vectors = []
        for text, item_media in zip(inputs, media):
            messages = []
            # several parts in one message is the natural shape here: unlike
            # Ollama, this API fuses a whole content array into a single vector
            user_content = [self._media_content_part(part) for part in self.as_descriptors(item_media)]

            if instruction:
                messages.append({"role": "system", "content": [{"type": "text", "text": instruction}]})

            if text:
                user_content.append({"type": "text", "text": text})

            messages.append({"role": "user", "content": user_content})
            messages.append({"role": "assistant", "content": [{"type": "text", "text": ""}]})  # necessary for vLLM

            payload = {
                "model": model_id,
                "messages": messages,
                "continue_final_message": True,
                "add_special_tokens": True,
            }
            if dimensions:
                payload["dimensions"] = dimensions
            vectors += self._post_embeddings(payload, timeout, 1)

        return vectors

    def cut_text(self, model_id: str, text: str, timeout: int = 300) -> str:
        """
        Get the beginning of a text, as much as the model can read.

        vLLM can also cut texts itself, but then leaves out the mark for the end
        of the text. Models such as Qwen3-Embedding need that mark, and return a
        meaningless embedding without it.

        :param str model_id:  Model ID within this server's context.
        :param str text:  Text to cut
        :param int timeout:  Request timeout in seconds.
        :return str:  The beginning, or the whole text if it is short enough
        :raises LLMRequestRefusedException:  If the server cannot do this
        """
        result = self._post_to_vllm("tokenize", {"model": model_id, "prompt": text, "add_special_tokens": False},
                                    timeout)
        tokens, longest = result.get("tokens"), result.get("max_model_len")
        if not tokens or not longest:
            raise LLMRequestRefusedException("The text is too long, and this server cannot tell where to cut it.")

        # stay below the maximum: the server adds a few tokens of its own, and
        # vLLM can get stuck on a text of exactly the maximum length
        longest -= max(16, longest // 100)
        if len(tokens) <= longest:
            return text

        result = self._post_to_vllm("detokenize", {"model": model_id, "tokens": tokens[:longest]}, timeout)
        # the last character may have been cut in half
        beginning = result.get("prompt", "").rstrip("\ufffd")
        if not beginning:
            raise LLMRequestRefusedException("The text is too long, and this server could not cut it.")

        return beginning

    def _post_to_vllm(self, path: str, payload: dict, timeout: int) -> dict:
        """
        Send a request that only vLLM supports.

        :param str path:  Path on the server
        :param dict payload:  Request body
        :param int timeout:  Request timeout in seconds.
        :return dict:  The response
        :raises LLMRequestRefusedException:  If the server does not support it
        """
        url = f"{self.base_url}/{path}"
        try:
            response = self._session.post(url, headers=self._headers, json=payload, timeout=(self.timeout, timeout))
        except requests.RequestException as e:
            raise LLMServerUnavailableException(f"Could not reach {url}: {e}")

        if response.status_code in (404, 405, 501):
            raise LLMRequestRefusedException("The text is too long, and this server cannot cut it.")

        if response.status_code != 200:
            raise get_request_error(response.status_code, f"Server returned status {response.status_code} while "
                                                          f"cutting a text: {response.text[:500]}")
        try:
            return response.json()
        except ValueError as e:
            raise LLMServerException(f"Server returned invalid JSON while cutting a text: {e}")

    @staticmethod
    def _media_content_part(item_media: dict) -> dict:
        """
        Build one OpenAI-style content part for a media descriptor.

        vLLM keys the part by modality - `video_url` for video, `audio_url` for
        audio, `image_url` for images - and accepts a `data:` URI in place of an
        http URL.

        :param dict item_media:  Media descriptor (`type`, `mime`, `data`).
        :return dict:  Content part for the `messages` payload.
        """
        media_type = item_media.get("type", "image")
        mime = item_media.get("mime") or f"{media_type}/*"
        url = item_media.get("url") or f"data:{mime};base64,{item_media.get('data', '')}"

        key = {"video": "video_url", "audio": "audio_url"}.get(media_type, "image_url")
        return {"type": key, key: {"url": url}}

    def parse_supported_media_types(self, meta: dict) -> list[str]:
        """
        Derive the media types a model supports from its LiteLLM metadata.

        :param dict meta:  `model info` response dict, or `None`.
        :returns list[str]:  Ordered list of supported media type strings.
          Returns `[]` when `meta` is `None`
        """
        media_types = {"text"}  # far as I can tell, text is always supported

        if meta is None or not meta.get("capabilities"):
            return list(media_types)

        if meta["capabilities"].get("vision"):
            media_types.add("image")

        # no way to tell if model supports embeddings input as far as I can see...

        return list(media_types)

    def parse_supported_tasks(self, meta: dict) -> list[str]:
        """
        Derive the tasks a model supports from its type, if the server has one.

        LM Studio reports a type for each model; vLLM does not. Other servers may
        use the same field for something else, so only LM Studio's values count.

        :param dict meta:  Model metadata, or `None`.
        :returns list[str]:  Supported tasks - `"generate"`, `"embed"`, or an
          empty list if the model can do neither.
        """
        lm_studio_types = {"llm": ["generate"], "embedding": ["embed"], "decision": []}
        model_type = (meta or {}).get("type")

        if model_type in lm_studio_types:
            return lm_studio_types[model_type]

        return super().parse_supported_tasks(meta)

    def format_display_name(self, meta: dict) -> str:
        """
        Build a human-readable display name for a model.
=
        :param dict meta:  `/api/show` response dict, or `None`.
        :returns str:  Human-readable display name string.
        """
        model_name = self.get_model_id(meta)

        if meta.get("display_name"):
            model_name = meta["display_name"]

        extra_bits = []
        if meta.get("publisher"):
            extra_bits.append(meta["publisher"])

        if meta.get("params_string"):
            extra_bits.append(meta["params_string"])

        # only append the parenthetical when there is something to put in it -
        # a plain /v1/models entry has neither publisher nor size
        if extra_bits:
            model_name += f" ({', '.join(extra_bits)})"

        return model_name
