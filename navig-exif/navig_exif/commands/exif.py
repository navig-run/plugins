"""``navig exif`` / ``navig-exif`` — scan & strip photo/document metadata before sharing.

One Typer app drives both back-ends (ExifTool when present, pure-Python fallback
otherwise). Local-only: nothing is uploaded, and ``strip`` never deletes the source —
it writes a cleaned copy unless you explicitly ask for ``--in-place``.

Uses plain typer + rich so it never imports navig; the same app is mounted as
``navig exif`` and shipped as the standalone ``navig-exif`` script.
"""
from __future__ import annotations

import json as _json
import os
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from ..engine import (
    ERASE_GROUPS,
    IMAGE_EXTS,
    OOXML_EXTS,
    PDF_EXTS,
    EngineError,
    ScanResult,
    collect_files,
    copy_tags,
    erase,
    exiftool_version,
    find_exiftool,
    read_all,
    scan,
    set_tags,
    strip,
)
from ..rules import describe

exif_app = typer.Typer(
    name="exif",
    help="View, edit, copy, export & erase photo/document metadata — Exif Pilot + ExifEraser, clean-room and local-only.",
    no_args_is_help=True,
    add_completion=False,
)

_console = Console()

_RISK_STYLE = {"high": "red", "medium": "yellow", "low": "dim", "none": "dim"}
_RISK_LABEL = {"high": "✗ high", "medium": "! medium", "low": "· low", "none": "○ clean"}


def _render(results: list[ScanResult]) -> None:
    if not results:
        _console.print("[dim]nothing to scan.[/dim]")
        return
    for res in results:
        style = _RISK_STYLE[res.risk]
        _console.print(
            f"[bold]{res.path}[/bold]  "
            f"[{style}]{_RISK_LABEL[res.risk]}[/{style}]  [dim]{res.backend}[/dim]"
        )
        if not res.findings:
            _console.print(f"  [dim]{res.note or 'no risky metadata'}[/dim]\n")
            continue
        table = Table(box=None, show_header=True, padding=(0, 2))
        table.add_column("Risk", no_wrap=True)
        table.add_column("Group", no_wrap=True)
        table.add_column("Tag", no_wrap=True)
        table.add_column("Value", overflow="fold")
        for finding in res.findings:
            colour = _RISK_STYLE[finding.risk]
            table.add_row(
                f"[{colour}]{_RISK_LABEL[finding.risk]}[/{colour}]",
                finding.group or "—",
                finding.tag,
                finding.value,
            )
        _console.print(table)
        _console.print()

    high = sum(1 for r in results for f in r.findings if f.risk == "high")
    medium = sum(1 for r in results for f in r.findings if f.risk == "medium")
    clean = sum(1 for r in results if not r.findings)
    parts = [f"[bold]{len(results)}[/bold] file(s)"]
    if high:
        parts.append(f"[red]{high} high[/red]")
    if medium:
        parts.append(f"[yellow]{medium} medium[/yellow]")
    if clean:
        parts.append(f"[dim]{clean} clean[/dim]")
    _console.print(" · ".join(parts))
    if high or medium:
        _console.print("[dim]next: `navig exif strip <path> --out <dir>` (or --in-place) to remove it.[/dim]")


def _fail(exc: Exception) -> "typer.Exit":
    _console.print(f"[red]✗ {exc}[/red]")
    return typer.Exit(1)


# ── commands ─────────────────────────────────────────────────────────────────

