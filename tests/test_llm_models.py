"""
Tests for LLM model task capabilities:

- `common/lib/llm/llm_client.py` — the task filter that keeps generative and
  embedding models out of each other's processors.
- `common/lib/llm/clients/ollama_client.py` — deriving tasks and media types
  from Ollama's reported capabilities.

These need no server. Only the `LLMAdapter` test needs the LangChain stack; it
is skipped where that is not installed.
"""
from pathlib import Path
from types import SimpleNamespace

import pytest

from common.lib.exceptions import LLMRequestRefusedException, LLMServerException
from common.lib.llm.clients.ollama_client import OllamaClient
from common.lib.llm.llm_client import get_model_library, supports_task


class DummyConfig:
    """Minimal stand-in for the 4CAT config reader."""

    def __init__(self, settings=None):
        self.settings = settings or {}

    def get(self, key, default=None):
        return self.settings.get(key, default)


def make_meta(capabilities):
    """Build an Ollama entry shaped like the one `list_models()` produces."""
    return {"model": "test-model", "metadata": {"capabilities": capabilities}}


@pytest.fixture
def client():
    server = {"name": "Test Ollama", "type": "ollama", "url": "http://localhost:11434",
              "auth_header": "", "auth_key": "", "_id": "ollama-test"}
    return OllamaClient(DummyConfig(), server, log=None)


# --------------------------------------------------------------------------- #
# supports_task

def test_supports_task_reads_declared_tasks():
    assert supports_task({"supported_tasks": ["embed"]}, "embed")
    assert not supports_task({"supported_tasks": ["embed"]}, "generate")
    assert supports_task({"supported_tasks": ["generate", "embed"]}, "generate")


def test_supports_task_defaults_legacy_entries_to_generative():
    """Entries built before `supported_tasks` existed all predate embedding."""
    assert supports_task({}, "generate")
    assert not supports_task({}, "embed")


# --------------------------------------------------------------------------- #
# OllamaClient.parse_supported_tasks

def test_parse_tasks_maps_completion_and_embedding(client):
    assert client.parse_supported_tasks(make_meta(["completion"])) == ["generate"]
    assert client.parse_supported_tasks(make_meta(["embedding"])) == ["embed"]
    assert client.parse_supported_tasks(make_meta(["completion", "embedding"])) == ["generate", "embed"]


def test_parse_tasks_ignores_orthogonal_capabilities(client):
    """
    `qwen3-embedding:latest` reports ["tools", "embedding"] and no "completion".
    Treating any non-embedding capability as evidence of generation would offer
    it in the prompter, where it can only fail.
    """
    assert client.parse_supported_tasks(make_meta(["tools", "embedding"])) == ["embed"]
    assert client.parse_supported_tasks(make_meta(["vision", "completion"])) == ["generate"]


def test_parse_tasks_falls_back_to_generative_when_unknown(client):
    """An unreachable /api/show must not hide a model from every processor."""
    assert client.parse_supported_tasks(None) == ["generate"]
    assert client.parse_supported_tasks({"model": "x"}) == ["generate"]
    assert client.parse_supported_tasks(make_meta([])) == ["generate"]


def test_parse_tasks_reads_inline_capabilities(client):
    """/api/tags reports capabilities inline, without a `metadata` key."""
    assert client.parse_supported_tasks({"model": "x", "capabilities": ["embedding"]}) == ["embed"]


# --------------------------------------------------------------------------- #
# OllamaClient.parse_supported_media_types

def test_embedding_model_still_consumes_text(client):
    """Embedding is a task, not a media type - an embedder still takes text in."""
    assert client.parse_supported_media_types(make_meta(["embedding"])) == ["text"]
    assert "embedding" not in client.parse_supported_media_types(make_meta(["embedding"]))


def test_media_types_still_detect_vision(client):
    assert client.parse_supported_media_types(make_meta(["completion", "vision"])) == ["text", "image"]


def test_media_types_unknown_stays_empty(client):
    assert client.parse_supported_media_types(None) == []


# --------------------------------------------------------------------------- #
# OllamaClient.embed

def test_media_becomes_objects_in_the_input_list(client):
    """
    /api/embed takes either a plain string or an object with any of `text`,
    `image` and `audio` - that object is how one vector comes to represent a
    frame together with its soundtrack.
    """
    entries = client.build_input(["a tone"], [[
        {"type": "image", "data": "IMG"},
        {"type": "audio", "data": "AUD"},
    ]])

    assert entries == [{"text": "a tone", "image": "IMG", "audio": "AUD"}]


def test_plain_text_stays_a_plain_string(client):
    assert client.build_input(["one", "two"], None) == ["one", "two"]


