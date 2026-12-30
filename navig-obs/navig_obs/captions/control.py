"""The caption controls, in one place: the CLI, the OBS dock (gateway) and the
voice remote all call these — none of them keeps its own idea of the state.

Every function returns the honest snapshot afterwards (control + the engine's
own status), so a caller never reports a change it did not observe.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from typing import Any

from navig_obs.captions import state as st

START_TIMEOUT_S = 90  # the first model load can take a while


class CaptionError(RuntimeError):
    pass


def log_path():
    return st.state_dir() / "captions.log"


def snapshot() -> dict[str, Any]:
    return {"control": st.Control.load().__dict__, "status": st.Status.load().to_json()}


def spawn() -> int:
    """Start the engine detached from the caller; its output goes to a log."""
    st.state_dir().mkdir(parents=True, exist_ok=True)
    log = open(log_path(), "ab")  # noqa: SIM115 — handed to the child
    flags = 0
    if os.name == "nt":
        flags = (
            subprocess.CREATE_NEW_PROCESS_GROUP
            | getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
    proc = subprocess.Popen(  # noqa: S603 — our own module, fixed argv
        [sys.executable, "-m", "navig_obs.captions.run"],
        stdout=log, stderr=log, stdin=subprocess.DEVNULL,
        creationflags=flags, close_fds=True,
    )
    return proc.pid


def wait_ready(pid: int, timeout: float = START_TIMEOUT_S) -> st.Status:
    end = time.monotonic() + timeout
    s = st.Status.load()
    while time.monotonic() < end:
        s = st.Status.load()
        if s.pid == pid and s.state in ("listening", "error", "stopped"):
            return s
        time.sleep(0.5)
    return s


def clear_screen() -> bool:
    from navig_obs.captions.engine import obs_emit

    return obs_emit({"text": "", "lang": ""})


def turn_on(lang: str, *, model: str | None = None, device: str | None = None) -> dict[str, Any]:
    """Captions on in LANG: starts the engine, or switches the running one."""
    if lang not in st.LANGS:
        raise CaptionError(f"language must be one of: {', '.join(st.LANGS)}")
    ctl = st.Control.load()
    ctl.lang, ctl.enabled = lang, True
    if model:
        ctl.model = model
    if device is not None:
        ctl.device = device or None
    ctl.save()
    s = st.Status.load()
    if not s.alive():
        pid = spawn()
        s = wait_ready(pid)
        if s.pid != pid or s.state != "listening":
            raise CaptionError(
                f"the caption engine did not start: {s.error or 'no answer'} (log: {log_path()})"
            )
    return snapshot()


def set_lang(lang: str) -> dict[str, Any]:
    """Switch the spoken language live: the running engine reads the next phrase in LANG."""
    if lang not in st.LANGS:
        raise CaptionError(f"language must be one of: {', '.join(st.LANGS)}")
    ctl = st.Control.load()
    ctl.lang = lang
    ctl.save()
    return snapshot()


def turn_off() -> dict[str, Any]:
    """Standard mode: the engine stops and the screen is cleared."""
    ctl = st.Control.load()
    ctl.enabled = False
    ctl.save()
    s = st.Status.load()
    end = time.monotonic() + 5
    while s.alive() and time.monotonic() < end:
        time.sleep(0.3)
        s = st.Status.load()
    if s.alive():
        try:  # it did not hear the control file in time: stop it
            os.kill(s.pid, 9)
        except OSError:
            pass
    clear_screen()
    return snapshot()


def restart() -> dict[str, Any]:
    """Recognition stuck or the GPU recovered: a fresh engine, same language."""
    lang = st.Control.load().lang
    turn_off()
    return turn_on(lang)
