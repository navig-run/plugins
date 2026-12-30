"""``navig devhost preview`` — build one pinned commit aside, serve it, roll it back."""

from __future__ import annotations

import json as _json

import typer
from rich.console import Console
from rich.table import Table

from navig_devhost.commands.server import _apps, _error, _log
from navig_devhost.engine import previews
from navig_devhost.engine.apps import AppsError

console = Console()
preview_app = typer.Typer(
    name="preview",
    help="Pinned-commit preview builds with instant rollback (Linux, systemd user units).",
    no_args_is_help=True,
)


def _guard(call) -> None:
    try:
        call()
    except AppsError as exc:
        _error(str(exc))
        raise typer.Exit(2) from None
    except previews.PreviewError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from None


@preview_app.command()
def deploy(
    name: str = typer.Argument(..., help="App name from apps.json."),
    rev: str = typer.Option("main", "--rev", help="Commit, branch or tag to build."),
    allow_dirty: bool = typer.Option(False, "--allow-dirty", help="Build although the checkout has changes."),
    timeout: int = typer.Option(900, "--timeout", help="Seconds for install and for the build."),
    wait: int = typer.Option(120, "--wait", help="Seconds to wait for the build to answer."),
) -> None:
    """Build a commit and switch the preview to it; a build that does not answer is switched back."""
    apps = _apps()
    _guard(lambda: previews.deploy(apps, name, rev, allow_dirty=allow_dirty, timeout=timeout, wait=wait, log=_log))


@preview_app.command()
def rollback(name: str = typer.Argument(..., help="App name.")) -> None:
    """Serve the good build deployed before the live one."""
    apps = _apps()
    _guard(lambda: previews.rollback(apps, name, log=_log))


@preview_app.command("history")
def history_cmd(
    name: str = typer.Argument(..., help="App name."),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON."),
) -> None:
    """Deploys of one app, newest first."""
    apps = _apps(json_out)
    rows = list(reversed(previews.history(name)[-20:]))
    live = previews.current_build(apps, name)
    for row in rows:
        row["live"] = bool(row.get("ok") and live and row.get("short") == live.name)
    if json_out:
        typer.echo(_json.dumps(rows))
        return
    if not rows:
        typer.echo(f"no deploys recorded for {name}")
        raise typer.Exit(1)
    table = Table(box=None, padding=(0, 2))
    for col in ("When", "Commit", "Result", "Live", "Subject"):
        table.add_column(col)
    marked = False
    for row in rows:
        is_live, marked = row["live"] and not marked, marked or row["live"]
        result = ("rollback" if row.get("rollback") else "ok") if row.get("ok") else row.get("reason", "failed")
        table.add_row(row["at"], row["short"], result, "yes" if is_live else "", row.get("subject", ""))
    console.print(table)


@preview_app.command("status")
def status_cmd(json_out: bool = typer.Option(False, "--json", help="Emit JSON.")) -> None:
    """The live build of each app and whether it answers."""
    rows = previews.status(_apps(json_out))
    if json_out:
        typer.echo(_json.dumps(rows))
        return
    table = Table(box=None, padding=(0, 2))
    for col in ("App", "Build", "Port", "Server"):
        table.add_column(col)
    for r in rows:
        table.add_row(r["app"], r["build"] or "-", str(r["port"]), "up" if r["serving"] else "down")
    console.print(table)
