"""Test bootstrap: this tree's core, an isolated data dir, and no network.

Every test uses :class:`FakeTransport` and :class:`FakeSecrets`; nothing here
opens a socket, reads the operator's config or touches the real vault.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

_TESTS = Path(__file__).resolve().parent
_PLUGIN = _TESTS.parent
_REPO = _PLUGIN.parents[1]

for _candidate in (
    _REPO / "registry" / "sdk" / "python" / "navig_sdk",
    _REPO / "core",
    _PLUGIN,
):
    if _candidate.exists():
        sys.path.insert(0, str(_candidate.parent if _candidate.name == "navig" else _candidate))

from navig_router import config as config_mod  # noqa: E402
from navig_router.config import Alias, Provider, Registry, Settings  # noqa: E402
from navig_router.secrets import SecretError  # noqa: E402
from navig_router.transport import HttpResponse, ProviderHTTPError  # noqa: E402

# ── isolation ───────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    """Never read the operator's config, stats or vault."""
    data = tmp_path / "data"
    monkeypatch.setenv("NAVIG_DATA_DIR", str(data))
    monkeypatch.setenv("NAVIG_ROUTER_DATA", str(data / "router"))
    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("NAVIG_ROUTER_CONFIG", str(tmp_path / "router" / "config.json"))
    monkeypatch.setattr(config_mod, "_navig_config_overlay", lambda: {})
    from navig_router import service

    service.reset_router()
    yield
    service.reset_router()


# ── registry ────────────────────────────────────────────────────────────────


def make_registry(*, auth: bool = False, retries: int = 2) -> Registry:
    providers = {
        "alpha": Provider(
            id="alpha", base_url="https://alpha.test/v1", api="openai",
            key_ref="vault:alpha", models={"fast": "alpha-fast-1", "slow": "alpha-slow-1"},
            pricing={"alpha-slow-1": (10.0, 10.0), "alpha-fast-1": (1.0, 1.0)},
        ),
        "beta": Provider(
            id="beta", base_url="https://beta.test/v1", api="openai",
            key_ref="vault:beta", models={"fast": "beta-fast-1"},
            pricing={"beta-fast-1": (0.1, 0.1)},
        ),
        "gamma": Provider(
            id="gamma", base_url="https://gamma.test", api="anthropic",
            key_ref="vault:gamma", models={"smart": "claude-test-1"},
            pricing={"claude-test-1": (3.0, 15.0)},
        ),
        "free": Provider(
            id="free", base_url="http://127.0.0.1:9/v1", api="openai",
            key_ref="", models={"local": "local-1"},
        ),
    }
    aliases = {
        "t/fast": Alias("t/fast", ("alpha/fast", "beta/fast")),
        "t/smart": Alias("t/smart", ("gamma/smart", "beta/fast")),
        "t/local": Alias("t/local", ("free/local",)),
        "t/cheap": Alias("t/cheap", ("alpha/slow", "beta/fast"), strategy="cheapest"),
        "t/solo": Alias("t/solo", ("beta/fast",)),
    }
    settings = Settings(
        retries=retries, backoff_base=0.01, backoff_max=0.05, timeout=5.0,
        auth_enabled=auth, auth_vault_ref="router", health_ttl=60.0,
    )
    return Registry(providers=providers, aliases=aliases, settings=settings, source="test")


@pytest.fixture()
def registry() -> Registry:
    return make_registry()


# ── fake vault ──────────────────────────────────────────────────────────────


class FakeSecrets:
    """A resolver-shaped object: no vault, no environment, no cache."""

    def __init__(self, values: dict[str, str] | None = None) -> None:
        self.values = dict(values or {"alpha": "sk-alpha-secret", "beta": "sk-beta-secret",
                                      "gamma": "sk-gamma-secret"})
        self.calls: list[str] = []
        self.invalidated = 0
        self.vault: dict[str, str] = {}

    def resolve(self, ref: str, *, caller: str = "test") -> str:
        self.calls.append(ref)
        key = str(ref or "").removeprefix("vault:").removeprefix("id:")
        if key in self.values:
            return self.values[key]
        raise SecretError(f"{ref} is not set", ref=ref, status="missing")

    def status(self, ref: str) -> str:
        if not ref:
            return "none"
        key = str(ref).removeprefix("vault:").removeprefix("id:")
        return "present" if key in self.values else "missing"

    def invalidate(self, ref: str | None = None) -> None:
        self.invalidated += 1

    def vault_token(self, label: str = "router") -> str:
        return self.vault.get(label, "")


