"""Hand a task to NAVIG Browser, the desktop app, and follow it.

The app works on it in a window of its own, signed in as the user, and asks them there before
it buys something or sends a message. There is no port: a task is a file in the app's own
folder, named on the command line, and the app writes how it goes into another one.
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

APP_ID = "com.navig-run.navig-browser"
GOAL_LIMIT = 4_000
#: Nothing more comes after these.
ENDED = frozenset({"done", "failed", "stopped"})
#: How long the app may take to pick a task up. A cold start is a few seconds.
STARTS_WITHIN = 45.0
_POLL = 0.4


class DesktopAppError(RuntimeError):
    """NAVIG Browser cannot take the task; the message says why."""


def data_dir() -> Path:
    """Where the app keeps its things."""
    own = os.environ.get("NAVIG_BROWSER_DATA_DIR")
    if own and Path(own).is_absolute():
        return Path(own)
    if sys.platform != "win32":
        raise DesktopAppError("NAVIG Browser works on its own only on Windows so far.")
    local = os.environ.get("LOCALAPPDATA")
    return (Path(local) if local else Path.home() / "AppData" / "Local") / APP_ID


def find_app() -> Path:
    """The program, as it wrote down itself when it last ran."""
    try:
        exe = Path(json.loads((data_dir() / "app.json").read_text(encoding="utf-8"))["exe"])
    except (OSError, ValueError, KeyError, TypeError):
        raise DesktopAppError("NAVIG Browser was not found. Open it once, then try again.") from None
    if not exe.is_file():
        raise DesktopAppError(f"NAVIG Browser is no longer at {exe}. Open it once, then try again.")
    return exe


def _tasks() -> Path:
    return data_dir() / "automation" / "tasks"


def start(goal: str, url: str | None = None) -> str:
    """Leave a task and wake the app up. Returns the task's id."""
    goal = goal.strip()
    if not goal:
        raise DesktopAppError("Say what is to be done.")
    if len(goal) > GOAL_LIMIT:
        raise DesktopAppError(f"The task is too long: {len(goal)} characters of at most {GOAL_LIMIT}.")
    if url and "://" not in url:
        url = f"https://{url}"
    if url and not url.lower().startswith(("http://", "https://")):
        raise DesktopAppError("Only web addresses can be opened.")
    exe = find_app()
    task = secrets.token_hex(16)
    folder = _tasks()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{task}.json"
    part = path.with_suffix(".part")
    part.write_text(json.dumps({"goal": goal, "url": url}), encoding="utf-8")
    part.replace(path)
    # It has to outlive this command, and the terminal it was given in.
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    try:
        subprocess.Popen(
            [str(exe), "--automation", f"--task={task}"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=flags, close_fds=True,
        )
    except OSError as e:
        path.unlink(missing_ok=True)
        raise DesktopAppError(f"NAVIG Browser did not start: {e}") from e
    return task


def status(task: str) -> dict[str, Any]:
    """``{"state", "summary", "log"}``; the state is ``waiting`` until the app has the task."""
    try:
        found = json.loads((_tasks() / f"{task}.status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):  # not there yet, or being replaced this moment
        found = None
    if not isinstance(found, dict) or "state" not in found:
        return {"state": "waiting", "summary": "", "log": []}
    return {"state": found["state"], "summary": found.get("summary") or "", "log": found.get("log") or []}


def follow(task: str, on_change: Callable[[dict[str, Any]], None] | None = None, timeout: float | None = None) -> dict[str, Any]:
    """Wait until the task has ended, or ``timeout`` seconds. The task itself goes on."""
    began = time.monotonic()
    last: dict[str, Any] | None = None
    while True:
        now = status(task)
        if now != last and now["state"] != "waiting" and on_change:
            on_change(now)
        last = now
        waited = time.monotonic() - began
        if now["state"] in ENDED or (timeout is not None and waited >= timeout):
            return now
        if now["state"] == "waiting" and waited > STARTS_WITHIN:
            # Not to be done by surprise the next time the app opens.
            (_tasks() / f"{task}.json").unlink(missing_ok=True)
            raise DesktopAppError("NAVIG Browser did not take the task. Is it up to date?")
        time.sleep(_POLL)