def test_a_single_descriptor_need_not_be_wrapped_in_a_list(client):
    entries = client.build_input([""], [{"type": "image", "data": "IMG"}])
    assert entries == [{"image": "IMG"}]


def test_video_is_refused_with_an_actionable_message(client):
    """
    The endpoint rejects video containers outright. Saying so here, naming the
    way round it, beats relaying "input.video not supported" from the server.
    """
    with pytest.raises(LLMServerException, match="frame and the audio track"):
        client.build_input([""], [{"type": "video", "data": "MP4"}])


def test_several_images_in_one_entry_are_refused(client):
    """
    `image` is a single value, so frames cannot be fused into one vector this
    way - better to say that than to silently drop all but one.
    """
    with pytest.raises(LLMServerException, match="one image per item"):
        client.build_input([""], [[{"type": "image", "data": "A"}, {"type": "image", "data": "B"}]])


def test_media_length_must_match_inputs(client):
    with pytest.raises(LLMServerException, match="each input needs its own entry"):
        client.embed("m", ["a", "b"], media=[{"type": "image", "data": "A"}])


def test_embed_short_circuits_on_empty_input(client):
    """No inputs means no request; an empty list is not an error."""
    assert client.embed("mxbai-embed-large:latest", []) == []
    assert client.embed("mxbai-embed-large:latest", [], media=None) == []


# --------------------------------------------------------------------------- #
# get_model_library

@pytest.fixture
def config():
    servers = {"ollama-test": {"name": "Test Ollama", "type": "ollama", "url": "http://localhost:11434",
                               "_id": "ollama-test"}}
    models = {
        "gen": {"name": "Generative", "server": "ollama-test", "supported_tasks": ["generate"]},
        "emb": {"name": "Embedder", "server": "ollama-test", "supported_tasks": ["embed"]},
        "both": {"name": "Both", "server": "ollama-test", "supported_tasks": ["generate", "embed"]},
        "legacy": {"name": "Legacy", "server": "ollama-test"},
        "disabled": {"name": "Disabled", "server": "ollama-test", "supported_tasks": ["embed"]},
    }
    return DummyConfig({
        "llm.available_models": models,
        "llm.enabled_models": ["gen", "emb", "both", "legacy"],
        "llm.servers": servers,
        "llm.access": True,
    })


def test_library_separates_tasks(config):
    assert set(get_model_library(config, task="generate")["Test Ollama"]) == {"gen", "both", "legacy"}
    assert set(get_model_library(config, task="embed")["Test Ollama"]) == {"emb", "both"}


def test_library_defaults_to_generative(config):
    assert get_model_library(config) == get_model_library(config, task="generate")


def test_library_respects_enabled_models(config):
    for task in ("generate", "embed"):
        assert "disabled" not in get_model_library(config, task=task).get("Test Ollama", {})


@pytest.mark.parametrize("server_type, reported, media_type, expected", [
    ("ollama", ["text", "image"], "image", True),
    ("ollama", ["text", "image"], "video", True),  # sent as one frame
    ("ollama", ["text", "image"], "audio", False),
    ("ollama", ["text"], "image", False),
    ("ollama", [], "image", True),  # not known
    ("openai-like", ["text"], "video", True),  # these servers do not report it
    ("litellm", ["text", "image"], "image", False),
    ("thirdparty", ["text", "image"], "image", False),
])
def test_media_a_model_can_embed(config, server_type, reported, media_type, expected):
    config.settings["llm.servers"]["ollama-test"]["type"] = server_type
    config.settings["llm.available_models"]["emb"]["supported_media_types"] = reported

    from common.lib.llm.llm_client import get_available_models, resolve_model
    assert ("emb" in get_available_models(config, "embed", {media_type})) is expected
    assert (resolve_model(config, "emb", "embed", {media_type})[0] is not None) is expected
    # for text it does not matter
    assert "emb" in get_available_models(config, "embed")


def test_task_chosen_by_admin_replaces_the_detected_one(config):
    """The admin choice counts for the options list and when running."""
    config.settings["llm.model_tasks"] = {"gen": ["embed"], "legacy": ["generate", "embed"], "disabled": ["embed"]}

    assert set(get_model_library(config, task="generate")["Test Ollama"]) == {"both", "legacy"}
    assert set(get_model_library(config, task="embed")["Test Ollama"]) == {"gen", "emb", "both", "legacy"}

    from common.lib.llm.llm_client import resolve_model
    assert resolve_model(config, "gen", task="embed")[0]["name"] == "Generative"
    assert resolve_model(config, "gen", task="generate")[0] is None


def test_admin_can_use_a_model_without_a_detected_task(config):
    config.settings["llm.available_models"]["gen"]["supported_tasks"] = []
    assert "gen" not in get_model_library(config)["Test Ollama"]

    config.settings["llm.model_tasks"] = {"gen": ["generate"]}
    assert "gen" in get_model_library(config)["Test Ollama"]


