"""The HTTP surface: health, routing, the verification gate, honest failure."""

from __future__ import annotations

import datetime as dt
import json

import pytest

from navig_alexa.config import Settings
from navig_alexa.server import MAX_BODY_BYTES, ALEXA_PATH, HEALTH_PATH, SkillApp, make_server
from navig_alexa.verify import RequestVerifier


class RecordingHandler:
    """A handler that records the parsed request and returns a fixed response."""

    def __init__(self, *, exc: Exception | None = None) -> None:
        self.requests: list[dict] = []
        self.exc = exc
        self.response = {
            "version": "1.0",
            "response": {
                "outputSpeech": {"type": "SSML", "ssml": "<speak>Okay.</speak>"},
                "shouldEndSession": True,
            },
        }

    def handle(self, request: dict) -> dict:
        self.requests.append(request)
        if self.exc is not None:
            raise self.exc
        return self.response


def _request_body() -> bytes:
    from navig_alexa.testkit import build_intent_request

    return json.dumps(
        build_intent_request("DeviceOnIntent", {"device": "desk lamp"})
    ).encode("utf-8")


def _app(handler=None, settings=None, *, verification: bool = False, verifier=None) -> SkillApp:
    return SkillApp(
        settings=settings or Settings(),
        handler=handler or RecordingHandler(),
        verifier=verifier,
        verification=verification,
    )


def test_health_is_liveness_without_secrets():
    app = _app(settings=Settings(skill_id="amzn1.ask.skill.SECRETVALUE"))
    result = app.handle("GET", HEALTH_PATH, {}, b"")
    assert result.status == 200
    assert result.payload["ok"] is True
    assert result.payload["service"] == "navig-alexa"
    assert result.payload["skill_id_configured"] is True
    assert "SECRETVALUE" not in json.dumps(result.payload)
    assert result.payload["requests"] == 1


def test_health_counts_requests():
    app = _app()
    app.handle("GET", HEALTH_PATH, {}, b"")
    result = app.handle("GET", HEALTH_PATH, {}, b"")
    assert result.payload["requests"] == 2


def test_post_to_alexa_dispatches_the_parsed_request():
    handler = RecordingHandler()
    app = _app(handler)
    result = app.handle("POST", ALEXA_PATH, {}, _request_body())
    assert result.status == 200
    assert handler.requests[0]["request"]["type"] == "IntentRequest"
    assert result.payload["response"]["outputSpeech"]["ssml"] == "<speak>Okay.</speak>"


def test_a_query_string_on_the_path_still_routes():
    handler = RecordingHandler()
    app = _app(handler)
    result = app.handle("POST", f"{ALEXA_PATH}?debug=1", {}, _request_body())
    assert result.status == 200
    assert len(handler.requests) == 1


@pytest.mark.parametrize(("method", "path"), [("GET", ALEXA_PATH), ("POST", HEALTH_PATH)])
def test_the_wrong_method_is_refused(method, path):
    result = _app().handle(method, path, {}, b"")
    assert result.status == 405


def test_unknown_paths_are_404():
    result = _app().handle("GET", "/nope", {}, b"")
    assert result.status == 404
    assert result.payload["ok"] is False


def test_an_empty_body_is_400():
    result = _app().handle("POST", ALEXA_PATH, {}, b"")
    assert result.status == 400


def test_invalid_json_is_400():
    result = _app().handle("POST", ALEXA_PATH, {}, b"{not json")
    assert result.status == 400


def test_a_json_array_is_400():
    result = _app().handle("POST", ALEXA_PATH, {}, b"[]")
    assert result.status == 400


def test_an_oversized_body_is_413():
    result = _app().handle("POST", ALEXA_PATH, {}, b"x" * (MAX_BODY_BYTES + 1))
    assert result.status == 413


def test_a_handler_crash_still_answers_alexa():
    app = _app(RecordingHandler(exc=RuntimeError("boom")))
    result = app.handle("POST", ALEXA_PATH, {}, _request_body())
    assert result.status == 200
    speech = result.payload["response"]["outputSpeech"]["ssml"]
    assert "something went wrong" in speech
    assert "boom" not in speech


def test_verification_is_reported_in_health():
    assert _app(verification=True).health()["verification"] is True
    assert _app(verification=False).health()["verification"] is False


def test_a_signed_request_passes_the_verification_gate(aids):
    from navig_alexa.testkit import build_intent_request

    settings = Settings(skill_id=aids.app_id)
    body = json.dumps(
        build_intent_request(
            "DeviceOnIntent", {"device": "desk lamp"}, application_id=aids.app_id
        )
    ).encode()
    verifier = RequestVerifier(
        expected_skill_id=aids.app_id,
        cert_fetcher=lambda url: aids.bundle.pem,
        clock=lambda: dt.datetime.now(dt.timezone.utc),
    )
    app = SkillApp(
        settings=settings,
        handler=RecordingHandler(),
        verifier=verifier,
    )
    result = app.handle("POST", ALEXA_PATH, aids.headers(body), body)
    assert result.status == 200


def test_an_unsigned_request_never_reaches_the_handler(aids):
    handler = RecordingHandler()
    verifier = RequestVerifier(
        expected_skill_id=aids.app_id,
        cert_fetcher=lambda url: aids.bundle.pem,
        clock=lambda: dt.datetime.now(dt.timezone.utc),
    )
    app = SkillApp(settings=Settings(skill_id=aids.app_id), handler=handler, verifier=verifier)
    result = app.handle("POST", ALEXA_PATH, {}, _request_body())
    assert result.status == 401
    assert handler.requests == []


def test_a_tampered_body_is_rejected_before_the_handler(aids):
    handler = RecordingHandler()
    verifier = RequestVerifier(
        expected_skill_id="",
        cert_fetcher=lambda url: aids.bundle.pem,
        clock=lambda: dt.datetime.now(dt.timezone.utc),
    )
    body = aids.body()
    headers = aids.headers(body)
    app = SkillApp(handler=handler, verifier=verifier)
    result = app.handle("POST", ALEXA_PATH, headers, body.replace(b"desk lamp", b"front door"))
    assert result.status == 401
    assert handler.requests == []


def test_make_server_binds_a_local_socket():
    server = make_server("127.0.0.1", 0, _app())
    try:
        assert server.server_address[0] == "127.0.0.1"
        assert server.server_address[1] > 0
    finally:
        server.server_close()
