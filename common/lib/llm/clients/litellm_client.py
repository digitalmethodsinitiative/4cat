"""
Centralized HTTP client for communicating with a LiteLLM server.
"""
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