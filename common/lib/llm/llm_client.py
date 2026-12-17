"""
Centralized HTTP client for communicating with an LLM server.

This class owns all direct HTTP calls to the server's REST API and provides
shared static helpers for capability parsing, display-name formatting, and
building canonical llm.available_models entries. It is a plain helper with no
4CAT base-class dependency.
"""

from abc import abstractmethod

import requests
import re

from common.lib.exceptions import (LLMInputTooLongException, LLMRequestRefusedException, LLMServerException,
                                   LLMServerUnavailableException)

def get_auth_headers(server_config: dict) -> dict:
    """
    Get the HTTP headers needed to log in to an LLM server.

    Anything that sends requests to a configured server should use this, so
    that the same settings work everywhere. A bearer token can be configured as
    either `Authorization` with `Bearer <key>` as the key, or as
    `Authorization: Bearer` with only the key.

    :param dict server_config:  Server parameters, as configured in 4CAT
    :return dict:  Headers to send; empty if no header is configured
    """
    header_name, _, value_prefix = (server_config.get("auth_header") or "").partition(":")
    header_name = header_name.strip()
    value_prefix = value_prefix.strip()
    if not header_name:
        return {}

    value = server_config.get("auth_key") or ""
    if value_prefix and not value.lower().startswith(value_prefix.lower()):
        value = f"{value_prefix} {value}".strip()

    return {header_name: value}


def get_request_error(status_code: int, message: str) -> LLMServerException:
    """
    Get the exception that fits the HTTP status code of a failed request.

    :param int status_code:  Status code the server answered with
    :param str message:  What went wrong
    :return LLMServerException:  Exception to raise
    """
    if status_code in (400, 413, 422):
        if "context length" in message.lower():
            # Ollama, vLLM and OpenAI all use these words if a text is too long
            return LLMInputTooLongException(message)

        # did not like what we sent
        return LLMRequestRefusedException(message)

    if status_code in (408, 429, 500, 502, 503, 504):
        # server not happy, but may be later
        return LLMServerUnavailableException(message)

    # e.g. a wrong API key or a missing model, which goes wrong every time
    return LLMServerException(message)