def test_library_without_local_access_drops_local_models(config):
    """Without `llm.access` only third-party models may be offered."""
    config.settings["llm.access"] = False
    assert get_model_library(config, task="generate") == {}
    assert get_model_library(config, task="embed") == {}


def test_library_empty_when_no_model_supports_task():
    config = DummyConfig({
        "llm.available_models": {"gen": {"name": "Generative", "server": "s", "supported_tasks": ["generate"]}},
        "llm.enabled_models": ["gen"],
        "llm.servers": {"s": {"name": "Server", "_id": "s"}},
        "llm.access": True,
    })
    assert get_model_library(config, task="embed") == {}


# --------------------------------------------------------------------------- #
# the processors that send prompts

def test_prompt_processors_need_a_model_that_takes_prompts(config):
    """With only embedding models enabled there is nothing to choose from."""
    from processors.machine_learning.llm_prompter import LLMPrompter
    from processors.machine_learning.prompt_compass import PromptCompassRunner

    dataset = SimpleNamespace(get_extension=lambda: "csv")
    for processor in (LLMPrompter, PromptCompassRunner):
        config.settings["llm.enabled_models"] = ["gen", "emb"]
        assert processor.is_compatible_with(dataset, config)

        config.settings["llm.enabled_models"] = ["emb"]
        assert not processor.is_compatible_with(dataset, config)


def test_prompt_compass_follows_the_task_chosen_by_admin(config):
    """The default model must be one of the options, and model cards must belong to one."""
    from processors.machine_learning.prompt_compass import PromptCompassRunner

    config.settings["PATH_ROOT"] = Path(__file__).parent.parent
    config.settings["llm.enabled_models"] = ["gen", "both"]
    config.settings["llm.model_tasks"] = {"both": ["embed"]}
    for model_id, model in config.settings["llm.available_models"].items():
        model["model_card"] = f"https://example.com/{model_id}"

    options = PromptCompassRunner.get_options(config=config)
    assert options["model"]["options"] == {"Test Ollama": {"gen": "Generative"}}
    assert options["model"]["default"] == "gen"

    cards = [option for option in options.values() if "model card" in option.get("help", "")]
    assert [card["requires"] for card in cards] == ["model==gen"]


@pytest.mark.parametrize("given_key, passed_key", [("secret", "secret"), (None, "")])
def test_prompt_compass_passes_on_the_api_key_and_names_the_model(config, given_key, passed_key):
    from processors.machine_learning.llm_prompter import LLMPrompter
    from processors.machine_learning.prompt_compass import PromptCompassRunner

    model_id = "ollama://localhost/org/test-model:1b"
    config.settings["llm.available_models"][model_id] = {
        "name": "Test model (1B)", "local_id": "org/test-model:1b", "server": "ollama-test"}
    config.settings["llm.enabled_models"] = [model_id]

    runner = SimpleNamespace(
        config=config,
        dataset=SimpleNamespace(update_label=lambda label: None),
        get_prompt_library=lambda config: [{"name": "Find Topic"}],
        parameters={"model": model_id, "api_key": given_key, "task": "task-1", "task-1": "Topic of [body]?",
                    "temperature": 0.1})
    parameters = PromptCompassRunner.get_processor_pipeline(runner)[0]["parameters"]

    assert parameters["annotation_label"] == "find_topic:org/test-model:1b"
    assert parameters["api_key"] == passed_key
    # so that it is not kept with the dataset
    assert LLMPrompter.get_options(config=config)["api_key"]["sensitive"]


# --------------------------------------------------------------------------- #
# name-based task fallback (servers that report no capabilities)

@pytest.fixture
def openai_client():
    from common.lib.llm.clients.openai_client import OpenAICompatibleClient
    server = {"name": "vLLM", "type": "openai-like", "url": "http://gpu:8000/v1",
              "auth_header": "", "auth_key": "", "_id": "vllm-test"}
    return OpenAICompatibleClient(DummyConfig(), server, log=None)


def test_base_url_drops_the_slash_left_by_stripping_v1(openai_client):
    """
    "http://gpu:8000/v1" must not become "http://gpu:8000/", or every request
    goes to a doubled slash - which a real vLLM answers with a 404.
    """
    assert openai_client.base_url == "http://gpu:8000"


def test_name_fallback_reads_embed_from_the_model_id(openai_client):
    assert openai_client.parse_supported_tasks({"key": "Qwen/Qwen3-VL-Embedding-8B"}) == ["embed"]
    assert openai_client.parse_supported_tasks({"key": "mxbai-embed-large"}) == ["embed"]
    assert openai_client.parse_supported_tasks({"key": "meta-llama/Llama-3.1-8B"}) == ["generate"]


