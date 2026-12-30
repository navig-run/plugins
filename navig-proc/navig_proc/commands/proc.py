"""``navig proc`` / ``navig-proc`` — the operator's machine monitor (clean-room Procmon).

Processes, ports, startup, snapshots/diffs, a risk audit, and live
process/network/file/registry events — all local, no kernel driver, no Sysinternals.
Uses plain typer + rich so it never imports navig; the same app is mounted as
``navig proc`` and shipped as the standalone ``navig-proc`` script.
"""
from __future__ import annotations

import json as _json
import os
import re
import time
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from ..capture import Event, capture
from ..procs import (
    attach_usernames,
    connection_rows,
    diff_snapshots,
    fmt_bytes,
    load_snapshot,
    process_info,
    process_rows,
    save_snapshot,
    sort_rows,
    tree_order,
)
from ..signatures import verify, verify_all
from ..startup import collect as startup_collect
from ..startup import entry_target
from ..trend import history_dir, program_report, read_history, record
from ..trend import report as trend_report

proc_app = typer.Typer(
    name="proc",
    help="Inspect processes, ports, startup and live file/registry/network events — local-only.",
    no_args_is_help=True,
    add_completion=False,
)

_console = Console()
_SOURCE_COLOUR = {"PROC": "cyan", "NET": "blue", "FILE": "magenta", "REG": "yellow"}


def _fail(message: str) -> "typer.Exit":
    _console.print(f"[red]✗ {message}[/red]")
    return typer.Exit(1)


def _sig_style(status: str) -> str:
    return {"valid": "green", "unsigned": "yellow", "untrusted": "red",
            "invalid": "red", "missing": "dim", "unsupported": "dim"}.get(status, "dim")


def _print_json(payload) -> None:
    _console.print_json(_json.dumps(payload))


def _risky_path(exe: str) -> bool:
    if not exe:
        return False
    path = exe.lower().replace("/", "\\")
    markers = [
        os.environ.get("TEMP", ""),
        os.environ.get("TMP", ""),
        str(Path.home() / "Downloads"),
        str(Path.home() / "Desktop"),
        "\\users\\public\\",
    ]
    return any(marker and marker.lower().replace("/", "\\") in path for marker in markers)


# ── top ──────────────────────────────────────────────────────────────────────

