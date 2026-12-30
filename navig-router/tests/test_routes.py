"""The HTTP surface: auth, both wire shapes, streaming, models and health."""

from __future__ import annotations

import json

import pytest

aiohttp = pytest.importorskip("aiohttp")

from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402
from conftest import anthropic_body, make_registry, openai_body, sse  # noqa: E402
from navig_router import deck_routes, service  # noqa: E402
from navig_router.auth import AuthManager  # noqa: E402
from navig_router.config import data_root  # noqa: E402

ALPHA = "https://alpha.test/v1/chat/completions"
GAMMA = "https://gamma.test/v1/messages"


@pytest.fixture()
def app(monkeypatch):
    import navig.modules.gate as gate

    monkeypatch.setattr(gate, "requires_module", lambda _id: (lambda handler: handler))
    application = web.Application()
    deck_routes.register(application)
    return application


@pytest.fixture()
def router(monkeypatch, transport, secrets, tmp_path):
    from navig_router.router import Router
    from navig_router.stats import StatsStore

    instance = Router(
        make_registry(auth=True),
        transport=transport,
        secrets=secrets,
        stats=StatsStore(tmp_path / "route-stats"),
    )
    monkeypatch.setattr(service, "get_router", lambda reload=False: instance)
    return instance


@pytest.fixture()
def token(tmp_path) -> str:
    return AuthManager(data_root()).create_token("test-client")[0]


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def test_a_request_without_a_token_is_refused(app, router):
    async with TestClient(TestServer(app)) as client:
        response = await client.post("/v1/chat/completions", json={
            "model": "t/fast", "messages": [{"role": "user", "content": "hi"}]})
        payload = await response.json()
    assert response.status == 401
    assert payload["error"]["code"] == "invalid_api_key"
    assert response.headers["WWW-Authenticate"] == "Bearer"


async def test_an_anthropic_auth_failure_uses_the_anthropic_shape(app, router):
    async with TestClient(TestServer(app)) as client:
        response = await client.post("/v1/messages", json={
            "model": "t/smart", "max_tokens": 8,
            "messages": [{"role": "user", "content": "hi"}]})
        payload = await response.json()
    assert response.status == 401
    assert payload["type"] == "error"
    assert payload["error"]["type"] == "authentication_error"


async def test_chat_completions_non_streaming(app, router, transport, token):
    transport.on(ALPHA, openai_body("hello over http"))
    async with TestClient(TestServer(app)) as client:
        response = await client.post("/v1/chat/completions", headers=auth(token), json={
            "model": "t/fast", "messages": [{"role": "user", "content": "hi"}]})
        payload = await response.json()
    assert response.status == 200
    assert payload["model"] == "t/fast"
    assert payload["choices"][0]["message"]["content"] == "hello over http"
    assert payload["usage"]["prompt_tokens"] == 10


async def test_chat_completions_per_request_strategy(app, router, transport, token):
    transport.on("https://beta.test/v1/chat/completions", openai_body("beta"))
    async with TestClient(TestServer(app)) as client:
        response = await client.post("/v1/chat/completions", headers={
            **auth(token), "x-router-strategy": "cheapest"}, json={
            "model": "t/cheap", "messages": [{"role": "user", "content": "hi"}]})
        payload = await response.json()
    assert response.status == 200
    assert payload["choices"][0]["message"]["content"] == "beta"


async def test_messages_shim_maps_the_anthropic_request_and_response(app, router, transport, token):
    transport.on(GAMMA, anthropic_body("hello from claude"))
    async with TestClient(TestServer(app)) as client:
        response = await client.post("/v1/messages", headers={
            **auth(token), "anthropic-version": "2023-06-01"}, json={
            "model": "t/smart", "max_tokens": 64,
            "system": "be nice",
            "messages": [{"role": "user", "content": "hi"}]})
        payload = await response.json()
    assert response.status == 200
    assert payload["type"] == "message"
    assert payload["role"] == "assistant"
    assert payload["model"] == "t/smart"
    assert payload["content"][0] == {"type": "text", "text": "hello from claude"}
    assert payload["stop_reason"] == "end_turn"
    assert payload["usage"]["input_tokens"] == 12
    sent = transport.calls[0]["payload"]
    assert sent["model"] == "claude-test-1"
    assert sent["system"] == "be nice"
    assert sent["max_tokens"] == 64


async def test_count_tokens_answers_without_calling_a_provider(app, router, transport, token):
    async with TestClient(TestServer(app)) as client:
        response = await client.post("/v1/messages/count_tokens", headers={
            **auth(token), "anthropic-version": "2023-06-01"}, json={
            "model": "t/smart", "messages": [{"role": "user", "content": "count me"}]})
        payload = await response.json()
    assert response.status == 200
    assert payload["input_tokens"] > 0
    assert transport.calls == []


async def test_models_openai_shape(app, router, token):
    async with TestClient(TestServer(app)) as client:
        response = await client.get("/v1/models", headers=auth(token))
        payload = await response.json()
    assert response.status == 200
    assert payload["object"] == "list"
    ids = {entry["id"] for entry in payload["data"]}
    assert {"t/fast", "t/smart", "t/local"} <= ids
    entry = next(entry for entry in payload["data"] if entry["id"] == "t/fast")
    assert entry["object"] == "model"
    assert entry["router"]["targets"] == ["alpha/fast", "beta/fast"]