def test_name_fallback_is_case_insensitive(openai_client):
    """The vendor spelling is "Embedding", the substring searched for is lowercase."""
    assert openai_client.parse_supported_tasks({"key": "SOME-EMBEDDING-MODEL"}) == ["embed"]


def test_name_fallback_survives_missing_metadata(openai_client):
    assert openai_client.parse_supported_tasks({}) == ["generate"]
    assert openai_client.parse_supported_tasks(None) == ["generate"]


@pytest.mark.parametrize("model_type,name,tasks", [
    ("embedding", "bge-m3", ["embed"]),
    ("llm", "embed-in-name-only", ["generate"]),
    ("decision", "some-model", []),
    ("base", "nomic-embed-text", ["embed"]),  # not an LM Studio type, so go by the name
])
def test_lm_studio_type_goes_before_the_name(openai_client, model_type, name, tasks):
    assert openai_client.parse_supported_tasks({"key": name, "type": model_type}) == tasks


@pytest.mark.parametrize("mode,name,tasks", [
    ("embedding", "bge-m3", ["embed"]),
    ("chat", "embed-in-name-only", ["generate"]),
    ("responses", "some-model", ["generate"]),
    ("image_generation", "some-model", []),
    (None, "nomic-embed-text", ["embed"]),  # not known to LiteLLM, so go by the name
    (None, "some-model", ["generate"]),
])
def test_litellm_mode_goes_before_the_name(mode, name, tasks):
    from common.lib.llm.clients.litellm_client import LiteLLMClient
    server = {"name": "l", "type": "litellm", "url": "http://h", "_id": "l"}
    litellm_client = LiteLLMClient(DummyConfig(), server, log=None)

    assert litellm_client.parse_supported_tasks({"model_name": name, "model_info": {"mode": mode}}) == tasks
    assert litellm_client.parse_supported_tasks({"model_name": "some-model"}) == ["generate"]


def test_model_that_can_do_neither_task_is_not_offered():
    assert not supports_task({"supported_tasks": []}, "generate")
    assert not supports_task({"supported_tasks": []}, "embed")


def test_ollama_prefers_real_capabilities_over_the_name(client):
    """
    The heuristic cannot see that bge-m3 and all-minilm are embedders. Ollama
    reports it, so Ollama must not fall back to the name.
    """
    for name in ("bge-m3:latest", "all-minilm:latest"):
        meta = {"model": name, "metadata": {"capabilities": ["embedding"]}}
        assert client.parse_supported_tasks(meta) == ["embed"], name


# --------------------------------------------------------------------------- #
# OpenAI-compatible embed payloads

class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = text

    def json(self):
        return self._payload


LM_STUDIO_MODEL = {"type": "llm", "key": "google/gemma", "display_name": "Gemma", "publisher": "google",
                   "capabilities": {"vision": True}}


def fake_server(client, monkeypatch, pages):
    """Let `client` talk to a server that has only these pages, and log what it asks for."""
    asked = []

    def fake_get(url, headers=None, timeout=None):
        path = url.replace(client.base_url, "")
        asked.append(path)
        return FakeResponse(payload=pages[path]) if path in pages else FakeResponse(status_code=404)

    monkeypatch.setattr(client._session, "get", fake_get)
    return asked


def test_lm_studio_uses_its_detailed_model_list(openai_client, monkeypatch):
    """LM Studio has both lists; the standard one lacks names and capabilities."""
    asked = fake_server(openai_client, monkeypatch, {
        "/api/v1/models": {"models": [LM_STUDIO_MODEL]},
        "/v1/models": {"data": [{"id": "google/gemma"}]},
    })
    entry = openai_client.build_model_entry(openai_client.list_models()[0])

    assert asked == ["/api/v1/models"]
    assert entry["local_id"] == "google/gemma"
    assert entry["name"] == "Gemma (google)"
    assert "image" in entry["supported_media_types"]


@pytest.mark.parametrize("other_page", [
    {},  # vLLM: no such page
    {"/api/v1/models": {"error": "Unexpected endpoint"}},  # answers, but with no list
])
def test_standard_model_list_is_used_if_there_is_no_detailed_one(openai_client, monkeypatch, other_page):
    fake_server(openai_client, monkeypatch, {**other_page, "/v1/models": {"data": [{"id": "Qwen/Qwen3"}]}})

    assert openai_client.get_status() == 200
    assert openai_client.build_model_entry(openai_client.list_models()[0])["local_id"] == "Qwen/Qwen3"


def test_no_models_if_the_server_has_neither_list(openai_client, monkeypatch):
    fake_server(openai_client, monkeypatch, {})
    assert openai_client.get_status() == 404
    assert openai_client.list_models() == []


