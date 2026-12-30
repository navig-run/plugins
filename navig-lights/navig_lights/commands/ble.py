"""`navig lights ble` — Govee Bluetooth frames through a Linux host's radio."""

from __future__ import annotations

import json
import sys
from typing import Any

import typer
from navig_sdk import console as ch

from navig_lights import ble
from navig_lights.providers import LightsError, _config_value

ble_app = typer.Typer(
    name="ble",
    help="Govee lights over Bluetooth LE, using the radio of a Linux host of yours.",
    no_args_is_help=True,
    add_completion=False,
)

_HOST = typer.Option("", "--host", help="ssh host with the radio (config: lights.ble_host).")
_TYPE = typer.Option("random", "--type", help="Bluetooth address type: random|public.")
_DRY = typer.Option(False, "--dry-run", help="Print the frame; send nothing.")
_JSON = typer.Option(False, "--json")


def _fail(exc: LightsError) -> None:
    ch.error(str(exc))
    if exc.hint:
        ch.dim(exc.hint)
    raise typer.Exit(1)


def _json_out(data: Any) -> None:
    sys.stdout.write(json.dumps(data, ensure_ascii=False, indent=1) + "\n")


def _send(mac: str, cls: int, payload: bytes, host: str, address_type: str,
          dry_run: bool, json_out: bool) -> None:
    try:
        packet = ble.frame(cls, payload)
        if dry_run:
            replies: list[str] = []
        else:
            replies = ble.write(host or _config_value("lights.ble_host"), mac, packet,
                                address_type=address_type)
    except LightsError as exc:
        _fail(exc)
    if json_out:
        _json_out({"ok": True, "sent": not dry_run, "frame": packet.hex(), "replies": replies})
        return
    if dry_run:
        ch.info(f"frame {packet.hex()} (not sent)")
        return
    ch.info(f"delivered {packet.hex()}")
    for reply in replies:
        ch.dim(f"reply {reply}")
    if not replies:
        ch.warning("the device did not answer")
    ch.dim("delivery is not proof the light changed — look at it")


@ble_app.command("scan")
def scan_cmd(
    host: str = _HOST,
    seconds: int = typer.Option(10, "--seconds", min=2, max=60),
    json_out: bool = _JSON,
) -> None:
    """Bluetooth LE devices the host can hear."""
    try:
        found = ble.scan(host or _config_value("lights.ble_host"), seconds)
    except LightsError as exc:
        _fail(exc)
    if json_out:
        _json_out({"ok": True, "devices": found})
        return
    if not found:
        ch.warning("nothing heard")
        return
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Address", no_wrap=True)
    table.add_column("Name")
    for item in found:
        table.add_row(item["mac"], item["name"])
    ch.console.print(table)
    ch.dim("next: navig lights ble on <address>")


@ble_app.command("on")
def on_cmd(mac: str, host: str = _HOST, address_type: str = _TYPE,
           dry_run: bool = _DRY, json_out: bool = _JSON) -> None:
    """Send the power-on frame."""
    _send(mac, ble.POWER, b"\x01", host, address_type, dry_run, json_out)


@ble_app.command("off")
def off_cmd(mac: str, host: str = _HOST, address_type: str = _TYPE,
            dry_run: bool = _DRY, json_out: bool = _JSON) -> None:
    """Send the power-off frame."""
    _send(mac, ble.POWER, b"\x00", host, address_type, dry_run, json_out)


@ble_app.command("brightness")
def brightness_cmd(
    level: int = typer.Argument(..., min=0, max=100),
    mac: str = typer.Argument(...),
    host: str = _HOST,
    address_type: str = _TYPE,
    dry_run: bool = _DRY,
    json_out: bool = _JSON,
) -> None:
    """Send the brightness frame (the scale varies between models)."""
    _send(mac, ble.BRIGHTNESS, bytes([level]), host, address_type, dry_run, json_out)
