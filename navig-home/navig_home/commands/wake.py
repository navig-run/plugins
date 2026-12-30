"""`navig home wake` — the morning timeline: plan it, run it, test it, schedule it.

Config: ``~/.navig/home/wake.yaml``. The run is the owner's actual goal: the Somneo and/or
the lamps ramp up over the configured minutes, then the house says good morning, then the
optional brief runs.
"""

from __future__ import annotations

import typer
from navig_sdk import console as ch

from navig_home import inventory, wake
from navig_home.commands._common import esc, fail, json_out as _emit_json
from navig_home.errors import HomeError

wake_app = typer.Typer(
    name="wake",
    help="Morning wake-up: Somneo sunrise, lamp ramp, spoken greeting, optional brief.",
    no_args_is_help=True,
    add_completion=False,
)

_JSON = typer.Option(False, "--json")


def _config(at: str) -> wake.WakeConfig:
    try:
        config = wake.load()
        if at.strip():
            hour, minute = wake.parse_time(at)
            config.times = [f"{hour:02d}:{minute:02d}"]
    except HomeError as exc:
        fail(exc)
    return config


def _devices() -> list[inventory.Device]:
    try:
        return inventory.load()
    except HomeError as exc:
        fail(exc)


@wake_app.command("plan")
def plan_cmd(
    at: str = typer.Option("", "--at", help="Plan for this HH:MM instead of the config's first time."),
    json_out: bool = _JSON,
) -> None:
    """Show the full timeline with absolute clock times."""
    config = _config(at)
    timeline = wake.plan(config)
    payload = {"ok": True, **timeline.as_dict()}
    if json_out:
        _emit_json(payload)
        return
    from rich.table import Table

    ch.success(f"{config.name} — {', '.join(config.times)} · "
               f"{', '.join(config.weekdays)} · ramp {config.ramp_minutes} min")
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("At", no_wrap=True)
    table.add_column("Offset", no_wrap=True)
    table.add_column("Action", no_wrap=True)
    table.add_column("Target")
    table.add_column("Detail")
    for step in timeline.steps:
        table.add_row(esc(step.at), esc(wake.format_offset(step.offset_seconds)),
                      esc(step.action), esc(step.target), esc(step.detail))
    ch.console.print(table)
    ch.dim(f"first lamp step → {esc(config.brightness)}% · "
           f"somneo: {esc(config.somneo or 'none')} · brief: {esc(config.brief or 'off')}")
    ch.dim("next: navig home wake test  (2-second demo)  ·  navig home wake run")


@wake_app.command("run")
def run_cmd(
    dry_run: bool = typer.Option(False, "--dry-run",
                                 help="Show every action without touching a device."),
    json_out: bool = _JSON,
) -> None:
    """Run the whole wake-up now."""
    config = _config("")
    devices = _devices()
    try:
        result = wake.run(config, devices, dry_run=dry_run)
    except HomeError as exc:
        fail(exc)
    if json_out:
        _emit_json(result.as_dict())
        return
    _print_result(result)
    if not result.ok:
        raise typer.Exit(1)


@wake_app.command("test")
def test_cmd(json_out: bool = _JSON) -> None:
    """A 2-second demo: lamps to 10% then 100%, then the greeting."""
    config = _config("")
    devices = _devices()
    try:
        result = wake.test(config, devices)
    except HomeError as exc:
        fail(exc)
    if json_out:
        _emit_json(result.as_dict())
        return
    _print_result(result, quiet_details=True)
    if not result.ok:
        raise typer.Exit(1)
    ch.dim("sounds right? next: navig home wake plan  ·  navig home wake schedule")


@wake_app.command("schedule")
def schedule_cmd(json_out: bool = _JSON) -> None:
    """Print the exact command that schedules the wake-up."""
    config = _config("")
    payload = {"ok": True, "name": config.name, **wake.schedule_commands(config)}
    if json_out:
        _emit_json(payload)
        return
    ch.success(f"{config.name} — schedule for {', '.join(config.times)} "
               f"on {', '.join(config.weekdays)}")
    ch.console.print("  [bold]Windows Task Scheduler[/bold]")
    ch.console.print(f"    {esc(payload['schtasks'])}")
    ch.console.print("  [bold]navig cron[/bold] (needs the gateway running)")
    ch.console.print(f"    {esc(payload['navig_cron'])}")
    ch.console.print("  [bold]cron line[/bold] (WSL / Linux)")
    ch.console.print(f"    {esc(payload['cron_line'])}")
    ch.dim(esc(payload["note"]))


def _print_result(result: wake.WakeResult, *, quiet_details: bool = False) -> None:
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("#", no_wrap=True)
    table.add_column("Action", no_wrap=True)
    table.add_column("Target")
    table.add_column("Status", no_wrap=True)
    table.add_column("Detail")
    for step in result.steps:
        status = "[green]✓[/green]" if step.ok else "[red]✗[/red]"
        if step.skipped:
            status = "[dim]skip[/dim]"
        detail = step.detail if step.ok else (step.error or "failed")
        if quiet_details and step.skipped:
            detail = "skipped"
        table.add_row(str(step.index), esc(step.action), esc(step.target), status,
                      esc(detail))
    ch.console.print(table)
    label = "dry run — " if result.dry_run else ""
    if result.ok:
        suffix = f" · {result.skipped} skipped" if result.skipped else ""
        ch.success(f"{label}{result.name} woke up: {len(result.steps)} step(s){suffix}")
    else:
        ch.error(f"{label}{result.name}: {result.failures} step(s) failed")
        for step in result.steps:
            if not step.ok and step.hint:
                ch.dim(esc(step.hint))
