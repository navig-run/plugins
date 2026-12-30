"""``navig distribution broadcast`` — the channel pipeline, end to end.

One project owns its content and its state (a workspace directory with
``channel.json``); this plugin owns the flow: schedule → freeze → review card →
approve → publish through NAVIG → receipts → status. Nothing here renders
content and nothing here holds a token.

Exit codes are the contract a scheduled task depends on: ``0`` done · ``1``
refused (nothing to do, guard tripped, policy said no) · ``3`` not sent (NAVIG
could not be reached or its outcome is unknown — the post is still frozen, so
re-running is always safe).
"""

from __future__ import annotations

from typing import Annotated, Any, Optional

import typer
from rich.table import Table

from navig import console_helper as ch

from ..broadcast import calendar as BC
from ..broadcast import schedule as BS
from ..broadcast import staging as BST
from ..broadcast import status as BSTAT
from ..broadcast.workspace import BroadcastWorkspace, WorkspaceError, resolve_workspace

broadcast_app = typer.Typer(
    name="broadcast",
    help="The channel pipeline: schedule, freeze, review, approve, publish, status.",
    no_args_is_help=True,
)

CMD = "navig distribution broadcast"

_WORKSPACE_HELP = (
    "The project workspace that owns the content and state (a directory with "
    "channel.json). Default: $NAVIG_BROADCAST_WORKSPACE, then the legacy channel folder."
)


def _workspace(explicit: Optional[str]) -> BroadcastWorkspace:
    try:
        return resolve_workspace(explicit)
    except WorkspaceError as exc:
        ch.error("No workspace", str(exc))
        raise typer.Exit(BST.EXIT_REFUSED) from exc


def _finish(out: BST.Outcome, as_json: bool, payload: dict[str, Any] | None = None) -> None:
    """Print the outcome and exit with its code — the whole command contract."""
    data = {"ok": out.code == BST.EXIT_OK, "exit": out.code, "lines": out.lines}
    if payload:
        data.update(payload)
    if as_json:
        ch.emit_json(data)
    else:
        for line in out.lines:
            ch.console.print(line)
    if out.code != BST.EXIT_OK:
        raise typer.Exit(out.code)


def _slot(ws: BroadcastWorkspace, slot_id: str) -> dict:
    slot = BS.find_slot(ws, slot_id)
    if slot is None:
        ch.error("No such post", f"{slot_id} is not in {ws.schedule_path.name}")
        raise typer.Exit(BST.EXIT_REFUSED)
    return slot


# ── schedule ────────────────────────────────────────────────────────────────

@broadcast_app.command("plan")
def broadcast_plan(
    workspace: Annotated[Optional[str], typer.Option("--workspace", "-w",
                                                     help=_WORKSPACE_HELP)] = None,
    days: Annotated[int, typer.Option("--days", "-n", help="How many days to show.")] = 14,
    extend: Annotated[bool, typer.Option("--extend",
                                         help="Also extend the calendar to 28 days.")] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Emit the rows as JSON.")] = False,
) -> None:
    """What the channel will post, day by day, and what already shipped."""
    ws = _workspace(workspace)
    if extend:
        BS.build_schedule(ws, days=28)
    rows = BS.build_schedule(ws, days=28)
    posted = BS.posted_ids(ws)
    skipped = BS.skipped_ids(ws)
    current = BS.current_pending(ws)
    current_id = current["slot"]["id"] if current else None
    today = ws.now().date().isoformat()
    view = []
    for slot in rows[:days]:
        if slot["id"] in posted:
            state = "sent"
        elif slot["id"] in skipped:
            state = "skipped"
        elif slot["id"] == current_id:
            state = "current"
        elif slot["day"] < today:
            state = "expired"
        else:
            state = "upcoming"
        view.append({**slot, "label": BS.slot_label(ws, slot), "state": state})
    if as_json:
        ch.emit_json({"channel": ws.channel, "network": ws.network_label, "rows": view})
        return
    ch.header(f"{ws.title_prefix} · {ws.network_label}",
              f"{len(rows)} scheduled · {len(posted)} sent")
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Day", no_wrap=True)
    table.add_column("Time", no_wrap=True)
    table.add_column("Post", style="bold")
    table.add_column("State", no_wrap=True)
    glyph = {"sent": "[green]● sent[/green]", "skipped": "[dim]○ skipped[/dim]",
             "current": "[yellow]● waiting[/yellow]", "expired": "[dim]· expired[/dim]",
             "upcoming": "[dim]· upcoming[/dim]"}
    for row in view:
        table.add_row(row["day"], str(row.get("at", ""))[-5:], row["label"],
                      glyph.get(row["state"], row["state"]))
    ch.console.print(table)
    ch.console.print(f"\n  [dim]Freeze today's post with[/dim] "
                     f"[cyan]{CMD} due[/cyan][dim] · review card goes to your phone[/dim]")