class LLMServerClient:
    _headers = {}
    server_config = {}

    @staticmethod
    def get_client_class(server_type: str) -> type["LLMServerClient"]:
        """
        Get the client class for a type of LLM server

        :param str server_type:  Server type, e.g. `"ollama"`
        :return type:  The client class
        """
        # in-line import because we otherwise get circular import shenanigans
        from common.lib.llm.clients.ollama_client import OllamaClient
        from common.lib.llm.clients.litellm_client import LiteLLMClient
        from common.lib.llm.clients.openai_client import OpenAICompatibleClient
        from common.lib.llm.clients.thirdparty_client import ThirdPartyClient

        for client_type in (OllamaClient, LiteLLMClient, OpenAICompatibleClient, ThirdPartyClient):
            if client_type.type == server_type:
                return client_type

        raise ValueError(f"LLMServerClient: Unknown server type {server_type}")

    @staticmethod
    def get_client(config, server_config: dict, log) -> "LLMServerClient":
        """
        Get a client for an LLM server

        Returns the appropriate sub-class depending on the server type.

        :param config:  4CAT config reader
        :param dict server_config:  Server parameters, as configured in
          4CAT
        :return LLMServerClient:  A client object appropriate for the server.
        """
        client_class = LLMServerClient.get_client_class(server_config["type"])
        return client_class(config, server_config, log=log)

    def __init__(self, config, server_config: dict, timeout: int = 10, log=None) -> None:
        """
        HTTP client for an LLM Server

        :param config:  4CAT config reader
        :param dict server_config:  Server parameters, as configured in 4CAT
        :param int timeout: Default request timeout in seconds.
        :param Logger log:  4CAT log handler
        """
        self.config = config
        self.server_config = server_config

        self.timeout = timeout
        self.timeout = timeout

        self.base_url = server_config["url"].rstrip("/")
        if self.base_url.endswith("v1"):
            # get rid of the 'v1' - we'll add this in the path.
            self.base_url = self.base_url[:-2].rstrip("/")

        self._session = requests.Session()
        self._headers = {"Content-Type": "application/json", **get_auth_headers(server_config)}

        self.log = log

    def get_status(self) -> bool | int:
        """
        Check if the server is reachable and responding to requests

        :return:  `False` if the server is not responding, or an HTTP status code.
        """
        try:
            r = self._session.get(
                f"{self.base_url}{self._models_info_path}",
                headers=self._headers,
                timeout=self.timeout,
            )
            if self.log and r.status_code != 200:
                self.log.warning(
                    f"{self.__class__.__name__}: server responded with status code {r.status_code} during availability check: {r.text}")
            return r.status_code
        except requests.RequestException as e:
            if self.log:
                self.log.warning(f"{self.__class__.__name__}: server is not available at {self.base_url}: {e}")
            return False

    def list_models(self) -> list[dict]:
        """
        List available models from the LLM server.

        :returns:   List of model dicts (un-mapped), or `[]` on failure.
        """
        try:
            r = self._session.get(
                f"{self.base_url}{self._models_info_path}",
                headers=self._headers,
                timeout=self.timeout,
            )
            if r.status_code == 200:
                return r.json().get(self._models_info_key, [])
            if self.log:
                self.log.warning(
                    f"{self.__class__.__name__}: failed to list models from {self.base_url}, status code {r.status_code}: {r.text}")
        except requests.RequestException as e:
            if self.log:
                self.log.warning(f"{self.__class__.__name__}: failed to list models from {self.base_url}: {e}")
        return []

    def build_model_entry(self, meta: dict) -> dict:
        """
        Build a canonical `llm.available_models` entry for a model.

        :param meta:  `/api/show` response dict, or `None` if unavailable.
        :returns:  Dict ready to store under `llm.available_models[model_id]`.
        """
        return {
            "id": self.get_global_model_id(meta),
            "local_id": self.get_model_id(meta),
            "name": self.format_display_name(meta),
            "model_card": self.get_model_card_url(meta),
            "server": self.server_config["_id"],
            "wrapper": self.server_config["type"],
            "supported_media_types": self.parse_supported_media_types(meta),
            "supported_tasks": self.parse_supported_tasks(meta),
            "metadata": meta,
        }

    def parse_supported_tasks(self, meta: dict) -> list[str]:
        """
        Derive the tasks a model can be used for from its metadata.

        This is a guess based on the model name: if it contains "embed", it's an
        embedder; otherwise, it's generative. Clients for servers that report what
        a model is for should use that first, and this only if it is not known.

        :param dict meta:  Model metadata, or `None` if unavailable.
        :returns list[str]:  Supported tasks - `"generate"`, `"embed"`, both, or
          an empty list if the model can do neither (e.g. an image generator).
        """
        try:
            model_id = str(self.get_model_id(meta) or "")
        except (KeyError, TypeError):
            # nothing to go on so assume generative
            return ["generate"]

        return ["embed"] if "embed" in model_id.lower() else ["generate"]

    @staticmethod
    def as_descriptors(item_media) -> list:
        """
        Normalise one item's media to a list of descriptors.

        :param item_media:  A descriptor, a list of them, or None
        :return list:  Descriptors, possibly empty
        """
        if not item_media:
            return []

        return list(item_media) if isinstance(item_media, (list, tuple)) else [item_media]

    @classmethod
    def can_embed_media(cls, model: dict, media_type: str) -> bool:
        """
        Check whether a model on this type of server can embed images, video or
        audio.

        Not possible by default. Clients with an `embed()` that accepts media
        override this.

        :param dict model:  A single `llm.available_models` entry.
        :param str media_type:  `"image"`, `"video"` or `"audio"`.
        :return bool:  False if it cannot, True if it can or if it is not known.
        """
        return False

    def embed(self, model_id: str, inputs: list, media: list | None = None, timeout: int = 300,
              instruction: str | None = None, dimensions: int | None = None,
              cut_long_texts: bool = False) -> list[list[float]]:
        """
        Embed one or more inputs, returning one vector per input.

        Not done through LangChain since it doesn't support multimodal embeddings.
        # todo: keep tabs on if/when this changes

        A client that cannot embed media must raise an exception when `media` is given
        rather than embedding the text alone.

        :param str model_id:  Model ID *within this server's context* (i.e. a
          `local_id`, not a global model ID).
        :param list inputs:  Texts to embed. With media, `inputs[i]` is embedded
          together with `media[i]`, and may be an empty string.
        :param list media:  Optional media to embed, one entry per input and
          paired by index, for servers that support multimodal embedding. Each
          entry is a descriptor dict:

              {"type": "video"|"image", "mime": "video/mp4", "data": "<base64>"}

          or, in place of `data`, a `"url"` the server can fetch itself. Each
          client translates this to whatever its own API expects.
        :param int timeout:  Request timeout in seconds.
        :param int dimensions:  Truncate each vector to this many dimensions,
          for models trained with Matryoshka representation learning. `None`
          keeps the model's full output.
        :param str instruction:  What the model should pay attention to, for all
          inputs. Only for servers with a separate place for it; other clients
          must raise an exception rather than add it to the text, since each
          model expects its own format there.
        :param bool cut_long_texts:  Embed only the beginning of a text that is
          too long for the model, instead of raising an exception. Clients that
          cannot do this must raise an exception.
        :returns list[list[float]]:  One vector per input, in input order.
        """
        raise LLMServerException(
            f"Embedding is not supported for {self.server_config.get('type', 'this')} connections, so the model "
            f"'{model_id}' cannot be used to generate embeddings. Use a model on an Ollama, LiteLLM or "
            f"OpenAI-compatible connection instead.")

    def _post_embeddings(self, payload: dict, timeout: int, expected: int) -> list[list[float]]:
        """
        Send one request to an OpenAI-style embeddings endpoint and get the
        vectors from the response.

        :param dict payload:  Request body.
        :param int timeout:  Request timeout in seconds.
        :param int expected:  How many vectors the response must contain.
        :return list[list[float]]:  Vectors, ordered by the response `index`
          field - the API does not promise to return them in input order.
        """
        url = f"{self.base_url}/v1/embeddings"
        try:
            # separate timeouts: embedding can take a while, but connecting to the server should be quick
            response = self._session.post(url, headers=self._headers, json=payload, timeout=(self.timeout, timeout))
        except requests.RequestException as e:
            raise LLMServerUnavailableException(f"Could not reach {url}: {e}")

        if response.status_code == 404:
            raise LLMServerException(
                f"{url} does not exist on this server, or the model behind it cannot be used for embeddings: "
                f"{response.text[:500]}")

        if response.status_code != 200:
            raise get_request_error(
                response.status_code,
                f"Server returned status {response.status_code} while embedding with model "
                f"'{payload.get('model')}': {response.text[:500]}")

        try:
            data = response.json().get("data", [])
        except ValueError as e:
            raise LLMServerException(f"Server returned invalid JSON while embedding: {e}")

        if len(data) != expected:
            raise LLMServerException(
                f"Server returned {len(data)} embeddings for {expected} input(s); cannot map vectors back to items")

        ordered = sorted(data, key=lambda row: row.get("index", 0))
        return [row["embedding"] for row in ordered]

    def get_model_card_url(self, meta: dict) -> str:
        """
        Get a URL for a model card for a given model

        :param dict meta:  Model metadata
        :return str:  Model card URL (empty string if unavailable)
        """
        return ""

    @abstractmethod
    def parse_supported_media_types(self, meta: dict) -> list[str]:
        """
        Derive the media types a model supports from its Ollama metadata.

        **Primary path**: reads `meta["capabilities"]`:
        - `"completion"` → `"text"`
        - `"vision"`     → `"image"`
        - `"embedding"`  → `"embedding"`

        **Fallback path** (used when capabilities are absent or only yield `"text"`):
        inspects GGUF `model_info` / `details` for vision signals and adds
        `"image"` if any are found.

        :param meta:    `/api/show` response dict, or `None`.
        :returns:       Ordered list of supported media type strings.
                        Returns `[]` when `meta` is `None` (unknown — callers
                        should include the model, not block it).
        """
        pass

    @abstractmethod
    def format_display_name(self, meta: dict) -> str:
        """
        Build a human-readable display name for a model.

        :param dict meta:  Model metadata
        :returns str:  Human-readable display name string.
        """
        pass

    def get_model_id(self, meta: dict) -> str:
        """
        Choose a model identifier based on model metadata.

        This is the ID within the server context, i.e. it is not guaranteed
        to be globally unique (use `get_global_model_id()` instead).

        :param dict meta:  Model metadata
        :return str:  Model ID
        """
        return meta[self._model_id_key]

    def get_global_model_id(self, meta: dict) -> str:
        """
        Choose a model identifier based on model metadata.

        This needs to be a *globally* unique ID, i.e. if multiple servers
        provide the same model, the ID should still be unique per server.

        :param dict meta:  Model metadata
        :return str:  Model ID
        """
        domain = re.sub(r"^https?://", "", self.server_config["url"])
        domain = domain.rstrip("/")
        return f"{self.server_config['type']}://{domain}/{self.get_model_id(meta)}"


