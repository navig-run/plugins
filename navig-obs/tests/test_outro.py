"""The outro: cut to 11 Debrief → burn → hold → hand the air back → stop OBS."""

from __future__ import annotations

from navig_obs.show.outro import OutroSettings, load_outro, run_outro


class FakeObs:
    def __init__(self, stop_fails=False):
        self.calls = []
        self.stop_fails = stop_fails

    def request(self, rtype, data=None):
        self.calls.append(rtype)
        if rtype == "StopStream" and self.stop_fails:
            raise RuntimeError("not streaming")
        return {}


def run(on_scene=lambda: True, **kw):
    obs = FakeObs(**kw)
    order = []
    res = run_outro(
        obs, OutroSettings(hold_s=2, handback_s=3),
        end_air=lambda: order.append("end_air"),
        on_scene=on_scene,
        sleep=lambda s: order.append(("sleep", s)),
        play_fx=lambda c, clip: order.append(("fx", clip)),
    )
    return res, order, obs


def test_burn_hold_handback_then_stop():
    res, order, obs = run()
    assert res == "done"
    assert order[0] == ("fx", "film-burn")
    i = order.index("end_air")
    assert sum(s for k, s in order[1:i] if k == "sleep") == 2  # the hold
    assert order[i + 1] == ("sleep", 3)  # the hand-back window
    assert obs.calls[-1] == "StopStream"


def test_cutting_away_during_the_hold_cancels_and_hands_nothing_back():
    seen = iter([True, False])
    res, order, obs = run(on_scene=lambda: next(seen, False))
    assert res == "cancelled"
    assert "end_air" not in order
    assert "StopStream" not in obs.calls


def test_a_stop_by_hand_meanwhile_is_not_an_error():
    res, _, _ = run(stop_fails=True)
    assert res == "stopped-early"


def test_settings_load_and_junk_falls_back():
    s = load_outro('{"hold_s": 5, "handback_s": 6, "scene": "11 Debrief"}')
    assert (s.hold_s, s.handback_s, s.scene) == (5.0, 6.0, "11 Debrief")
    assert load_outro("not json") == OutroSettings()
    assert load_outro({"enabled": "off"}).enabled is False
