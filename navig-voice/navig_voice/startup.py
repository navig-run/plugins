"""Start a speaker with this account's login, or in the background right now.

One entry per speaker, named after its id, so removing a speaker removes exactly what this
module added. The entry starts at login and not at boot: a microphone and a speaker belong
to a user session. Windows uses the account's own ``Run`` key, Linux a systemd user unit,
macOS a launch agent.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from navig_voice.devices import DeviceError

_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def command(device_id: str) -> list[str]:
    """The exact program: this Python, this package, no shell and no console window."""
    python = Path(sys.executable)
    windowless = python.with_name("pythonw.exe")
    return [str(windowless if windowless.is_file() else python), "-m", "navig_voice", "run", device_id,
            "--background"]


def _name(device_id: str) -> str:
    return f"NAVIG speaker {device_id}"


def is_enabled(device_id: str) -> bool:
    if sys.platform != "win32":
        return _unit(device_id).is_file()
    import winreg  # noqa: PLC0415

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as key:
            winreg.QueryValueEx(key, _name(device_id))
        return True
    except OSError:
        return False


def enable(device_id: str) -> None:
    if os.environ.get("NAVIG_CONFIG_DIR", "").strip():
        raise DeviceError("a login entry cannot use a temporary NAVIG_CONFIG_DIR", code="startup_unavailable",
                          hint="unset NAVIG_CONFIG_DIR, or start the speaker by hand")
    argv = command(device_id)
    if sys.platform == "win32":
        import winreg  # noqa: PLC0415

        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as key:
            winreg.SetValueEx(key, _name(device_id), 0, winreg.REG_SZ, subprocess.list2cmdline(argv))
        return
    from navig_sdk.host import atomic_write_text  # noqa: PLC0415

    unit = _unit(device_id)
    unit.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin":
        import plistlib  # noqa: PLC0415

        atomic_write_text(unit, plistlib.dumps(
            {"Label": f"run.navig.speaker.{device_id}", "ProgramArguments": argv, "RunAtLoad": True}).decode())
        return
    quoted = " ".join('"' + part.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"' for part in argv)
    atomic_write_text(unit, (
        f"[Unit]\nDescription={_name(device_id)}\nAfter=sound.target\nStartLimitIntervalSec=600\n"
        f"StartLimitBurst=5\n\n[Service]\nExecStart={quoted}\nRestart=on-failure\nRestartSec=15\n\n"
        "[Install]\nWantedBy=default.target\n"))
    _systemctl("daemon-reload")
    _systemctl("enable", unit.name)


def disable(device_id: str) -> None:
    """Remove this speaker's own entry; anything else is left alone."""
    if sys.platform == "win32":
        import winreg  # noqa: PLC0415

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, _name(device_id))
        except FileNotFoundError:
            pass
        return
    unit = _unit(device_id)
    if not unit.is_file():
        return
    if sys.platform != "darwin":
        _systemctl("disable", unit.name)
    unit.unlink()


def spawn(device_id: str) -> None:
    """Start the speaker now, independent of the program that asked for it."""
    if sys.platform.startswith("linux") and is_enabled(device_id):
        _systemctl("start", _unit(device_id).name)  # a child of the gateway would end with it
        return
    flags: dict[str, object] = (
        {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
        if sys.platform == "win32" else {"start_new_session": True})
    subprocess.Popen(command(device_id), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,  # noqa: S603
                     stderr=subprocess.DEVNULL, close_fds=True, **flags)  # type: ignore[call-overload]


def _unit(device_id: str) -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "LaunchAgents" / f"run.navig.speaker.{device_id}.plist"
    return Path.home() / ".config" / "systemd" / "user" / f"navig-speaker-{device_id}.service"


def _systemctl(*args: str) -> None:
    try:
        done = subprocess.run(["systemctl", "--user", *args], capture_output=True, timeout=20, check=False)  # noqa: S603, S607
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DeviceError("systemd did not answer", code="startup_failed", hint=str(exc)) from exc
    if done.returncode:
        raise DeviceError("systemd refused the login entry", code="startup_failed",
                          hint=done.stderr.decode("utf-8", "replace").strip()[:200])


__all__ = ["command", "disable", "enable", "is_enabled", "spawn"]
