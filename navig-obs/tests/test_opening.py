"""The go-live opening: signal lost → opening title → back to the owner's scene."""

from __future__ import annotations

from typer.testing import CliRunner

from navig_obs.commands import air
from navig_obs.show import actions
from navig_obs.show.opening import (
    OpeningSettings,
    load_opening,
    plan_opening,
    run_opening,
)

SCENES = ["02 The Architect", "04 Grid Control", "10 Signal Lost", "12 Offline",
          "14 Emergency Cut", "15 Opening Title"]


class FakeObs:
    def __init__(self, current="04 Grid Control", scenes=SCENES, move_to=None):
        self.current = current
        self.scenes = list(scenes)
        self.move_to = move_to  # the owner cuts here after our first cut
        self.sent: list[tuple[str, dict]] = []

    def request(self, rtype, data=None):
        data = data or {}
        self.sent.append((rtype, data))
        if rtype == "GetCurrentProgramScene":
            return {"currentProgramSceneName": self.current}
        if rtype == "GetSceneList":
            return {"scenes": [{"sceneName": n} for n in self.scenes]}
        if rtype == "SetCurrentProgramScene":
            self.current = data["sceneName"]
            if self.move_to:
                self.current, self.move_to = self.move_to, None
        return {}

    def cuts(self):
        return [d["sceneName"] for t, d in self.sent if t == "SetCurrentProgramScene"]


def run(obs, s=None):
    sleeps: list[float] = []
    fx: list[str] = []
    log: list[str] = []
    done = run_opening(obs, s or OpeningSettings(), sleep=sleeps.append, log=log.append,
                       play_fx=lambda _c, clip: fx.append(clip))
    return done, sleeps, fx, log


def test_the_full_opening_returns_to_the_owners_scene():
    obs = FakeObs()
    done, sleeps, fx, _ = run(obs)
    assert obs.cuts() == ["10 Signal Lost", "15 Opening Title", "04 Grid Control"]
    assert fx == ["static-burst", "film-burn"]
    assert sleeps == [3.0, 6.0, 0.6]
    ev = [d for t, d in obs.sent if t == "CallVendorRequest"][0]["requestData"]
    assert ev == {"event_name": "schema-fx", "event_data": {"kind": "noise", "ms": 3000}}
    assert done and done[-1].arg == "04 Grid Control"


def test_an_emergency_scene_is_never_left():
    for scene in ("14 Emergency Cut", "12 Offline"):
        obs = FakeObs(current=scene)
        done, sleeps, fx, log = run(obs)
        assert done == [] and obs.cuts() == [] and fx == [] and sleeps == []
        assert "never left" in log[0]


def test_starting_on_an_opening_scene_or_unknown_ends_on_the_architect():
    for current in ("10 Signal Lost", "15 Opening Title", None):
        obs = FakeObs(current=current)
        run(obs)
        assert obs.cuts()[-1] == "02 The Architect"


def test_a_missing_scene_is_skipped_never_a_crash():
    obs = FakeObs(scenes=["02 The Architect", "04 Grid Control", "10 Signal Lost"])
    _, sleeps, fx, _ = run(obs)
    assert obs.cuts() == ["10 Signal Lost", "04 Grid Control"]
    assert sleeps == [3.0, 0.6] and fx == ["static-burst", "film-burn"]


def test_without_either_opening_scene_the_stage_is_never_cut():
    obs = FakeObs(scenes=["04 Grid Control"])
    run(obs)
    assert obs.cuts() == []


def test_a_failed_beat_is_logged_and_the_opening_goes_on():
    obs = FakeObs()

    def fx(_c, clip):
        raise LookupError(f"no fx clip {clip!r}")

    log: list[str] = []
    run_opening(obs, OpeningSettings(), sleep=lambda _s: None, log=log.append, play_fx=fx)
    assert obs.cuts() == ["10 Signal Lost", "15 Opening Title", "04 Grid Control"]
    assert sum("skipped" in line for line in log) == 2


def test_the_owner_moving_the_stage_ends_the_opening():
    obs = FakeObs(move_to="02 The Architect")
    _, _, _, log = run(obs)
    assert obs.cuts() == ["10 Signal Lost"]
    assert "the owner's call" in log[-1]


def test_settings_override_timings_end_scene_and_can_turn_it_off():
    s = load_opening({"signal_lost_s": 1, "title_s": "2", "end_scene": "02 The Architect"})
    obs = FakeObs()
    _, sleeps, _, _ = run(obs, s)
    assert sleeps == [1.0, 2.0, 0.6] and obs.cuts()[-1] == "02 The Architect"
    assert load_opening('{"enabled": false}').enabled is False
    assert plan_opening("04 Grid Control", SCENES, load_opening({"enabled": False})) == []
    assert load_opening("not json") == OpeningSettings()
    assert load_opening(None).enabled is True
    assert load_opening({"title_s": -4}).title_s == 6.0


def test_play_fx_points_the_one_fx_input_and_refuses_a_missing_clip(tmp_path):
    (tmp_path / "film-burn.webm").write_bytes(b"x")
    obs = FakeObs()
    actions.play_fx(obs, "film-burn", root=tmp_path)
    (_, settings), (_, action) = obs.sent[-2:]
    assert settings["inputName"] == "SCHEMA · FX" and settings["inputSettings"]["local_file"].endswith("film-burn.webm")
    assert action["mediaAction"].endswith("RESTART")
    try:
        actions.play_fx(obs, "nope", root=tmp_path)
    except LookupError:
        pass
    else:
        raise AssertionError("a missing clip must raise")


def test_the_watcher_runs_the_opening_on_its_own_session_and_logs(monkeypatch):
    obs = FakeObs()
    events: list[str] = []

    class Client:
        def connect(self):
            events.append("connect")

        def close(self):
            events.append("close")

        def request(self, rtype, data=None):
            return obs.request(rtype, data)

    monkeypatch.setattr("navig_obs.show.opening.time.sleep", lambda _s: None)
    monkeypatch.setattr(actions, "fx_dir", lambda: __import__("pathlib").Path("/nonexistent"))
    log: list[str] = []
    air.run_opening_once(Client, log.append)
    assert events == ["connect", "close"]
    assert obs.cuts() == ["10 Signal Lost", "15 Opening Title", "04 Grid Control"]
    assert log[0].startswith("on air — the opening runs") and log[-1].startswith("opening done")


def test_the_watcher_logs_an_opening_that_cannot_reach_obs():
    class Down:
        def connect(self):
            raise OSError("refused")

        def close(self):
            pass

    log: list[str] = []
    air.run_opening_once(Down, log.append)
    assert log[-1].startswith("opening failed")


def test_show_opening_dry_run_prints_the_steps_and_touches_nothing(monkeypatch):
    from navig_obs.commands.obs import obs_app
    from navig_obs.commands import show as show_cmd

    obs = FakeObs()
    monkeypatch.setattr(show_cmd, "_obs_once", lambda move: move(obs))
    res = CliRunner().invoke(obs_app, ["show", "opening", "--dry-run"])
    assert res.exit_code == 0, res.output
    assert "cut to '10 Signal Lost'" in res.output and "cut to '04 Grid Control'" in res.output
    assert obs.cuts() == []
