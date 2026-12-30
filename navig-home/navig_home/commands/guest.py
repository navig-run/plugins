"""`navig home wifi guest` — your guest network, from a Linux host of yours."""

from __future__ import annotations

import typer
from navig_sdk import console as ch

from navig_home import guest
from navig_home.commands._common import esc, fail, json_out as _emit_json
from navig_home.errors import HomeError

guest_app = typer.Typer(
    name="guest",
    help="Attach a Linux host of yours to your guest network and list what is on it.",
    no_args_is_help=True,
    add_completion=False,
)

_HOST = typer.Option("", "--host", help="ssh host, or `local` for this machine (home.guest.host).")
_VIF = typer.Option("", "--vif", help=f"Interface to create (default {guest.DEFAULT_VIF}).")
_ADDRESS = typer.Option("", "--address",
                        help="Static address/prefix on the guest LAN (home.guest.address).")


def _run(mode: str, **options: str) -> tuple[guest.Target, str]:
    try:
        where = guest.target(mode, **options)
        return where, guest.run(mode, where)
    except HomeError as exc:
        fail(exc)


@guest_app.command("up")
def up_cmd(
    host: str = _HOST,
    ssid: str = typer.Option("", "--ssid", help="Guest SSID (home.guest.ssid)."),
    psk_file: str = typer.Option("", "--psk-file",
                                 help="Key file on that host (home.guest.psk_file)."),
    address: str = _ADDRESS,
    vif: str = _VIF,
    persist: bool = typer.Option(False, "--persist",
                                 help="Also at every boot, and re-join when the Wi-Fi drops."),
) -> None:
    """Attach the interface, firewalled; the host's default route is not changed."""
    where, _ = _run("install" if persist else "up", host=host, ssid=ssid, psk_file=psk_file, address=address, vif=vif)
    ch.success(f"{esc(where.host)} is attached to {esc(where.ssid)} as {where.vif}"
               + (", also after a reboot" if persist else ""))
    ch.dim("next: navig home wifi guest devices  ·  detach: navig home wifi guest down")


@guest_app.command("down")
def down_cmd(host: str = _HOST, vif: str = _VIF) -> None:
    """Remove the guest interface, its firewall rules and its boot service from the host."""
    where, _ = _run("down", host=host, vif=vif)
    ch.success(f"{where.vif} removed from {esc(where.host)}")


@guest_app.command("status")
def status_cmd(host: str = _HOST, vif: str = _VIF,
               json_out: bool = typer.Option(False, "--json")) -> None:
    """Is the guest interface attached, firewalled and kept across reboots?"""
    where, output = _run("status", host=host, vif=vif)
    lines = output.strip().splitlines()
    attached = bool(lines) and lines[0] == "attached"
    if json_out:
        _emit_json({"ok": True, "attached": attached, "detail": lines[1:]})
        return
    ch.info(f"{where.vif}: {'attached' if attached else 'detached'}")
    for line in lines[1:]:
        ch.dim(esc(line))


@guest_app.command("devices")
def devices_cmd(host: str = _HOST, address: str = _ADDRESS, vif: str = _VIF,
                json_out: bool = typer.Option(False, "--json")) -> None:
    """Ping-sweep the attached guest subnet: address, MAC, vendor, name."""
    where, output = _run("devices", host=host, address=address, vif=vif)
    rows = guest.parse_devices(output)
    if json_out:
        _emit_json({"ok": True, "subnet": where.subnet, "devices": rows})
        return
    if not rows:
        ch.warning("no device answered")
        return
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    for column in ("IP", "MAC", "Vendor", "Name"):
        table.add_column(column, no_wrap=column != "Name")
    for row in rows:
        table.add_row(*[esc(row[key] or "—") for key in ("ip", "mac", "vendor", "name")])
    ch.console.print(table)
    ch.dim(f"{len(rows)} device(s) on {where.subnet}")
