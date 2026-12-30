"""``navig glass`` — discover, open and inspect NAVIG Glass from the terminal.

Three verbs, no config: status reports what discovery actually verified,
where shows the search, open runs the same executable a double-click would.
Anything a script might parse offers ``--json``.
"""

from __future__ import annotations

import json
from typing import Any

import typer

glass_app = typer.Typer(
    name="glass",
    help="NAVIG Glass: discover the standalone viewer and open files through it.",
    no_args_is_help=True,
)

_INSTALL_HINT = "install: https://github.com/navig-run/glass/releases (or set NAVIG_GLASS_EXE)"


def _print_json(data: Any) -> None:
    typer.echo(json.dumps(data, indent=2, default=str))


def _install_payload(install) -> dict[str, Any]:
    return {
        "installed": True,
        "exe": str(install.exe),
        "contract_read": install.contract is not None,
        "note": install.note,
        "version": install.contract.version if install.contract else None,
        "protocol": install.contract.protocol if install.contract else None,
        "kinds": list(install.contract.kinds) if install.contract else [],
    }


@glass_app.command("status")
def status_cmd(json_out: bool = typer.Option(False, "--json", help="Output as JSON.")):
    """What discovery actually verified: path, contract version, capabilities."""
    from navig.console_helper import console

    from navig_glass.discover import find_install

    install = find_install()
    if json_out:
        if install is None:
            _print_json({"installed": False, "searched": [str(p) for p in _candidates()]})
            raise typer.Exit(1)  # scripts must see the miss in the exit code too
        _print_json(_install_payload(install))
        return
    if install is None:
        console.print("[red]✗ Glass not installed[/red] — searched:")
        for path in _candidates():
            console.print(f"  [dim]{path}[/dim]")
        console.print(f"[dim]{_INSTALL_HINT}[/dim]")
        raise typer.Exit(1)
    rows = [["[green]● installed[/green]", str(install.exe)]]
    if install.contract:
        rows.append(
            [
                "[green]● contract[/green]",
                f"v{install.contract.version} · protocol {install.contract.protocol} · "
                f"{', '.join(install.contract.kinds)}",
            ]
        )
    elif install.note:
        rows.append(["[yellow]○ contract[/yellow]", install.note])
    from navig.console_helper import Table, console as c

    table = Table(box=None, show_header=False, padding=(0, 2))
    for a, b in rows:
        table.add_row(a, b)
    c.print(table)
    console.print("[dim]next: navig glass open <file>[/dim]")


@glass_app.command("where")
def where_cmd(json_out: bool = typer.Option(False, "--json", help="Output as JSON.")):
    """Print the resolved executable, or every location that was searched."""
    from navig_glass.discover import find_install

    install = find_install(probe=False)
    if json_out:
        _print_json(
            {"exe": str(install.exe) if install else None, "searched": [str(p) for p in _candidates()]}
        )
        return
    if install is None:
        for path in _candidates():
            typer.echo(str(path))
        raise typer.Exit(1)
    typer.echo(str(install.exe))


@glass_app.command("open")
def open_cmd(
    path: str = typer.Argument(..., help="File to view in Glass."),
    json_out: bool = typer.Option(False, "--json", help="Output as JSON."),
):
    """Open a file in NAVIG Glass — the same binary, whether NAVIG is here or not."""
    from navig.console_helper import console

    from navig.platform.paths import resolve_user_path

    from navig_glass.discover import find_install, spawn_viewer

    try:
        target = resolve_user_path(path)
    except Exception as exc:  # noqa: BLE001 — bad paths are user error, not crashes
        console.print(f"[red]✗ cannot resolve path[/red] {path}: {exc}")
        raise typer.Exit(1) from exc
    if not target.is_file():
        console.print(f"[red]✗ not a file[/red] {target}")
        raise typer.Exit(1)
    install = find_install()
    if install is None:
        if json_out:
            _print_json({"ok": False, "error": "glass_not_installed", "path": str(target)})
        else:
            console.print(f"[red]✗ Glass not installed[/red] — {_INSTALL_HINT}")
        raise typer.Exit(1)
    try:
        spawn_viewer(install.exe, target)
    except Exception as exc:  # noqa: BLE001
        if json_out:
            _print_json({"ok": False, "error": str(exc), "exe": str(install.exe)})
        else:
            console.print(f"[red]✗ failed to launch[/red] {install.exe}: {exc}")
        raise typer.Exit(1) from exc
    if json_out:
        _print_json({"ok": True, "exe": str(install.exe), "path": str(target)})
        return
    console.print(f"[green]● opened[/green] {target.name} in [bold]Glass[/bold] [dim]({install.exe})[/dim]")


def _candidates() -> list:
    from navig_glass.discover import candidates

    return candidates()
