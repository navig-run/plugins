"""Is the mailroom watch actually running? The question nothing could answer.

`watch --every N` is one long-lived process on a workstation that has no NAVIG daemon to
supervise it, launched by a Startup shortcut. On 2026-10-27 it died at ~18:00 and nothing
noticed for two and a half hours: no crash file, no log line, and the only symptom was mail
quietly not being processed. Starting it again by hand works, but only if someone looks.

This module is the thing to look at. Every pass writes one small JSON file — pid, when it
started, when the last pass ended, how many passes have run, and the last error — and a
`watch --status` reads it back. A heartbeat older than a couple of intervals (or a file whose
process is gone) is a *fact*, not a guess, and it lets a scheduled `--supervise` revive the
watcher instead of depending on a human noticing.

Deliberately dependency-free and clock-injectable so the rules are testable without a mailbox.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .space_paths import MailroomPaths

FILE_NAME = "watch-heartbeat.json"
#: One interval plus room for a slow pass; beyond this the watcher is not "late", it is down.
STALE_FACTOR = 2.5
#: A heartbeat that cannot be parsed is not evidence of a running watcher.
FRESH = "fresh"
STALE = "stale"
NEVER = "never"


def path(paths: "MailroomPaths") -> Path:
    return Path(paths.state_dir) / FILE_NAME


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def write(
    paths: "MailroomPaths",
    *,
    pid: int | None = None,
    passes: int = 0,
    started_at: str | None = None,
    error: str = "",
) -> Path:
    """Write the heartbeat atomically: a reader never sees a half-written file.

    Written to a sibling temp file and `os.replace`d, because the reader is usually a different
    process (the `--status` command or the supervisor) and a partial JSON would read as "down".
    """
    target = path(paths)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "pid": int(pid if pid is not None else os.getpid()),
        "started_at": started_at or _now(),
        "last_pass_at": _now(),
        "passes": int(passes),
        "error": str(error or ""),
    }
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=".watch-hb-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return target


def read(paths: "MailroomPaths") -> dict[str, Any] | None:
    """The last heartbeat, or None when there is none (never ran) or it is unreadable."""
    try:
        raw = path(paths).read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _windows_command_line(pid: int) -> bytes | None:
    """The command line of `pid` on Windows, b"" when there is no such process, None on failure.

    `os.kill(pid, 0)` is NOT a liveness probe here: CPython routes it to TerminateProcess, so a
    signal 0 either fails or kills the target. The command-line query is the honest check, and
    it also answers the pid-reuse question — a recycled number belongs to another program.
    """
    import subprocess

    try:
        done = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine"],
            capture_output=True, timeout=10,
        )
    except Exception:  # noqa: BLE001 - a failed probe must not read as "dead"
        return None
    return done.stdout or b""


def pid_alive(pid: int) -> bool:
    """Whether `pid` names a live process that looks like our watcher.

    Three cases, and each one has its own failure: a reused pid belongs to another program, a
    failed probe must not spawn a second watcher, and on POSIX the signal-0 probe is real.
    """
    if not pid or pid <= 0:
        return False
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return True
    out = _windows_command_line(pid)
    if out is None:
        return True  # could not ask: assume alive rather than start a duplicate loop
    if not out.strip():
        return False  # no such process
    return b"email watch" in out.lower()


def _age_seconds(stamp: str | None, now: datetime) -> float | None:
    if not stamp:
        return None
    try:
        when = datetime.fromisoformat(str(stamp))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (now - when).total_seconds())


def verdict(
    beat: dict[str, Any] | None,
    *,
    interval_min: int,
    now: datetime | None = None,
) -> dict[str, Any]:
    """`fresh` / `stale` / `never`, with the age and a sentence that says what to do.

    The age alone is ambiguous — a watcher that just started has no age yet — so a heartbeat
    from a live pid is fresh even when its timestamp is old, and a heartbeat from a dead pid is
    stale even when its timestamp is recent. The point is "is mail being processed", not
    "was a file touched".
    """
    now = now or datetime.now(timezone.utc)
    interval = max(1, int(interval_min)) * 60
    if not beat:
        return {
            "state": NEVER,
            "age_seconds": None,
            "passes": 0,
            "error": "",
            "pid": 0,
            "detail": "no heartbeat — the watcher has not run on this space, or it was started before heartbeats existed",
        }
    age = _age_seconds(beat.get("last_pass_at"), now)
    pid = int(beat.get("pid") or 0)
    passes = int(beat.get("passes") or 0)
    error = str(beat.get("error") or "")
    alive = pid_alive(pid) if pid else False
    limit = interval * STALE_FACTOR
    if age is None:
        return {"state": STALE, "age_seconds": None, "passes": passes, "error": error, "pid": pid,
                "detail": "the heartbeat has no readable last_pass_at"}
    minutes = int(age // 60)
    if alive and age <= limit:
        return {"state": FRESH, "age_seconds": age, "passes": passes, "error": error, "pid": pid,
                "detail": f"running (pid {pid}), last pass {minutes} min ago"}
    if alive and age > limit:
        return {"state": STALE, "age_seconds": age, "passes": passes, "error": error, "pid": pid,
                "detail": f"pid {pid} is alive but has not finished a pass for {minutes} min — a pass is stuck"}
    return {"state": STALE, "age_seconds": age, "passes": passes, "error": error, "pid": pid,
            "detail": f"pid {pid} is gone; last pass {minutes} min ago"}