@pytest.fixture()
def secrets() -> FakeSecrets:
    return FakeSecrets()


# ── fake transport ──────────────────────────────────────────────────────────


class FakeTransport:
    """Scripted HTTP: queues per URL, SSE streams per URL, recorded calls."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.stream_calls: list[dict[str, Any]] = []
        self.queues: dict[str, list[Any]] = {}
        self.default: dict[str, Any] = {}
        self.stream_queues: dict[str, list[Any]] = {}
        self.health: dict[str, Any] = {}

    def on(self, url: str, response: Any) -> FakeTransport:
        self.default[url] = response
        return self

    def queue(self, url: str, responses: list[Any]) -> FakeTransport:
        self.queues[url] = list(responses)
        return self

    def stream(self, url: str, events: Any) -> FakeTransport:
        """One stream of ``(event, data)`` pairs, or a list of streams for retries."""
        if isinstance(events, list) and all(
            isinstance(item, tuple) and len(item) == 2 for item in events
        ):
            self.stream_queues[url] = [events]
        else:
            self.stream_queues[url] = list(events) if isinstance(events, list) else [events]
        return self

    def health_for(self, url: str, response: Any) -> FakeTransport:
        self.health[url] = response
        return self

    async def post_json(self, url: str, headers: dict[str, str], payload: dict[str, Any],
                        **_: Any) -> HttpResponse:
        self.calls.append({"url": url, "headers": headers, "payload": payload})
        item = self._next(url)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, HttpResponse):
            return item
        return HttpResponse(status=200, body=item)

    async def get_json(self, url: str, headers: dict[str, str], **_: Any) -> HttpResponse:
        self.calls.append({"url": url, "headers": headers, "payload": None})
        item = self.health.get(url)
        if item is None:
            item = self.default.get(url, {"data": []})
        if isinstance(item, Exception):
            raise item
        if isinstance(item, HttpResponse):
            return item
        return HttpResponse(status=200, body=item)

    def stream_sse(self, url: str, headers: dict[str, str], payload: dict[str, Any],
                   **_: Any):
        self.stream_calls.append({"url": url, "headers": headers, "payload": payload})
        return self._stream(url)

    async def _stream(self, url: str):
        queue = self.stream_queues.get(url)
        item = queue.pop(0) if queue else [("message", "[DONE]")]
        if isinstance(item, Exception):
            raise item
        for entry in item:
            if isinstance(entry, Exception):
                raise entry
            event, data = entry
            yield event, data

    def _next(self, url: str) -> Any:
        queue = self.queues.get(url)
        if queue:
            return queue.pop(0)
        if url in self.default:
            return self.default[url]
        raise ProviderHTTPError(500, f"no scripted response for {url}", code="test_unscripted")


@pytest.fixture()
def transport() -> FakeTransport:
    return FakeTransport()


@pytest.fixture()
def sleeps() -> list[float]:
    return []


@pytest.fixture()
def make_router(tmp_path, transport, secrets, sleeps):
    from navig_router.router import Router
    from navig_router.stats import StatsStore

    def build(reg: Registry | None = None, *, stats: StatsStore | None = None):
        async def sleep(delay: float) -> None:
            sleeps.append(delay)

        return Router(
            reg or make_registry(),
            transport=transport,
            secrets=secrets,
            stats=stats or StatsStore(tmp_path / "stats"),
            sleep=sleep,
        )

    return build


# ── response helpers ────────────────────────────────────────────────────────


def openai_body(text: str = "hello", *, usage: bool = True) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 1,
        "model": "upstream",
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": text},
            "finish_reason": "stop",
        }],
    }
    if usage:
        body["usage"] = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
    return body


def anthropic_body(text: str = "hello", *, usage: bool = True) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": "claude-test-1",
        "content": [{"type": "text", "text": text}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
    }
    if usage:
        body["usage"] = {"input_tokens": 12, "output_tokens": 7}
    return body


def sse(payload: dict[str, Any], event: str | None = None) -> tuple[str | None, str]:
    import json

    return event, json.dumps(payload)
