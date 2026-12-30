"""The HTTP surface: health, routing, guards, honest failure, no 500s."""

from __future__ import annotations

import json

import pytest

from navig_alice import protocol
from navig_alice.config import Settings
from navig_alice.server import (
    ALICE_PATH,
    HEALTH_PATH,
    MAX_BODY_BYTES,
    AliceApp,
    HttpResult,
    make_server,
)
from navig_alice.testkit import build_request


class RecordingHandler:
    """A handler that records parsed requests and returns a fixed response."""

    def __init__(self, *, exc: Exception | None = None) -> None:
        self.requests: list = []
        self.exc = exc
        self.response = protocol.response("Okay.", session_state={"intent": "status"})

    def handle(self, request):
        self.requests.append(request)
        if self.exc is not None:
            raise self.exc
        return self.response


def body_for(phrase: str = "статус", **kwargs) -> bytes:
    return json.dumps(build_request(phrase, **kwargs)).encode("utf-8")


def app_for(handler=None, settings=None) -> AliceApp:
    return AliceApp(settings=settings or Settings(), handler=handler or RecordingHandler())


def test_health_is_liveness_without_secrets():
    settings = Settings(skill_id="skill-secret-value", iot_token="y0_AgAAAA-secret")
    result = app_for(settings=settings).handle("GET", HEALTH_PATH, {}, b"")
    assert isinstance(result, HttpResult)
    assert result.status == 200
    assert result.payload["ok"] is True
    assert result.payload["service"] == "navig-alice"
    assert result.payload["skill_id_configured"] is True
    assert result.payload["iot_token_configured"] is True
    rendered = json.dumps(result.payload)
    assert "skill-secret-value" not in rendered
    assert "y0_AgAAAA-secret" not in rendered


def test_health_counts_requests():
    app = app_for()
    app.handle("GET", HEALTH_PATH, {}, b"")
    assert app.handle("GET", HEALTH_PATH, {}, b"").payload["requests"] == 2


def test_post_to_alice_dispatches_the_parsed_request():
    handler = RecordingHandler()
    result = app_for(handler).handle("POST", ALICE_PATH, {}, body_for("включи лампу"))
    assert result.status == 200
    assert handler.requests[0].command == "включи лампу"
    assert result.payload["response"]["text"] == "Okay."


def test_a_query_string_on_the_path_still_routes():
    handler = RecordingHandler()
    result = app_for(handler).handle("POST", f"{ALICE_PATH}?debug=1", {}, body_for())
    assert result.status == 200
    assert len(handler.requests) == 1


@pytest.mark.parametrize(("method", "path"), [("GET", ALICE_PATH), ("POST", HEALTH_PATH)])
def test_the_wrong_method_is_refused(method, path):
    assert app_for().handle(method, path, {}, b"").status == 405


def test_unknown_paths_are_404():
    result = app_for().handle("GET", "/nope", {}, b"")
    assert result.status == 404 and result.payload["ok"] is False


def test_an_empty_body_is_400():
    assert app_for().handle("POST", ALICE_PATH, {}, b"").status == 400


def test_invalid_json_is_400_not_500():
    result = app_for().handle("POST", ALICE_PATH, {}, b"{not json")
    assert result.status == 400
    assert "JSON" in result.payload["error"]


def test_a_json_array_is_400():
    assert app_for().handle("POST", ALICE_PATH, {}, b"[]").status == 400


def test_a_malformed_dialogs_body_is_400():
    result = app_for().handle("POST", ALICE_PATH, {}, b'{"session": {}}')
    assert result.status == 400
    assert "request" in result.payload["error"]


def test_an_unsupported_request_type_is_400():
    body = json.dumps(build_request("x", request_type="AudioPlayer.PlaybackStarted")).encode()
    assert app_for().handle("POST", ALICE_PATH, {}, body).status == 400


def test_an_oversized_body_is_413():
    result = app_for().handle("POST", ALICE_PATH, {}, b"x" * (MAX_BODY_BYTES + 1))
    assert result.status == 413


def test_a_handler_crash_still_answers_with_a_valid_dialogs_response():
    app = app_for(RecordingHandler(exc=RuntimeError("boom")))
    result = app.handle("POST", ALICE_PATH, {}, body_for())
    assert result.status == 200
    assert protocol.validate_response(result.payload) == []
    assert "Что-то пошло не так" in result.payload["response"]["text"]
    assert "boom" not in json.dumps(result.payload)


def test_the_apology_uses_the_request_locale():
    app = app_for(RecordingHandler(exc=RuntimeError("boom")))
    result = app.handle("POST", ALICE_PATH, {}, body_for(locale="en-US"))
    assert "went wrong" in result.payload["response"]["text"]


# ── skill-id pinning ────────────────────────────────────────────────────────


def test_a_pinned_skill_id_rejects_another_skill():
    handler = RecordingHandler()
    app = app_for(handler, Settings(skill_id="mine"))
    result = app.handle("POST", ALICE_PATH, {}, body_for(skill_id="other"))
    assert result.status == 401
    assert handler.requests == []


def test_a_pinned_skill_id_accepts_its_own_requests():
    handler = RecordingHandler()
    app = app_for(handler, Settings(skill_id="mine"))
    assert app.handle("POST", ALICE_PATH, {}, body_for(skill_id="mine")).status == 200
    assert len(handler.requests) == 1


def test_an_unpinned_server_accepts_any_skill_id():
    handler = RecordingHandler()
    app = app_for(handler, Settings())
    assert app.handle("POST", ALICE_PATH, {}, body_for(skill_id="anything")).status == 200


def test_an_empty_skill_id_is_allowed_for_local_requests():
    handler = RecordingHandler()
    app = app_for(handler, Settings(skill_id="mine"))
    assert app.handle("POST", ALICE_PATH, {}, body_for(skill_id="")).status == 200


# ── optional proxy secret ───────────────────────────────────────────────────


def test_a_configured_webhook_secret_is_required():
    app = app_for(settings=Settings(webhook_secret="hook"))
    assert app.handle("POST", ALICE_PATH, {}, body_for()).status == 401


def test_a_wrong_webhook_secret_is_refused():
    app = app_for(settings=Settings(webhook_secret="hook"))
    result = app.handle("POST", ALICE_PATH, {"X-Webhook-Token": "nope"}, body_for())
    assert result.status == 401


def test_the_webhook_secret_can_arrive_as_a_header():
    handler = RecordingHandler()
    app = app_for(handler, Settings(webhook_secret="hook"))
    result = app.handle("POST", ALICE_PATH, {"x-webhook-token": "hook"}, body_for())
    assert result.status == 200 and len(handler.requests) == 1


def test_the_webhook_secret_can_arrive_as_a_query_parameter():
    handler = RecordingHandler()
    app = app_for(handler, Settings(webhook_secret="hook"))
    result = app.handle("POST", f"{ALICE_PATH}?token=hook", {}, body_for())
    assert result.status == 200 and len(handler.requests) == 1


def test_no_secret_configured_means_no_secret_required():
    app = app_for(settings=Settings())
    assert app.handle("POST", ALICE_PATH, {}, body_for()).status == 200


# ── the socket layer ────────────────────────────────────────────────────────


def test_make_server_binds_a_local_socket():
    server = make_server("127.0.0.1", 0, app_for())
    try:
        assert server.server_address[0] == "127.0.0.1"
        assert server.server_address[1] > 0
        assert server.daemon_threads is True
    finally:
        server.server_close()


def test_head_health_is_allowed():
    assert app_for().handle("HEAD", HEALTH_PATH, {}, b"").status == 200
