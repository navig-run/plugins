"""The OpenAI-compatible endpoint and the simple ask API — transport-free tests."""

from __future__ import annotations

import json
import socket
import threading
from contextlib import contextmanager

import pytest

from navig_voice.server import ChatApp, make_server


def _post(app: ChatApp, path: str, payload: dict, headers: dict[str, str] | None = None):
    return app.handle(
        "POST",
        path,
        headers or {},
        json.dumps(payload).encode("utf-8"),
    )


def _chat(app: ChatApp, text: str, headers: dict[str, str] | None = None, **extra):
    payload = {"model": "navig-voice", "messages": [{"role": "user", "content": text}]}
    payload.update(extra)
    return _post(app, "/v1/chat/completions", payload, headers)


def test_chat_completion_is_openai_shaped(make_engine):
    app = ChatApp(engine=make_engine())
    result = _chat(app, "turn on the desk lamp")
    assert result.status == 200
    body = result.payload
    assert body["object"] == "chat.completion"
    assert body["id"].startswith("chatcmpl-")
    assert isinstance(body["created"], int)
    assert body["model"] == "navig-voice"
    choice = body["choices"][0]
    assert choice["index"] == 0
    assert choice["finish_reason"] == "stop"
    assert choice["message"]["role"] == "assistant"
    assert body["usage"]["total_tokens"] == (
        body["usage"]["prompt_tokens"] + body["usage"]["completion_tokens"]
    )


def test_chat_completion_content_is_the_display_text(make_engine):
    app = ChatApp(engine=make_engine())
    body = _chat(app, "turn on the desk lamp").payload
    content = body["choices"][0]["message"]["content"]
    assert content == "Desk lamp: on"


def test_chat_completion_echoes_the_requested_model(make_engine):
    app = ChatApp(engine=make_engine())
    body = _chat(app, "what time is it", model="gpt-4o-mini").payload
    assert body["model"] == "gpt-4o-mini"


def test_chat_completion_streams_sse_chunks(make_engine):
    app = ChatApp(engine=make_engine())
    result = _chat(app, "turn on the desk lamp", stream=True)
    assert result.status == 200
    assert result.sse is not None
    assert len(result.sse) == 3
    first, content, last = result.sse
    assert first["object"] == "chat.completion.chunk"
    assert first["choices"][0]["delta"] == {"role": "assistant"}
    assert content["choices"][0]["delta"] == {"content": "Desk lamp: on"}
    assert last["choices"][0]["finish_reason"] == "stop"
    assert all(chunk["id"] == first["id"] for chunk in result.sse)


def test_chat_completion_requires_auth_when_configured(make_engine):
    engine = make_engine()
    app = ChatApp(engine=engine, auth_token="s3cret")
    missing = _chat(app, "hello")
    assert missing.status == 401
    assert missing.payload["error"]["code"] == "invalid_api_key"
    wrong = _chat(app, "hello", headers={"authorization": "Bearer nope"})
    assert wrong.status == 401
    good = _chat(app, "hello", headers={"authorization": "Bearer s3cret"})
    assert good.status == 200


def test_chat_completion_rejects_invalid_json(make_engine):
    app = ChatApp(engine=make_engine())
    result = app.handle("POST", "/v1/chat/completions", {}, b"{nope")
    assert result.status == 400
    assert "valid JSON" in result.payload["error"]["message"]


def test_chat_completion_rejects_empty_body(make_engine):
    app = ChatApp(engine=make_engine())
    result = app.handle("POST", "/v1/chat/completions", {}, b"")
    assert result.status == 400


def test_chat_completion_requires_a_user_message(make_engine):
    app = ChatApp(engine=make_engine())
    result = _post(
        app,
        "/v1/chat/completions",
        {"messages": [{"role": "system", "content": "you are a voice assistant"}]},
    )
    assert result.status == 400
    assert result.payload["error"]["param"] == "messages"


def test_chat_completion_accepts_content_parts(make_engine):
    app = ChatApp(engine=make_engine())
    result = _post(
        app,
        "/v1/chat/completions",
        {
            "messages": [
                {
                    "role": "user",
                    "content": [{"type": "text", "text": "what time is it"}],
                }
            ]
        },
    )
    assert result.status == 200
    assert result.payload["choices"][0]["message"]["content"]


def test_chat_completion_rejects_get(make_engine):
    app = ChatApp(engine=make_engine())
    result = app.handle("GET", "/v1/chat/completions", {}, b"")
    assert result.status == 405


def test_ask_returns_the_three_channels(make_engine):
    app = ChatApp(engine=make_engine())
    result = _post(app, "/ask", {"text": "turn on the desk lamp"})
    assert result.status == 200
    body = result.payload
    assert body["ok"] is True
    assert body["speech"]
    assert body["display_text"] == "Desk lamp: on"
    assert body["intent"] == "home.power"
    assert body["skill"] == "home"
    assert body["language"] == "en"
    assert isinstance(body["directives"], list)


def test_ask_batch_returns_a_plan_and_confirm_executes(make_engine):
    app = ChatApp(engine=make_engine())
    planned = _post(app, "/ask", {"text": "turn off everything"}).payload
    assert planned["data"]["requires_confirmation"] is True
    token = planned["data"]["token"]
    executed = _post(app, "/ask", {"confirm": token}).payload
    assert executed["ok"] is True
    assert executed["data"]["done"] == 3


