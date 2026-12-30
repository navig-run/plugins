"""The heartbeat and the two commands that read it.

A dead watcher used to be invisible: no crash file, no log line, and mail quietly not being
processed for hours. These pin the answer instead of the guess — what a heartbeat means, when
it is stale, that a dead pid outranks a recent timestamp, and that `--status` exits non-zero so
a task or a monitor can act on it.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from navig_email import heartbeat


class _Paths:
    """The two attributes heartbeat needs; building MailroomPaths would demand a real space."""

    def __init__(self, root: Path) -> None:
        self.space_root = root / "space"
        self.state_dir = self.space_root / ".navig" / "email"


@pytest.fixture()
def paths(tmp_path: Path) -> _Paths:
    return _Paths(tmp_path)


def _beat(**fields):
    base = {
        "pid": 4242,
        "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "last_pass_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "passes": 3,
        "error": "",
    }
    base.update(fields)
    return base


def test_a_beat_round_trips_and_records_the_last_error(paths):
    written = heartbeat.write(paths, pid=99, passes=7, error="pass failed: timeout")
    assert written.exists()
    beat = heartbeat.read(paths)
    assert beat["pid"] == 99
    assert beat["passes"] == 7
    assert beat["error"] == "pass failed: timeout"
    assert beat["last_pass_at"]


def test_a_half_written_beat_reads_as_no_beat(paths):
    # The writer replaces atomically, but a truncation must never look like a live watcher.
    heartbeat.path(paths).parent.mkdir(parents=True, exist_ok=True)
    heartbeat.path(paths).write_text('{"pid": 12', encoding="utf-8")
    assert heartbeat.read(paths) is None
    verdict = heartbeat.verdict(None, interval_min=5)
    assert verdict["state"] == heartbeat.NEVER
    assert "no heartbeat" in verdict["detail"]


def test_no_beat_at_all_is_never_not_stale(paths):
    assert heartbeat.read(paths) is None
    assert heartbeat.verdict(None, interval_min=5)["state"] == heartbeat.NEVER


def test_a_recent_beat_from_a_live_pid_is_fresh(paths, monkeypatch):
    monkeypatch.setattr(heartbeat, "pid_alive", lambda pid: True)
    verdict = heartbeat.verdict(_beat(pid=1), interval_min=5, now=datetime.now(timezone.utc))
    assert verdict["state"] == heartbeat.FRESH
    assert "last pass 0 min ago" in verdict["detail"]


def test_an_old_beat_from_a_live_pid_is_stuck_not_fresh(paths, monkeypatch):
    monkeypatch.setattr(heartbeat, "pid_alive", lambda pid: True)
    old = (datetime.now(timezone.utc) - timedelta(minutes=40)).isoformat(timespec="seconds")
    verdict = heartbeat.verdict(_beat(last_pass_at=old, pid=1), interval_min=5)
    assert verdict["state"] == heartbeat.STALE
    assert "stuck" in verdict["detail"]


def test_a_recent_beat_from_a_dead_pid_is_stale(paths, monkeypatch):
    # The crash case: the file is seconds old, the process is gone. Age alone would say "fresh".
    monkeypatch.setattr(heartbeat, "pid_alive", lambda pid: False)
    verdict = heartbeat.verdict(_beat(pid=0), interval_min=5)
    assert verdict["state"] == heartbeat.STALE
    assert "gone" in verdict["detail"]


def test_the_stale_threshold_is_a_couple_of_intervals(paths, monkeypatch):
    monkeypatch.setattr(heartbeat, "pid_alive", lambda pid: True)
    now = datetime.now(timezone.utc)
    inside = (now - timedelta(minutes=12)).isoformat(timespec="seconds")
    outside = (now - timedelta(minutes=14)).isoformat(timespec="seconds")
    assert heartbeat.verdict(_beat(last_pass_at=inside), interval_min=5, now=now)["state"] == heartbeat.FRESH
    assert heartbeat.verdict(_beat(last_pass_at=outside), interval_min=5, now=now)["state"] == heartbeat.STALE


def test_an_unreadable_timestamp_is_stale_not_fresh(paths, monkeypatch):
    monkeypatch.setattr(heartbeat, "pid_alive", lambda pid: True)
    verdict = heartbeat.verdict(_beat(last_pass_at="not a date"), interval_min=5)
    assert verdict["state"] == heartbeat.STALE
    assert "readable last_pass_at" in verdict["detail"]


def test_a_reused_pid_without_our_command_line_is_not_alive(monkeypatch):
    # pids are recycled: the number existing is not evidence that the watcher owns it.
    import subprocess

    class _Out:
        stdout = rb"C:\Windows\System32\notepad.exe"

    monkeypatch.setattr(heartbeat.os, "kill", lambda pid, sig: None)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _Out())
    monkeypatch.setattr(heartbeat.sys, "platform", "win32")
    assert heartbeat.pid_alive(1234) is False


def test_status_exits_non_zero_when_the_watcher_is_down(tmp_path, monkeypatch):
    from navig_email.commands import email as email_cmd

    fake = _Paths(tmp_path)
    monkeypatch.setattr(email_cmd, "_paths", lambda space: fake)
    runner = CliRunner()
    result = runner.invoke(email_cmd.email_app, ["watch", "--space", "company", "--status"])
    assert result.exit_code == 1, result.stdout
    assert "never" in result.stdout.lower() or "no heartbeat" in result.stdout.lower()


def test_status_exits_zero_when_the_beat_is_fresh(tmp_path, monkeypatch):
    from navig_email.commands import email as email_cmd

    fake = _Paths(tmp_path)
    heartbeat.write(fake, pid=4321, passes=2)
    monkeypatch.setattr(email_cmd, "_paths", lambda space: fake)
    monkeypatch.setattr(heartbeat, "pid_alive", lambda pid: True)
    runner = CliRunner()
    result = runner.invoke(email_cmd.email_app, ["watch", "--space", "company", "--status"])
    assert result.exit_code == 0, result.stdout
    assert "fresh" in result.stdout.lower()

def test_supervise_does_nothing_when_the_watcher_is_fresh(tmp_path, monkeypatch):
    # Idempotence is the contract a periodic task relies on: fresh means no second loop.
    from navig_email.commands import email as email_cmd

    fake = _Paths(tmp_path)
    heartbeat.write(fake, pid=4321, passes=1)
    monkeypatch.setattr(email_cmd, "_paths", lambda space: fake)
    monkeypatch.setattr(heartbeat, "pid_alive", lambda pid: True)
    runner = CliRunner()
    result = runner.invoke(email_cmd.email_app, ["watch", "--space", "company", "--supervise"])
    assert result.exit_code == 0, result.stdout
    assert "nothing to do" in result.stdout.lower()

def test_a_windows_probe_that_finds_the_watcher_is_alive(monkeypatch):
    monkeypatch.setattr(heartbeat.sys, "platform", "win32")
    monkeypatch.setattr(heartbeat, "_windows_command_line",
                        lambda pid: br'"C:\Python313\python.exe" -m navig email watch --space company')
    assert heartbeat.pid_alive(999) is True


def test_a_failed_windows_probe_is_treated_as_alive(monkeypatch):
    monkeypatch.setattr(heartbeat.sys, "platform", "win32")
    # The one error that must not spawn a second loop: "could not ask". A broken probe that read
    # as "dead" would start a duplicate watcher on every supervisor run.
    monkeypatch.setattr(heartbeat, "_windows_command_line", lambda pid: None)
    assert heartbeat.pid_alive(999) is True


def test_a_windows_probe_with_no_output_means_the_process_is_gone(monkeypatch):
    monkeypatch.setattr(heartbeat.sys, "platform", "win32")
    monkeypatch.setattr(heartbeat, "_windows_command_line", lambda pid: b"")
    assert heartbeat.pid_alive(999) is False