def test_text_embed_uses_the_standard_input_field(openai_client, monkeypatch):
    sent = {}

    def fake_post(url, headers=None, json=None, timeout=None):
        sent["url"], sent["body"] = url, json
        return FakeResponse(payload={"data": [{"index": 0, "embedding": [0.1, 0.2]},
                                              {"index": 1, "embedding": [0.3, 0.4]}]})

    monkeypatch.setattr(openai_client._session, "post", fake_post)
    vectors = openai_client.embed("m", ["one", "two"])

    assert sent["url"] == "http://gpu:8000/v1/embeddings"
    assert sent["body"] == {"model": "m", "input": ["one", "two"]}
    assert vectors == [[0.1, 0.2], [0.3, 0.4]]


@pytest.mark.parametrize("cut", [False, True])
def test_ollama_only_cuts_long_texts_if_asked_to(client, monkeypatch, cut):
    sent = []

    def fake_post(url, headers=None, json=None, timeout=None):
        sent.append(json)
        return FakeResponse(payload={"embeddings": [[0.1]]})

    monkeypatch.setattr(client._session, "post", fake_post)
    client.embed("m", ["one"], cut_long_texts=cut)
    assert sent[0]["truncate"] is cut


def cut_with_vllm(openai_client, monkeypatch, text, cut=True, longest=100):
    """Embed a text on a fake vLLM server, for which each letter is a token."""
    sent = []

    def fake_post(url, headers=None, json=None, timeout=None):
        if url == "http://gpu:8000/tokenize":
            return FakeResponse(payload={"tokens": [ord(letter) for letter in json["prompt"]],
                                         "max_model_len": longest})
        if url == "http://gpu:8000/detokenize":
            return FakeResponse(payload={"prompt": "".join(chr(token) for token in json["tokens"])})
        sent.append(json)
        return FakeResponse(payload={"data": [{"index": 0, "embedding": [0.1]}]})

    monkeypatch.setattr(openai_client._session, "post", fake_post)
    openai_client.embed("m", [text], cut_long_texts=cut)
    return sent


@pytest.mark.parametrize("text, cut, expected", [
    # a bit shorter than the maximum, as the server adds a few tokens
    ("a" * 50 + "b" * 100, True, "a" * 50 + "b" * 34),
    ("short", True, "short"),
    # only cut if asked to
    ("a" * 150, False, "a" * 150),
    # half a character at the end is left out
    ("a" * 83 + "\ufffd" + "b" * 50, True, "a" * 83),
])
def test_vllm_gets_the_beginning_of_a_long_text(openai_client, monkeypatch, text, cut, expected):
    """vLLM's own way of cutting makes the embedding meaningless, so that is not used."""
    assert cut_with_vllm(openai_client, monkeypatch, text, cut) == [{"model": "m", "input": [expected]}]


def test_a_server_that_cannot_cut_texts_refuses(openai_client, monkeypatch):
    """E.g. LM Studio. The item is then left out, and the run continues."""
    monkeypatch.setattr(openai_client._session, "post",
                        lambda *args, **kwargs: FakeResponse(status_code=404, payload={}))
    with pytest.raises(LLMRequestRefusedException, match="cannot cut"):
        openai_client.embed("m", ["one"], cut_long_texts=True)


def test_media_embed_uses_messages_with_a_video_part(openai_client, monkeypatch):
    sent = {}

    def fake_post(url, headers=None, json=None, timeout=None):
        sent["body"] = json
        return FakeResponse(payload={"data": [{"index": 0, "embedding": [1.0]}]})

    monkeypatch.setattr(openai_client._session, "post", fake_post)
    media = [{"type": "video", "mime": "video/mp4", "data": "QUJD"}]
    assert openai_client.embed("m", ["describe"], media=media) == [[1.0]]

    content = sent["body"]["messages"][0]["content"]
    assert "input" not in sent["body"]
    assert content[0] == {"type": "video_url", "video_url": {"url": "data:video/mp4;base64,QUJD"}}
    assert {"type": "text", "text": "describe"} in content


def test_media_embed_keys_each_modality_separately(openai_client, monkeypatch):
    """
    vLLM keys a content part by modality. Sending audio as `image_url` - which
    is what every non-video descriptor used to become - makes a model that
    reads audio reject the request, or worse, read the bytes as an image.
    """
    sent = {}

    def fake_post(url, headers=None, json=None, timeout=None):
        sent["body"] = json
        return FakeResponse(payload={"data": [{"index": 0, "embedding": [1.0]}]})

    monkeypatch.setattr(openai_client._session, "post", fake_post)
    media = [[
        {"type": "video", "mime": "video/mp4", "data": "QUJD"},
        {"type": "audio", "mime": "audio/wav", "data": "WFla"},
        {"type": "image", "mime": "image/jpeg", "data": "SUlJ"},
    ]]
    openai_client.embed("m", [""], media=media)

    # one request, one vector: the parts are fused, not embedded separately
    assert [part["type"] for part in sent["body"]["messages"][0]["content"]] == [
        "video_url", "audio_url", "image_url"]
    assert sent["body"]["messages"][0]["content"][1] == {
        "type": "audio_url", "audio_url": {"url": "data:audio/wav;base64,WFla"}}


