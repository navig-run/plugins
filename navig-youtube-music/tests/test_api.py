"""The native-API transport: URLs, bodies, auth handling and typed error mapping."""

from __future__ import annotations

import io
import json
import urllib.error

import pytest

from navig_youtube_music import app as appmod
from navig_youtube_music.api import NativeApi
from navig_youtube_music.errors import MusicError


class _Response(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def capture(monkeypatch, payload=None):
    """Patch the loopback opener and record (url, method, headers, body)."""
    calls = []

    def fake_open(request, timeout=8.0):
        body = None
        if hasattr(request, "data") and request.data is not None:
            body = json.loads(request.data.decode())
        calls.append(
            {
                "url": request.full_url,
                "method": request.get_method(),
                "headers": dict(request.headers),
                "body": body,
                "timeout": timeout,
            }
        )
        response = payload if payload is not None else (
            {} if body is None and request.full_url.endswith("/track/volume") else {"ok": True}
        )
        return _Response(json.dumps(response).encode())

    monkeypatch.setattr(appmod, "open_loopback", fake_open)
    return calls


def test_identity_is_verified_before_use(monkeypatch):
    monkeypatch.setattr(appmod, "open_loopback", lambda *a, **k: _Response(
        json.dumps({"name": "YTMDesktop2 Api", "authRequired": True, "routes": []}).encode()
    ))
    api = NativeApi(13091, "tok")
    info = api.verify_identity()
    assert info["name"] == "YTMDesktop2 Api"
    assert info["port"] == 13091


def test_a_foreign_service_on_the_port_is_refused(monkeypatch):
    monkeypatch.setattr(appmod, "open_loopback", lambda *a, **k: _Response(
        json.dumps({"name": "Some Other App"}).encode()
    ))
    with pytest.raises(MusicError) as exc:
        NativeApi(13091, "tok").verify_identity()
    assert exc.value.code == "API_UNREACHABLE"
    assert "not the YouTube Music desktop API" in exc.value.message


def test_requests_carry_the_bearer_token(monkeypatch):
    calls = capture(monkeypatch)
    api = NativeApi(13091, "tok-123")
    api.state()
    assert calls[-1]["url"].endswith("/track/state")
    assert calls[-1]["headers"]["Authorization"] == "Bearer tok-123"


def test_like_sends_a_json_boolean(monkeypatch):
    calls = capture(monkeypatch, payload=True)
    assert NativeApi(13091, "tok").like(True) is True
    assert calls[-1]["body"] is True


def test_seek_uses_milliseconds_and_absolute_mode(monkeypatch):
    calls = capture(monkeypatch)
    NativeApi(13091, "tok").seek(30_500, absolute=True)
    assert calls[-1]["url"].endswith("/track/seek")
    assert calls[-1]["body"] == {"time": 30500, "type": "seek"}


def test_volume_read_uses_an_empty_post(monkeypatch):
    calls = capture(monkeypatch, payload={"volume": 42})
    assert NativeApi(13091, "tok").volume_read() == 42
    assert calls[-1]["url"].endswith("/track/volume")
    assert calls[-1]["body"] is None


def test_queue_add_sends_only_the_non_empty_target(monkeypatch):
    calls = capture(monkeypatch)
    NativeApi(13091, "tok").queue_add(video_id="abc")
    assert calls[-1]["body"] == {"videoId": "abc"}
    NativeApi(13091, "tok").queue_add(playlist_id="PL1")
    assert calls[-1]["body"] == {"playlistId": "PL1"}


def test_missing_token_fails_before_any_request(monkeypatch):
    calls = capture(monkeypatch)
    with pytest.raises(MusicError) as exc:
        NativeApi(13091, "").state()
    assert exc.value.code == "API_UNAUTHENTICATED"
    assert calls == []


def test_401_is_authentication_required_with_a_remedy(monkeypatch):
    def fail(*_a, **_k):
        raise urllib.error.HTTPError("url", 401, "unauthorized", {}, io.BytesIO(b"{}"))

    monkeypatch.setattr(appmod, "open_loopback", fail)
    with pytest.raises(MusicError) as exc:
        NativeApi(13091, "stale").state()
    assert exc.value.code == "API_UNAUTHENTICATED"
    assert "attach --force" in exc.value.hint


def test_400_is_validated_input_not_a_crash(monkeypatch):
    def fail(*_a, **_k):
        raise urllib.error.HTTPError(
            "url", 400, "bad", {}, io.BytesIO(b'{"error":"invalid videoId"}')
        )

    monkeypatch.setattr(appmod, "open_loopback", fail)
    with pytest.raises(MusicError) as exc:
        NativeApi(13091, "tok").watch("short")
    assert exc.value.code == "INVALID_INPUT"
    assert "invalid videoId" in exc.value.message


def test_503_is_not_ready(monkeypatch):
    def fail(*_a, **_k):
        raise urllib.error.HTTPError("url", 503, "busy", {}, io.BytesIO(b'{"error":"ytm not ready"}'))

    monkeypatch.setattr(appmod, "open_loopback", fail)
    with pytest.raises(MusicError) as exc:
        NativeApi(13091, "tok").play()
    assert exc.value.code == "APP_UNRESPONSIVE"


def test_connection_refused_is_api_unreachable_with_the_toggle_hint(monkeypatch):
    def fail(*_a, **_k):
        raise urllib.error.URLError(ConnectionRefusedError(10061, "refused"))

    monkeypatch.setattr(appmod, "open_loopback", fail)
    with pytest.raises(MusicError) as exc:
        NativeApi(13091, "tok").state()
    assert exc.value.code == "API_UNREACHABLE"
    assert "Enable the API" in exc.value.hint


def test_timeout_is_unresponsive_and_never_retries_a_mutation(monkeypatch):
    calls = []

    def slow(*_a, **_k):
        calls.append(1)
        raise TimeoutError("no answer")

    monkeypatch.setattr(appmod, "open_loopback", slow)
    with pytest.raises(MusicError) as exc:
        NativeApi(13091, "tok").next()
    assert exc.value.code == "APP_UNRESPONSIVE"
    assert len(calls) == 1, "a non-idempotent action must not be retried behind the caller"


def test_non_loopback_host_is_refused_at_construction():
    with pytest.raises(MusicError) as exc:
        NativeApi(13091, "tok", host="10.0.0.5")
    assert exc.value.code == "API_UNREACHABLE"
