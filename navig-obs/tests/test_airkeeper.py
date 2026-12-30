"""The air keeper: OBS's Start/Stop buttons take and give the air lease."""

from __future__ import annotations

import sys

import pytest

from navig_obs.commands.air import ingest_matches
from navig_obs.show.airkeeper import HANDOFF_WAIT_S, RENEW_EVERY_S, AirKeeper

INGEST = "rtmp://abc.in.example.test/live/SECRET-KEY-123"


def make(ours=True, lease_fails=0):
    calls: list[tuple[str, object]] = []
    fails = {"n": lease_fails}

    def lease(hold):
        if fails["n"] > 0:
            fails["n"] -= 1
            raise RuntimeError("api down")
        calls.append(("lease", hold))

    keeper = AirKeeper(
        lease=lease,
        is_ours=lambda: ours,
        start_stream=lambda: calls.append(("start", None)),
    )
    return keeper, calls


def feed(keeper, now, *states):
    for s in states:
        keeper.on_state(s)
    keeper.tick(now)


def test_start_takes_the_air_and_stop_gives_it_back():
    k, calls = make()
    feed(k, 0, "starting", "live")
    assert calls == [("lease", True)] and k.holds
    feed(k, 60, "off")
    assert calls[-1] == ("lease", False) and not k.holds


