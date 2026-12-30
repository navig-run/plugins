"""Start OBS Studio on this computer, once, and check that it runs."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path
from typing import Callable

from navig_obs.doctor import obs_install_dir


class LaunchError(RuntimeError):
    """OBS could not be started; the message says why."""


def is_running() -> bool:
    """Is an OBS process alive? Independent of the websocket, which may be turned off."""
    if sys.platform == "win32":
        argv = ["tasklist", "/FI", "IMAGENAME eq obs64.exe", "/NH", "/FO", "CSV"]
        flags = {"creationflags": subprocess.CREATE_NO_WINDOW}
    else:
        argv, flags = ["pgrep", "-x", "obs|OBS"], {}
    try:
        done = subprocess.run(argv, capture_output=True, timeout=15, check=False, **flags)  # noqa: S603
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LaunchError(f"could not list the running programs: {exc}") from exc
    return b"obs64.exe" in done.stdout.lower() if sys.platform == "win32" else done.returncode == 0


def executable() -> Path:
    root = obs_install_dir()
    if root is not None:
        for name in ("bin/64bit/obs64.exe", "bin/obs", "Contents/MacOS/OBS"):
            if (root / name).exists():
                return root / name
    raise LaunchError("OBS Studio is not installed on this computer")


def _spawn(path: Path) -> None:
    flags: dict[str, object] = (
        {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
        if sys.platform == "win32" else {"start_new_session": True}
    )
    # OBS finds its data relative to the working directory, so it must start in its own.
    subprocess.Popen(  # noqa: S603 - a fixed path, no arguments
        [str(path)], cwd=str(path.parent), stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **flags,  # type: ignore[call-overload]
    )


def launch(*, wait: float = 20.0, spawn: Callable[[Path], None] = _spawn,
           running: Callable[[], bool] = is_running, sleep: Callable[[float], None] = time.sleep) -> bool:
    """Start OBS unless it runs. Returns True when it was already running."""
    if running():
        return True
    path = executable()
    try:
        spawn(path)
    except OSError as exc:
        raise LaunchError(f"OBS did not start: {exc}") from exc
    for _ in range(max(1, int(wait / 0.5))):
        if running():
            return False
        sleep(0.5)
    raise LaunchError(f"OBS was started but is not running after {wait:.0f} seconds")
