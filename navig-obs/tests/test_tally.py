"""The tally: OBS's real stream/record state → the overlay, the file, the light."""

from __future__ import annotations

import asyncio
import json
import threading
import time

from typer.testing import CliRunner

from navig_obs.commands.obs import obs_app
from navig_obs.commands.tally import look_for
from navig_obs.engine.errors import ObsConnectionError
from navig_obs.show import tally as tl
from navig_obs.show.bridge import ShowBridge
from navig_obs.show.settings import ShowSettings

runner = CliRunner()


def ev(kind: str, state: str = "") -> dict:
    return {"eventType": kind, "eventData": {"outputState": state} if state else {}}


# ── the state ────────────────────────────────────────────────────────────────
def test_not_connected_is_off_whatever_was_seen():
    t = tl.Tally(stream="live", record=True, obs=False)
    assert t.state == "off"


def test_seed_reads_obs_status():
    t = tl.Tally()
    t.seed({"outputActive": True}, {"outputActive": False})
    assert t.state == "live"
    t.seed({"outputActive": True, "outputReconnecting": True}, {})
    assert t.state == "reconnecting"
    t.seed({"outputActive": False}, {"outputActive": True})
    assert t.state == "rec"


def test_a_stream_goes_through_its_states_and_stopping_is_still_on_air():
    t = tl.Tally(obs=True)
    seen = []
    for state in ("STARTING", "STARTED", "RECONNECTING", "RECONNECTED", "STOPPING", "STOPPED"):
        t.apply(ev("StreamStateChanged", f"OBS_WEBSOCKET_OUTPUT_{state}"))
        seen.append(t.state)
    assert seen == ["starting", "live", "reconnecting", "live", "live", "off"]


def test_streaming_wins_over_recording_and_recording_shows_when_alone():
    t = tl.Tally(obs=True)
    assert t.apply(ev("RecordStateChanged", "OBS_WEBSOCKET_OUTPUT_STARTED")) is True
    assert t.state == "rec"
    t.apply(ev("StreamStateChanged", "OBS_WEBSOCKET_OUTPUT_STARTED"))
    assert t.state == "live"
    assert t.apply(ev("RecordStateChanged", "OBS_WEBSOCKET_OUTPUT_STOPPED")) is False  # still live
    t.apply(ev("StreamStateChanged", "OBS_WEBSOCKET_OUTPUT_STOPPED"))
    assert t.state == "off"


def test_unrelated_events_change_nothing():
    t = tl.Tally(obs=True)
    assert t.apply(ev("InputMuteStateChanged")) is False
    assert t.apply(ev("StreamStateChanged", "SOMETHING_NEW")) is False


# ── the file ─────────────────────────────────────────────────────────────────
def test_state_file_round_trip_and_staleness(tmp_path):
    p = tmp_path / "tally.json"
    tl.write_state({"state": "live", "obs": True, "at": 1000.0}, p)
    assert tl.read_state(p, now=1005.0)["stale"] is False
    assert tl.read_state(p, now=1000.0 + tl.STALE_S + 1)["stale"] is True
    assert tl.read_state(tmp_path / "none.json")["stale"] is True
    p.write_text(json.dumps({"state": "bogus", "at": 1000.0}), encoding="utf-8")
    assert tl.read_state(p, now=1001.0)["state"] == "off"


# ── the watch ────────────────────────────────────────────────────────────────
class EventsObs:
    def __init__(self, events, stream=None, record=None):
        self.events = list(events)
        self.stream = stream or {}
        self.record = record or {}
        self.subscriptions = None

    def connect(self, event_subscriptions=0):
        self.subscriptions = event_subscriptions

    def close(self):
        pass

    def request(self, rtype, data=None):
        return self.stream if rtype == "GetStreamStatus" else self.record

    def stream_events(self, deadline=None):
        if self.events:
            return self.events.pop(0)
        raise ObsConnectionError("obs closed")


def test_the_watch_reports_every_change_then_off_when_obs_goes(tmp_path):
    changes, scenes = [], []
    done = threading.Event()
    obs = EventsObs([
        ev("StreamStateChanged", "OBS_WEBSOCKET_OUTPUT_STARTING"),
        ev("StreamStateChanged", "OBS_WEBSOCKET_OUTPUT_STARTED"),
        ev("CurrentProgramSceneChanged"),
        ev("InputVolumeChanged"),
    ])
    calls = {"n": 0}

    def factory():
        calls["n"] += 1
        if calls["n"] > 1:
            done.set()
            raise ObsConnectionError("refused")
        return obs

    w = tl.TallyWatch(factory, on_change=changes.append, on_scene=lambda: scenes.append(1),
                      path=tmp_path / "tally.json")
    w.start()
    assert done.wait(10)
    w.stop()
    assert changes[:4] == ["off", "starting", "live", "off"]  # seed, 2 events, OBS gone
    assert scenes == [1]
    assert obs.subscriptions == tl._SUBSCRIPTIONS
    assert tl.read_state(tmp_path / "tally.json")["obs"] is False


# ── the bridge ───────────────────────────────────────────────────────────────
class EmitObs:
    def __init__(self):
        self.calls = []

    def connect(self, event_subscriptions=0):
        pass

    def close(self):
        pass

    def request(self, rtype, data=None):
        self.calls.append((rtype, data))
        return {}


def test_the_bridge_tells_every_page_and_its_listeners():
    obs = EmitObs()
    b = ShowBridge(ShowSettings(enabled=True, deploy_feed="", events_feed="", tally=False),
                   client_factory=lambda: obs)
    heard = []

    async def listener(state):
        heard.append(state)

    b.on_air_listeners.append(listener)
    b.on_air_listeners.append(lambda s: 1 / 0)  # a broken listener never stops the rest
    asyncio.run(b.on_tally("live"))
    rtype, data = obs.calls[-1]
    assert rtype == "CallVendorRequest"
    assert data["requestData"] == {"event_name": "schema-tally", "event_data": {"state": "live"}}
    assert heard == ["live"]


# ── the light ────────────────────────────────────────────────────────────────
def test_the_light_is_never_green_and_pulses_only_in_between():
    for state in ("live", "rec", "starting", "reconnecting", "off"):
        bg, _fg, _label, pulses = look_for({"state": state})
        assert bg.upper() not in {"#00FF00", "#5FBF9A", "#2ECC71"}
        assert pulses == (state in ("starting", "reconnecting"))
    assert look_for({"state": "live", "stale": True})[2] == "NO TALLY"


def test_status_command_reads_the_file(tmp_path, monkeypatch):
    p = tmp_path / "tally.json"
    tl.write_state({"state": "rec", "obs": True, "at": time.time()}, p)
    monkeypatch.setattr(tl, "tally_path", lambda: p)
    res = runner.invoke(obs_app, ["tally", "status", "--json"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["state"] == "rec"
