"""The API transport and media capture: what they do, and what they refuse to pretend."""

from __future__ import annotations

import json

import pytest

from navig_perplexity import api, engine
from navig_perplexity.engine import DelegationError, Request, delegate, resolve_backend
from navig_perplexity.threads import Registry

from fake_driver import FakeDriver


class FakeResult:
    def __init__(self, content: str, citations=None, model: str = "sonar") -> None:
        self.content = content
        self.citations = citations or []
        self.model = model
        self.usage = {"prompt_tokens": 10, "completion_tokens": 20}


class FakeClient:
    """Stands in for NAVIG's provider client (async search, sync close)."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.fail = False

    async def search(self, query, *, model=None, **kwargs):
        self.calls.append(("search", query, model))
        if self.fail:
            raise RuntimeError("401 Unauthorized")
        return FakeResult(f"answer to: {query}", citations=["https://example.com/a"], model=model)

    def close(self) -> None:
        self.calls.append(("close",))


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    FakeDriver.instances = []
    FakeDriver.fail_at = None
    FakeDriver.answer_text = "the finished work"
    FakeDriver.sources = []
    FakeDriver.sidebar_titles = []
    FakeDriver.media_urls = ["https://example.com/pic.png"]
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("NAVIG_SESSION_ID", "session-test")
    monkeypatch.delenv("DSH_SESSION_ID", raising=False)
    monkeypatch.delenv("PERPLEXITY_API_KEY", raising=False)
    monkeypatch.delenv("PPLX_API_KEY", raising=False)
    monkeypatch.delenv("NAVIG_PERPLEXITY_API_KEY", raising=False)
    monkeypatch.setattr(engine, "Driver", FakeDriver)
    return tmp_path


def keyed(monkeypatch, key: str = "pplx-test-key-123456") -> None:
    monkeypatch.setenv("PERPLEXITY_API_KEY", key)


# ── backend resolution ─────────────────────────────────────────────────


def test_backend_auto_prefers_the_api_when_a_key_exists(monkeypatch):
    assert resolve_backend("auto") == "cdp"
    keyed(monkeypatch)
    assert resolve_backend("auto") == "api"


def test_an_explicit_api_backend_requires_a_key():
    with pytest.raises(DelegationError) as excinfo:
        resolve_backend("api")
    assert "PERPLEXITY_API_KEY" in str(excinfo.value.hint)


def test_an_explicit_cdp_backend_wins_over_a_key(monkeypatch):
    keyed(monkeypatch)
    assert resolve_backend("cdp") == "cdp"


def test_an_unknown_backend_is_refused():
    with pytest.raises(DelegationError):
        resolve_backend("carrier-pigeon")


def test_the_key_is_never_printed(monkeypatch):
    keyed(monkeypatch, "pplx-super-secret-key-987")
    payload = api.models()
    assert "pplx-super-secret" not in json.dumps(payload)


# ── API models ─────────────────────────────────────────────────────────


def test_api_models_are_labelled_documented_not_discovered():
    listing = api.models()
    assert listing["source"] == "documented"
    labels = [row["label"] for row in listing["models"]]
    assert "sonar" in labels
    assert any("reasoning" in label for label in labels)
    caps = {cap["label"]: cap for cap in listing["capabilities"]}
    assert caps["sonar-reasoning"]["thinking"] is True
    assert "not discovered" in caps["sonar"]["notes"]


def test_configured_models_extend_the_documented_list(monkeypatch):
    monkeypatch.setattr(
        "navig_sdk.settings.get", lambda *a, **k: ["custom-sonar-9"], raising=False
    )
    listing = api.models()
    assert "custom-sonar-9" in [row["label"] for row in listing["models"]]


# ── the API ask ────────────────────────────────────────────────────────


def test_api_ask_returns_content_sources_and_usage(monkeypatch):
    keyed(monkeypatch)
    client = FakeClient()
    backend = api.ApiBackend(client_factory=lambda **_: client)
    out = backend.ask("what is a preprint?", model="sonar")
    assert out["ok"] is True
    assert out["answer"].startswith("answer to:")
    assert out["sources"] == ["https://example.com/a"]
    assert out["usage"]["completion_tokens"] == 20
    assert client.calls[0][0] == "search"


def test_api_ask_without_a_key_fails_with_a_hint():
    with pytest.raises(api.ApiError) as excinfo:
        api.ApiBackend(key="").ask("hello")
    assert "PERPLEXITY_API_KEY" in str(excinfo.value.hint)


def test_api_ask_reports_a_provider_failure_honestly(monkeypatch):
    keyed(monkeypatch)
    client = FakeClient()
    client.fail = True
    backend = api.ApiBackend(client_factory=lambda **_: client)
    with pytest.raises(api.ApiError) as excinfo:
        backend.ask("hello")
    assert "401" in str(excinfo.value)


def test_the_api_refuses_desktop_only_features_by_name(monkeypatch):
    keyed(monkeypatch)
    backend = api.ApiBackend(client_factory=lambda **_: FakeClient())
    with pytest.raises(api.ApiError) as mode:
        backend.require(mode="research", connectors=[], attachments=[])
    assert "mode" in str(mode.value).lower()
    with pytest.raises(api.ApiError):
        backend.require(mode="auto", connectors=["Figma"], attachments=[])
    with pytest.raises(api.ApiError):
        backend.require(mode="auto", connectors=[], attachments=["/tmp/a.pdf"])


# ── engine over the API ────────────────────────────────────────────────


def test_a_delegation_over_the_api_uses_the_registry_and_replays_history(monkeypatch):
    keyed(monkeypatch)
    client = FakeClient()
    real_backend = api.ApiBackend
    monkeypatch.setattr(engine.api_mod, "ApiBackend",
                        lambda **_: real_backend(client_factory=lambda **_: client))
    reg = Registry()

    first = delegate(Request(prompt="What is a preprint?", task="research", project="navig"),
                     registry=reg).as_dict()
    assert first["success"] is True
    assert first["backend"] == "api"
    assert first["model_used"] == "sonar-pro" or first["model_used"].startswith("sonar")
    assert first["sources"] == ["https://example.com/a"]
    thread = reg.get(first["thread_alias"])
    assert thread.backend == "api"
    assert thread.title

    second = delegate(Request(prompt="And a postprint?", thread=first["thread_alias"],
                              project="navig"), registry=reg).as_dict()
    assert second["thread_alias"] == first["thread_alias"]
    # The second call carried the first exchange as history.
    assert api.load_history(first["thread_alias"])
    assert any("postprint" in call[1] or "preprint" in call[1] for call in client.calls)


def test_an_api_thread_has_no_app_copy_to_delete(monkeypatch):
    keyed(monkeypatch)
    client = FakeClient()
    real_backend = api.ApiBackend
    monkeypatch.setattr(engine.api_mod, "ApiBackend",
                        lambda **_: real_backend(client_factory=lambda **_: client))
    reg = Registry()
    result = delegate(Request(prompt="ping", task="rewrite", project="navig",
                              lifecycle="temporary"), registry=reg).as_dict()
    from navig_perplexity.engine import forget

    FakeDriver.fail_at = "delete_thread"  # would fail if the engine tried the app
    out = forget([reg.get(result["thread_alias"])])
    assert out["success"] is True
    assert reg.find(result["thread_alias"]) is None


def test_api_results_carry_no_app_thread_identity(monkeypatch):
    keyed(monkeypatch)
    client = FakeClient()
    real_backend = api.ApiBackend
    monkeypatch.setattr(engine.api_mod, "ApiBackend",
                        lambda **_: real_backend(client_factory=lambda **_: client))
    result = delegate(Request(prompt="What is a preprint?", task="research", project="navig"),
                      registry=Registry()).as_dict()
    assert result["thread_id"] == ""
    assert result["thread_url"] == ""
    assert result["api_usage"]


# ── media capture ──────────────────────────────────────────────────────


def test_media_is_copied_into_the_conversation_folder(tmp_path, monkeypatch):
    import io
    import urllib.request

    class Blob(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: Blob(b"png-bytes"))
    reg = Registry()
    result = delegate(Request(prompt="Summarise this", project="navig", media=True),
                      registry=reg).as_dict()
    assert result["media"], "no media was downloaded"
    saved = result["media"][0]
    assert (tmp_path / "data" / "perplexity" / "media").as_posix() in saved.replace("\\", "/")
    thread = reg.get(result["thread_alias"])
    assert any(item.get("path") == saved for item in json.loads(thread.artifacts))


def test_image_urls_written_as_markup_are_found():
    from navig_perplexity.engine import _image_urls_in_text

    text = ('Here: <img src="https://st.perplexity.ai/a.png" width="350" /> and '
            '![x](https://example.com/b.jpg) plus https://example.com/c.webp?x=1')
    urls = _image_urls_in_text(text)
    assert "https://st.perplexity.ai/a.png" in urls
    assert "https://example.com/b.jpg" in urls
    assert "https://example.com/c.webp?x=1" in urls
    assert _image_urls_in_text("no images here") == []


def test_the_media_suffix_falls_back_to_the_content_type(monkeypatch, tmp_path):
    import io
    import urllib.request

    class Response(io.BytesIO):
        headers = {"Content-Type": "image/jpeg"}

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: Response(b"jpeg"))
    reg = Registry()
    reg.create(alias="media", project="navig")
    from navig_perplexity.engine import _download_media

    saved = _download_media(["https://example.com/no-extension"], reg, "media")
    assert saved and saved[0].endswith(".jpg")


def test_a_screenshot_is_written_and_linked(tmp_path):
    from fake_driver import FakeDriver as Driver

    target = tmp_path / "shot.png"
    with Driver() as driver:
        out = driver.screenshot(str(target))
    assert out["ok"] is True
    assert target.read_bytes() == b"fake-png"