def supports_task(model: dict, task: str = "generate") -> bool:
    """
    Check whether a model entry can be used for a given task.

    :param dict model:  A single `llm.available_models` entry.
    :param str task:  Task to check for - `"generate"` or `"embed"`.
    :return bool:  Whether the model supports the task.
    """
    return task in model.get("supported_tasks", ["generate"])


def get_available_models(config, task: str = "generate", media_types: set | None = None) -> dict:
    """
    Return which models are available to a particular user

    What a model is used for is detected when the model list is refreshed, but
    if an admin chose something else in the control panel, that is used instead.

    :param config:  4CAT config reader (context-aware, so per-user `llm.access`
      is respected)
    :param str task:  Task the model must support - `"generate"` or `"embed"`.
    :param set media_types:  Media types of which the model must be able to embed
      at least one, e.g. `{"image"}`
    :return dict:  `{model ID: model entry}`
    """
    available_models = config.get("llm.available_models", {})
    enabled_model_ids = config.get("llm.enabled_models", [])
    if not config.get("llm.access"):
        enabled_model_ids = [_ for _ in enabled_model_ids if _.startswith("thirdparty")]

    chosen_tasks = config.get("llm.model_tasks", {}) or {}
    servers = config.get("llm.servers", {})

    models = {}
    for model_id, model in available_models.items():
        if model_id not in enabled_model_ids:
            continue

        if model_id in chosen_tasks:
            model = {**model, "supported_tasks": chosen_tasks[model_id]}

        if not supports_task(model, task):
            continue

        if media_types:
            server = servers.get(model["server"])
            if not server:
                continue

            client_class = LLMServerClient.get_client_class(server["type"])
            if not any(client_class.can_embed_media(model, media_type) for media_type in media_types):
                continue

        models[model_id] = model

    return models