@broadcast_app.command("calendar")
def broadcast_calendar(
    workspace: Annotated[Optional[str], typer.Option("--workspace", "-w",
                                                     help=_WORKSPACE_HELP)] = None,
    days: Annotated[int, typer.Option("--days", "-n", help="How many days to show.")] = 7,
    as_json: Annotated[bool, typer.Option("--json", help="Emit the grid as JSON.")] = False,
) -> None:
    """The cross-network grid: auto, hand-off, blocked or waiting, per post."""
    ws = _workspace(workspace)
    rows = BC.plan(ws, days=days)
    gaps = BC.gaps(rows)
    if as_json:
        ch.emit_json({"channel": ws.channel, "networks": list(BC.NETWORKS),
                      "rows": rows, "gaps": gaps})
        return
    ch.header(f"{ws.title_prefix} · {ws.network_label}", "cross-network plan")
    for line in BC.render(rows):
        ch.console.print(line)
    if gaps:
        ch.console.print("")
        for gap in gaps[:8]:
            ch.console.print(f"  [yellow]![/yellow] {gap}")


@broadcast_app.command("due")
def broadcast_due(
    workspace: Annotated[Optional[str], typer.Option("--workspace", "-w",
                                                     help=_WORKSPACE_HELP)] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run",
                                          help="Show what is due; freeze nothing.")] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Emit the result as JSON.")] = False,
) -> None:
    """Freeze the newest post that is due and send the review card.

    The scheduled task's verb: it never publishes. Approval is a human tap.
    """
    ws = _workspace(workspace)
    due = BS.due_slots(ws)
    if not due:
        BST.expire_stale(ws)
        _finish(BST.Outcome(0, ["  nothing due"]), as_json)
        return
    slot = due[-1]  # a missed week previews/queues the newest post, not seven
    if dry_run:
        out = BST.send_slot(ws, slot, dry=True)
    else:
        out = BST.freeze(ws, slot)
    _finish(out, as_json, {"slot": slot["id"]})


@broadcast_app.command("freeze")
def broadcast_freeze(
    slot_id: Annotated[str, typer.Argument(help="Post id, e.g. 2026-12-01-tx-006")],
    workspace: Annotated[Optional[str], typer.Option("--workspace", "-w",
                                                     help=_WORKSPACE_HELP)] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit the result as JSON.")] = False,
) -> None:
    """Freeze one named post for review — the artifact is now fixed."""
    ws = _workspace(workspace)
    _finish(BST.freeze(ws, _slot(ws, slot_id)), as_json, {"slot": slot_id})


# ── review ──────────────────────────────────────────────────────────────────

@broadcast_app.command("card")
def broadcast_card(
    workspace: Annotated[Optional[str], typer.Option("--workspace", "-w",
                                                     help=_WORKSPACE_HELP)] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit the result as JSON.")] = False,
) -> None:
    """Re-send the review card for the waiting post."""
    ws = _workspace(workspace)
    _finish(BST.resend_card(ws), as_json)


