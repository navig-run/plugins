"""navig lights — control your lamps (Govee LAN/cloud, Home Assistant)."""

from __future__ import annotations

import json
import sys
from typing import Any

import typer
from navig_sdk import console as ch

from navig_lights import providers as P
from navig_lights.commands.ble import ble_app

CMD = "navig lights"
app = typer.Typer(
    name="lights",
    help="Control your lamps: Govee over LAN or cloud, anything Home Assistant knows.",
    no_args_is_help=True,
    add_completion=False,
)

app.add_typer(ble_app, name="ble")

PROVIDERS = ("auto", "lan", "cloud", "ha")


def _fail(exc: P.LightsError) -> None:
    ch.error(str(exc))
    if exc.hint:
        ch.dim(exc.hint)
    raise typer.Exit(1)


def _json_out(data: Any) -> None:
    sys.stdout.write(json.dumps(data, ensure_ascii=False, indent=1) + "\n")


def _table(devices: list[P.Device]) -> None:
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Key", no_wrap=True)
    table.add_column("Name")
    table.add_column("IP", no_wrap=True)
    table.add_column("SKU", no_wrap=True)
    table.add_column("Provider", no_wrap=True)
    for device in devices:
        table.add_row(device.key, device.name, device.ip or "—", device.sku or "—", device.provider)
    ch.console.print(table)


def _devices(provider: str) -> list[P.Device]:
    if provider == "ha":
        url, token = P.ha_target()
        if not (url and token):
            raise P.LightsError("Home Assistant is not configured",
                                "set HA_URL and HA_TOKEN (or navig config homeassistant.url/.token)")
        return P.ha_lights(url, token)
    if provider == "cloud":
        key = P.govee_key()
        if not key:
            raise P.LightsError("no Govee API key configured",
                                "create one at https://developer.govee.com, then `navig config set govvee.api_key <key>`")
        return P.cloud_devices(key)
    return P.scan()


def _apply(device: P.Device, action: str, value: Any) -> None:
    if device.provider == "lan":
        if action == "turn":
            P.lan_turn(device.ip, bool(value))
        elif action == "brightness":
            P.lan_brightness(device.ip, int(value))
        elif action == "color":
            P.lan_color(device.ip, *P.parse_hex_color(str(value)))
        elif action == "temp":
            P.lan_temperature(device.ip, int(value))
        else:
            raise P.LightsError(f"the LAN provider does not do {action!r}",
                                "use --provider cloud for scenes")
        return
    if device.provider == "cloud":
        key = P.govee_key()
        meta = device.meta or {}
        rd, model = str(meta.get("device") or ""), str(meta.get("model") or "")
        if action == "turn":
            P.cloud_turn(key, rd, model, bool(value))
        elif action == "brightness":
            P.cloud_brightness(key, rd, model, int(value))
        elif action == "color":
            P.cloud_color(key, rd, model, *P.parse_hex_color(str(value)))
        elif action == "temp":
            P.cloud_temperature(key, rd, model, int(value))
        elif action == "scene":
            P.cloud_scene(key, rd, model, int(value))
        else:
            raise P.LightsError(f"unknown action {action!r}")
        return
    url, token = P.ha_target()
    entity = (device.meta or {}).get("entity_id") or device.key.removeprefix("ha:")
    payload: dict[str, Any] = {}
    if action == "turn":
        payload["state"] = "on" if value else "off"
    elif action == "brightness":
        payload["brightness_pct"] = int(value)
    elif action == "color":
        payload["rgb_color"] = list(P.parse_hex_color(str(value)))
    elif action == "temp":
        payload["kelvin"] = int(value)
    elif action == "scene":
        raise P.LightsError("Home Assistant scenes are scripts, not light attributes",
                            "call the scene entity with `navig lights on <scene>`... or use HA directly")
    P.ha_service(url, token, entity, **payload)


def _control(target: str, action: str, value: Any, provider: str, all_flag: bool) -> dict[str, Any]:
    chosen = provider
    if chosen == "auto":
        chosen = "lan" if P.scan() else ("cloud" if P.govee_key() else "ha")
    devices = _devices(chosen)
    selection = devices if all_flag else [P.resolve(target, devices)]
    for device in selection:
        _apply(device, action, value)
    return {"ok": True, "provider": chosen, "action": action, "value": str(value),
            "devices": [d.as_dict() for d in selection]}