@proc_app.command("top")
def top_cmd(
    sort: str = typer.Option("cpu", "--sort", "-s", help="cpu | mem | name | pid"),
    limit: int = typer.Option(25, "--limit", "-n", min=0, help="0 = all"),
    tree: bool = typer.Option(False, "--tree", "-t", help="Render the process tree."),
    sample: float = typer.Option(0.25, "--sample", help="CPU sampling window (seconds)."),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Process table with CPU, memory, threads and owner."""
    rows = process_rows(sample=sample)
    pairs: list[tuple[int, object]] = []
    if tree:
        pairs = tree_order(rows)[: limit or None]
        rows_ordered = [row for _, row in pairs]
    else:
        rows_ordered = sort_rows(rows, by=sort)
        if limit:
            rows_ordered = rows_ordered[:limit]
    attach_usernames(rows_ordered)

    if as_json:
        _print_json([row.as_dict() for row in rows_ordered])
        return

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("PID", justify="right", no_wrap=True)
    table.add_column("PPID", justify="right", no_wrap=True)
    table.add_column("CPU%", justify="right", no_wrap=True)
    table.add_column("MEM", justify="right", no_wrap=True)
    table.add_column("THR", justify="right", no_wrap=True)
    table.add_column("USER", no_wrap=True, max_width=18, overflow="ellipsis")
    table.add_column("NAME", overflow="fold")
    if tree:
        for depth, row in pairs:
            table.add_row(
                str(row.pid), str(row.ppid), f"{row.cpu:.1f}", fmt_bytes(row.rss),
                str(row.threads), row.user or "—", "  " * depth + row.name,
            )
    else:
        for row in rows_ordered:
            table.add_row(
                str(row.pid), str(row.ppid), f"{row.cpu:.1f}", fmt_bytes(row.rss),
                str(row.threads), row.user or "—", row.name,
            )
    _console.print(table)
    _console.print(
        f"[dim]{len(rows)} processes · next: `navig proc explain <pid|name>`, "
        "`navig proc ports`, `navig proc startup`[/dim]"
    )


# ── ports ────────────────────────────────────────────────────────────────────

@proc_app.command("ports")
def ports_cmd(
    listen: bool = typer.Option(False, "--listen", "-l", help="Only listening sockets."),
    pid: Optional[int] = typer.Option(None, "--pid", help="Only this process."),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Live TCP/UDP connections and the process that owns each."""
    rows = connection_rows()
    if listen:
        rows = [row for row in rows if row["state"].upper() == "LISTEN"]
    if pid:
        rows = [row for row in rows if row["pid"] == pid]
    rows.sort(key=lambda row: (row["state"].upper() != "LISTEN", row["pid"], row["local"]))

    if as_json:
        _print_json(rows)
        return
    if not rows:
        _console.print("[dim]no matching connections.[/dim]")
        return
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Proto", no_wrap=True)
    table.add_column("Local", no_wrap=True)
    table.add_column("Remote", no_wrap=True)
    table.add_column("State", no_wrap=True)
    table.add_column("PID", justify="right", no_wrap=True)
    table.add_column("Process", overflow="fold")
    for row in rows:
        state_style = "green" if row["state"].upper() == "LISTEN" else "dim"
        table.add_row(
            row["proto"], row["local"], row["remote"],
            f"[{state_style}]{row['state'] or '—'}[/{state_style}]",
            str(row["pid"]), row["process"] or "—",
        )
    _console.print(table)
    listening = sum(1 for row in rows if row["state"].upper() == "LISTEN")
    _console.print(f"[dim]{len(rows)} sockets · {listening} listening[/dim]")


# ── startup ──────────────────────────────────────────────────────────────────

@proc_app.command("startup")
def startup_cmd(
    tasks: bool = typer.Option(True, "--tasks/--no-tasks", help="Include scheduled tasks."),
    sign: bool = typer.Option(False, "--sign", help="Add an Authenticode column (slower)."),
    only_unsigned: bool = typer.Option(False, "--unsigned", help="Only unsigned/missing targets."),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Autostart inventory: Run keys, Startup folders, services, scheduled tasks."""
    entries = startup_collect(include_tasks=tasks)
    rows = []
    for entry in entries:
        target = entry_target(entry)
        exists = bool(target and os.path.isfile(target))
        status = verify(target).status if target else "missing"
        if only_unsigned and status == "valid":
            continue
        rows.append((entry, target, exists, status))

    if as_json:
        _print_json([
            {**entry.as_dict(), "target": target, "exists": exists, "signature": status}
            for entry, target, exists, status in rows
        ])
        return
    if not rows:
        _console.print("[dim]no autostart entries.[/dim]")
        return
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Source", no_wrap=True)
    table.add_column("On", no_wrap=True)
    table.add_column("Name", no_wrap=True, max_width=28, overflow="ellipsis")
    table.add_column("Command", overflow="fold")
    if sign:
        table.add_column("Sign", no_wrap=True)
    for entry, target, exists, status in rows:
        command = entry.command or "—"
        if target and not exists:
            command = f"[red]{command}[/red] [dim](missing target)[/dim]"
        cells = [entry.source, "[green]on[/green]" if entry.enabled else "[dim]off[/dim]", entry.name, command]
        if sign:
            cells.append(f"[{_sig_style(status)}]{status}[/{_sig_style(status)}]")
        table.add_row(*cells)
    _console.print(table)
    _console.print(
        f"[dim]{len(rows)} entries · next: `navig proc startup --unsigned`, "
        "`navig proc snapshot` to keep a baseline[/dim]"
    )


# ── explain ──────────────────────────────────────────────────────────────────

@proc_app.command("explain")
def explain_cmd(
    target: str = typer.Argument(..., help="PID or process name."),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Everything known about one process: path, chain, signature, connections."""
    info = process_info(target)
    if info is None:
        raise _fail(f"no process matches {target!r}")
    if as_json:
        _print_json(info)
        return

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Field", style="bold", no_wrap=True)
    table.add_column("Value", overflow="fold")
    for field in ("pid", "name", "exe", "cmdline", "cwd", "user", "status", "created", "threads", "rss", "ppid"):
        value = info.get(field)
        if field == "rss" and value:
            value = fmt_bytes(int(value))
        elif field == "cmdline" and isinstance(value, list):
            value = " ".join(value)
        elif field == "created" and value:
            value = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(value)))
        table.add_row(field, str(value) if value not in (None, "") else "—")
    signature = info.get("signature") or {}
    status = signature.get("status", "?")
    table.add_row("signature", f"[{_sig_style(status)}]{status}[/{_sig_style(status)}]")
    _console.print(table)

    chain = info.get("parents") or []
    if chain:
        _console.print("[dim]parent chain:[/dim] " + " ← ".join(
            f"{item['name']} ({item['pid']})" for item in chain
        ))
    connections = info.get("connections") or []
    if connections:
        _console.print("[dim]connections:[/dim]")
        for conn in connections:
            _console.print(
                f"  {conn['proto']} {conn['local']} -> {conn['remote']} \\[{conn['state']}]"
            )
    else:
        _console.print("[dim]no open connections.[/dim]")


