"""The control channel: intents polled, applied in OBS, read back, acknowledged.

No network and no OBS: the API is a scripted fake, OBS a small state machine.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone

import pytest
from typer.testing import CliRunner

from navig_obs.engine.errors import ObsConnectionError, ObsRequestError
from navig_obs.show import control, profile
from navig_obs.show.control import ControlConfig, ControlLoop, ControlNetError

NOW = 1_800_000_000.0
CFG = ControlConfig(
    api="https://api.example.test",
    pending_path="/intents/pending",
    ack_path="/intents/{id}/ack",
    poll_seconds=2.0,
    safe_scene="Safe",
)


def _iso(offset_s: float) -> str:
    return datetime.fromtimestamp(NOW + offset_s, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def intent(iid: str, rev: int, kind: str, args: dict | None = None, expires_in: float = 15.0) -> dict:
    return {
        "intentId": iid,
        "kind": kind,
        "args": args or {},
        "appliedRevision": rev,
        "actorKind": "person",
        "createdAt": _iso(-1),
        "expiresAt": _iso(expires_in),
    }


class FakeObs:
    """OBS as state: scenes, studio mode, preview/program, outputs. Shared by every client."""

    def __init__(self, *, studio: bool = True, program: str = "Main", preview: str = "Cam",
                 scenes: tuple[str, ...] = ("Main", "Cam", "Safe", "Slides"), closed: bool = False,
                 refuse_studio: bool = False, streaming: bool = False) -> None:
        self.studio, self.program, self.preview = studio, program, preview
        self.scenes = set(scenes)
        self.closed = closed
        self.refuse_studio = refuse_studio
        self.streaming = streaming
        self.moves: list[tuple[str, dict]] = []
        self.played: list[str] = []

    def client(self) -> FakeClient:
        return FakeClient(self)


class FakeClient:
    def __init__(self, obs: FakeObs) -> None:
        self.obs = obs

    def connect(self) -> dict:
        if self.obs.closed:
            raise ObsConnectionError("cannot connect to OBS")
        return {}

    def close(self) -> None:
        pass

    def request(self, rtype: str, data: dict | None = None) -> dict:
        o = self.obs
        data = data or {}
        if rtype == "GetStudioModeEnabled":
            return {"studioModeEnabled": o.studio}
        if rtype == "GetCurrentProgramScene":
            return {"currentProgramSceneName": o.program}
        if rtype == "GetCurrentPreviewScene":
            if not o.studio:
                raise ObsRequestError(rtype, 506, "studio mode not active")
            return {"currentPreviewSceneName": o.preview}
        if rtype == "GetStreamStatus":
            return {"outputActive": o.streaming}
        if rtype == "GetRecordStatus":
            return {"outputActive": False}
        o.moves.append((rtype, dict(data)))
        if rtype == "SetStudioModeEnabled":
            if not o.refuse_studio:
                o.studio = bool(data["studioModeEnabled"])
            return {}
        if rtype in ("SetCurrentPreviewScene", "SetCurrentProgramScene"):
            if data["sceneName"] not in o.scenes:
                raise ObsRequestError(rtype, 600, "No source was found")
            if rtype == "SetCurrentPreviewScene":
                o.preview = data["sceneName"]
            else:
                o.program = data["sceneName"]
            return {}
        if rtype == "TriggerStudioModeTransition":
            o.program, o.preview = o.preview, o.program
            return {}
        return {}


class FakeApi:
    """The show API's two machine routes, scripted."""

    def __init__(self, batches: list | None = None, *, latched: bool = False) -> None:
        self.batches = list(batches or [])
        self.latched = latched
        self.calls: list[tuple[str, str, dict | None]] = []
        self.acks: list[tuple[str, dict]] = []
        self.pending_status = 200
        self.ack_status = 200
        self.down = False

    def __call__(self, method: str, url: str, *, token: str, body: dict | None = None):
        assert token == "tok"
        self.calls.append((method, url, body))
        if self.down:
            raise ControlNetError("connection refused")
        if method == "GET":
            if self.pending_status != 200:
                return self.pending_status, {"error": "Not found"}
            intents = self.batches.pop(0) if self.batches else []
            return 200, {"intents": intents, "latch": {"latched": self.latched}, "show": {}}
        iid = url.rsplit("/", 2)[-2]
        self.acks.append((iid, body or {}))
        return self.ack_status, {"intent": {"intentId": iid}}