@app.command("discover")
def discover(
    cloud: bool = typer.Option(False, "--cloud", help="Also list cloud-only devices."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Find lamps on the LAN (Govee LAN Control must be on), optionally with the cloud list."""
    devices = P.scan()
    if cloud and P.govee_key():
        devices += P.cloud_devices(P.govee_key())
    if json_out:
        _json_out({"ok": True, "devices": [d.as_dict() for d in devices]})
        return
    if not devices:
        ch.warning("no lamps found")
        ch.dim("Govee LAN Control: enable it per device in the Govee Home app (device → settings → LAN Control)")
        ch.dim("Govee cloud: `navig config set govee.api_key <key>` · Home Assistant: HA_URL + HA_TOKEN")
        raise typer.Exit(1)
    _table(devices)


@app.command("status")
def status(json_out: bool = typer.Option(False, "--json")) -> None:
    """Which providers are usable (LAN, Govee cloud, Home Assistant)."""
    data = P.status()
    if json_out:
        _json_out(data)
        return
    for name, ok in data["providers"].items():
        ch.console.print(f"{'[green]● ready[/green]' if ok else '[dim]○ not configured[/dim]'}  {name}"
                         + ("" if name != "cloud" else f"  key {data['govee_key']}"))
    if data["home_assistant"] != "(not configured)":
        ch.dim(f"Home Assistant: {data['home_assistant']}")


@app.command("on")
def on(
    target: str = typer.Argument(None, help="Light name, key or IP."),
    all_: bool = typer.Option(False, "--all", help="Every device from the provider."),
    provider: str = typer.Option("auto", "--provider", help="auto|lan|cloud|ha"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Turn one light (or --all) on."""
    try:
        data = _control(target, "turn", True, provider, all_)
    except P.LightsError as exc:
        _fail(exc)
    if json_out:
        _json_out(data)
        return
    ch.success(f"on — {len(data['devices'])} light(s) via {data['provider']}")


@app.command("off")
def off(
    target: str = typer.Argument(None),
    all_: bool = typer.Option(False, "--all"),
    provider: str = typer.Option("auto", "--provider"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Turn one light (or --all) off."""
    try:
        data = _control(target, "turn", False, provider, all_)
    except P.LightsError as exc:
        _fail(exc)
    if json_out:
        _json_out(data)
        return
    ch.success(f"off — {len(data['devices'])} light(s) via {data['provider']}")


@app.command("brightness")
def brightness(
    level: int = typer.Argument(..., min=0, max=100, help="0–100."),
    target: str = typer.Argument(None),
    all_: bool = typer.Option(False, "--all"),
    provider: str = typer.Option("auto", "--provider"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Set brightness (0–100)."""
    try:
        data = _control(target, "brightness", level, provider, all_)
    except P.LightsError as exc:
        _fail(exc)
    if json_out:
        _json_out(data)
        return
    ch.success(f"brightness {level}% — {len(data['devices'])} light(s) via {data['provider']}")


@app.command("color")
def color(
    hex_color: str = typer.Argument(..., help="#rrggbb"),
    target: str = typer.Argument(None),
    all_: bool = typer.Option(False, "--all"),
    provider: str = typer.Option("auto", "--provider"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Set an RGB colour."""
    try:
        data = _control(target, "color", hex_color, provider, all_)
    except P.LightsError as exc:
        _fail(exc)
    if json_out:
        _json_out(data)
        return
    ch.success(f"colour {hex_color} — {len(data['devices'])} light(s) via {data['provider']}")


@app.command("temp")
def temp(
    kelvin: int = typer.Argument(..., min=2000, max=9000, help="2000–9000 K"),
    target: str = typer.Argument(None),
    all_: bool = typer.Option(False, "--all"),
    provider: str = typer.Option("auto", "--provider"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Set colour temperature."""
    try:
        data = _control(target, "temp", kelvin, provider, all_)
    except P.LightsError as exc:
        _fail(exc)
    if json_out:
        _json_out(data)
        return
    ch.success(f"{kelvin}K — {len(data['devices'])} light(s) via {data['provider']}")


@app.command("scene")
def scene(
    scene_id: int = typer.Argument(..., help="Scene id from `navig lights scenes <target>`."),
    target: str = typer.Argument(None),
    provider: str = typer.Option("cloud", "--provider"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Apply a Govee cloud scene (cloud provider only)."""
    try:
        data = _control(target, "scene", scene_id, provider, False)
    except P.LightsError as exc:
        _fail(exc)
    if json_out:
        _json_out(data)
        return
    ch.success(f"scene {scene_id} — 1 light via {data['provider']}")


@app.command("scenes")
def scenes(
    target: str = typer.Argument(..., help="Cloud device name."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """List the scenes a Govee cloud device supports."""
    key = P.govee_key()
    if not key:
        _fail(P.LightsError("no Govee API key configured",
                            "`navig config set govee.api_key <key>` — see developer.govee.com"))
    try:
        device = P.resolve(target, P.cloud_devices(key))
    except P.LightsError as exc:
        _fail(exc)
    meta = device.meta or {}
    result = {"ok": True, "device": device.name,
              "scenes": P.cloud_scenes(key, str(meta.get("device") or ""), str(meta.get("model") or ""))}
    if json_out:
        _json_out(result)
        return
    for item in result["scenes"]:
        ch.console.print(f"{item.get('sceneId')}  {item.get('sceneName', '')}")
