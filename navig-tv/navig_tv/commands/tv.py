"""navig tv — full control of a Fire TV / Android TV over ADB."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import typer
from navig_sdk import console as ch

from navig_tv import adb as A

CMD = "navig tv"
app = typer.Typer(
    name="tv",
    help="Full control of a Fire TV / Android TV over ADB: power, d-pad, apps, text, volume, screenshots.",
    no_args_is_help=True,
    add_completion=False,
)


def _fail(exc: A.TvError) -> None:
    ch.error(str(exc))
    if exc.hint:
        ch.dim(exc.hint)
    raise typer.Exit(1)


def _json_out(data: Any) -> None:
    sys.stdout.write(json.dumps(data, ensure_ascii=False, indent=1) + "\n")


def _serial(serial: str) -> str:
    """Resolve the target device: --serial → NAVIG_TV → first network device."""
    adb = A.adb_path()
    return A.pick_serial(A.devices(adb), serial)


@app.command("status")
def status(
    serial: str = typer.Option("", "--serial", "-s", help="Device serial (default: the network TV)."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Which TVs are connected, and what is on screen."""
    try:
        adb = A.adb_path()
        listed = A.devices(adb)
        chosen = A.pick_serial(listed, serial)
        state = A.state(adb, serial=chosen)
    except A.TvError as exc:
        _fail(exc)
    payload = {"ok": True, "adb": adb, "devices": listed, "tv": state}
    if json_out:
        _json_out(payload)
        return
    ch.success(f"{state['model'] or 'Android TV'} — {chosen}")
    ch.dim(f"screen {'on' if state['awake'] else 'off'} · {state['current_app'] or 'unknown app'}")
    if len(listed) > 1:
        for device in listed:
            ch.dim(f"  {device['serial']} · {device.get('model', '')}")


@app.command("devices")
def devices_cmd(json_out: bool = typer.Option(False, "--json")) -> None:
    """Every ADB device this machine can see."""
    try:
        listed = A.devices(A.adb_path())
    except A.TvError as exc:
        _fail(exc)
    if json_out:
        _json_out({"ok": True, "devices": listed})
        return
    if not listed:
        ch.warning("no devices")
        ch.dim("run `navig tv discover`, then `navig tv connect <ip>`")
        return
    for device in listed:
        ch.console.print(f"{device['serial']}  {device['state']}  {device.get('model', '')}")


@app.command("discover")
def discover(json_out: bool = typer.Option(False, "--json")) -> None:
    """Scan the LAN for TVs exposing ADB (port 5555)."""
    hosts = A.discover()
    if json_out:
        _json_out({"ok": True, "hosts": hosts})
        return
    if not hosts:
        ch.warning("no TV with ADB found on this network")
        ch.dim("on the TV: Settings → My Fire TV → Developer Options → ADB debugging: ON")
        raise typer.Exit(1)
    for host in hosts:
        ch.console.print(host)


