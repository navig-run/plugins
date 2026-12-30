"""`navig home find` — recognise home devices, add the ones that need nothing."""

from __future__ import annotations

from dataclasses import asdict

import typer
from navig_sdk import console as ch

from navig_home import discovery, finder
from navig_home.commands._common import esc, fail, json_out as _emit_json
from navig_home.errors import HomeError

_STATE = {
    finder.READY: "[green]● ready[/green]",
    finder.NEEDS_YOU: "[yellow]○ needs you[/yellow]",
    finder.NO_CONNECTOR: "[dim]○ no connector[/dim]",
    finder.UNKNOWN: "[dim]? unknown[/dim]",
}


def _switch(on: bool) -> None:
    try:
        finder.switch(on)
    except HomeError as exc:
        fail(exc)
    if on:
        ch.success(f"looking for new devices every {finder.interval() / 60:.0f} minutes, "
                   "while the NAVIG daemon runs here")
    else:
        ch.success("no longer looking for devices in the background")


def find_cmd(
    auto: bool = typer.Option(None, "--auto/--no-auto",
                              help="Keep looking in the background, or stop."),
    every: bool = typer.Option(False, "--all", help="Also list what was not recognised."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Find home devices on every network this machine is on, and add the ready ones."""
    if auto is not None:
        _switch(auto)
        return
    try:
        rows = finder.run()
    except HomeError as exc:
        fail(exc)
    if json_out:
        _emit_json({"ok": True, "networks": discovery.local_subnets(), "auto": finder.enabled(),
                    "devices": [asdict(row) for row in rows]})
        return
    known = [row for row in rows if row.state != finder.UNKNOWN]
    shown = rows if every else known
    if shown:
        from rich.table import Table

        table = Table(box=None, show_header=True, padding=(0, 2))
        for column in ("Device", "What", "Address", "State", "Next step"):
            table.add_column(column, no_wrap=column != "Next step")
        for row in shown:
            table.add_row(esc(row.title()[:32]), esc(row.label or row.vendor[:28] or "—"),
                          esc(row.ip), _STATE[row.state], esc(row.needs or "—"))
        ch.console.print(table)
    others = len(rows) - len(known)
    ch.dim(f"{len(known)} home device(s), {others} other(s) on "
           f"{', '.join(discovery.local_subnets()) or 'no network'}")
    if not every and others:
        ch.dim("show the others: navig home find --all")
    if not finder.enabled():
        ch.dim("keep looking in the background: navig home find --auto")
