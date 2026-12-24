"""
Centralized HTTP client for communicating with a LiteLLM server.
"""
from common.lib.exceptions import LLMServerException
from common.lib.llm.llm_client import LLMServerClient

class LiteLLMClient(LLMServerClient):
    type = "litellm"

    _models_info_path = "/model/info"
    _models_info_key = "data"
    _model_id_key = "model_name"

    def parse_supported_media_types(self, meta: dict) -> list[str]:
        """
        Derive the media types a model supports from its LiteLLM metadata.

        :param meta:    `model info` response dict, or `None`.
        :returns:       Ordered list of supported media type strings.
                        Returns `[]` when `meta` is `None`
        """
        if meta is None or not meta.get("model_info"):
            return []

        media_types = {"text"}  # far as I can tell, text is always supported
        if meta["model_info"].get("supports_vision"):
            media_types.add("image")

        if meta["model_info"].get("supports_audio_input"):
            media_types.add("audio")

        # no way to tell if model supports embeddings input as far as I can see...

        return list(media_types)

    def parse_supported_tasks(self, meta: dict) -> list[str]:
        """
        Derive the tasks a model supports from its LiteLLM mode.

        LiteLLM leaves the mode empty for models it does not know, unless it is
        set in the LiteLLM configuration.

        :param meta:    `model info` response dict, or `None`.
        :returns:       Supported tasks - `"generate"`, `"embed"`, or an empty
                        list if the model can do neither.
        """
        model_info = (meta or {}).get("model_info") or {}
        mode = model_info.get("mode")

        if not mode:
            return super().parse_supported_tasks(meta)

        if mode == "embedding":
            return ["embed"]

        # other modes are e.g. image generation or speech recognition
        return ["generate"] if mode in ("chat", "completion", "responses", "anthropic_messages") else []

    def embed(self, model_id: str, inputs: list, media: list | None = None, timeout: int = 300,
              instruction: str | None = None, dimensions: int | None = None,
              cut_long_texts: bool = False) -> list[list[float]]:
        """
        Embed texts via LiteLLM's OpenAI-compatible `/v1/embeddings` endpoint.

        LiteLLM passes the request on to many kinds of servers, which do not
        agree on how to send media, so only text is supported.

        :param str model_id:  Model name in LiteLLM.
        :param list inputs:  Texts to embed.
        :param list media:  Not supported.
        :param int timeout:  Request timeout in seconds.
        :param str instruction:  Not supported, since the request has no place for it.
        :param int dimensions:  Truncate vectors to this many dimensions.
        :param bool cut_long_texts:  Not supported, since it works differently
          for each kind of server behind LiteLLM.
        :returns list[list[float]]:  One vector per input, in input order.
        :raises LLMServerException
        """
        if media:
            raise LLMServerException(
                "Embedding images, video or audio is not supported for LiteLLM connections. Use a model on an Ollama "
                "or OpenAI-compatible connection instead.")

        if instruction:
            raise LLMServerException(
                "A separate prompt or instruction is not supported when embedding text. Add it to the text itself, in "
                "the format the model expects.")

        if cut_long_texts:
            raise LLMServerException("Embedding only the beginning of long texts is not supported for LiteLLM "
                                     "connections.")

        if not inputs:
            return []

        payload = {"model": model_id, "input": list(inputs)}
        if dimensions:
            payload["dimensions"] = dimensions

        return self._post_embeddings(payload, timeout, len(inputs))

    def format_display_name(self, meta: dict) -> str:
        """
        Build a human-readable display name for a model.

        :param meta:        `/api/show` response dict, or `None`.
        :returns:           Human-readable display name string.
        """
        model_name = self.get_global_model_id(meta)

        if meta.get("model_name"):
            model_name = meta["model_name"]

        if meta["litellm_params"].get("model"):
            model_name = "/".join(meta["litellm_params"].get("model").split("/")[1:])

        return model_name