def resolve_model(config, model_id: str, task: str = "generate", media_types: set | None = None) -> tuple:
    """
    Look up a model and its server, by the same rules the form offers them.

    :param config:  4CAT config reader (context-aware)
    :param str model_id:  ID of the model to look up
    :param str task:  Task the model must support - `"generate"` or `"embed"`.
    :param set media_types:  Media types of which the model must be able to embed
      at least one, e.g. `{"image"}`
    :return tuple:  `(model, server, None)`, or `(None, None, error message)`
    """
    models = get_available_models(config, task, media_types)

    if model_id not in models:
        return None, None, (f"The '{model_id}' model is not available. Ask an admin to enable it, or pick another "
                            f"model.")

    model = models[model_id]
    server = config.get("llm.servers", {}).get(model["server"])
    if not server:
        return None, None, f"The LLM server for model '{model_id}' is no longer configured."

    return model, server, None


def get_model_library(config, task: str = "generate", media_types: set | None = None) -> dict:
    """
    Get the LLM models available for a given task, grouped by server.

    :param config:  4CAT config reader (context-aware, so per-user `llm.access`
      is respected)
    :param str task:  Task the model must support - `"generate"` or `"embed"`.
    :param set media_types:  Media types of which the model must be able to embed
      at least one, e.g. `{"image"}`
    :return dict:  `{server name: {model ID: model display name}}`, shaped for
      a `UserInput.OPTION_CHOICE` option.
    """
    servers = config.get("llm.servers", {})

    models_option = {}
    for key, value in get_available_models(config, task, media_types).items():
        # a model whose server was removed cannot be offered; skipping it keeps
        # the processor's options page working instead of raising a KeyError
        server = servers.get(value["server"])
        if not server:
            continue

        if server["name"] not in models_option:
            models_option[server["name"]] = {}

        models_option[server["name"]][key] = value["name"]

    return models_option
