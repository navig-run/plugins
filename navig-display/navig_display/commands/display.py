"""``navig display`` — the CLI half of the monitor-brightness capability."""

from __future__ import annotations

import typer

from navig import console_helper as ch

from navig_display import control, ddc

display_app = typer.Typer(
    name="display",
    help="Monitor brightness — read, set, dim, brighten and restore physical backlights.",
    no_args_is_help=False,
    rich_markup_mode="rich",
)


# ── Shared rendering ─────────────────────────────────────────────────────────


def _payload(outcome: control.Outcome) -> dict[str, object]:
    return {
        "action": outcome.action,
        "headline": control.headline(outcome),
        "monitors": [
            {
                "index": row.monitor.index,
                "device": row.monitor.device,
                "label": row.monitor.label,
                "hardware_id": row.monitor.hardware_id,
                "serial": row.monitor.serial,
                "percent": row.percent,
                "error": row.error,
            }
            for row in outcome.rows
        ],
    }


def _render(outcome: control.Outcome, *, json_out: bool = False) -> None:
    if json_out:
        ch.emit_json(_payload(outcome))
        return

    table = ch.create_table(
        "Displays" if outcome.action == "status" else control.headline(outcome),
        [
            {"name": "#", "style": "dim", "justify": "right"},
            {"name": "Monitor", "style": "bold"},
            {"name": "Output", "style": "dim"},
            {"name": "Size", "style": "dim"},
            {"name": "Brightness", "justify": "right"},
            {"name": "State"},
        ],
    )
    for row in outcome.rows:
        monitor = row.monitor
        if row.error is not None:
            brightness, state = "—", f"[red]✗ {row.error}[/red]"
        elif row.percent is None:
            brightness, state = "—", "[dim]no DDC/CI[/dim]"
        else:
            brightness = f"[bold]{row.percent}%[/bold]"
            state = "[green]● DDC/CI[/green]"
        table.add_row(
            str(monitor.index),
            monitor.label,
            monitor.device.replace("\\\\?", "\\"),
            f"{monitor.width}x{monitor.height}",
            brightness,
            state,
        )
    ch.console.print(table)
    if outcome.action != "status":
        ch.success(control.headline(outcome)) if not outcome.failed else ch.warning(
            control.headline(outcome)
        )
    if outcome.note:
        ch.dim(outcome.note)
    if outcome.action == "status":
        ch.dim("Darker: navig display dim · exact: navig display set 30 · undo: navig display restore")


def _fail(exc: ddc.DisplayError) -> None:
    if not ddc.platform_supported():
        ch.error("Display control is Windows-only in this build", str(exc))
    else:
        ch.error("Display control failed", str(exc))
    raise typer.Exit(1)


def _require_monitors() -> None:
    """No monitor answered: say which side of the problem it is, and exit non-zero."""
    try:
        monitors = ddc.read_monitors()
    except ddc.DisplayError as exc:
        _fail(exc)
        return
    if not monitors:
        ch.error(
            "No DDC/CI monitor found",
            "A monitor answers DDC/CI when its on-screen menu enables it; KVMs and some "
            "docks/adapters break the channel.",
        )
        raise typer.Exit(1)


# ── Commands ─────────────────────────────────────────────────────────────────


@display_app.callback(invoke_without_command=True)
def display_default(ctx: typer.Context) -> None:
    """Show every monitor and its current brightness."""
    if ctx.invoked_subcommand is not None:
        return
    try:
        outcome = control.status()
    except ddc.DisplayError as exc:
        _fail(exc)
        return
    if not outcome.rows:
        _require_monitors()
    _render(outcome)


@display_app.command("list")
def display_list(
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output"),
) -> None:
    """List connected monitors and their brightness."""
    try:
        outcome = control.status()
    except ddc.DisplayError as exc:
        _fail(exc)
        return
    if not outcome.rows:
        _require_monitors()
    _render(outcome, json_out=json_out)


@display_app.command("set")
def display_set(
    level: int = typer.Argument(..., help="Brightness 0-100"),
    monitor: list[str] | None = typer.Option(
        None, "--monitor", "-m", help="Monitor selector (repeatable); default all"
    ),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output"),
) -> None:
    """Set every selected monitor to an exact brightness."""
    if not 0 <= level <= 100:
        ch.error("Brightness must be between 0 and 100", f"Got {level}")
        raise typer.Exit(1)
    try:
        outcome = control.set_level(level, monitor or [])
    except ddc.DisplayError as exc:
        _fail(exc)
        return
    _render(outcome, json_out=json_out)


@display_app.command("dim")
def display_dim(
    level: int | None = typer.Argument(None, help="Target 0-100; omit to step down"),
    by: int | None = typer.Option(None, "--by", help="Step down by this many points"),
    monitor: list[str] | None = typer.Option(
        None, "--monitor", "-m", help="Monitor selector (repeatable); default all"
    ),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output"),
) -> None:
    """Make monitors darker — an exact level, a step, or the default 20-point step."""
    try:
        if level is not None and not 0 <= level <= 100:
            ch.error("Brightness must be between 0 and 100", f"Got {level}")
            raise typer.Exit(1)
        outcome = (
            control.set_level(level, monitor or [])
            if level is not None
            else control.step(-abs(by if by is not None else 20), monitor or [])
        )
    except ddc.DisplayError as exc:
        _fail(exc)
        return
    _render(outcome, json_out=json_out)


@display_app.command("bright")
def display_bright(
    level: int | None = typer.Argument(None, help="Target 0-100; omit to step up"),
    by: int | None = typer.Option(None, "--by", help="Step up by this many points"),
    monitor: list[str] | None = typer.Option(
        None, "--monitor", "-m", help="Monitor selector (repeatable); default all"
    ),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output"),
) -> None:
    """Make monitors brighter — an exact level, a step, or the default 20-point step."""
    try:
        if level is not None and not 0 <= level <= 100:
            ch.error("Brightness must be between 0 and 100", f"Got {level}")
            raise typer.Exit(1)
        outcome = (
            control.set_level(level, monitor or [])
            if level is not None
            else control.step(abs(by if by is not None else 20), monitor or [])
        )
    except ddc.DisplayError as exc:
        _fail(exc)
        return
    _render(outcome, json_out=json_out)


@display_app.command("restore")
def display_restore(
    monitor: list[str] | None = typer.Option(
        None, "--monitor", "-m", help="Monitor selector (repeatable); default all"
    ),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output"),
) -> None:
    """Put back the brightness saved before the first change."""
    try:
        outcome = control.restore(monitor or [])
    except ddc.DisplayError as exc:
        _fail(exc)
        return
    _render(outcome, json_out=json_out)
    if outcome.note:
        raise typer.Exit(1)