def test_renews_while_on_air_and_never_off_air():
    k, calls = make()
    feed(k, 0, "starting", "live")
    for t in range(1, 95):
        k.tick(t)
    renewals = [c for c in calls if c == ("lease", True)]
    assert len(renewals) == 1 + int(94 // RENEW_EVERY_S)
    feed(k, 100, "off")
    for t in range(101, 200):
        k.tick(t)
    assert calls[-1] == ("lease", False)
    assert calls.count(("lease", False)) == 1


def test_a_foreign_destination_never_touches_the_lease():
    k, calls = make(ours=False)
    feed(k, 0, "starting", "live")
    for t in range(1, 70):
        k.tick(t)
    feed(k, 70, "off")
    assert calls == []


def test_recording_alone_never_takes_the_air():
    k, calls = make()
    feed(k, 0, "rec")
    k.tick(40)
    assert calls == []


def test_a_busy_ingest_gets_one_retry_after_the_vps_stands_down():
    k, calls = make()
    feed(k, 0, "starting")  # lease taken at t=0
    feed(k, 4, "off")  # the ingest refused: the VPS still pushes
    assert k.holds, "keeps the air while it waits"
    k.tick(HANDOFF_WAIT_S - 1)
    assert ("start", None) not in calls
    k.tick(HANDOFF_WAIT_S)
    assert ("start", None) in calls
    feed(k, HANDOFF_WAIT_S + 2, "starting", "live")
    assert calls.count(("lease", False)) == 0


def test_the_retry_happens_once_not_in_a_loop():
    k, calls = make()
    feed(k, 0, "starting")
    feed(k, 3, "off")
    k.tick(HANDOFF_WAIT_S)
    feed(k, HANDOFF_WAIT_S + 1, "starting")
    feed(k, HANDOFF_WAIT_S + 3, "off")
    for t in range(int(HANDOFF_WAIT_S) + 4, 120):
        k.tick(t)
    assert calls.count(("start", None)) == 1
    assert calls[-1] == ("lease", False) and not k.holds


def test_owner_pressing_start_during_the_wait_cancels_the_retry():
    k, calls = make()
    feed(k, 0, "starting")
    feed(k, 3, "off")
    feed(k, 10, "starting", "live")  # the owner pressed again
    k.tick(HANDOFF_WAIT_S + 5)
    assert ("start", None) not in calls
    assert k.holds


def test_a_stop_after_a_real_broadcast_gives_back_without_retry():
    k, calls = make()
    feed(k, 0, "starting")
    feed(k, 5, "live")
    feed(k, 8, "off")  # a short live stream stopped by hand
    assert calls[-1] == ("lease", False)
    k.tick(HANDOFF_WAIT_S + 1)
    assert ("start", None) not in calls


def test_a_failed_lease_call_is_retried_not_fatal():
    k, calls = make(lease_fails=2)
    feed(k, 0, "starting", "live")
    assert calls == [] and not k.holds
    k.tick(5)
    k.tick(10)
    assert calls == [("lease", True)] and k.holds


def test_ingest_matches_compares_server_and_key():
    ours = {"streamServiceType": "rtmp_custom",
            "streamServiceSettings": {"server": "rtmp://abc.in.example.test/live/", "key": "SECRET-KEY-123"}}
    other = {"streamServiceType": "rtmp_common",
             "streamServiceSettings": {"server": "auto", "key": "personal"}}
    assert ingest_matches(ours, INGEST) is True
    assert ingest_matches(other, INGEST) is False
    assert ingest_matches(None, INGEST) is None


def test_event_subscription_bits_match_obs_websocket_5():
    """protocol.md EventSubscription: Filters is 1<<5 and Outputs 1<<6 — the
    table once skipped Filters, so stream/record listeners heard nothing."""
    from navig_obs.engine.client import EVENT_TOPICS

    expected = {"general": 1, "config": 2, "scenes": 4, "inputs": 8, "transitions": 16,
                "filters": 32, "outputs": 64, "sceneitems": 128, "media": 256,
                "vendors": 512, "ui": 1024}
    assert EVENT_TOPICS == expected


def test_autostart_runs_the_windowless_interpreter(tmp_path):
    from navig_obs.commands.air import autostart_command

    exe = tmp_path / "python.exe"
    exe.write_text("")
    assert autostart_command(str(exe)) == f'"{exe}" -m navig obs air watch'
    (tmp_path / "pythonw.exe").write_text("")
    assert autostart_command(str(exe)) == f'"{tmp_path / "pythonw.exe"}" -m navig obs air watch'


def test_the_watch_log_rolls_over(tmp_path, monkeypatch):
    from navig_obs.commands import air

    log = tmp_path / "air-watch.log"
    monkeypatch.setattr(air, "watch_log_path", lambda: log)
    log.write_text("x" * (256 * 1024 + 1), encoding="utf-8")
    air._log_line("2026-11-30 20:00:00 OBS goes on air")
    assert log.read_text(encoding="utf-8").strip().endswith("OBS goes on air")
    assert (tmp_path / "air-watch.log.1").exists()


# ── hold-first hand-over (2026-12-01: OBS and the VPS on one ingest flapped) ──
def make_handoff(vps=True, lease_fails=0, start_fails=False):
    calls: list[tuple[str, object]] = []
    fails = {"n": lease_fails}

    def lease(hold):
        if fails["n"] > 0:
            fails["n"] -= 1
            raise RuntimeError("api down")
        calls.append(("lease", hold))

    def start():
        if start_fails:
            raise RuntimeError("obs gone")
        calls.append(("start", None))

    keeper = AirKeeper(
        lease=lease,
        is_ours=lambda: True,
        start_stream=start,
        stop_stream=lambda: calls.append(("stop", None)),
        vps_on_air=lambda: vps,
    )
    return keeper, calls


def test_a_start_while_the_vps_pushes_holds_the_air_first():
    k, calls = make_handoff()
    feed(k, 0, "starting")
    # The lease is taken and OBS's own start is stopped before any frame goes out.
    assert calls == [("stop", None), ("lease", True)] and k.holds
    feed(k, 1, "off")  # our stop: the lease stays
    assert ("lease", False) not in calls and k.holds
    for t in range(2, int(HANDOFF_WAIT_S)):
        k.tick(t)
    assert ("start", None) not in calls  # still waiting for the VPS
    k.tick(HANDOFF_WAIT_S)
    assert calls[-1] == ("start", None)
    feed(k, HANDOFF_WAIT_S + 1, "starting", "live")
    assert calls.count(("stop", None)) == 1  # the restart is not handed over again
    feed(k, 200, "off")
    assert calls[-1] == ("lease", False) and not k.holds


def test_no_hand_over_when_the_vps_is_not_on_air():
    k, calls = make_handoff(vps=False)
    feed(k, 0, "starting", "live")
    assert calls == [("lease", True)]


def test_pressing_start_again_during_the_wait_keeps_it_held():
    k, calls = make_handoff()
    feed(k, 0, "starting")
    feed(k, 1, "off")
    feed(k, 5, "starting")  # impatient owner
    assert calls.count(("stop", None)) == 2
    feed(k, 6, "off")
    assert k.holds and ("lease", False) not in calls
    k.tick(HANDOFF_WAIT_S)  # the original deadline still holds
    assert calls[-1] == ("start", None)


def test_an_unreachable_lease_never_starts_obs_and_gives_up():
    k, calls = make_handoff(lease_fails=10_000)
    feed(k, 0, "starting")
    feed(k, 1, "off")
    for t in range(2, 200):
        k.tick(t)
    assert ("start", None) not in calls
    assert any("could not take the air" in line for line in k.log)


def test_a_lease_that_lands_late_starts_obs_once_it_holds():
    k, calls = make_handoff(lease_fails=3)
    feed(k, 0, "starting")
    feed(k, 1, "off")
    for t in range(2, 60):
        k.tick(t)
        if calls[-1] == ("start", None) and k._state == "off":
            feed(k, t, "starting", "live")  # OBS answers the restart
    assert k.holds and calls.count(("start", None)) == 1


def test_obs_that_will_not_restart_gives_the_air_back():
    k, calls = make_handoff(start_fails=True)
    feed(k, 0, "starting")
    feed(k, 1, "off")
    k.tick(HANDOFF_WAIT_S)
    assert calls[-1] == ("lease", False) and not k.holds


# ── local recording while the PC holds the air (the VPS records nothing) ─────
def make_rec(recording=False, ours=True, record_fails=False):
    k, calls = make(ours=ours)
    rec = {"on": recording}

    def set_recording(on):
        if record_fails:
            raise RuntimeError("disk full")
        rec["on"] = on
        calls.append(("record", on))

    k.is_recording = lambda: rec["on"]
    k.set_recording = set_recording
    return k, calls, rec


def test_the_take_starts_a_local_recording_and_the_give_stops_it():
    k, calls, rec = make_rec()
    feed(k, 0, "starting", "live")
    assert calls == [("lease", True), ("record", True)] and rec["on"]
    for t in range(1, 95):
        k.tick(t)  # renewals never restart the recording
    assert calls.count(("record", True)) == 1
    feed(k, 100, "off")
    assert calls[-2:] == [("lease", False), ("record", False)] and not rec["on"]


def test_a_recording_the_owner_started_is_kept_and_never_stopped():
    k, calls, rec = make_rec(recording=True)
    feed(k, 0, "starting", "live")
    feed(k, 60, "off")
    assert ("record", True) not in calls and ("record", False) not in calls
    assert rec["on"], "the owner's own recording runs on"


def test_a_foreign_destination_never_touches_the_recording():
    k, calls, _ = make_rec(ours=False)
    feed(k, 0, "starting", "live")
    feed(k, 30, "off")
    assert not any(c[0] == "record" for c in calls)


def test_a_recording_failure_never_costs_the_air():
    k, calls, _ = make_rec(record_fails=True)
    feed(k, 0, "starting", "live")
    assert k.holds and calls == [("lease", True)]
    assert any("recording start failed" in line for line in k.log)


def test_a_busy_ingest_retry_keeps_one_recording():
    k, calls, _ = make_rec()
    feed(k, 0, "starting")
    feed(k, 3, "off")  # first connect refused while the VPS still pushed
    k.tick(HANDOFF_WAIT_S + 1)
    feed(k, HANDOFF_WAIT_S + 2, "starting", "live")
    assert calls.count(("record", True)) == 1 and ("record", False) not in calls


def _with_recording(k, calls):
    rec = {"on": False}

    def set_recording(on):
        rec["on"] = on
        calls.append(("record", on))

    k.is_recording = lambda: rec["on"]
    k.set_recording = set_recording
    return rec


def test_the_hold_first_hand_over_keeps_one_recording_from_the_take_to_the_give():
    k, calls = make_handoff()
    rec = _with_recording(k, calls)
    feed(k, 0, "starting")
    feed(k, 1, "off")  # our own stop while the VPS steps aside: still recording
    assert rec["on"] and calls.count(("record", True)) == 1
    k.tick(HANDOFF_WAIT_S)
    feed(k, HANDOFF_WAIT_S + 1, "starting", "live")
    assert calls.count(("record", True)) == 1, "the restart never starts a second recording"
    feed(k, 200, "off")
    assert not rec["on"] and calls[-2:] == [("lease", False), ("record", False)]


def test_an_obs_that_will_not_restart_stops_the_recording_with_the_air():
    k, calls = make_handoff(start_fails=True)
    rec = _with_recording(k, calls)
    feed(k, 0, "starting")
    feed(k, 1, "off")
    k.tick(HANDOFF_WAIT_S)
    assert not k.holds and not rec["on"]
    assert ("record", False) in calls


# ── on_air: the go-live opening fires once per take ─────────────────────────
def _with_on_air(k):
    fired: list[float] = []
    k.on_air = lambda: fired.append(1)
    return fired


def test_on_air_fires_once_on_the_normal_take():
    k, calls = make()
    fired = _with_on_air(k)
    feed(k, 0, "starting")
    assert fired == [], "not before OBS is live"
    feed(k, 1, "live")
    assert fired == [1]
    for t in range(2, 120):  # renewals
        k.tick(t)
    feed(k, 120, "reconnecting")
    feed(k, 121, "live")
    assert fired == [1], "never on a renewal or a reconnect"


def test_on_air_fires_when_starting_and_live_land_in_one_tick():
    k, calls = make()
    fired = _with_on_air(k)
    feed(k, 0, "starting", "live")
    assert k.holds and fired == [1]


def test_on_air_fires_after_the_hold_first_restart_not_during_the_hand_over():
    k, calls = make_handoff()
    fired = _with_on_air(k)
    feed(k, 0, "starting", "live")  # OBS raced to live before our stop landed
    feed(k, 1, "off")
    for t in range(2, int(HANDOFF_WAIT_S)):
        k.tick(t)
    assert fired == []
    k.tick(HANDOFF_WAIT_S)
    feed(k, HANDOFF_WAIT_S + 1, "starting")
    assert fired == []
    feed(k, HANDOFF_WAIT_S + 2, "live")
    assert fired == [1]


def test_on_air_fires_after_the_busy_ingest_retry():
    k, calls = make()
    fired = _with_on_air(k)
    feed(k, 0, "starting")
    feed(k, 4, "off")  # busy ingest: waiting to retry
    k.tick(HANDOFF_WAIT_S)
    assert calls[-1] == ("start", None) and fired == []
    feed(k, HANDOFF_WAIT_S + 1, "starting", "live")
    assert fired == [1]


def test_on_air_never_fires_for_a_foreign_destination():
    k, calls = make(ours=False)
    fired = _with_on_air(k)
    feed(k, 0, "starting", "live")
    for t in range(1, 60):
        k.tick(t)
    assert fired == []


def test_on_air_fires_again_only_after_the_air_was_given_back():
    k, calls = make()
    fired = _with_on_air(k)
    feed(k, 0, "starting", "live")
    feed(k, 60, "off")
    assert not k.holds
    feed(k, 100, "starting", "live")
    assert fired == [1, 1]


def test_a_failing_on_air_hook_never_costs_the_air():
    k, calls = make()

    def boom():
        raise RuntimeError("obs gone")

    k.on_air = boom
    feed(k, 0, "starting", "live")
    assert k.holds and any("on-air hook failed" in line for line in k.log)
    k.tick(1)
    assert sum("on-air hook failed" in line for line in k.log) == 1


# ── the outro hands the air back while OBS finishes ─────────────────────────
def test_end_air_gives_the_lease_once_and_never_renews_until_off():
    k, calls = make()
    feed(k, 0, "starting", "live")
    assert k.on_our_air
    k.end_air()
    k.tick(1)
    assert calls[-1] == ("lease", False) and not k.holds
    assert not k.on_our_air
    for t in range(2, 120):
        k.tick(t)
    assert calls.count(("lease", True)) == 1  # no renewal while OBS finishes
    feed(k, 121, "off")
    assert calls.count(("lease", False)) == 1  # the stop adds no second give
    feed(k, 200, "starting", "live")  # the next show takes the air again
    assert calls[-1] == ("lease", True) and k.holds


def test_end_air_without_the_air_does_nothing():
    k, calls = make(ours=False)
    feed(k, 0, "starting", "live")
    k.end_air()
    k.tick(1)
    assert calls == []


@pytest.mark.skipif(sys.platform != "win32", reason="the Run key and CreateProcess are Windows-only")
def test_start_detached_runs_a_quoted_interpreter_path():
    """--install's "start it now": the quoted command line must start, not WinError 2."""
    from navig_obs.commands.air import start_detached

    proc = start_detached(f'"{sys.executable}" -c "raise SystemExit(7)"', flags=0)
    assert proc.wait(timeout=30) == 7


def test_a_second_air_watcher_on_the_machine_is_refused():
    """Two watchers would both take the lease and both cut to the opening/outro."""
    from typer.testing import CliRunner

    from navig_obs.commands.air import air_app
    from navig_obs.show.runner import RunLock
    from navig_obs.show.settings import state_dir

    holder = RunLock(state_dir() / "air-watch.lock")
    holder.acquire()
    try:
        result = CliRunner().invoke(air_app, ["watch"])
    finally:
        holder.release()
    assert result.exit_code == 3
    assert "one air watcher per machine" in result.output
