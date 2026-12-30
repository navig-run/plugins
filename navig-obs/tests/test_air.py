"""`navig obs air`: the hand-over order, the give-back, and the key never printed."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from navig_obs.commands import air
from navig_obs.commands.obs import obs_app

runner = CliRunner()
INGEST = "rtmp://abc.in.example.test/live/SECRET-KEY-123"
TOKEN = "tok-secret"


@pytest.fixture
def api(monkeypatch):
    """A fake SCHEMA API recording every call; no network, no sleeping."""
    class Calls(list):
        pass

    calls: Calls = Calls()
    state = {"encoder": "vps"}

    def fake_http(method, path, *, token=None, body=None):
        calls.append((method, path, body, token))
        if path == "/api/broadcast":
            return {"streaming": state["encoder"] == "vps", "ambient": True, "session": False, "encoder": state["encoder"]}
        if path == "/api/broadcaster/pc-lease":
            state["encoder"] = "pc" if body["hold"] else "vps"
            return {"holds": body["hold"]}
        if path == "/api/broadcaster/stage":
            return {"stageUrl": "https://schema.example/broadcast?sound=1&key=k", "key": "k"}
        raise AssertionError(path)

    monkeypatch.setattr(air, "http", fake_http)
    monkeypatch.setattr(air, "sleep", lambda _s: None)
    monkeypatch.setenv("NAVIG_OBS_AIR_TOKEN", TOKEN)
    monkeypatch.setenv("NAVIG_OBS_AIR_INGEST", INGEST)
    calls.state = state  # type: ignore[attr-defined]
    return calls


def _streaming_after_start(server_state):
    def status(_data):
        return {"outputActive": server_state["on"]}

    def start(_data):
        server_state["on"] = True
        return {}

    def stop(_data):
        server_state["on"] = False
        return {}

    return status, start, stop


def test_split_ingest_takes_the_last_segment_as_key():
    assert air.split_ingest(INGEST) == ("rtmp://abc.in.example.test/live", "SECRET-KEY-123")


def test_dry_run_touches_nothing_and_never_prints_the_key(api, obs_factory):
    server = obs_factory()
    result = runner.invoke(obs_app, ["--port", str(server.port), "air", "take", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "SECRET-KEY-123" not in result.output
    assert "abc.in.example.test" in result.output
    assert [c[1] for c in api] == ["/api/broadcast"], "a dry run only reads the public switch"
    assert server.received == [] or all(r[0] in ("GetStreamStatus",) for r in server.received)


def test_take_leases_before_streaming_and_gives_back_when_obs_stops(api, obs_factory):
    st = {"on": False}
    status, start, stop = _streaming_after_start(st)
    renew_rounds = {"n": 0}

    def status_then_drop(data):
        # On air for the start confirmation and one renewal, then OBS stops.
        if st["on"]:
            renew_rounds["n"] += 1
            if renew_rounds["n"] > 2:
                st["on"] = False
        return status(data)

    def start_only_after_lease(data):
        # One ingest, one publisher: OBS may push only once the PC holds the air.
        assert api.state["encoder"] == "pc", "StartStream before the air lease"
        return start(data)

    server = obs_factory(
        requests={
            "GetStreamStatus": status_then_drop,
            "GetStreamServiceSettings": {"streamServiceType": "rtmp_custom", "streamServiceSettings": {}},
            "SetStreamServiceSettings": {},
            "StartStream": start_only_after_lease,
            "StopStream": stop,
            "SetInputSettings": {},
        }
    )
    result = runner.invoke(
        obs_app, ["--port", str(server.port), "air", "take", "--stage-source", "SCHEMA · Stage"]
    )
    assert result.exit_code == 0, result.output
    assert "SECRET-KEY-123" not in result.output

    sent = [r[0] for r in server.received]
    settings = next(d for t, d in server.received if t == "SetStreamServiceSettings")
    assert settings["streamServiceSettings"]["server"] == "rtmp://abc.in.example.test/live"
    assert settings["streamServiceSettings"]["key"] == "SECRET-KEY-123"
    assert ("SetInputSettings", {"inputName": "SCHEMA · Stage", "inputSettings": {"url": "https://schema.example/broadcast?sound=1&key=k"}}) in server.received

    leases = [c for c in api if c[1] == "/api/broadcaster/pc-lease"]
    assert leases[0][2]["hold"] is True and leases[0][3] == TOKEN
    assert leases[-1][2]["hold"] is False, "OBS stopped → the air goes back to the VPS"
    assert "StartStream" in sent
    assert sent.index("SetStreamServiceSettings") < sent.index("StartStream")


def test_take_refuses_when_obs_already_streams(api, obs_factory):
    server = obs_factory(requests={"GetStreamStatus": {"outputActive": True}})
    result = runner.invoke(obs_app, ["--port", str(server.port), "air", "take"])
    assert result.exit_code == 1
    assert not any(c[1] == "/api/broadcaster/pc-lease" for c in api), "never takes the air over a running stream"


def test_give_stops_obs_and_releases(api, obs_factory):
    st = {"on": True}
    status, start, stop = _streaming_after_start(st)
    server = obs_factory(requests={"GetStreamStatus": status, "StopStream": stop})
    result = runner.invoke(obs_app, ["--port", str(server.port), "air", "give"])
    assert result.exit_code == 0, result.output
    assert "StopStream" in [r[0] for r in server.received]
    lease = [c for c in api if c[1] == "/api/broadcaster/pc-lease"][-1]
    assert lease[2]["hold"] is False


def test_status_json(api, obs_factory):
    server = obs_factory(requests={"GetStreamStatus": {"outputActive": False}})
    result = runner.invoke(obs_app, ["--port", str(server.port), "air", "status", "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["encoder"] == "vps" and data["obsStreaming"] is False


def test_requests_name_their_caller(monkeypatch):
    """The API's edge answers 403 to urllib's default User-Agent."""
    seen = {}

    class Res:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self):
            return b"{}"

    def fake_urlopen(req, timeout):
        seen["ua"] = req.get_header("User-agent")
        return Res()

    monkeypatch.setattr(air.urllib.request, "urlopen", fake_urlopen)
    air._http("GET", "/api/broadcast")
    assert seen["ua"] == air.USER_AGENT


def test_take_records_locally_and_stops_only_its_own_recording(api, obs_factory):
    st = {"on": False}
    rec = {"on": False}
    status, start, stop = _streaming_after_start(st)
    rounds = {"n": 0}

    def status_then_drop(data):
        if st["on"]:
            rounds["n"] += 1
            if rounds["n"] > 2:
                st["on"] = False
        return status(data)

    def set_rec(on):
        def handler(_data):
            rec["on"] = on
            return {}

        return handler

    server = obs_factory(
        requests={
            "GetStreamStatus": status_then_drop,
            "GetStreamServiceSettings": {"streamServiceType": "rtmp_custom", "streamServiceSettings": {}},
            "SetStreamServiceSettings": {},
            "StartStream": start,
            "StopStream": stop,
            "GetRecordStatus": lambda _d: {"outputActive": rec["on"]},
            "StartRecord": set_rec(True),
            "StopRecord": set_rec(False),
        }
    )
    result = runner.invoke(obs_app, ["--port", str(server.port), "air", "take"])
    assert result.exit_code == 0, result.output
    sent = [r[0] for r in server.received]
    assert sent.index("StartStream") < sent.index("StartRecord"), "record once on air"
    assert "StopRecord" in sent and not rec["on"], "our recording stops with the air"


def test_take_keeps_a_recording_already_running(api, obs_factory):
    st = {"on": False}
    status, start, stop = _streaming_after_start(st)
    rounds = {"n": 0}

    def status_then_drop(data):
        if st["on"]:
            rounds["n"] += 1
            if rounds["n"] > 2:
                st["on"] = False
        return status(data)

    server = obs_factory(
        requests={
            "GetStreamStatus": status_then_drop,
            "GetStreamServiceSettings": {"streamServiceType": "rtmp_custom", "streamServiceSettings": {}},
            "SetStreamServiceSettings": {},
            "StartStream": start,
            "StopStream": stop,
            "GetRecordStatus": {"outputActive": True},
            "StartRecord": {},
            "StopRecord": {},
        }
    )
    result = runner.invoke(obs_app, ["--port", str(server.port), "air", "take"])
    assert result.exit_code == 0, result.output
    sent = [r[0] for r in server.received]
    assert "StartRecord" not in sent and "StopRecord" not in sent
