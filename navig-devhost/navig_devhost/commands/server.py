"""``navig devhost server`` — dev servers as time-boxed systemd user units."""

from __future__ import annotations

import json as _json

import typer
from rich.console import Console
from rich.table import Table

from navig_devhost.engine import apps as apps_file
from navig_devhost.engine import servers, units

console = Console()
server_app = typer.Typer(
    name="server",
    help="Start, stop and time-box dev servers on a Linux box (systemd user units).",
    no_args_is_help=True,
)


def _apps(json_out: bool = False) -> apps_file.Apps:
    try:
        return apps_file.load()
    except apps_file.AppsError as exc:
        _error(str(exc), json_out)
        raise typer.Exit(2) from None


def _error(message: str, json_out: bool = False) -> None:
    if json_out:
        typer.echo(_json.dumps({"ok": False, "error": message}))
    else:
        console.print(f"[red]✗[/red] {message}", markup=True, highlight=False)


def _require_systemd(json_out: bool = False) -> None:
    """Without systemd every unit reads as stopped: say so instead of reporting that."""
    if not units.available():
        _error("systemd user units are not reachable here: run this on the Linux box", json_out)
        raise typer.Exit(1)


def _log(message: str) -> None:
    typer.echo(message)


def _guard(call) -> None:
    """Run an engine call that returns an exit code."""
    try:
        code = call()
    except apps_file.AppsError as exc:
        _error(str(exc))
        raise typer.Exit(2) from None
    if code:
        raise typer.Exit(code)


@server_app.command("status")
def status_cmd(json_out: bool = typer.Option(False, "--json", help="Emit JSON.")) -> None:
    """What runs, on which port, using how much memory, for how much longer."""
    apps = _apps(json_out)
    _require_systemd(json_out)
    rows = servers.status(apps)
    free = units.mem_available_mb()
    if json_out:
        typer.echo(_json.dumps({"mem_available_mb": free, "apps": rows}))
        return
    table = Table(box=None, padding=(0, 2))
    for col in ("App", "State", "Port", "RAM", "TTL", "URL"):
        table.add_column(col)
    for r in rows:
        table.add_row(r["app"], r["mode"], str(r["port"]),
                      f"{r['mem_mb']}M" if r["mem_mb"] else "-",
                      f"{r['ttl_left_min']}m" if r["ttl_left_min"] is not None else "-", r["url"])
    console.print(table)


@server_app.command()
def up(
    name: str = typer.Argument(..., help="App name from apps.json."),
    ttl: int = typer.Option(None, "--ttl", help="Minutes before `reap` stops it."),
    only: bool = typer.Option(False, "--only", help="Stop the other apps first."),
    force: bool = typer.Option(False, "--force", help="Skip the RAM / capacity guard."),
) -> None:
    """Start a dev server and wait until it listens."""
    apps = _apps()
    _guard(lambda: servers.up(apps, name, ttl=ttl, only=only, force=force, log=_log))


@server_app.command()
def down(
    name: str = typer.Argument(..., help="App name, or 'all'."),
    keep_preview: bool = typer.Option(False, "--keep-preview", help="Stop the dev server only."),
) -> None:
    """Stop an app's units."""
    apps = _apps()
    _require_systemd()
    names = list(apps.apps) if name == "all" else [name]
    _guard(lambda: max((servers.down(apps, n, keep_preview=keep_preview, log=_log) for n in names), default=0))


@server_app.command()
def reap() -> None:
    """Stop servers past their time box (run it from a timer)."""
    apps = _apps()
    _require_systemd()
    _guard(lambda: servers.reap(apps, log=_log))


@server_app.command()
def logs(
    name: str = typer.Argument(..., help="App name."),
    lines: int = typer.Option(40, "--lines", "-n"),
) -> None:
    """The running unit's journal."""
    apps = _apps()
    try:
        app = apps.get(name)
    except apps_file.AppsError as exc:
        _error(str(exc))
        raise typer.Exit(2) from None
    unit = app.unit
    if not units.active(unit) and app.preview and units.active(app.preview.unit):
        unit = app.preview.unit
    typer.echo(units.journal(unit, lines))


@server_app.command()
def doctor(json_out: bool = typer.Option(False, "--json", help="Emit JSON.")) -> None:
    """Check systemd, units, listeners, time boxes and memory."""
    checks = servers.doctor(_apps(json_out))
    if json_out:
        typer.echo(_json.dumps([{"level": a, "check": b, "detail": c} for a, b, c in checks]))
    else:
        marks = {"ok": "[green]✓[/green]", "warn": "[yellow]![/yellow]", "fail": "[red]✗[/red]"}
        table = Table(box=None, padding=(0, 2), show_header=False)
        for level, what, detail in checks:
            table.add_row(marks[level], what, detail)
        console.print(table)
    if any(c[0] == "fail" for c in checks):
        raise typer.Exit(1)