def make(api: FakeApi, obs: FakeObs, tmp_path=None, **kw) -> ControlLoop:
    return ControlLoop(
        kw.pop("config", CFG),
        client_factory=obs.client,
        token_source=lambda: "tok",
        http=api,
        now=lambda: NOW,
        sleep=lambda s: None,
        status_path=(tmp_path / "control-state.json") if tmp_path else None,
        **kw,
    )


def results(api: FakeApi) -> list[tuple[str, str]]:
    return [(iid, b["result"]) for iid, b in api.acks]


# ── order, read-back, idempotence ──────────────────────────────────────────
def test_intents_apply_in_revision_order_and_ack_with_the_read_back():
    obs = FakeObs()
    api = FakeApi([[intent("take0001", 2, "take", {"scene": "Slides"}),
                    intent("prev0001", 1, "set_preview", {"scene": "Slides"})]])
    loop = make(api, obs)
    poll = loop.poll_once()
    assert [m[0] for m in obs.moves] == ["SetCurrentPreviewScene", "TriggerStudioModeTransition"]
    assert results(api) == [("prev0001", "applied"), ("take0001", "applied")]
    observed = api.acks[1][1]["observed"]
    assert observed["program"] == "Slides" and observed["preview"] == "Main"
    assert observed["state"] == "READY" and observed["since"] == int(NOW * 1000)
    assert api.acks[0][1]["observed"]["preview"] == "Slides"
    assert loop.since == 2 and poll.delay == 2.0
    assert api.calls[0][1] == "https://api.example.test/intents/pending?since=0"
    loop.poll_once()
    assert api.calls[-1][1].endswith("?since=2")


def test_a_duplicate_intent_id_is_applied_once():
    obs = FakeObs()
    again = intent("prev0001", 1, "set_preview", {"scene": "Slides"})
    api = FakeApi([[again], [dict(again)]])
    loop = make(api, obs)
    loop.poll_once()
    loop.since = 0  # the API hands it out again (a lost ack, a restart of its cursor)
    poll = loop.poll_once()
    assert [m for m in obs.moves if m[0] == "SetCurrentPreviewScene"] == [
        ("SetCurrentPreviewScene", {"sceneName": "Slides"})
    ]
    assert len(api.acks) == 1
    assert poll.decisions[0]["action"] == "duplicate"


def test_an_expired_intent_is_skipped_with_no_move_and_no_ack():
    obs = FakeObs()
    api = FakeApi([[intent("late0001", 1, "take", {"scene": "Cam"}, expires_in=-1),
                    intent("prev0001", 2, "set_preview", {"scene": "Slides"})]])
    loop = make(api, obs)
    poll = loop.poll_once()
    assert [d["action"] for d in poll.decisions] == ["expired", "apply"]
    assert results(api) == [("prev0001", "applied")]
    assert "TriggerStudioModeTransition" not in [m[0] for m in obs.moves]
    assert loop.since == 2


# ── failures ───────────────────────────────────────────────────────────────
def test_obs_closed_is_a_failed_ack_never_a_crash(tmp_path):
    obs = FakeObs(closed=True)
    api = FakeApi([[intent("take0001", 1, "take", {"scene": "Cam"})]])
    loop = make(api, obs, tmp_path)
    loop.poll_once()
    (iid, body), = api.acks
    assert body["result"] == "failed" and body["error"].startswith("obs_unavailable")
    assert body["observed"]["state"] == "OFFLINE"
    status = json.loads((tmp_path / "control-state.json").read_text(encoding="utf-8"))
    assert status["lastAck"]["result"] == "failed" and status["since"] == 1


def test_obs_refusing_a_scene_is_a_failed_ack_with_the_read_back():
    obs = FakeObs()
    api = FakeApi([[intent("prev0001", 1, "set_preview", {"scene": "Nope"})]])
    make(api, obs).poll_once()
    body = api.acks[0][1]
    assert body["result"] == "failed" and body["error"].startswith("obs_refused")
    assert body["observed"]["preview"] == "Cam"


def test_set_preview_turns_studio_mode_on_or_fails_when_obs_refuses():
    obs = FakeObs(studio=False)
    api = FakeApi([[intent("prev0001", 1, "set_preview", {"scene": "Slides"})]])
    make(api, obs).poll_once()
    assert obs.studio and results(api) == [("prev0001", "applied")]

    stubborn = FakeObs(studio=False, refuse_studio=True)
    api2 = FakeApi([[intent("prev0002", 1, "set_preview", {"scene": "Slides"})]])
    make(api2, stubborn).poll_once()
    assert api2.acks[0][1]["error"] == "studio_mode_refused"