def test_media_embed_keeps_instruction_and_text_apart(openai_client, monkeypatch):
    """The instruction goes in the system message, a caption goes with the video."""
    sent = {}

    def fake_post(url, headers=None, json=None, timeout=None):
        sent["body"] = json
        return FakeResponse(payload={"data": [{"index": 0, "embedding": [1.0]}]})

    monkeypatch.setattr(openai_client._session, "post", fake_post)
    media = [{"type": "video", "mime": "video/mp4", "data": "QUJD"}]
    openai_client.embed("m", ["a caption"], media=media, instruction="Represent the video.")

    system, user, assistant = sent["body"]["messages"]
    assert system == {"role": "system", "content": [{"type": "text", "text": "Represent the video."}]}
    assert user == {"role": "user",
                    "content": [{"type": "video_url", "video_url": {"url": "data:video/mp4;base64,QUJD"}},
                                {"type": "text", "text": "a caption"}]}
    # left open, so the prompt ends where the model takes its vector
    assert assistant == {"role": "assistant", "content": [{"type": "text", "text": ""}]}
    assert sent["body"]["continue_final_message"] is True
    assert sent["body"]["add_special_tokens"] is True


def test_media_embed_without_instruction_sends_no_system_turn(openai_client, monkeypatch):
    """No instruction means the model's chat template supplies its default."""
    sent = {}

    def fake_post(url, headers=None, json=None, timeout=None):
        sent["body"] = json
        return FakeResponse(payload={"data": [{"index": 0, "embedding": [1.0]}]})

    monkeypatch.setattr(openai_client._session, "post", fake_post)
    openai_client.embed("m", [""], media=[{"type": "image", "mime": "image/jpeg", "data": "QUJD"}],
                        instruction="")

    assert [message["role"] for message in sent["body"]["messages"]] == ["user", "assistant"]


@pytest.mark.parametrize("media", [None, [{"type": "image", "data": "IMG"}]])
def test_ollama_refuses_an_instruction(client, monkeypatch, media):
    """Ollama can only take it as text, which changes the result without reliably steering it."""
    sent = []

    def fake_post(url, headers=None, json=None, timeout=None):
        sent.append(json["input"])
        return FakeResponse(payload={"embeddings": [[0.1]]})

    monkeypatch.setattr(client._session, "post", fake_post)

    with pytest.raises(LLMServerException, match="does not support a separate prompt or instruction"):
        client.embed("m", ["some text"], media=media, instruction="Represent the image.")
    assert sent == []

    # an empty instruction is fine, and text is still embedded
    client.embed("m", ["some text"], media=media, instruction="")
    assert sent == [[{"text": "some text", "image": "IMG"}] if media else ["some text"]]


def test_instruction_for_text_is_refused_rather_than_ignored(openai_client, monkeypatch):
    """The request for text has no place for an instruction."""
    monkeypatch.setattr(openai_client._session, "post", lambda *args, **kwargs: pytest.fail("should not be sent"))

    with pytest.raises(LLMServerException, match="only supported when embedding media"):
        openai_client.embed("m", ["some text"], instruction="Identify the topic.")


def test_media_embed_rejects_a_length_mismatch(openai_client):
    with pytest.raises(LLMServerException, match="each input needs exactly one media entry"):
        openai_client.embed("m", ["a", "b"], media=[{"type": "video", "data": "x"}])


def test_vectors_are_returned_in_input_order(openai_client, monkeypatch):
    """The API does not promise response order, so it is sorted by `index`."""
    def fake_post(url, headers=None, json=None, timeout=None):
        return FakeResponse(payload={"data": [{"index": 1, "embedding": [2.0]},
                                              {"index": 0, "embedding": [1.0]}]})

    monkeypatch.setattr(openai_client._session, "post", fake_post)
    assert openai_client.embed("m", ["first", "second"]) == [[1.0], [2.0]]


def test_missing_endpoint_is_reported_with_the_url(openai_client, monkeypatch):
    """
    A generatively-served model has no /v1/embeddings route at all, so a 404
    here means the wrong runner rather than a transient failure. The message
    names the URL that was missing.
    """
    def fake_post(url, headers=None, json=None, timeout=None):
        return FakeResponse(status_code=404, payload={"detail": "Not Found"})

    monkeypatch.setattr(openai_client._session, "post", fake_post)
    with pytest.raises(LLMServerException, match="does not exist on this server"):
        openai_client.embed("m", ["hello"])


