"""navig sessions — finish the Claude Code sessions that are waiting, safely."""

from __future__ import annotations

import json
import sys
from typing import Any

from pathlib import Path

import typer
from navig_sdk import console as ch

from navig_sessions import cdp

CMD = "navig sessions"
app = typer.Typer(
    name="sessions",
    help="Read and finish the Claude Code sessions open in VS Code over CDP.",
    no_args_is_help=True,
    add_completion=False,
)


def _fail(exc: cdp.SessionError) -> None:
    ch.error(str(exc))
    if exc.hint:
        ch.dim(exc.hint)
    raise typer.Exit(1)


def _report_path(value: str) -> Path:
    """A run report path typed by the operator, resolved where they typed it."""
    try:
        from navig.platform.paths import resolve_user_path  # noqa: PLC0415 - standalone fallback

        return resolve_user_path(value)
    except ImportError:  # pragma: no cover - standalone install without core
        import os

        return Path(os.path.expanduser(value)).resolve()


def _json_out(data: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(data, ensure_ascii=False, indent=1) + "\n")


def _handoff():
    """The core Recall hand-off, or None when running standalone without core installed."""
    try:
        from navig.recall import handoff  # noqa: PLC0415

        return handoff
    except ImportError:  # pragma: no cover - standalone install without core
        return None


def _recall_snapshot() -> dict[str, int]:
    """Transcripts as they are BEFORE the nudges — the diff after the run is what changed."""
    h = _handoff()
    if h is None:
        return {}
    return h.snapshot(h.transcript_files())


def _recall_handoff(before: dict[str, int], *, budget: float, settle: float) -> dict[str, Any]:
    h = _handoff()
    if h is None:
        return {"skipped": "navig core not installed (standalone plugin)"}  # pragma: no cover
    try:
        return h.extract_changed(before, budget=budget, settle=settle)
    except Exception as exc:  # noqa: BLE001 — a bank failure never fails the finish run
        return {"skipped": f"{type(exc).__name__}: {exc}"[:300]}


@app.command("list")
def list_sessions(
    cdp_url: str = typer.Option("http://127.0.0.1:9411", "--cdp", help="VS Code CDP endpoint."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Every Claude Code session mounted in VS Code, with its working state."""
    try:
        playwright, page = cdp.attach(cdp_url)
    except cdp.SessionError as exc:
        _fail(exc)
    try:
        sessions = []
        for frame in cdp.claude_frames(page):
            info = cdp.read_frame(frame)
            sessions.append({"title": info.get("title", ""), "working": info.get("working", False),
                             "chars": info.get("chars", 0), "ok": info.get("ok", False),
                             "error": info.get("error", "")})
    finally:
        playwright.stop()
    if json_out:
        _json_out({"ok": True, "mounted": len(sessions), "sessions": sessions})
        return
    ch.console.print(f"{len(sessions)} session(s) mounted")
    for item in sessions:
        state = "[yellow]working[/yellow]" if item["working"] else "[green]idle[/green]"
        if not item["ok"]:
            state = "[dim]not loaded[/dim]"
        ch.console.print(f"  {state}  {item['title'][:90] or '(untitled)'}")


@app.command("finish")
def finish(
    limit: int = typer.Option(5, "--limit", "-l", help="Sessions to finish this run."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Report only; send nothing."),
    wait: float = typer.Option(45.0, "--wait", help="Seconds to wait per session (unused in dry-run)."),
    cdp_url: str = typer.Option("http://127.0.0.1:9411", "--cdp", help="VS Code CDP endpoint."),
    report: str = typer.Option("inbox/sessions-finish-run.json", "--report",
                               help="Where to write the JSON report."),
    extract: bool = typer.Option(True, "--extract/--no-extract",
                                 help="Ingest and extract what changed into the Recall bank (default)."),
    extract_budget: float = typer.Option(1.0, "--extract-budget",
                                         help="USD cap for this run's Recall extraction."),
    settle: float = typer.Option(30.0, "--settle",
                                 help="Seconds to let a just-nudged session write before extracting."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Send one finishing prompt to each idle session (working sessions are skipped).

    Afterwards the sessions that wrote during the run go into the Recall bank — the local
    ingest always runs when reading is on; the model extraction only runs when
    ``recall.extract.remote`` is on and stays inside ``--extract-budget``.
    """
    before = _recall_snapshot() if (extract and not dry_run) else {}
    try:
        result = cdp.finish(cdp=cdp_url, limit=limit, dry_run=dry_run, wait=wait)
    except cdp.SessionError as exc:
        _fail(exc)
    if extract and not dry_run:
        result["recall"] = _recall_handoff(before, budget=extract_budget, settle=settle)
    target = _report_path(report)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    if json_out:
        _json_out(result)
        return
    ch.console.print(f"{result.get('mounted', 0)} mounted · {result.get('finished', 0)} "
                     f"{'would finish' if dry_run else 'finished'}")
    for item in result.get("sessions") or []:
        if item.get("skipped"):
            ch.dim(f"  skip ({item['skipped']}): {item.get('title', '')[:70]}")
        elif item.get("sent"):
            ch.success(f"  sent: {item.get('title', '')[:70]}")
        elif item.get("dry_run"):
            ch.console.print(f"  would finish: {item.get('title', '')[:70]}")
    recall = result.get("recall") or {}
    changed = recall.get("changed_sources", 0)
    if recall.get("skipped") and changed:
        ch.dim(f"recall: {recall['skipped']}")
    elif recall.get("extracted"):
        ex = recall["extracted"]
        ch.success(
            f"recall: {changed} source(s) · {ex['calls']} call(s) · "
            f"${ex['cost_usd']:.4f} · {ex['records_created']} new record(s)"
        )
    ch.dim(f"report: {target}")


@app.command("repath")
def repath_sessions(
    old: str = typer.Argument(None, help="Old project folder."),
    new: str = typer.Argument(None, help="New project folder."),
    map_file: str = typer.Option(None, "--map", help="Tab-separated file with from/to columns."),
    apply: bool = typer.Option(False, "--apply", help="Do it (default: dry run)."),
    live_files: bool = typer.Option(
        False, "--live-files", help="Also edit settings files (close Claude Code and the editor)."
    ),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Make AI chat history follow a project folder that moved."""
    from rich.markup import escape
    from rich.table import Table

    from navig_sessions import repath

    try:
        if map_file:
            pairs = repath.read_map(_report_path(map_file))
        else:
            pairs = [(old or "", new or "")]
        result = repath.run(pairs, apply=apply, live_files=live_files)
    except (repath.RepathError, OSError) as exc:
        ch.error(str(exc))
        raise typer.Exit(1) from exc
    failed = any(a["action"] == "error" for a in result["actions"])
    if json_out:
        _json_out({"ok": not failed, **result})
    elif not result["actions"]:
        ch.console.print("no history found for the old path")
    else:
        table = Table(box=None, show_header=True, padding=(0, 2))
        table.add_column("Store", no_wrap=True)
        table.add_column("Action", no_wrap=True)
        table.add_column("Detail")
        for item in result["actions"]:
            table.add_row(item["store"], item["action"], escape(item["detail"]))
        ch.console.print(table)
        if not apply:
            ch.console.print("[yellow]dry run[/yellow] - add --apply to do it")
        elif result["backup"]:
            ch.console.print(f"backup: {escape(result['backup'])}")
    if failed:
        raise typer.Exit(1)