# ── snapshot / diff ──────────────────────────────────────────────────────────

@proc_app.command("snapshot")
def snapshot_cmd(
    out: Optional[Path] = typer.Option(None, "--out", "-o", help="Destination JSON path."),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Write a diffable snapshot of processes, connections and startup."""
    path = out or (
        Path.home() / ".navig" / "proc" / "snapshots"
        / f"snapshot-{time.strftime('%Y%m%d-%H%M%S')}.json"
    )
    try:
        save_snapshot(path)
    except OSError as exc:
        raise _fail(f"could not write snapshot: {exc}") from exc
    if as_json:
        _print_json({"snapshot": str(path)})
        return
    _console.print(f"[green]● snapshot written[/green] [dim]{path}[/dim]")
    _console.print("[dim]next: `navig proc diff <before> <after>`[/dim]")


@proc_app.command("diff")
def diff_cmd(
    before: Path = typer.Argument(..., help="Older snapshot JSON."),
    after: Path = typer.Argument(..., help="Newer snapshot JSON."),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """What changed between two snapshots."""
    try:
        delta = diff_snapshots(load_snapshot(before), load_snapshot(after))
    except (OSError, ValueError) as exc:
        raise _fail(f"could not read snapshots: {exc}") from exc
    if as_json:
        _print_json(delta)
        return
    totals = {}
    for section in ("processes", "connections", "startup"):
        part = delta[section]
        totals[section] = (len(part["added"]), len(part["removed"]), len(part["changed"]))
        _console.print(f"[bold]{section}[/bold]")
        for item in part["added"]:
            _console.print(f"  [green]+ {_brief(item)}[/green]")
        for item in part["removed"]:
            _console.print(f"  [red]- {_brief(item)}[/red]")
        for item in part["changed"]:
            _console.print(f"  [yellow]~ {_brief(item['after'])}[/yellow]")
        if not any(totals[section]):
            _console.print("  [dim]no change[/dim]")
    _console.print(
        "[dim]"
        + " · ".join(f"{name}: +{a} -{r} ~{c}" for name, (a, r, c) in totals.items())
        + "[/dim]"
    )


def _brief(item: dict) -> str:
    if "pid" in item:
        return f"{item.get('name') or '?'} ({item['pid']})"
    if "proto" in item:
        return f"{item['proto']} {item.get('local')} -> {item.get('remote')}"
    return f"{item.get('source')}: {item.get('name')}"


# ── trend ────────────────────────────────────────────────────────────────────

_VERDICT = {
    "leak": ("red", "leaking"), "likely-leak": ("yellow", "probably leaking, look again later"),
    "growing": ("yellow", "growing slowly"), "flat": ("green", "not leaking"),
    "too-early": ("dim", "under an hour of samples since it started, too early to say"),
}
_SYSTEM_ROWS = (
    ("commit_gb", "Committed memory", "GB"), ("avail_gb", "Free memory", "GB"),
    ("pool_paged_gb", "Kernel paged pool", "GB"), ("pool_nonpaged_gb", "Kernel non-paged pool", "GB"),
    ("handles", "Handles", ""), ("procs", "Processes", ""),
)


@proc_app.command("trend")
def trend_cmd(
    program: Optional[str] = typer.Argument(None, help="Look at one program, e.g. Telegram: is it leaking?"),
    sample: bool = typer.Option(False, "--sample", help="Record one sample and exit. For a scheduled task."),
    hours: float = typer.Option(24.0, "--hours", min=0.1, help="How far back to compare."),
    history: Optional[Path] = typer.Option(None, "--history", help="Folder of samples (default: ~/.navig/proc/trend)."),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """What has been growing on this machine, and which program is doing it."""
    if sample:
        try:
            taken, path = record(history)
        except OSError as exc:
            raise _fail(f"could not write the sample: {exc}") from exc
        if as_json:
            _print_json(taken)
        else:
            _console.print(f"[green]● sample written[/green] [dim]{path}[/dim]")
        return

    samples = read_history(hours, history)
    if len(samples) < 2:
        if as_json:
            _print_json({"samples": len(samples), "error": "not enough samples"})
        else:
            _console.print(f"[yellow]● {len(samples)} sample(s) in the last {hours:g} h; two are needed.[/yellow]")
            _console.print("[dim]Run `navig proc trend --sample` every few minutes from a scheduled task. "
                           f"Samples are kept in {history or history_dir()}[/dim]")
        raise typer.Exit(1)

    if program:
        found = program_report(samples, program)
        if found is None:
            raise _fail(f"{program} was not running in the last {hours:g} h")
        if as_json:
            _print_json(found)
            return
        colour, words = _VERDICT[found["verdict"]]
        _console.print(f"[{colour}]● {found['program']}: {words}[/{colour}]")
        _console.print(f"  {found['private_mb']:,.0f} MB in {found['processes']} process(es), "
                       f"{found['growth_mb']:+,.0f} MB over {found['hours']:.1f} h ({found['mb_per_hour']:+.1f} MB/h)")
        if found["restarts"]:
            _console.print(f"  [dim]restarted {found['restarts']}× in the window; measured since the last start[/dim]")
        if not found["running"]:
            _console.print("  [dim]not running in the latest sample[/dim]")
        return

    data = trend_report(samples)
    if as_json:
        _print_json(data)
        return
    _console.print(f"[bold]trend[/bold] · {data['samples']} samples over {data['hours']:.1f} h")
    system = Table(box=None, show_header=True, padding=(0, 2))
    for name in ("", "Before", "Now", "Change"):
        system.add_column(name, justify="left" if not name else "right", no_wrap=True)
    for key, label, unit in _SYSTEM_ROWS:
        row = data["system"].get(key)
        if row:
            digits = ",.1f" if unit else ",.0f"
            system.add_row(label, f"{row['from']:{digits}} {unit}", f"{row['to']:{digits}} {unit}",
                           f"{row['to'] - row['from']:+{digits}} {unit}")
    _console.print(system)

    cpu = {row["name"]: row for row in data["cpu"]}
    programs = Table(box=None, show_header=True, padding=(0, 2))
    programs.add_column("Program")
    for name in ("Processes", "Memory", "Growth", "CPU, % of one core"):
        programs.add_column(name, justify="right", no_wrap=True)
    for row in data["memory"]:
        colour = "red" if row["growth_mb"] >= 1024 else "yellow" if row["growth_mb"] >= 256 else "dim"
        used = cpu.get(row["name"])
        programs.add_row(row["name"], str(row["count"]), f"{row['private_mb']:,.0f} MB",
                         f"[{colour}]{row['growth_mb']:+,.0f} MB[/{colour}]",
                         f"{used['one_core_pct']:.0f}%" if used else "[dim]—[/dim]")
    _console.print(programs)
    for line in data["findings"]:
        _console.print(f"[yellow]●[/yellow] {line}", highlight=False)
    if not data["findings"]:
        _console.print("[green]● nothing is growing[/green]")
    _console.print("[dim]next: `navig proc trend <program>` checks one program for a leak[/dim]")


# ── audit ────────────────────────────────────────────────────────────────────

@proc_app.command("audit")
def audit_cmd(as_json: bool = typer.Option(False, "--json", help="Machine-readable output.")) -> None:
    """Unsigned processes, risky locations, listening ports, startup gaps."""
    rows = process_rows(sample=0.0)
    startup = [(entry, entry_target(entry)) for entry in startup_collect(include_tasks=True)]
    verify_all([*(row.exe for row in rows if row.exe), *(target for _, target in startup if target)])
    unsigned = []
    risky = []
    for row in rows:
        if not row.exe:
            continue
        status = verify(row.exe).status
        if status != "valid":
            unsigned.append({**row.as_dict(), "signature": status})
        if _risky_path(row.exe):
            risky.append(row.as_dict())

    startup_issues = []
    for entry, target in startup:
        if not target:
            continue
        if not os.path.isfile(target):
            startup_issues.append({**entry.as_dict(), "target": target, "issue": "missing"})
        elif verify(target).status != "valid":
            startup_issues.append({**entry.as_dict(), "target": target, "issue": "unsigned"})

    listening = [row for row in connection_rows() if row["state"].upper() == "LISTEN"]
    payload = {
        "processes": len(rows),
        "unsigned": unsigned,
        "risky_location": risky,
        "startup_issues": startup_issues,
        "listening": listening,
    }
    if as_json:
        _print_json(payload)
        return

    _console.print(f"[bold]{len(rows)}[/bold] processes · [yellow]{len(unsigned)} unsigned[/yellow] · "
                   f"[red]{len(risky)} from Temp/Downloads/Public[/red] · "
                   f"[cyan]{len(listening)} listening[/cyan] · "
                   f"[yellow]{len(startup_issues)} startup gaps[/yellow]")
    if risky:
        table = Table(box=None, show_header=True, padding=(0, 2))
        table.add_column("PID", justify="right", no_wrap=True)
        table.add_column("Name", no_wrap=True)
        table.add_column("Path", overflow="fold")
        for row in risky[:20]:
            table.add_row(str(row["pid"]), row["name"], row["exe"])
        _console.print(table)
    if startup_issues:
        _console.print("[dim]startup gaps:[/dim]")
        for item in startup_issues[:15]:
            _console.print(f"  [yellow]{item['issue']}[/yellow] {item['source']}: {item['name']} → {item['target']}")
    _console.print("[dim]review, don't panic — unsigned is not malicious by itself.[/dim]")


# ── live events: watch / capture ─────────────────────────────────────────────

def _print_event(event: Event, as_json: bool) -> None:
    if as_json:
        print(_json.dumps(event.as_dict()))
        return
    stamp = time.strftime("%H:%M:%S", time.localtime(event.ts)) + f".{int(event.ts * 1000) % 1000:03d}"
    colour = _SOURCE_COLOUR.get(event.source, "white")
    who = f" [dim]({event.process} {event.pid})[/dim]" if event.process else ""
    _console.print(
        f"[dim]{stamp}[/dim] [{colour}]{event.source:<4}[/{colour}] "
        f"{event.operation:<8} {event.target}{who}"
    )


@proc_app.command("watch")
def watch_cmd(
    duration: float = typer.Option(0.0, "--duration", "-d", help="Seconds; 0 = until Ctrl+C."),
    interval: float = typer.Option(1.0, "--interval", "-i", min=0.2, help="Poll interval (s)."),
    as_json: bool = typer.Option(False, "--json", help="JSON-lines output."),
) -> None:
    """Live process + network activity (Procmon-lite, no file/registry)."""
    if not as_json:
        _console.print("[dim]watching processes and connections — Ctrl+C to stop[/dim]")
    try:
        capture(duration=duration, poll=interval, include_procs=True, include_net=True,
                on_event=lambda event: _print_event(event, as_json))
    except KeyboardInterrupt:
        _console.print("[dim]stopped.[/dim]")
    except Exception as exc:  # pragma: no cover - OS-level failure
        raise _fail(f"watch failed: {exc}") from exc


@proc_app.command("capture")
def capture_cmd(
    path: Optional[list[Path]] = typer.Option(None, "--path", "-p", help="Directory to watch for file events (repeatable)."),
    registry: bool = typer.Option(False, "--registry", help="Also watch Run/RunOnce values."),
    duration: float = typer.Option(15.0, "--duration", "-d", help="Seconds; 0 = until Ctrl+C."),
    interval: float = typer.Option(0.5, "--interval", "-i", min=0.2, help="Poll interval (s)."),
    as_json: bool = typer.Option(False, "--json", help="JSON-lines output."),
) -> None:
    """Live process, network, file and registry events — the Procmon replacement."""
    paths = [p for p in (path or [])]
    for item in paths:
        if not os.path.isdir(item):
            raise _fail(f"not a directory: {item}")
    if not paths and not registry and not as_json:
        _console.print("[dim]tip: add --path <dir> for file events, --registry for Run-key changes.[/dim]")
    try:
        capture(paths, registry=registry, duration=duration, poll=interval,
                include_procs=True, include_net=True,
                on_event=lambda event: _print_event(event, as_json))
    except KeyboardInterrupt:
        _console.print("[dim]stopped.[/dim]")
    except Exception as exc:  # pragma: no cover - OS-level failure
        raise _fail(f"capture failed: {exc}") from exc


# ── status ───────────────────────────────────────────────────────────────────

@proc_app.command("status")
def status_cmd(as_json: bool = typer.Option(False, "--json", help="Machine-readable output.")) -> None:
    """Which collection backends are available on this machine."""
    import platform

    import psutil

    from ..native_watch import FileWatcher

    watcher_supported = os.name == "nt" and FileWatcher(Path("."), lambda _event: None).supported
    payload = {
        "platform": platform.platform(),
        "psutil": psutil.__version__,
        "admin": _is_admin(),
        "signatures": os.name == "nt",
        "file_events": watcher_supported,
        "registry": os.name == "nt",
        "startup": os.name == "nt",
    }
    if as_json:
        _print_json(payload)
        return
    _console.print(f"[bold]proc[/bold] · {payload['platform']}")
    _console.print("[green]● psutil[/green] " + payload["psutil"])
    _console.print("[green]● signatures[/green] WinVerifyTrust" if payload["signatures"]
                   else "[dim]○ signatures — Windows only[/dim]")
    _console.print("[green]● file events[/green] ReadDirectoryChangesW" if payload["file_events"]
                   else "[dim]○ file events unavailable[/dim]")
    _console.print("[green]● startup[/green] registry + folders + services + tasks" if payload["startup"]
                   else "[dim]○ startup — Windows only[/dim]")
    _console.print(f"[dim]admin: {'yes' if payload['admin'] else 'no (some PIDs stay hidden)'}[/dim]")


def _is_admin() -> bool:
    try:
        import ctypes

        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


# ── reap ─────────────────────────────────────────────────────────────────────

@proc_app.command("reap")
def reap_cmd(
    match: str = typer.Option(..., "--match", help="Regular expression on the command line."),
    min_age: float = typer.Option(5.0, "--min-age", help="Minutes a process must have existed."),
    apply: bool = typer.Option(False, "--apply", help="Stop them (default: list only)."),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable JSON."),
) -> None:
    """Stop leftover wrappers: matching processes with no child and no CPU activity."""
    from rich.markup import escape

    from .. import reap

    try:
        found = reap.find_stale(match, min_age=min_age)
    except (ValueError, re.error) as exc:
        raise _fail(str(exc)) from exc
    failed = 0
    if apply:
        for entry in found:
            entry["error"] = reap.stop(entry)
            failed += entry["error"] is not None
    if as_json:
        _print_json({"applied": apply, "processes": found})
    elif not found:
        _console.print("nothing idle matches")
    else:
        table = Table(box=None, show_header=True, padding=(0, 2))
        for name in ("PID", "Name", "Age (min)", "Memory", "Result"):
            table.add_column(name, no_wrap=True)
        table.add_column("Command", overflow="ellipsis", no_wrap=True, max_width=60)
        for entry in found:
            result = "idle" if not apply else (entry["error"] or "stopped")
            table.add_row(str(entry["pid"]), entry["name"], f"{entry['age_minutes']:g}",
                          fmt_bytes(entry["memory"]), escape(result), escape(entry["command"]))
        _console.print(table)
        if not apply:
            _console.print("[dim]list only - add --apply to stop them[/dim]")
    if failed:
        raise typer.Exit(1)