@exif_app.command("scan")
def scan_cmd(
    paths: list[Path] = typer.Argument(..., help="Files or directories to inspect."),
    recursive: bool = typer.Option(False, "--recursive", "-r", help="Descend into directories."),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Report metadata that can identify place, device or author."""
    try:
        results = scan(paths, recursive=recursive)
    except EngineError as exc:
        raise _fail(exc) from exc
    if as_json:
        _console.print_json(_json.dumps([r.as_dict() for r in results]))
        return
    _render(results)


@exif_app.command("strip")
def strip_cmd(
    paths: list[Path] = typer.Argument(..., help="Files or directories to clean."),
    recursive: bool = typer.Option(False, "--recursive", "-r", help="Descend into directories."),
    out: Optional[Path] = typer.Option(None, "--out", "-o", help="Directory for cleaned copies."),
    in_place: bool = typer.Option(False, "--in-place", help="Rewrite the files themselves."),
    keep_dates: bool = typer.Option(
        False, "--keep-dates", help="Preserve capture dates (ExifTool back-end only)."
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would be stripped."),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Write metadata-free copies (or clean in place). Never deletes the source."""
    if out is None and not in_place:
        _console.print("[red]✗ choose --out <dir> or --in-place[/red]")
        raise typer.Exit(2)
    if out is not None and in_place:
        _console.print("[red]✗ --out and --in-place are mutually exclusive[/red]")
        raise typer.Exit(2)
    try:
        files = collect_files(paths, recursive=recursive)
    except EngineError as exc:
        raise _fail(exc) from exc

    if dry_run:
        try:
            _render(scan(files))
        except EngineError as exc:
            raise _fail(exc) from exc
        _console.print("[dim]dry run — nothing written.[/dim]")
        return

    results = []
    failures = 0
    for path in files:
        try:
            results.append(strip(path, out=out, in_place=in_place, keep_dates=keep_dates))
        except EngineError as exc:
            _console.print(f"[red]✗ {path}: {exc}[/red]")
            failures += 1

    if as_json:
        _console.print_json(_json.dumps([r.as_dict() for r in results]))
    else:
        table = Table(box=None, show_header=True, padding=(0, 2))
        table.add_column("File", style="bold", no_wrap=True, max_width=38, overflow="ellipsis")
        table.add_column("Wrote", no_wrap=True, max_width=38, overflow="ellipsis")
        table.add_column("Backend", no_wrap=True)
        table.add_column("Removed", overflow="fold")
        for res in results:
            removed = "all" if res.removed == ["all"] else f"{len(res.removed)} fields"
            if res.note:
                removed = f"{removed} · {res.note}"
            table.add_row(str(res.path), str(res.out), res.backend, removed)
        if results:
            _console.print(table)
        _console.print(f"[green]● {len(results)} file(s) cleaned[/green]" + (f" · [red]{failures} failed[/red]" if failures else ""))
    if failures:
        raise typer.Exit(1)


@exif_app.command("fix")
def fix_cmd(
    directory: Path = typer.Argument(..., help="Directory to clean."),
    recursive: bool = typer.Option(True, "--recursive/--no-recursive", help="Descend into subdirs."),
    apply: bool = typer.Option(False, "--apply", help="Write the changes (default: dry run)."),
    keep_dates: bool = typer.Option(False, "--keep-dates", help="Preserve capture dates."),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Batch-clean a folder (dry run unless --apply)."""
    if not os.path.isdir(directory):
        _console.print(f"[red]✗ not a directory: {directory}[/red]")
        raise typer.Exit(2)
    try:
        files = collect_files([directory], recursive=recursive)
    except EngineError as exc:
        raise _fail(exc) from exc

    try:
        results = scan(files)
    except EngineError as exc:
        raise _fail(exc) from exc

    if not apply:
        if as_json:
            _console.print_json(_json.dumps([r.as_dict() for r in results]))
            return
        _render(results)
        _console.print("[dim]dry run — pass --apply to strip in place.[/dim]")
        return

    stripped = []
    failures = 0
    for res in results:
        try:
            stripped.append(strip(res.path, in_place=True, keep_dates=keep_dates))
        except EngineError as exc:
            _console.print(f"[red]✗ {res.path}: {exc}[/red]")
            failures += 1
    if as_json:
        _console.print_json(_json.dumps([r.as_dict() for r in stripped]))
    else:
        _console.print(f"[green]● {len(stripped)} file(s) cleaned in place[/green]" + (f" · [red]{failures} failed[/red]" if failures else ""))
    if failures:
        raise typer.Exit(1)


@exif_app.command("rules")
def rules_cmd(as_json: bool = typer.Option(False, "--json", help="Machine-readable output.")) -> None:
    """Show the share-safety policy presets."""
    policies = describe()
    if as_json:
        _console.print_json(_json.dumps(policies))
        return
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Preset", style="bold", no_wrap=True)
    table.add_column("Strips", overflow="fold")
    table.add_column("Keeps", overflow="fold")
    table.add_column("When", overflow="fold")
    for policy in policies:
        table.add_row(
            policy["name"],
            ", ".join(policy["strip"]) or "—",
            ", ".join(policy["keep"]) or "—",
            policy["description"],
        )
    _console.print(table)


@exif_app.command("status")
def status_cmd(as_json: bool = typer.Option(False, "--json", help="Machine-readable output.")) -> None:
    """Which metadata back-end is active on this machine."""
    exe = find_exiftool()
    if exe:
        payload = {
            "backend": "exiftool",
            "path": exe,
            "version": exiftool_version(exe),
            "fallback": ["pillow", "pypdf", "ooxml"],
        }
    else:
        payload = {
            "backend": "python-fallback",
            "path": None,
            "version": None,
            "backends": ["pillow", "pypdf", "ooxml"],
            "hint": "install ExifTool for full tag coverage and lossless strip",
        }
    if as_json:
        _console.print_json(_json.dumps(payload))
        return
    if exe:
        _console.print(f"[green]● exiftool[/green] {payload['version'] or '?'} · [dim]{exe}[/dim]")
    else:
        _console.print("[yellow]! ExifTool not found[/yellow] · using the pure-Python fallback")
        _console.print("[dim]images (Pillow) · PDF (pypdf) · OOXML (stdlib).[/dim]")
        _console.print("[dim]install ExifTool for full tag coverage and lossless strip.[/dim]")


# ── viewer / editor (Exif Pilot parity) ─────────────────────────────────────

@exif_app.command("read")
def read_cmd(
    paths: list[Path] = typer.Argument(..., help="Files or directories to read."),
    recursive: bool = typer.Option(False, "--recursive", "-r", help="Descend into directories."),
    group: Optional[str] = typer.Option(None, "--group", "-g", help="Only tags whose group contains this (gps, xmp, exif…)."),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Read every metadata tag (not just the risky ones) — the viewer."""
    try:
        results = read_all(paths, recursive=recursive)
    except EngineError as exc:
        raise _fail(exc) from exc
    if group:
        needle = group.lower()
        for result in results:
            result.findings = [f for f in result.findings if needle in (f.group or "").lower()]
    if as_json:
        _console.print_json(_json.dumps([r.as_dict() for r in results]))
        return
    _render(results)


def _parse_assignments(pairs: list[str]) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for item in pairs:
        if "=" not in item:
            _console.print(f"[red]✗ expected TAG=VALUE, got {item!r}[/red]")
            raise typer.Exit(2)
        key, value = item.split("=", 1)
        if not key.strip():
            _console.print(f"[red]✗ empty tag name in {item!r}[/red]")
            raise typer.Exit(2)
        parsed[key.strip()] = value
    return parsed


@exif_app.command("set")
def set_cmd(
    path: Path = typer.Argument(..., help="File to edit."),
    assignments: list[str] = typer.Argument(..., help="TAG=VALUE pairs, e.g. Artist=Alice."),
    out: Optional[Path] = typer.Option(None, "--out", "-o", help="Write a copy instead of editing the file."),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Write or replace metadata tags (the editor)."""
    parsed = _parse_assignments(assignments)
    try:
        result = set_tags(path, parsed, out=out, in_place=out is None)
    except EngineError as exc:
        raise _fail(exc) from exc
    if as_json:
        _console.print_json(_json.dumps(result.as_dict()))
        return
    _console.print(
        f"[green]● wrote {len(result.applied)} tag(s)[/green] → [bold]{result.out}[/bold] "
        f"[dim]({result.backend}{', ' + result.note if result.note else ''})[/dim]"
    )


@exif_app.command("copy")
def copy_cmd(
    source: Path = typer.Argument(..., help="File whose tags are copied."),
    destination: Path = typer.Argument(..., help="File to write the tags onto."),
    copy_mode: bool = typer.Option(False, "--copy", help="Write a sibling copy instead of editing the destination."),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Copy every tag from one file onto another."""
    try:
        result = copy_tags(source, destination, in_place=not copy_mode)
    except EngineError as exc:
        raise _fail(exc) from exc
    if as_json:
        _console.print_json(_json.dumps(result.as_dict()))
        return
    _console.print(f"[green]● tags copied[/green] {source} → [bold]{result.out}[/bold] [dim]({result.backend})[/dim]")


# ── selective erase (ExifEraser parity) ─────────────────────────────────────

@exif_app.command("erase")
def erase_cmd(
    paths: list[Path] = typer.Argument(..., help="Files or directories to erase."),
    group: list[str] = typer.Option(
        [], "--group", "-g",
        help=f"Metadata family to erase, repeatable: {', '.join(ERASE_GROUPS)} (default: all).",
    ),
    recursive: bool = typer.Option(False, "--recursive", "-r", help="Descend into directories."),
    out: Optional[Path] = typer.Option(None, "--out", "-o", help="Directory for cleaned copies."),
    in_place: bool = typer.Option(False, "--in-place", help="Erase from the files themselves."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would be erased."),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Erase selected metadata families (all, gps, exif, xmp, author, dates)."""
    groups = group or ["all"]
    unknown = [item for item in groups if item not in ERASE_GROUPS]
    if unknown:
        _console.print(f"[red]✗ unknown group(s): {', '.join(unknown)}[/red]")
        raise typer.Exit(2)
    if out is None and not in_place:
        _console.print("[red]✗ choose --out <dir> or --in-place[/red]")
        raise typer.Exit(2)
    if out is not None and in_place:
        _console.print("[red]✗ --out and --in-place are mutually exclusive[/red]")
        raise typer.Exit(2)
    try:
        files = collect_files(paths, recursive=recursive)
    except EngineError as exc:
        raise _fail(exc) from exc

    if dry_run:
        try:
            _render(read_all(files))
        except EngineError as exc:
            raise _fail(exc) from exc
        _console.print(f"[dim]dry run — would erase: {', '.join(groups)}[/dim]")
        return

    results = []
    failures = 0
    for path in files:
        try:
            results.append(erase(path, groups, out=out, in_place=in_place))
        except EngineError as exc:
            _console.print(f"[red]✗ {path}: {exc}[/red]")
            failures += 1
    if as_json:
        _console.print_json(_json.dumps([r.as_dict() for r in results]))
    else:
        table = Table(box=None, show_header=True, padding=(0, 2))
        table.add_column("File", style="bold", no_wrap=True, max_width=38, overflow="ellipsis")
        table.add_column("Wrote", no_wrap=True, max_width=38, overflow="ellipsis")
        table.add_column("Groups", overflow="fold")
        for result in results:
            table.add_row(str(result.path), str(result.out), ", ".join(result.removed))
        if results:
            _console.print(table)
        _console.print(f"[green]● {len(results)} file(s) erased[/green]" + (f" · [red]{failures} failed[/red]" if failures else ""))
    if failures:
        raise typer.Exit(1)


@exif_app.command("export")
def export_cmd(
    path: Path = typer.Argument(..., help="File whose tags to export."),
    out: Optional[Path] = typer.Option(None, "--out", "-o", help="Write JSON here instead of stdout."),
) -> None:
    """Dump every tag as JSON (the 'export catalogue' side of an editor)."""
    try:
        results = read_all([path])
    except EngineError as exc:
        raise _fail(exc) from exc
    payload = _json.dumps([result.as_dict() for result in results], indent=2)
    if out is None:
        _console.print_json(payload)
        return
    if out.exists() and (os.path.samefile(out, path) or out.suffix.lower() in IMAGE_EXTS | OOXML_EXTS | PDF_EXTS):
        raise _fail(f"{out} is a photo or document, not a tag list; choose a .json name")
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(payload, encoding="utf-8")
    except OSError as exc:
        raise _fail(f"could not write {out}: {exc}") from exc
    _console.print(f"[green]● exported[/green] [dim]{out}[/dim]")