def test_take_refuses_when_obs_preview_is_not_what_the_operator_saw():
    obs = FakeObs(preview="Cam")
    api = FakeApi([[intent("take0001", 1, "take", {"scene": "Slides"})]])
    make(api, obs).poll_once()
    assert api.acks[0][1]["error"] == "preview_changed"
    assert obs.program == "Main"


def test_take_without_studio_mode_goes_straight_to_program():
    obs = FakeObs(studio=False)
    api = FakeApi([[intent("take0001", 1, "take", {"scene": "Slides"})]])
    make(api, obs).poll_once()
    assert obs.program == "Slides" and results(api) == [("take0001", "applied")]


def test_404_on_pending_is_control_off_a_quiet_growing_backoff(caplog):
    api = FakeApi()
    api.pending_status = 404
    loop = make(api, FakeObs())
    with caplog.at_level("INFO", logger="navig_obs.show.control"):
        delays = [loop.poll_once().delay for _ in range(4)]
    assert delays == [30.0, 60.0, 120.0, 240.0]
    assert loop.state == "control-off"
    assert len([r for r in caplog.records if "control" in r.getMessage()]) == 1
    assert all(r.levelname == "INFO" for r in caplog.records)


def test_network_errors_back_off_and_log_once_per_state_change(caplog):
    api = FakeApi()
    api.down = True
    loop = make(api, FakeObs())
    with caplog.at_level("INFO", logger="navig_obs.show.control"):
        d = [loop.poll_once().delay for _ in range(3)]
        api.down = False
        back = loop.poll_once()
    assert d == [2.0, 4.0, 8.0] and back.delay == 2.0
    msgs = [r.getMessage() for r in caplog.records]
    assert sum("unreachable" in m for m in msgs) == 1 and any(m.endswith("control ok") for m in msgs)


def test_an_ack_that_does_not_land_is_retried_never_reapplied():
    obs = FakeObs()
    api = FakeApi([[intent("prev0001", 1, "set_preview", {"scene": "Slides"})]])
    api.ack_status = 503
    loop = make(api, obs)
    loop.poll_once()
    assert loop.status()["unsentAcks"] == 1
    api.ack_status = 200
    loop.poll_once()
    assert results(api) == [("prev0001", "applied"), ("prev0001", "applied")]
    assert loop.status()["unsentAcks"] == 0
    assert len([m for m in obs.moves if m[0] == "SetCurrentPreviewScene"]) == 1


# ── emergency ──────────────────────────────────────────────────────────────
def test_emergency_cut_jumps_the_queue_and_supersedes_what_came_before():
    obs = FakeObs(preview="Slides", streaming=True)
    api = FakeApi([[intent("prev0001", 1, "set_preview", {"scene": "Cam"}),
                    intent("take0001", 2, "take", {"scene": "Cam"}),
                    intent("cut00001", 3, "emergency_cut", {"reason": "bad feed"}),
                    intent("cue00001", 4, "cue", {"cue": "sting"})]],
                  latched=True)
    loop = make(api, obs)
    loop.poll_once()
    assert obs.moves[0] == ("SetCurrentProgramScene", {"sceneName": "Safe"})
    assert obs.program == "Safe"
    assert results(api) == [("cut00001", "applied"), ("prev0001", "failed"),
                            ("take0001", "failed"), ("cue00001", "failed")]
    cut = api.acks[0][1]["observed"]
    assert cut["state"] == "DEGRADED" and cut["reason"] == "bad feed" and cut["latched"] is True
    assert api.acks[1][1]["error"] == "superseded_by_emergency_cut"
    assert api.acks[3][1]["error"] == "latched"  # after the cut, the latch holds
    assert loop.latched


def test_clear_latch_moves_nothing_and_acks_the_read_back():
    obs = FakeObs()
    api = FakeApi([[intent("cut00001", 1, "emergency_cut")],
                   [intent("clr00001", 2, "clear_latch"),
                    intent("prev0001", 3, "set_preview", {"scene": "Slides"})]])
    loop = make(api, obs)
    loop.poll_once()
    moves_after_cut = len(obs.moves)
    loop.poll_once()
    assert results(api) == [("cut00001", "applied"), ("clr00001", "applied"), ("prev0001", "applied")]
    assert obs.moves[moves_after_cut][0] == "SetCurrentPreviewScene"  # clear_latch itself moved nothing
    assert api.acks[1][1]["observed"]["program"] == "Safe"
    assert not loop.latched