async def test_models_anthropic_shape_and_provider_listing(app, router, token):
    async with TestClient(TestServer(app)) as client:
        response = await client.get(
            "/v1/models?include=providers",
            headers={**auth(token), "anthropic-version": "2023-06-01"})
        payload = await response.json()
    assert response.status == 200
    assert payload["has_more"] is False
    assert payload["first_id"]
    ids = {entry["id"] for entry in payload["data"]}
    assert "alpha/fast" in ids
    assert all(entry["type"] == "model" for entry in payload["data"])


async def test_health_reports_reachability_without_a_key(app, router, transport):
    transport.health_for("https://alpha.test/v1/models", {"data": [{"id": "a"}, {"id": "b"}]})
    transport.health_for("https://beta.test/v1/models", {"data": []})
    transport.health_for("https://gamma.test/v1/models", {"data": []})
    transport.health_for("http://127.0.0.1:9/v1/models", {"data": []})
    async with TestClient(TestServer(app)) as client:
        response = await client.get("/router/health")
        payload = await response.json()
    assert response.status == 200
    data = payload["data"]
    assert data["ok"] is True
    assert data["providers"]["alpha"]["state"] == "ready"
    assert data["providers"]["alpha"]["listed_models"] == 2
    assert data["providers"]["free"]["key"] == "none"
    assert "sk-" not in json.dumps(payload)


async def test_chat_streaming_is_sse_and_ends_with_done(app, router, transport, token):
    transport.stream(ALPHA, [
        sse({"id": "chatcmpl-9", "object": "chat.completion.chunk", "model": "upstream",
             "choices": [{"index": 0, "delta": {"content": "streamed"},
                          "finish_reason": None}]}),
        sse({"id": "chatcmpl-9", "object": "chat.completion.chunk", "model": "upstream",
             "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}),
        sse("[DONE]"),
    ])
    async with TestClient(TestServer(app)) as client:
        response = await client.post("/v1/chat/completions", headers=auth(token), json={
            "model": "t/fast", "stream": True,
            "messages": [{"role": "user", "content": "hi"}]})
        body = await response.text()
    assert response.status == 200
    assert "text/event-stream" in response.headers["Content-Type"]
    assert '"content": "streamed"' in body
    assert '"model": "t/fast"' in body
    assert body.rstrip().endswith("data: [DONE]")


async def test_messages_streaming_uses_anthropic_events(app, router, transport, token):
    transport.stream(GAMMA, [
        sse({"type": "message_start", "message": {
            "id": "msg_9", "usage": {"input_tokens": 11, "output_tokens": 0}}},
            event="message_start"),
        sse({"type": "content_block_start", "index": 0,
             "content_block": {"type": "text", "text": ""}}, event="content_block_start"),
        sse({"type": "content_block_delta", "index": 0,
             "delta": {"type": "text_delta", "text": "hello"}},
            event="content_block_delta"),
        sse({"type": "content_block_stop", "index": 0}, event="content_block_stop"),
        sse({"type": "message_delta", "delta": {"stop_reason": "end_turn"},
             "usage": {"output_tokens": 3}}, event="message_delta"),
        sse({"type": "message_stop"}, event="message_stop"),
    ])
    async with TestClient(TestServer(app)) as client:
        response = await client.post("/v1/messages", headers={
            **auth(token), "anthropic-version": "2023-06-01"}, json={
            "model": "t/smart", "max_tokens": 32, "stream": True,
            "messages": [{"role": "user", "content": "hi"}]})
        body = await response.text()
    assert response.status == 200
    assert "event: message_start" in body
    assert "event: content_block_delta" in body
    assert '"text": "hello"' in body
    assert "event: message_stop" in body
    assert '"model": "t/smart"' in body


async def test_an_unknown_model_is_a_404_with_aliases(app, router, token):
    async with TestClient(TestServer(app)) as client:
        response = await client.post("/v1/chat/completions", headers=auth(token), json={
            "model": "nope/nope", "messages": [{"role": "user", "content": "hi"}]})
        payload = await response.json()
    assert response.status == 404
    assert payload["error"]["code"] == "model_not_found"
    assert "t/fast" in payload["error"]["details"]["aliases"]


async def test_a_disabled_module_fails_closed(monkeypatch):
    import navig.modules.registry as registry_module

    class Disabled:
        def is_enabled(self, module_id: str) -> bool:
            return False

    monkeypatch.setattr(registry_module, "get_registry", lambda: Disabled())
    application = web.Application()
    deck_routes.register(application)
    async with TestClient(TestServer(application)) as client:
        response = await client.get("/router/health")
        payload = await response.json()
    assert response.status == 403
    assert payload["error"] == "module_disabled"
    assert payload["module"] == "router"


def test_the_route_table_is_pinned():
    table = deck_routes.routes_snapshot()
    assert table == [
        {"method": "POST", "path": "/v1/chat/completions"},
        {"method": "POST", "path": "/v1/messages"},
        {"method": "POST", "path": "/v1/messages/count_tokens"},
        {"method": "GET", "path": "/v1/models"},
        {"method": "GET", "path": "/router/health"},
    ]
