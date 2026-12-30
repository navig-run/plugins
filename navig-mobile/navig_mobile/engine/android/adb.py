"""One ``adb`` binary for the whole plugin — resolution, wiring, and thin runners.

Why this module exists: Android paths in this plugin used to call
``shutil.which("adb")`` (or let adbutils find one on PATH). On a machine that runs an
Android *emulator* (LDPlayer, BlueStacks, MuMu…), the emulator ships its own
``adb.exe`` that is **not on PATH** — so discovery, install and shell all failed with
"adb not found" while a perfectly good adb sat next to the emulator. It also meant two
different adb versions could end up talking to two different servers (the classic
"device offline" trap).

Resolution order (first valid wins):

1. ``plugins.mobile.adb_path`` — explicit, user-owned
2. ``ADBUTILS_ADB_PATH`` — the env var adbutils itself honours
3. ``ANDROID_HOME`` / ``ANDROID_SDK_ROOT`` platform-tools
4. emulator installs (LDPlayer, BlueStacks, MuMu, Nox, Genymotion)
5. PATH

:func:`wire` writes the winner back to ``ADBUTILS_ADB_PATH`` so the device engine
(adbutils) and :func:`run` (shell-outs) agree on ONE binary.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

from navig_mobile.engine.base import DeviceError

from navig_sdk.host import command_name  # noqa: E402

CMD = command_name("mobile")

_WIN = sys.platform.startswith("win")
_EXE = "adb.exe" if _WIN else "adb"
ENV_KEY = "ADBUTILS_ADB_PATH"


# ── candidates ───────────────────────────────────────────────────────────────

def _sdk_dirs() -> list[Path]:
    dirs: list[Path] = []
    for env in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        val = os.environ.get(env)
        if val:
            dirs.append(Path(val) / "platform-tools")
    home = Path.home()
    dirs += [
        home / "Android" / "Sdk" / "platform-tools",
        home / "AppData" / "Local" / "Android" / "Sdk" / "platform-tools",
        home / "Library" / "Android" / "sdk" / "platform-tools",
        Path("/usr/lib/android-sdk/platform-tools"),
    ]
    return dirs


def _emulator_dirs() -> list[Path]:
    """Dirs where Android emulators drop an adb binary (lazy import — the emulator
    provider module imports *this* module at module level)."""
    try:
        from navig_mobile.engine.android import emulator

        return emulator.adb_dirs()
    except Exception:
        return []


def _configured() -> Path | None:
    try:
        from navig_mobile import config

        val = config.get("adb_path")
        return Path(str(val)).expanduser() if val else None
    except Exception:
        return None


def candidates() -> list[Path]:
    """Every adb path worth trying, in priority order (existing files only)."""
    seen: list[Path] = []
    for cand in [_configured(), _env_adb(), *_sdk_dirs(), *_emulator_dirs()]:
        if cand is None:
            continue
        path = Path(cand)
        if path.is_dir():
            path = path / _EXE
        if path.exists() and path not in seen:
            seen.append(path)
    found = _which_adb()
    if found and found not in seen:
        seen.append(found)
    return seen


def _env_adb() -> Path | None:
    val = os.environ.get(ENV_KEY)
    return Path(val) if val else None


def _which_adb() -> Path | None:
    import shutil

    hit = shutil.which("adb")
    return Path(hit) if hit else None


def find_adb() -> Path | None:
    """The adb binary to use, or ``None`` when nothing on this machine has one."""
    cands = candidates()
    return cands[0] if cands else None


def require_adb() -> Path:
    """Resolve adb or raise :class:`DeviceError` with actionable install guidance."""
    path = find_adb()
    if path is None:
        raise DeviceError(
            "No `adb` binary found — install Android platform-tools, start an "
            "emulator that ships adb (LDPlayer), or set it explicitly: "
            f"`{CMD} config set adb_path <path-to-adb>`."
        )
    return path


def wire() -> Path:
    """Resolve adb and make it the process-wide one adbutils uses too."""
    path = require_adb()
    os.environ[ENV_KEY] = str(path)
    return path


def version() -> str:
    """``adb version`` first line ('' when unavailable)."""
    try:
        path = find_adb()
        if path is None:
            return ""
        rc, out = run(["version"], timeout=10)
        return out.strip().splitlines()[0] if rc == 0 and out.strip() else ""
    except Exception:
        return ""


def hint() -> str:
    if _WIN:
        return "winget install Google.PlatformTools  (or start LDPlayer/an emulator that ships adb)"
    if sys.platform == "darwin":
        return "brew install android-platform-tools"
    return "apt install adb  (android-sdk-platform-tools)"


# ── runners ──────────────────────────────────────────────────────────────────

def run(args: list[str], *, serial: str | None = None, timeout: float = 30) -> tuple[int, str]:
    """Run adb with optional ``-s <serial>``; return ``(returncode, combined text)``."""
    from navig_sdk.host import run_text

    adb = require_adb()
    argv = [str(adb)]
    if serial:
        argv += ["-s", serial]
    argv += list(args)
    try:
        proc = run_text(argv, timeout=timeout)
    except FileNotFoundError as exc:
        raise DeviceError(f"adb disappeared: {exc}") from exc
    except Exception as exc:  # timeout, OSError mid-op
        raise DeviceError(f"adb error: {exc}") from exc
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def shell(serial: str | None, command: str, *, timeout: float = 30) -> tuple[int, str]:
    return run(["shell", command], serial=serial, timeout=timeout)


def devices() -> list[tuple[str, str]]:
    """``[(serial, state)]`` from ``adb devices``."""
    rc, out = run(["devices"], timeout=20)
    if rc != 0:
        raise DeviceError(out.strip() or "adb devices failed")
    rows: list[tuple[str, str]] = []
    for line in out.splitlines():
        line = line.strip()
        if not line or line.startswith("List of devices") or line.startswith("*"):
            continue
        parts = line.split()
        if len(parts) >= 2:
            rows.append((parts[0], parts[1]))
    return rows


def state(serial: str) -> str | None:
    for s, st in devices():
        if s == serial:
            return st
    return None


def connect(address: str) -> tuple[int, str]:
    return run(["connect", address], timeout=30)


def disconnect(address: str) -> tuple[int, str]:
    return run(["disconnect", address], timeout=20)


def start_server() -> tuple[int, str]:
    return run(["start-server"], timeout=30)


def kill_server() -> tuple[int, str]:
    return run(["kill-server"], timeout=20)


def wait_for_device(serial: str, *, timeout: float = 120.0, poll: float = 1.0) -> bool:
    """Block until ``serial`` reports ``device``. An ``offline`` entry is nudged once
    with ``adb reconnect offline`` — the usual stuck state after an emulator restart."""
    deadline = time.monotonic() + max(1.0, timeout)
    nudged = False
    while time.monotonic() < deadline:
        st = state(serial)
        if st == "device":
            return True
        if st == "offline" and not nudged:
            try:
                run(["reconnect", "offline"], timeout=15)
            except DeviceError:
                pass
            nudged = True
        time.sleep(poll)
    return False


def shell_quote(value: str) -> str:
    """Quote a value for the on-device shell (spaces/punctuation safe)."""
    if value and all(ch.isalnum() or ch in "/._-@+:%" for ch in value):
        return value
    return "'" + value.replace("'", "'\\''") + "'"
