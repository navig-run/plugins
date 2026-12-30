"""Regressions from PR review: the air keeper, `air take`, the outro, the
go-live opening and the caption engine."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
import typer

from navig_obs.captions import run as captions_run
from navig_obs.captions import state as st
from navig_obs.commands import air
from navig_obs.show import opening
from navig_obs.show.airkeeper import HANDOFF_WAIT_S, AirKeeper
from navig_obs.show.outro import OutroSettings, run_outro


def _keeper(ours=lambda: True, *, lease=None, **kw):
    calls: list[tuple] = []
    keeper = AirKeeper(
        lease=lease or (lambda hold: calls.append(("lease", hold))),
        is_ours=ours,
        start_stream=lambda: calls.append(("start",)),
        **kw,
    )
    return keeper, calls


def _feed(keeper, now, *states):
    for s in states:
        keeper.on_state(s)
    keeper.tick(now)


def test_an_unknown_destination_takes_nothing_until_obs_says():
    answer = {"v": None}
    k, calls = _keeper(lambda: answer["v"])
    _feed(k, 0, "starting", "live")
    k.tick(1)
    assert calls == [] and not k.holds
    answer["v"] = True
    k.tick(5)
    assert calls == [("lease", True)] and k.holds


def test_an_unknown_destination_that_turns_out_foreign_is_never_leased():
    answer = {"v": None}
    k, calls = _keeper(lambda: answer["v"])
    _feed(k, 0, "starting")
    answer["v"] = False
    for t in range(1, 70):
        k.tick(t)
    assert calls == []


def test_a_start_and_its_failure_in_one_batch_still_get_the_retry():
    k, calls = _keeper()
    _feed(k, 0, "starting", "off")
    k.tick(HANDOFF_WAIT_S + 1)
    assert ("start",) in calls and k.holds


def test_the_hand_over_wait_starts_when_the_lease_lands():
    landed = {"at": None}
    now = {"t": 0}
    calls: list[tuple] = []

    def lease(hold):
        if now["t"] < 20:
            raise RuntimeError("api down")
        if hold and landed["at"] is None:
            landed["at"] = now["t"]

    k = AirKeeper(lease=lease, is_ours=lambda: True, start_stream=lambda: calls.append(("start", now["t"])),
                  stop_stream=lambda: None, vps_on_air=lambda: True)
    k.on_state("starting")
    for t in range(0, 80):
        now["t"] = t
        k.tick(t)
    assert calls and calls[0][1] - landed["at"] >= HANDOFF_WAIT_S


def test_release_stops_our_recording_even_when_the_give_fails():
    recording: list[bool] = []

    def lease(hold):
        if not hold:
            raise RuntimeError("api down")

    k, _ = _keeper(lease=lease, set_recording=recording.append, is_recording=lambda: False)
    _feed(k, 0, "starting", "live")
    assert k.release(10) is False
    assert recording == [True, False]


def test_stream_ends_counts_each_broadcast_that_stopped():
    k, _ = _keeper()
    for state in ("off", "starting", "live", "off", "rec", "starting"):
        k.on_state(state)
    assert k.stream_ends == 1


class _Obs:
    def __init__(self):
        self.calls: list[str] = []

    def request(self, rtype, data=None):
        self.calls.append(rtype)
        return {}


def test_the_outro_never_stops_a_broadcast_started_meanwhile():
    obs, given, same = _Obs(), [], {"v": True}

    def end_air():
        given.append(True)
        same["v"] = False  # the owner stops and restarts during the hand-back

    res = run_outro(obs, OutroSettings(hold_s=1, handback_s=1), end_air=end_air, on_scene=lambda: True,
                    sleep=lambda _s: None, play_fx=lambda c, clip: None, same_stream=lambda: same["v"])
    assert res == "stopped-early" and given and "StopStream" not in obs.calls


def test_the_outro_hands_nothing_back_for_a_replaced_broadcast():
    obs, given = _Obs(), []
    res = run_outro(obs, OutroSettings(hold_s=1, handback_s=1), end_air=lambda: given.append(True),
                    on_scene=lambda: True, sleep=lambda _s: None, play_fx=lambda c, clip: None,
                    same_stream=lambda: False)
    assert res == "stopped-early" and not given and "StopStream" not in obs.calls


def _settings(**kw):
    return opening.OpeningSettings(signal_lost_scene="Lost", title_scene="Title",
                                   fallback_scene="Main", **kw)


@pytest.mark.parametrize("over", [{}, {"end_scene": "Debrief"}])
def test_the_opening_never_ends_on_the_sign_off_scene(over):
    s = opening.clear_of_outro(_settings(**over), OutroSettings(scene="Debrief"))
    steps = opening.plan_opening("Debrief", ["Debrief", "Lost", "Title", "Main"], s)
    assert [x.arg for x in steps if x.kind == "scene"][-1] == "Main"


def test_with_the_outro_off_the_sign_off_scene_is_restored():
    s = opening.clear_of_outro(_settings(), OutroSettings(enabled=False, scene="Debrief"))
    steps = opening.plan_opening("Debrief", ["Debrief", "Lost", "Title", "Main"], s)
    assert steps[-1].arg == "Debrief"


def test_no_effect_plays_after_the_owner_cuts_away_from_the_title():
    program = {"v": "Main"}
    fx: list[str] = []

    class Obs:
        def request(self, rtype, data=None):
            if rtype == "GetCurrentProgramScene":
                return {"currentProgramSceneName": program["v"]}
            if rtype == "GetSceneList":
                return {"scenes": [{"sceneName": n} for n in ("Main", "Lost", "Title", "Emergency")]}
            if rtype == "SetCurrentProgramScene":
                program["v"] = data["sceneName"]
            return {}

    def sleep(seconds):
        if program["v"] == "Title":
            program["v"] = "Emergency"

    s = _settings(title_s=6, noise_clip="noise", burn_clip="burn")
    opening.run_opening(Obs(), s, sleep=sleep, play_fx=lambda c, clip: fx.append(clip))
    assert fx == ["noise"]


@pytest.fixture
def take(monkeypatch):
    """`_hold` with a scripted lease: True = the call lands, False = it fails."""
    seen: list[str] = []
    script: list[bool] = []

    def lease(token, hold):
        seen.append(f"lease:{hold}")
        if not script.pop(0):
            raise typer.Exit(1)

    monkeypatch.setattr(air, "_lease", lease)
    monkeypatch.setattr(air, "sleep", lambda _s: None)
    monkeypatch.setattr(air, "_stop_local_record", lambda ours: seen.append("stop-record"))
    monkeypatch.setattr(air, "request_optional", lambda rtype, data=None: seen.append(rtype) or {})
    return seen, script


def test_a_lease_that_cannot_be_renewed_stops_obs_before_it_lapses(take, monkeypatch):
    seen, script = take
    script.extend([False, False])
    monkeypatch.setattr(air, "_obs_streaming", lambda: True)
    with pytest.raises(typer.Exit):
        air._hold("t", True)
    assert seen == ["lease:True", "lease:True", "StopStream", "stop-record"]


def test_one_missed_renewal_is_retried(take, monkeypatch):
    seen, script = take
    script.extend([False, True, True])
    on = iter([True, True, False])
    monkeypatch.setattr(air, "_obs_streaming", lambda: next(on))
    air._hold("t", True)
    assert "StopStream" not in seen and seen[-1] == "lease:False"


@pytest.mark.parametrize("interrupted", [False, True])
def test_recording_stops_even_when_releasing_the_lease_fails(take, monkeypatch, interrupted):
    seen, script = take
    script.append(False)

    def streaming():
        if interrupted:
            raise KeyboardInterrupt
        return False

    monkeypatch.setattr(air, "_obs_streaming", streaming)
    with pytest.raises(typer.Exit):
        air._hold("t", True)
    assert "stop-record" in seen


def test_two_threads_can_save_the_caption_status(tmp_path):
    path, errors = tmp_path / "status.json", []

    def save():
        try:
            for _ in range(200):
                st.Status(state="listening", pid=1).save(path)
        except OSError as exc:
            errors.append(exc)

    threads = [threading.Thread(target=save) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []


def test_a_recording_test_leaves_the_live_captions_alone(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(st, "state_dir", lambda: tmp_path)
    st.Control(lang="fr", enabled=True).save()
    st.Status(state="listening", pid=4242).save()
    built: dict = {}

    class FakeEngine:
        def __init__(self, **kw):
            built.update(kw)
            self.status = st.Status()
            self.results: list = []

        def run(self):
            st.Status(state="stopped", pid=1).save(built["status_path"])
            return 0

    monkeypatch.setattr(captions_run, "Engine", FakeEngine)
    assert captions_run.main(["--file", str(tmp_path / "x.wav"), "--lang", "ru", "--no-obs"]) == 0
    assert st.Control.load().lang == "fr"
    assert st.Status.load().pid == 4242
    assert built["lang"] == "ru" and Path(built["status_path"]) != st.status_path()


def test_captions_declare_an_installable_extra():
    text = (Path(__file__).parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    assert "captions = [\"faster-whisper" in text
