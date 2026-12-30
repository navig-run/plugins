"""``navig disk`` — plain-language drive health: disks, volumes, free space, SMART.

House style: a Rich table per view, one wrappable free-text column, semantic colour,
``--json`` for scripts/agents. The health views are read-only — no format, no wipe,
no partition changes. File operations live in :mod:`navig_disk.commands.files`.
"""
from __future__ import annotations

import json as _json
from typing import Annotated, Optional

import typer
from rich.console import Console
from rich.table import Table

from navig_disk.engine import DiskError, collect, fmt_bytes

disk_app = typer.Typer(
    name="disk",
    help="Plain-language drive health: disks, volumes, free space and SMART.",
    no_args_is_help=False,
    invoke_without_command=True,
)

_console = Console()

_VERDICT_STYLE = {"healthy": "green", "watch": "dim", "warning": "yellow", "critical": "red"}
_VERDICT_GLYPH = {"healthy": "● healthy", "watch": "○ watch", "warning": "! warning", "critical": "✗ critical"}


def _fail(message: str) -> None:
    _console.print(f"[red]✗[/red] {message}")
    raise typer.Exit(1)


def _print_json(payload) -> None:
    _console.print_json(_json.dumps(payload))


def _badge(level: str) -> str:
    style = _VERDICT_STYLE.get(level, "dim")
    return f"[{style}]{_VERDICT_GLYPH.get(level, level)}[/{style}]"


def _disk_table(disks: list[dict]) -> Table:
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Disk", style="cyan", no_wrap=True, max_width=30, overflow="ellipsis")
    table.add_column("Size", no_wrap=True)
    table.add_column("Media", no_wrap=True)
    table.add_column("Bus", no_wrap=True)
    table.add_column("Health", no_wrap=True)
    table.add_column("Temp", no_wrap=True)
    table.add_column("Wear", no_wrap=True)
    table.add_column("Verdict", no_wrap=True)
    for disk in disks:
        smart = disk.get("smart") or {}
        nvme = smart.get("nvme") or {}
        temperature = smart.get("temperature")
        temp_txt = f"{temperature}°C" if temperature is not None else "—"
        if temperature is not None and temperature >= 70:
            temp_txt = f"[red]{temp_txt}[/red]"
        elif temperature is not None and temperature >= 55:
            temp_txt = f"[yellow]{temp_txt}[/yellow]"
        wear = nvme.get("percentage_used")
        wear_txt = f"{wear}%" if wear is not None else "—"
        if wear is not None and wear >= 90:
            wear_txt = f"[red]{wear_txt}[/red]"
        elif wear is not None and wear >= 80:
            wear_txt = f"[yellow]{wear_txt}[/yellow]"
        health = disk.get("health") or "—"
        health_style = "green" if health.lower() == "healthy" else "red"
        table.add_row(
            disk.get("name") or "?",
            fmt_bytes(disk.get("size", 0)),
            disk.get("media") or "—",
            disk.get("bus") or "—",
            f"[{health_style}]{health}[/{health_style}]",
            temp_txt, wear_txt,
            _badge((disk.get("verdict") or {}).get("level", "watch")),
        )
    return table


def _volume_table(volumes: list[dict]) -> Table:
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Drive", style="cyan", no_wrap=True)
    table.add_column("Label", no_wrap=True, max_width=20, overflow="ellipsis")
    table.add_column("FS", no_wrap=True)
    table.add_column("Size", no_wrap=True)
    table.add_column("Free", no_wrap=True)
    table.add_column("Used", no_wrap=True)
    table.add_column("Health", no_wrap=True)
    for volume in sorted(volumes, key=lambda item: item.get("used_pct", 0), reverse=True):
        used = float(volume.get("used_pct", 0))
        used_txt = f"{used:.0f}%"
        if used >= 90:
            used_txt = f"[red]{used_txt}[/red]"
        elif used >= 80:
            used_txt = f"[yellow]{used_txt}[/yellow]"
        health = volume.get("health") or "—"
        health_style = "green" if health.lower() in ("healthy", "") else "red"
        table.add_row(
            f'{volume.get("letter") or "?"}:',
            volume.get("label") or "—",
            volume.get("fs") or "—",
            fmt_bytes(volume.get("size", 0)),
            fmt_bytes(volume.get("free", 0)),
            used_txt,
            f"[{health_style}]{health}[/{health_style}]",
        )
    return table


def _summary(data: dict) -> None:
    disks = data.get("disks") or []
    volumes = data.get("volumes") or []
    worst = "healthy"
    order = {"healthy": 0, "watch": 1, "warning": 2, "critical": 3}
    for disk in disks:
        level = (disk.get("verdict") or {}).get("level", "watch")
        if order.get(level, 0) > order.get(worst, 0):
            worst = level
    smart = data.get("smartctl") or {}
    _console.print(
        f"[dim]{len(disks)} disk(s) · {len(volumes)} volume(s) · worst:[/dim] {_badge(worst)} · "
        + (f"[dim]smartctl: {smart.get('path') or 'present'}[/dim]" if smart.get("present")
           else "[yellow]smartctl not found — install smartmontools for SMART detail[/yellow]")
    )
    if disks:
        _console.print("[dim]next: `navig disk health` for the full SMART report[/dim]")