def test_emergency_cut_without_a_safe_scene_fails_but_still_latches():
    obs = FakeObs()
    api = FakeApi([[intent("cut00001", 1, "emergency_cut")]])
    loop = make(api, obs, config=ControlConfig(api=CFG.api, pending_path=CFG.pending_path,
                                               ack_path=CFG.ack_path))
    loop.poll_once()
    assert api.acks[0][1]["error"] == "no_safe_scene" and loop.latched


def test_an_empty_pending_list_reconciles_the_latch_with_the_api():
    loop = make(FakeApi(latched=False), FakeObs())
    loop.latched = True
    loop.poll_once()
    assert not loop.latched


# ── cue, dry run, configuration ─────────────────────────────────────────────
def test_cue_fires_through_the_cue_mechanism():
    fired: list[str] = []

    def cue(c, name):
        if name != "sting":
            raise control.ControlRefused("unknown_cue")
        fired.append(name)

    api = FakeApi([[intent("cue00001", 1, "cue", {"cue": "sting"}),
                    intent("cue00002", 2, "cue", {"cue": "nope"})]])
    make(api, FakeObs(), cue=cue).poll_once()
    assert fired == ["sting"]
    assert results(api) == [("cue00001", "applied"), ("cue00002", "failed")]
    assert api.acks[1][1]["error"] == "unknown_cue"


def test_dry_run_plans_without_touching_obs_or_acking():
    obs = FakeObs()
    api = FakeApi([[intent("prev0001", 1, "set_preview", {"scene": "Slides"})]])
    loop = make(api, obs)
    poll = loop.poll_once(dry_run=True)
    assert poll.decisions[0]["action"] == "apply" and "result" not in poll.decisions[0]
    assert obs.moves == [] and api.acks == [] and loop.since == 0 and loop.done == {}


def test_unconfigured_or_tokenless_never_calls_the_api():
    api = FakeApi()
    loop = make(api, FakeObs(), config=ControlConfig())
    assert loop.poll_once().delay == control.UNCONFIGURED_WAIT and loop.state == "unconfigured"
    loop2 = ControlLoop(CFG, client_factory=FakeObs().client, token_source=lambda: None, http=api)
    loop2.poll_once()
    assert loop2.state == "no-token" and api.calls == []


def test_ack_url_quotes_the_intent_id():
    assert CFG.ack_url("abc_DEF-12") == "https://api.example.test/intents/abc_DEF-12/ack"


def test_profile_control_keys_validate():
    p = profile.parse({"profileVersion": 1, "air": {"api": "https://api.example.test"},
                       "scenes": {"emergency": "Cut"},
                       "control": {"pendingPath": "/p", "ackPath": "/a/{id}", "pollSeconds": 1}})
    assert p.text("control.ackPath") == "/a/{id}" and p.get("control.pollSeconds") == 1.0
    assert p.summary()["control"] is True
    with pytest.raises(profile.ProfileError):
        profile.parse({"profileVersion": 1, "control": {"ackPath": "/a/ack"}})
    with pytest.raises(profile.ProfileError):
        profile.parse({"profileVersion": 1, "control": {"pollSeconds": 0}})
    generic = profile.parse({"profileVersion": 1})
    assert generic.text("control.pendingPath") == "" and generic.summary()["control"] is False


def test_load_config_reads_the_active_profile(monkeypatch, tmp_path):
    f = tmp_path / "show.json"
    f.write_text(json.dumps({"profileVersion": 1, "air": {"api": "https://api.example.test/"},
                             "scenes": {"signalLost": "Lost"},
                             "control": {"pendingPath": "/p", "ackPath": "/a/{id}"}}), encoding="utf-8")
    monkeypatch.setenv(profile.ENV, str(f))
    monkeypatch.delenv("NAVIG_OBS_AIR_API", raising=False)
    profile.reset_cache()
    try:
        cfg = control.load_config()
        assert cfg.configured and cfg.api == "https://api.example.test"
        assert cfg.safe_scene == "Lost" and cfg.poll_seconds == 2.0
        assert control.load_config("http://127.0.0.1:9").api == "http://127.0.0.1:9"
    finally:
        profile.reset_cache()