def test_wrong_vector_count_is_refused(openai_client, monkeypatch):
    def fake_post(url, headers=None, json=None, timeout=None):
        return FakeResponse(payload={"data": [{"index": 0, "embedding": [1.0]}]})

    monkeypatch.setattr(openai_client._session, "post", fake_post)
    with pytest.raises(LLMServerException, match="cannot map vectors back"):
        openai_client.embed("m", ["one", "two"])


@pytest.fixture
def litellm_client():
    from common.lib.llm.clients.litellm_client import LiteLLMClient
    server = {"name": "l", "type": "litellm", "url": "http://proxy:4000", "auth_header": "Authorization: Bearer",
              "auth_key": "SECRET", "_id": "l"}
    return LiteLLMClient(DummyConfig(), server, log=None)


def test_litellm_embeds_text(litellm_client, monkeypatch):
    sent = {}

    def fake_post(url, headers=None, json=None, timeout=None):
        sent["url"], sent["headers"], sent["body"] = url, headers, json
        return FakeResponse(payload={"data": [{"index": 1, "embedding": [2.0]}, {"index": 0, "embedding": [1.0]}]})

    monkeypatch.setattr(litellm_client._session, "post", fake_post)

    assert litellm_client.embed("my-embedder", ["one", "two"], dimensions=1) == [[1.0], [2.0]]
    assert sent["url"] == "http://proxy:4000/v1/embeddings"
    assert sent["headers"]["Authorization"] == "Bearer SECRET"
    assert sent["body"] == {"model": "my-embedder", "input": ["one", "two"], "dimensions": 1}


@pytest.mark.parametrize("unsupported", [{"media": [{"type": "image", "data": "IMG"}]}, {"instruction": "Find topics"},
                                         {"cut_long_texts": True}])
def test_litellm_refuses_what_it_cannot_embed(litellm_client, monkeypatch, unsupported):
    """Embedding only the text would give a result that looks fine but is not what was asked for."""
    monkeypatch.setattr(litellm_client._session, "post", lambda *args, **kwargs: pytest.fail("should not be sent"))

    with pytest.raises(LLMServerException, match="not supported"):
        litellm_client.embed("my-embedder", ["a caption"], **unsupported)


def test_not_found_error_includes_the_answer_of_the_server(litellm_client, monkeypatch):
    """Through LiteLLM, a 404 can also come from the model behind it."""
    monkeypatch.setattr(litellm_client._session, "post", lambda *args, **kwargs: FakeResponse(
        status_code=404, payload={"error": "model has no embeddings"}, text="model has no embeddings"))

    with pytest.raises(LLMServerException, match="model has no embeddings"):
        litellm_client.embed("my-embedder", ["one"])


# --------------------------------------------------------------------------- #
# auth header spellings

@pytest.mark.parametrize("header,key", [
    ("Authorization: Bearer", "SECRET"),
    ("Authorization", "Bearer SECRET"),
    ("Authorization: Bearer", "Bearer SECRET"),
])
def test_bearer_token_spellings_all_produce_one_valid_header(header, key):
    """
    "Authorization: Bearer" is a header *value* prefix, not a name, but it is
    what people paste from curl examples. As a name it makes requests raise
    InvalidHeader, which reaches the user as "server unavailable".
    """
    from common.lib.llm.clients.openai_client import OpenAICompatibleClient
    server = {"name": "v", "type": "openai-like", "url": "http://h/v1",
              "auth_header": header, "auth_key": key, "_id": "v"}
    client = OpenAICompatibleClient(DummyConfig(), server, log=None)

    assert client._headers["Authorization"] == "Bearer SECRET"
    assert not any(":" in name for name in client._headers)


@pytest.mark.parametrize("server_type", ["ollama", "litellm", "openai-like"])
@pytest.mark.parametrize("header,key", [
    ("Authorization: Bearer", "SECRET"),
    ("Authorization", "Bearer SECRET"),
])
def test_prompts_use_the_same_auth_header_as_the_model_list(server_type, header, key):
    """
    Prompts are sent by LangChain rather than by the server client, so a header
    only the client understands gives a server that looks fine but fails on
    every prompt.
    """
    adapter = pytest.importorskip("common.lib.llm.adapter")
    server = {"name": "v", "type": server_type, "url": "http://h", "auth_header": header, "auth_key": key, "_id": "v"}
    llm = adapter.LLMAdapter(model={"wrapper": server_type, "local_id": "m"}, server=server).llm

    headers = llm.client_kwargs["headers"] if server_type == "ollama" else llm.default_headers
    assert headers == {"Authorization": "Bearer SECRET"}