@disk_app.callback(invoke_without_command=True)
def overview(
    ctx: typer.Context,
    as_json: Annotated[bool, typer.Option("--json", help="Machine-readable JSON.")] = False,
) -> None:
    """Disks, volumes and free space at a glance (SMART on NVMe)."""
    if ctx.invoked_subcommand is not None:
        return
    try:
        data = collect(attempt_all=False)
    except DiskError as exc:
        _fail(str(exc))
    if as_json:
        _print_json(data)
        return
    disks = data.get("disks") or []
    volumes = data.get("volumes") or []
    if disks:
        _console.print(_disk_table(disks))
    else:
        _console.print("[yellow]no physical disks found[/yellow]")
    if volumes:
        _console.print(_volume_table(volumes))
    _summary(data)


@disk_app.command("list")
def list_cmd(
    as_json: Annotated[bool, typer.Option("--json", help="Machine-readable JSON.")] = False,
) -> None:
    """Physical disks only (model, size, bus, health, SMART verdict)."""
    try:
        data = collect(attempt_all=False)
    except DiskError as exc:
        _fail(str(exc))
    if as_json:
        _print_json(data.get("disks") or [])
        return
    disks = data.get("disks") or []
    if not disks:
        _console.print("[yellow]no physical disks found[/yellow]")
        return
    _console.print(_disk_table(disks))
    _summary(data)


@disk_app.command("volumes")
def volumes_cmd(
    as_json: Annotated[bool, typer.Option("--json", help="Machine-readable JSON.")] = False,
) -> None:
    """Volumes with size, free space and used percentage (busiest first)."""
    try:
        data = collect(attempt_all=False)
    except DiskError as exc:
        _fail(str(exc))
    volumes = data.get("volumes") or []
    if as_json:
        _print_json(volumes)
        return
    if not volumes:
        _console.print("[yellow]no volumes found[/yellow]")
        return
    _console.print(_volume_table(volumes))
    _console.print(f"[dim]{len(volumes)} volume(s)[/dim]")


@disk_app.command("health")
def health_cmd(
    disk: Annotated[Optional[int], typer.Option("--disk", "-d", help="Only this physical disk id.")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Machine-readable JSON.")] = False,
) -> None:
    """Full SMART report: temperature, wear, power-on hours, errors, verdict."""
    try:
        data = collect(attempt_all=True)
    except DiskError as exc:
        _fail(str(exc))
    disks = data.get("disks") or []
    if disk is not None:
        disks = [item for item in disks if int(item.get("id", -1)) == disk]
        if not disks:
            _fail(f"no physical disk with id {disk}")
    if as_json:
        _print_json({"disks": disks, "smartctl": data.get("smartctl")})
        return
    if not disks:
        _console.print("[yellow]no physical disks found[/yellow]")
        return
    for item in disks:
        _render_health(item)
    smart = data.get("smartctl") or {}
    if not smart.get("present"):
        _console.print(
            "[yellow]smartctl not found[/yellow] — install smartmontools to read temperature/wear/errors"
        )


def _render_health(disk: dict) -> None:
    smart = disk.get("smart") or {}
    level = (disk.get("verdict") or {}).get("level", "watch")
    _console.print(
        f"[bold]{disk.get('name')}[/bold] [dim]#{disk.get('id')} · "
        f"{fmt_bytes(disk.get('size', 0))} · {disk.get('bus') or '—'} · "
        f"{disk.get('media') or '—'}[/dim]  " + _badge(level)
    )
    if not smart:
        error = disk.get("smart_error") or "no SMART data"
        _console.print(f"  [yellow]{error}[/yellow]")
        _console.print()
        return
    nvme = smart.get("nvme") or {}
    ata = smart.get("ata") or {}
    table = Table(box=None, show_header=False, padding=(0, 2))
    table.add_column("field", style="dim", no_wrap=True)
    table.add_column("value")
    table.add_row("model", smart.get("model") or disk.get("name") or "—")
    table.add_row("serial", smart.get("serial") or "—")
    table.add_row("firmware", smart.get("firmware") or "—")
    passed = smart.get("passed")
    passed_txt = "[green]passed[/green]" if passed else ("[red]FAILED[/red]" if passed is False else "—")
    table.add_row("SMART", passed_txt)
    if smart.get("temperature") is not None:
        table.add_row("temperature", f"{smart['temperature']}°C")
    if smart.get("power_on_hours") is not None:
        hours = int(smart["power_on_hours"])
        table.add_row("power-on", f"{hours:,} h ({hours / 24 / 365:.1f} years)")
    if nvme:
        if nvme.get("percentage_used") is not None:
            table.add_row("wear", f"{nvme['percentage_used']}% used")
        if nvme.get("available_spare") is not None:
            table.add_row("spare", f'{nvme["available_spare"]}% (threshold {nvme.get("available_spare_threshold", "—")}%)')
        if nvme.get("media_errors") is not None:
            table.add_row("media errors", str(nvme["media_errors"]))
        if nvme.get("unsafe_shutdowns") is not None:
            table.add_row("unsafe shutdowns", str(nvme["unsafe_shutdowns"]))
        if nvme.get("data_units_written") is not None:
            table.add_row("data written", f'{nvme["data_units_written"]:,} units')
    if ata:
        for key in ("reallocated", "pending", "uncorrectable", "crc"):
            if ata.get(key) is not None:
                table.add_row(key, str(ata[key]))
    _console.print(table)
    reasons = (disk.get("verdict") or {}).get("reasons") or []
    for reason in reasons:
        _console.print(f"  [yellow]•[/yellow] {reason}")
    _console.print()


# Registers move / trash / restore / tree on ``disk_app`` (imports the helpers above).
from navig_disk.commands import files as _files  # noqa: E402,F401