def test_control_is_off_by_default(monkeypatch):
    from navig_obs.show.settings import ShowSettings, load_settings

    monkeypatch.delenv("NAVIG_OBS_SHOW_CONTROL", raising=False)
    assert ShowSettings().control is False
    monkeypatch.setenv("NAVIG_OBS_SHOW_CONTROL", "1")
    assert load_settings().control is True


def test_the_bridge_hosts_the_loop_only_when_control_is_on(tmp_path, monkeypatch):
    from navig_obs.show.bridge import ShowBridge
    from navig_obs.show.settings import ShowSettings

    started: list[str] = []

    async def fake_forever(self):
        started.append("on")
        await asyncio.sleep(3600)

    monkeypatch.setattr(ControlLoop, "run_forever", fake_forever)
    off = ShowBridge(ShowSettings(cues_file=tmp_path / "none.json", frames_watch=False, tally=False),
                     state_path=tmp_path / "feed-state.json")
    on = ShowBridge(ShowSettings(cues_file=tmp_path / "none.json", frames_watch=False, tally=False,
                                 control=True), state_path=tmp_path / "feed-state.json")

    async def go():
        await off.start()
        await on.start()
        await asyncio.sleep(0)
        st = (off.status()["control"], on.status()["control"])
        await off.stop()
        await on.stop()
        return st

    off_st, on_st = asyncio.run(go())
    assert off_st is None and on_st["state"] == "idle" and started == ["on"]


def test_cli_status_reads_the_bridge_file(tmp_path, monkeypatch):
    from navig_obs.commands import show as show_cmd
    from navig_obs.commands.obs import obs_app

    (tmp_path / "control-state.json").write_text(json.dumps(
        {"state": "ok", "since": 7, "latched": False, "reachable": True,
         "lastAck": {"intentId": "prev0001", "result": "applied", "status": 200}}), encoding="utf-8")
    monkeypatch.setattr(show_cmd, "state_dir", lambda: tmp_path)
    res = CliRunner().invoke(obs_app, ["show", "control", "status", "--json"])
    assert res.exit_code == 0, res.output
    doc = json.loads(res.output)
    assert doc["bridge"]["since"] == 7 and "enabled" in doc


def test_expiry_is_judged_on_the_api_clock_not_a_drifted_workstation():
    api = FakeApi([[intent("prev0001", 1, "set_preview", {"scene": "Slides"}, expires_in=10)]])
    real = api.__call__

    def with_date(method, url, *, token, body=None):
        status, doc = real(method, url, token=token, body=body)
        if method == "GET":
            doc[control.SERVER_TIME] = NOW  # the API's own now
        return status, doc

    ahead = ControlLoop(CFG, client_factory=FakeObs().client, token_source=lambda: "tok",
                        http=with_date, now=lambda: NOW + 60, sleep=lambda s: None)
    poll = ahead.poll_once()  # this PC runs a minute fast: still applied
    assert poll.decisions[0]["action"] == "apply" and results(api) == [("prev0001", "applied")]


def test_http_json_answers_status_body_and_the_api_clock(monkeypatch):
    import io
    import urllib.error
    from email.message import Message

    seen: list = []

    class Res:
        status = 200
        headers = {"Date": "Wed, 04 Dec 2026 12:00:00 GMT"}

        def read(self):
            return b'{"intents": []}'

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def ok(req, timeout):
        seen.append((req.get_method(), req.full_url, req.get_header("Authorization"),
                     req.get_header("User-agent")))
        return Res()

    monkeypatch.setattr(control.urllib.request, "urlopen", ok)
    status, doc = control.http_json("GET", "https://api.example.test/p?since=0", token="tok")
    assert status == 200 and doc["intents"] == []
    assert doc[control.SERVER_TIME] == datetime(2026, 12, 4, 12, tzinfo=timezone.utc).timestamp()
    assert seen == [("GET", "https://api.example.test/p?since=0", "Bearer tok", control.USER_AGENT)]

    def not_found(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 404, "nf", Message(), io.BytesIO(b'{"error":"Not found"}'))

    monkeypatch.setattr(control.urllib.request, "urlopen", not_found)
    assert control.http_json("POST", "https://x.test/a", token="t", body={}) == (404, {"error": "Not found"})

    def down(req, timeout):
        raise urllib.error.URLError("refused")

    monkeypatch.setattr(control.urllib.request, "urlopen", down)
    with pytest.raises(ControlNetError):
        control.http_json("GET", "https://x.test/p", token="t")
