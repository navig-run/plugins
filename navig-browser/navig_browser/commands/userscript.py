"""``navig cdp userscript`` — Tampermonkey's scripts in a browser whose debug port you name."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import typer
from navig_sdk import console as ch

from navig_browser import userscripts
from navig_browser._compat import resolve_user_path

userscript_app = typer.Typer(
    name="userscript",
    help="Tampermonkey userscripts in a running browser: list, install, export, enable, disable.",
    no_args_is_help=True,
)

PortOpt = typer.Option(..., "--port", "-p", help="Debug port of the browser to act on (never guessed).")
ExtOpt = typer.Option(None, "--extension-id", help="Tampermonkey's id, if not one of the store ids.")
JsonOpt = typer.Option(False, "--json", help="Emit JSON.")


def _do(call, json_out: bool):
    try:
        return call()
    except (userscripts.UserscriptError, OSError, asyncio.TimeoutError) as exc:
        message = str(exc) or "the browser did not answer in time"
        if json_out:
            typer.echo(json.dumps({"ok": False, "error": message}))
        else:
            ch.error(message)
        raise typer.Exit(1) from None


@userscript_app.command("list")
def list_cmd(port: int = PortOpt, extension_id: str = ExtOpt, json_out: bool = JsonOpt):
    """Installed scripts: on or off, version, name."""
    scripts = _do(lambda: asyncio.run(userscripts.list_scripts(port, extension_id)), json_out)
    rows = [{k: s[k] for k in ("uuid", "name", "version", "enabled")} for s in scripts]
    if json_out:
        typer.echo(json.dumps({"ok": True, "scripts": rows}, ensure_ascii=False))
        return
    if not rows:
        typer.echo("no userscripts installed")
        return
    from rich.table import Table

    table = Table(box=None, padding=(0, 2))
    for col in ("On", "Version", "Id", "Name"):
        table.add_column(col, no_wrap=col != "Name")
    for r in rows:
        table.add_row("[green]on[/green]" if r["enabled"] else "[dim]off[/dim]", r["version"], r["uuid"][:8], r["name"])
    ch.console.print(table)


@userscript_app.command("export")
def export_cmd(
    out: Path = typer.Argument(..., help="Folder for the .user.js files."),
    selector: str = typer.Argument(None, help="One script (name or uuid); omitted = all."),
    port: int = PortOpt,
    force: bool = typer.Option(False, "--force", help="Overwrite files that differ."),
    extension_id: str = ExtOpt,
    json_out: bool = JsonOpt,
):
    """Save scripts' code to files."""
    target = resolve_user_path(out.expanduser())

    def work():
        scripts = asyncio.run(userscripts.list_scripts(port, extension_id))
        if selector:
            scripts = [userscripts.find(scripts, selector)]
        return userscripts.export(scripts, target, force=force)

    rows = _do(work, json_out)
    if json_out:
        typer.echo(json.dumps({"ok": True, "folder": str(target), "scripts": rows}, ensure_ascii=False))
    else:
        ch.success(f"{len(rows)} script(s) written to {target}")


@userscript_app.command("install")
def install_cmd(
    file: Path = typer.Argument(..., help="A .user.js file."),
    port: int = PortOpt,
    wait: float = typer.Option(120.0, "--wait", help="Seconds to wait for your confirmation in the browser."),
    extension_id: str = ExtOpt,
    json_out: bool = JsonOpt,
):
    """Open Tampermonkey's install page for a file; you press Install there."""
    path = resolve_user_path(file.expanduser())
    if not json_out:
        ch.dim("Tampermonkey opens its confirmation page in the browser: press Install (or Update) there.")
    result = _do(lambda: asyncio.run(userscripts.install(port, path, extension_id, wait=wait)), json_out)
    if json_out:
        typer.echo(json.dumps({"ok": True} | result, ensure_ascii=False))
    else:
        verb = "installed" if result["changed"] else "already installed"
        ch.success(f"{result['name']} {result['version']} {verb}".replace("  ", " "))


def _toggle(selector: str, enabled: bool, port: int, extension_id: str | None, json_out: bool) -> None:
    result = _do(lambda: asyncio.run(userscripts.set_enabled(port, selector, enabled, extension_id)), json_out)
    if json_out:
        typer.echo(json.dumps({"ok": True} | result, ensure_ascii=False))
    else:
        state = "on" if enabled else "off"
        ch.success(f"{result['name']} is {state}" + ("" if result["changed"] else " (already was)"))


@userscript_app.command()
def enable(selector: str = typer.Argument(..., help="Script name or uuid."), port: int = PortOpt,
           extension_id: str = ExtOpt, json_out: bool = JsonOpt):
    """Switch a script on."""
    _toggle(selector, True, port, extension_id, json_out)


@userscript_app.command()
def disable(selector: str = typer.Argument(..., help="Script name or uuid."), port: int = PortOpt,
            extension_id: str = ExtOpt, json_out: bool = JsonOpt):
    """Switch a script off (its code and data stay)."""
    _toggle(selector, False, port, extension_id, json_out)