@broadcast_app.command("edit")
def broadcast_edit(
    file: Annotated[Optional[str], typer.Argument(
        help="Caption file (UTF-8) — the card appends it as the last argument.")] = None,
    workspace: Annotated[Optional[str], typer.Option("--workspace", "-w",
                                                     help=_WORKSPACE_HELP)] = None,
    caption: Annotated[Optional[str], typer.Option("--caption",
                                                   help="The new caption, inline.")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit the envelope as JSON.")] = False,
) -> None:
    """Replace the waiting post's caption and re-freeze it (a new version).

    The card's ✏️ Edit button runs this with a caption file; the new card
    payload is printed as the last line of stdout, which is what the card reads.
    """
    ws = _workspace(workspace)
    if caption is not None:
        out = BST.apply_caption(ws, caption)
    elif file:
        out = BST.apply_caption_file(ws, file)
    else:
        ch.error("Nothing to apply", "pass --caption or a caption file")
        raise typer.Exit(BST.EXIT_REFUSED)
    if as_json:
        ch.emit_json({"ok": out.code == BST.EXIT_OK, "exit": out.code, "lines": out.lines})
    else:
        for line in out.lines:
            ch.console.print(line)
    if out.payload is not None:
        ch.emit_json(out.payload)  # the card's contract: JSON on the last line
    if out.code != BST.EXIT_OK:
        raise typer.Exit(out.code)


@broadcast_app.command("regenerate")
def broadcast_regenerate(
    workspace: Annotated[Optional[str], typer.Option("--workspace", "-w",
                                                     help=_WORKSPACE_HELP)] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit the envelope as JSON.")] = False,
) -> None:
    """Rewrite the waiting post's body from the project's own context (NAVIG's LLM)."""
    ws = _workspace(workspace)
    out = BST.regenerate(ws)
    if as_json:
        ch.emit_json({"ok": out.code == BST.EXIT_OK, "exit": out.code, "lines": out.lines})
    else:
        for line in out.lines:
            ch.console.print(line)
    if out.payload is not None:
        ch.emit_json(out.payload)
    if out.code != BST.EXIT_OK:
        raise typer.Exit(out.code)


@broadcast_app.command("skip")
def broadcast_skip(
    workspace: Annotated[Optional[str], typer.Option("--workspace", "-w",
                                                     help=_WORKSPACE_HELP)] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit the result as JSON.")] = False,
) -> None:
    """Abandon the waiting post — nothing is sent, the day is closed."""
    ws = _workspace(workspace)
    _finish(BST.skip(ws), as_json)


# ── approval ────────────────────────────────────────────────────────────────

@broadcast_app.command("approve")
def broadcast_approve(
    workspace: Annotated[Optional[str], typer.Option("--workspace", "-w",
                                                     help=_WORKSPACE_HELP)] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run",
                                          help="Run every guard, send nothing.")] = False,
    expect_hash: Annotated[Optional[str], typer.Option(
        "--expect-hash",
        help="Refuse unless the waiting post is this exact content hash (what the card showed).")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit the result as JSON.")] = False,
) -> None:
    """Publish the frozen post through NAVIG — exactly the bytes that were reviewed."""
    ws = _workspace(workspace)
    out = BST.approve(ws, dry=dry_run, expect_hash=expect_hash)
    _finish(out, as_json)


@broadcast_app.command("send")
def broadcast_send(
    slot_id: Annotated[str, typer.Argument(help="Post id, e.g. 2026-12-01-tx-006")],
    workspace: Annotated[Optional[str], typer.Option("--workspace", "-w",
                                                     help=_WORKSPACE_HELP)] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run",
                                          help="Show the caption; send nothing.")] = False,
    force: Annotated[bool, typer.Option("--force",
                                        help="Send even when this post already has a receipt.")] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Emit the result as JSON.")] = False,
) -> None:
    """Freeze and publish one named post in a single step (operator override)."""
    ws = _workspace(workspace)
    slot = _slot(ws, slot_id)
    if slot_id in BS.posted_ids(ws) and not force:
        _finish(BST.Outcome(BST.EXIT_REFUSED,
                            [f"  already posted {slot_id} — refusing (use --force)"]), as_json)
        return
    _finish(BST.send_slot(ws, slot, dry=dry_run), as_json, {"slot": slot_id})