def test_ask_requires_text(make_engine):
    app = ChatApp(engine=make_engine())
    assert _post(app, "/ask", {}).status == 400
    assert _post(app, "/ask", {"text": "  "}).status == 400


def test_ask_requires_auth_when_configured(make_engine):
    app = ChatApp(engine=make_engine(), auth_token="s3cret")
    assert _post(app, "/ask", {"text": "hello"}).status == 401
    assert _post(app, "/ask", {"text": "hello"}, {"authorization": "Bearer s3cret"}).status == 200


def test_ask_accepts_a_language_override(make_engine):
    app = ChatApp(engine=make_engine())
    body = _post(app, "/ask", {"text": "status", "language": "fr"}).payload
    assert body["language"] == "fr"


def test_health_is_open_and_leaks_no_token(make_engine):
    app = ChatApp(engine=make_engine(), auth_token="s3cret")
    result = app.handle("GET", "/health", {}, b"")
    assert result.status == 200
    assert result.payload["service"] == "navig-voice"
    assert result.payload["auth_required"] is True
    assert result.payload["ok"] is True
    assert "s3cret" not in json.dumps(result.payload)


def test_skills_lists_the_manifests(make_engine):
    app = ChatApp(engine=make_engine())
    result = app.handle("GET", "/skills", {}, b"")
    assert result.status == 200
    names = {skill["name"] for skill in result.payload["skills"]}
    assert names == {"home", "timers", "alarms", "status", "time", "help", "persona"}
    assert result.payload["endpoints"]["chat"] == "/v1/chat/completions"


def test_skills_requires_auth_when_configured(make_engine):
    app = ChatApp(engine=make_engine(), auth_token="s3cret")
    assert app.handle("GET", "/skills", {}, b"").status == 401
    result = app.handle("GET", "/skills", {"authorization": "Bearer s3cret"}, b"")
    assert result.status == 200


def test_index_and_unknown_routes(make_engine):
    app = ChatApp(engine=make_engine())
    index = app.handle("GET", "/", {}, b"")
    assert index.status == 200
    assert "/v1/chat/completions" in index.payload["endpoints"]
    assert app.handle("GET", "/nope", {}, b"").status == 404


def test_requests_are_counted(make_engine):
    app = ChatApp(engine=make_engine())
    app.handle("GET", "/health", {}, b"")
    app.handle("GET", "/health", {}, b"")
    assert app.requests == 2


# ── over a real socket ───────────────────────────────────────────────────


@contextmanager
def _listening(app: ChatApp):
    server = make_server("127.0.0.1", 0, app)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def _raw(server, data: bytes) -> bytes:
    """Send bytes, then read until the server closes the connection."""
    with socket.create_connection(server.server_address, timeout=10) as client:
        client.sendall(data)
        received = b""
        while chunk := client.recv(65536):
            received += chunk
        return received


SMUGGLED = b"GET /health HTTP/1.1\r\nHost: x\r\n\r\n"


@pytest.mark.parametrize(
    ("request_head", "status"),
    [
        (b"POST /ask HTTP/1.1\r\nHost: x\r\nContent-Length: 99999999\r\n\r\n", b"413"),
        (b"POST /ask HTTP/1.1\r\nHost: x\r\nContent-Length: -1\r\n\r\n", b"413"),
        (b"POST /ask HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n", b"411"),
        (b"GET /health HTTP/1.1\r\nHost: x\r\nContent-Length: 37\r\n\r\n", b"200"),
    ],
)
def test_an_unread_body_is_never_taken_for_another_request(make_engine, request_head, status):
    app = ChatApp(engine=make_engine(), auth_token="")
    with _listening(app) as server:
        received = _raw(server, request_head + SMUGGLED)
    assert received.startswith(b"HTTP/1.1 " + status)
    assert received.count(b"HTTP/1.1 ") == 1
    assert b"Connection: close" in received


def test_a_silent_client_is_let_go(make_engine, monkeypatch):
    monkeypatch.setattr("navig_voice.server._VoiceHandler.timeout", 0.2)
    with _listening(ChatApp(engine=make_engine(), auth_token="")) as server:
        assert _raw(server, b"POST /ask HTTP/1.1\r\nHost: x\r\nContent-Length: 12\r\n\r\n") == b""


def test_a_token_outside_ascii_is_compared_not_crashed_on(make_engine):
    app = ChatApp(engine=make_engine(), auth_token="cl\u00e9")
    for supplied, status in (("cl\u00e9", 200), ("cl\u00e9".encode().decode("latin-1"), 200), ("\u043a\u043b", 401)):
        assert app.handle("GET", "/skills", {"Authorization": f"Bearer {supplied}"}, b"").status == status


@pytest.mark.parametrize("path", ["/ask", "/v1/chat/completions"])
def test_a_failing_skill_still_gets_an_answer(make_engine, monkeypatch, path):
    app = ChatApp(engine=make_engine(), auth_token="")

    def broken(*_args):
        raise RuntimeError("private detail")

    monkeypatch.setattr(app.engine, "ask", broken)
    body = json.dumps({"text": "hi", "messages": [{"role": "user", "content": "hi"}]}).encode()
    result = app.handle("POST", path, {}, body)
    assert result.status == 500
    assert "private detail" not in json.dumps(result.payload)