@app.command("connect")
def connect(
    host: str = typer.Argument(..., help="IP or ip:port."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Connect to a TV over ADB (accept the prompt on the TV if it appears)."""
    try:
        result = A.connect(A.adb_path(), host)
    except A.TvError as exc:
        _fail(exc)
    if json_out:
        _json_out(result)
        if not result["ok"]:
            raise typer.Exit(1)
        return
    if not result["ok"]:
        ch.warning(f"{result['serial']} is not connected yet ({result['state']})")
        ch.dim("accept the debugging prompt on the TV (choose 'Always allow'), then run this again")
        raise typer.Exit(1)
    ch.success(f"connected to {result['serial']}")
    pin = "setx NAVIG_TV " if sys.platform == "win32" else "export NAVIG_TV="
    ch.dim(f"pin it with: {pin}\"{result['serial']}\"")


@app.command("key")
def key(
    name: str = typer.Argument(..., help="home|back|select|up|down|left|right|power|play_pause|…"),
    serial: str = typer.Option("", "--serial", "-s"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Send one remote key."""
    try:
        result = A.press(A.adb_path(), name, serial=_serial(serial))
    except A.TvError as exc:
        _fail(exc)
    if json_out:
        _json_out(result)
        return
    ch.success(f"key {name}")


@app.command("home")
def home(serial: str = typer.Option("", "--serial", "-s")) -> None:
    """Go to the TV home screen."""
    try:
        A.press(A.adb_path(), "home", serial=_serial(serial))
    except A.TvError as exc:
        _fail(exc)
    ch.success("home")


@app.command("back")
def back(serial: str = typer.Option("", "--serial", "-s")) -> None:
    """Back."""
    try:
        A.press(A.adb_path(), "back", serial=_serial(serial))
    except A.TvError as exc:
        _fail(exc)
    ch.success("back")


@app.command("power")
def power(
    on: bool = typer.Option(False, "--on", help="Wake instead of toggling."),
    serial: str = typer.Option("", "--serial", "-s"),
) -> None:
    """Toggle power (or --on to wake)."""
    try:
        A.press(A.adb_path(), "wake" if on else "power", serial=_serial(serial))
    except A.TvError as exc:
        _fail(exc)
    ch.success("woken" if on else "power toggled")


@app.command("volume")
def volume(
    action: str = typer.Argument(..., help="up|down|mute"),
    steps: int = typer.Argument(1, min=1, max=30),
    serial: str = typer.Option("", "--serial", "-s"),
) -> None:
    """Volume up/down (steps) or mute."""
    key_name = {"up": "volume_up", "down": "volume_down", "mute": "mute"}.get(action.lower())
    if key_name is None:
        _fail(A.TvError(f"unknown volume action {action!r}", "up|down|mute"))
    try:
        tv_serial = _serial(serial)
        for _ in range(1 if key_name == "mute" else steps):
            A.press(A.adb_path(), key_name, serial=tv_serial)
    except A.TvError as exc:
        _fail(exc)
    ch.success(f"volume {action}{'' if key_name == 'mute' else f' ×{steps}'}")


@app.command("play")
def play(serial: str = typer.Option("", "--serial", "-s")) -> None:
    """Play / pause."""
    try:
        A.press(A.adb_path(), "play_pause", serial=_serial(serial))
    except A.TvError as exc:
        _fail(exc)
    ch.success("play/pause")


@app.command("next")
def next_track(serial: str = typer.Option("", "--serial", "-s")) -> None:
    """Next track / chapter."""
    try:
        A.press(A.adb_path(), "next", serial=_serial(serial))
    except A.TvError as exc:
        _fail(exc)
    ch.success("next")


@app.command("text")
def text(
    value: str = typer.Argument(..., help="Text to type into the focused field."),
    serial: str = typer.Option("", "--serial", "-s"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Type text into the TV's focused field."""
    try:
        result = A.text(A.adb_path(), value, serial=_serial(serial))
    except A.TvError as exc:
        _fail(exc)
    if json_out:
        _json_out(result)
        return
    ch.success(f"typed {value!r}")


@app.command("apps")
def apps_cmd(
    serial: str = typer.Option("", "--serial", "-s"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Installed apps on the TV."""
    try:
        listed = A.apps(A.adb_path(), serial=_serial(serial))
    except A.TvError as exc:
        _fail(exc)
    if json_out:
        _json_out({"ok": True, "apps": listed})
        return
    for package in listed:
        ch.console.print(package)


@app.command("launch")
def launch(
    target: str = typer.Argument(..., help="youtube|prime|netflix|disney|plex|kodi|spotify|<package>"),
    serial: str = typer.Option("", "--serial", "-s"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Open an app on the TV."""
    try:
        result = A.launch(A.adb_path(), target, serial=_serial(serial))
    except A.TvError as exc:
        _fail(exc)
    if json_out:
        _json_out(result)
        return
    ch.success(f"launched {result['package']}")


@app.command("current")
def current(
    serial: str = typer.Option("", "--serial", "-s"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """What is on screen right now."""
    try:
        state = A.state(A.adb_path(), serial=_serial(serial))
    except A.TvError as exc:
        _fail(exc)
    if json_out:
        _json_out(state)
        return
    ch.console.print(f"{state['current_app'] or 'unknown'} · screen "
                     f"{'on' if state['awake'] else 'off'}")


@app.command("screenshot")
def screenshot(
    out: str = typer.Option("", "--out", "-o", help="Save the screenshot here."),
    serial: str = typer.Option("", "--serial", "-s"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Screenshot the TV."""
    target = _resolve_out(out) if out else None
    try:
        result = A.screenshot(A.adb_path(), serial=_serial(serial), out=target)
    except A.TvError as exc:
        _fail(exc)
    if json_out:
        _json_out(result)
        return
    ch.success(f"saved {result['path']} ({result['bytes']} bytes)")


def _resolve_out(value: str) -> Path:
    try:
        from navig.platform.paths import resolve_user_path  # noqa: PLC0415 - standalone fallback

        return resolve_user_path(value)
    except ImportError:  # pragma: no cover - standalone install without core
        import os

        return Path(os.path.expanduser(value)).resolve()


@app.command("install-adb")
def install_adb(json_out: bool = typer.Option(False, "--json")) -> None:
    """Download the official Android platform-tools (adb) into NAVIG's tools folder."""
    try:
        adb = A.install_adb()
    except A.TvError as exc:
        _fail(exc)
    result = {"ok": adb.exists(), "adb": str(adb)}
    if json_out:
        _json_out(result)
        return
    ch.success(f"adb at {adb}")
    ch.dim('next: navig tv discover  ·  navig tv connect <ip>')