# ── state ───────────────────────────────────────────────────────────────────

@broadcast_app.command("status")
def broadcast_status(
    content_id: Annotated[Optional[str], typer.Argument(
        help="A content id, e.g. schema:wave1:2026-12-01-tx-006")] = None,
    workspace: Annotated[Optional[str], typer.Option("--workspace", "-w",
                                                     help=_WORKSPACE_HELP)] = None,
    ledger: Annotated[bool, typer.Option("--ledger",
                                         help="The channel's own ledger instead of one post.")] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Emit the envelope as JSON.")] = False,
) -> None:
    """Publication state: one content id, or the whole channel ledger."""
    ws = _workspace(workspace)
    if content_id is None and not ledger:
        ledger = True
    if ledger:
        summary = BSTAT.receipt_summary(ws)
        if as_json:
            ch.emit_json(summary)
            return
        ch.header(f"{ws.title_prefix} · {ws.network_label}", "ledger")
        counts = summary["counts"]
        ch.console.print(
            f"  {summary['schedule_days']} scheduled · {counts.get('sent', 0)} sent · "
            f"{counts.get('skipped', 0)} skipped · {counts.get('upcoming', 0)} upcoming · "
            f"{summary['posted']} receipts")
        if summary["pending"]:
            ch.console.print(f"  [yellow]● waiting for review[/yellow] "
                             f"{summary['pending']} → [cyan]{CMD} approve[/cyan]")
        transport = summary["transport"]
        target = transport["target"]
        ch.console.print(
            f"  [dim]transport: "
            f"{'enabled' if transport['enabled'] else 'disabled'} · "
            f"target {target or 'not connected'}[/dim]")
        for row in summary["receipts"]:
            ch.console.print(f"  [dim]{row.get('at', '')[:16]} · {row.get('id')} · "
                             f"msg {row.get('message_id')}[/dim]")
        return
    envelope = BSTAT.snapshot(ws, content_id)
    if as_json:
        ch.emit_json(envelope)
    else:
        for line in BSTAT.render(envelope):
            ch.console.print(line)
    code = BSTAT.code_for(envelope)
    if code != BSTAT.FOUND:
        raise typer.Exit(code)


# ── pin ─────────────────────────────────────────────────────────────────────

@broadcast_app.command("pin")
def broadcast_pin(
    workspace: Annotated[Optional[str], typer.Option("--workspace", "-w",
                                                     help=_WORKSPACE_HELP)] = None,
    repo: Annotated[Optional[str], typer.Option("--repo",
        help="The navig checkout to snapshot. Default: $NAVIG_REPO, then the repo "
             "the current pin came from.")] = None,
    ref: Annotated[str, typer.Option("--ref", help="The commit to pin.")] = "origin/main",
    no_fetch: Annotated[bool, typer.Option("--no-fetch",
        help="Pin the ref as the checkout already knows it.")] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Emit the result as JSON.")] = False,
) -> None:
    """Snapshot the navig code the workspace's jobs import into <workspace>/_pin/site."""
    from pathlib import Path

    from ..broadcast import pin as BP

    ws = _workspace(workspace)
    try:
        source = BP.resolve_repo(Path(ws.path), repo)
        result = BP.pin(Path(ws.path), source, ref, fetch=not no_fetch)
    except BP.PinError as exc:
        if as_json:
            ch.emit_json({"ok": False, "exit": BST.EXIT_REFUSED, "error": str(exc)})
        else:
            ch.error("Pin not changed", str(exc))
        raise typer.Exit(BST.EXIT_REFUSED) from exc
    if as_json:
        ch.emit_json({"ok": True, "exit": BST.EXIT_OK, "sha": result.sha, "ref": result.ref,
                      "repo": str(result.repo), "site": str(result.site)})
    else:
        ch.console.print(f"pin: navig {result.sha} ({result.ref}) → {result.site}")