def test_plain_header_name_is_left_alone():
    from common.lib.llm.clients.openai_client import OpenAICompatibleClient
    server = {"name": "v", "type": "openai-like", "url": "http://h/v1",
              "auth_header": "X-API-KEY", "auth_key": "SECRET", "_id": "v"}
    client = OpenAICompatibleClient(DummyConfig(), server, log=None)
    assert client._headers["X-API-KEY"] == "SECRET"


def test_no_auth_header_configured_sends_none():
    from common.lib.llm.clients.openai_client import OpenAICompatibleClient
    server = {"name": "v", "type": "openai-like", "url": "http://h/v1",
              "auth_header": "", "auth_key": "SECRET", "_id": "v"}
    client = OpenAICompatibleClient(DummyConfig(), server, log=None)
    assert list(client._headers) == ["Content-Type"]


# --------------------------------------------------------------------------- #
# clients that cannot embed must fail the way processors expect

def test_client_without_embedding_support_raises_a_catchable_error():
    """
    Processors catch LLMServerException and report it on the dataset. A bare
    NotImplementedError escapes that and crashes the run with a stack trace,
    which is what a third-party embedding model used to do.
    """
    from pathlib import Path
    from common.lib.llm.clients.thirdparty_client import ThirdPartyClient

    class RootConfig(DummyConfig):
        def get(self, key, default=None):
            return Path(__file__).resolve().parent.parent if key == "PATH_ROOT" else default

    server = {"name": "Third-party APIs", "type": "thirdparty", "url": "",
              "auth_header": "", "auth_key": "", "_id": "thirdparty-models"}
    client = ThirdPartyClient(RootConfig(), server, log=None)

    with pytest.raises(LLMServerException, match="not supported"):
        client.embed("text-embedding-3-small", ["hello"])


def test_the_error_names_the_model_and_connection_type():
    """The message has to be enough to act on, since it reaches the user as-is."""
    from pathlib import Path
    from common.lib.llm.clients.thirdparty_client import ThirdPartyClient

    class RootConfig(DummyConfig):
        def get(self, key, default=None):
            return Path(__file__).resolve().parent.parent if key == "PATH_ROOT" else default

    client = ThirdPartyClient(RootConfig(), {"name": "x", "type": "thirdparty", "url": "",
                                             "auth_header": "", "auth_key": "", "_id": "x"}, log=None)
    try:
        client.embed("text-embedding-3-small", ["hello"])
    except LLMServerException as e:
        assert "text-embedding-3-small" in str(e) and "thirdparty" in str(e)


def test_audio_capability_maps_to_an_audio_media_type(client):
    """
    Ollama reports `audio` for models with an audio encoder. Dropping it made
    the settings page under-report what a model like embeddinggemma-2 takes.
    """
    assert client.parse_supported_media_types(
        make_meta(["embedding", "vision", "audio"])) == ["text", "image", "audio"]


def test_audio_only_model_still_consumes_text(client):
    assert client.parse_supported_media_types(make_meta(["embedding", "audio"])) == ["text", "audio"]


# --------------------------------------------------------------------------- #
# resolve_model

def test_resolve_model_returns_the_model_and_its_server(config):
    from common.lib.llm.llm_client import resolve_model

    model, server, error = resolve_model(config, "emb", task="embed")
    assert error is None
    assert model["name"] == "Embedder" and server["_id"] == "ollama-test"


def test_resolve_model_refuses_a_model_that_cannot_do_the_task(config):
    """An embedding model returns a vector, so it cannot be prompted."""
    from common.lib.llm.llm_client import resolve_model

    model, server, error = resolve_model(config, "emb", task="generate")
    assert model is None and server is None and "not available" in error


def test_resolve_model_refuses_a_local_model_without_access(config):
    """
    The privilege is checked where the model is resolved, not only where the
    options are built: a processor that looked the model up itself would
    otherwise run a local one for a user who may not use it.
    """
    from common.lib.llm.llm_client import resolve_model

    config.settings["llm.access"] = False
    model, _, error = resolve_model(config, "emb", task="embed")
    assert model is None and error


def test_resolve_model_refuses_a_disabled_model(config):
    from common.lib.llm.llm_client import resolve_model

    model, _, error = resolve_model(config, "disabled", task="embed")
    assert model is None and error


def test_resolve_model_reports_a_missing_server(config):
    from common.lib.llm.llm_client import resolve_model

    config.settings["llm.servers"] = {}
    model, _, error = resolve_model(config, "emb", task="embed")
    assert model is None and "no longer configured" in error


def test_library_skips_a_model_whose_server_is_gone(config):
    """A leftover model entry should not break the whole options page."""
    config.settings["llm.servers"] = {}
    assert get_model_library(config, task="embed") == {}
