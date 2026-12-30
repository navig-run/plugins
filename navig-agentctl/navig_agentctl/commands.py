"""``navig agentctl`` — the Agent Control Center from the terminal.

Read-only Observer verbs mirroring the deck routes. Tables follow the house
style (Rich, one wrappable column, semantic glyphs); anything a script might
parse also offers ``--json``.
"""

from __future__ import annotations

import json
from typing import Any

import typer

agentctl_app = typer.Typer(
    name="agentctl",
    help="Agent Control Center: sessions, worktrees, tasks & the Agent Monitor (runs, hooks).",
    no_args_is_help=True,
)


def _print_json(data: Any) -> None:
    typer.echo(json.dumps(data, indent=2, default=str))


def _table(headers: list[str], rows: list[list[str]], no_wrap: set[int] | None = None):
    from navig.console_helper import Table, console

    table = Table(box=None, show_header=True, padding=(0, 2))
    nw = no_wrap or set()
    for i, h in enumerate(headers):
        table.add_column(h, no_wrap=i in nw)
    for row in rows:
        table.add_row(*row)
    console.print(table)


def _state_glyph(state: str) -> str:
    return {
        "active": "[green]● active[/green]",
        "idle": "[dim]○ idle[/dim]",
        "young": "[cyan]◐ young[/cyan]",
        "stale": "[red]✗ stale[/red]",
    }.get(state, f"[dim]? {state or 'unknown'}[/dim]")


@agentctl_app.command("sessions")
def sessions_cmd(
    project: str = typer.Option("", "--project", "-p", help="Filter by project label substring."),
    json_out: bool = typer.Option(False, "--json", help="Output as JSON."),
):
    """Live agent sessions (who is working where, idle or active)."""
    from navig_agentctl.snapshots import session_snapshot

    rows = session_snapshot()
    if project:
        rows = [r for r in rows if project.lower() in (r.get("project") or "").lower()]
    if json_out:
        _print_json(rows)
        return
    if not rows:
        typer.echo("No agent sessions found.")
        return
    _table(
        ["State", "Session", "Project", "Owner", "Mem", "Reason"],
        [
            [
                _state_glyph(r["state"]),
                (r["session_id"] or "")[:12],
                (r.get("project") or "")[:28],
                (r.get("owner") or "")[:16],
                f"{r.get('mem_mb') or 0:.0f}MB",
                (r.get("reason") or "")[:40],
            ]
            for r in rows
        ],
        no_wrap={0, 1, 4},
    )
    typer.echo(f"\n{len(rows)} session(s). Next: navig agentctl worktrees --project <path>")


@agentctl_app.command("worktrees")
def worktrees_cmd(
    project: str = typer.Option(".", "--project", "-p", help="Repo path (default: current directory)."),
    conflicts: bool = typer.Option(False, "--conflicts", help="Also run the pairwise conflict radar."),
    json_out: bool = typer.Option(False, "--json", help="Output as JSON."),
):
    """Git worktrees of a repo: branch, ahead/behind, dirty, last commit."""
    from navig_agentctl.snapshots import conflict_pairs, worktree_snapshot

    # Typed paths follow the operator: resolve against the invocation cwd, never
    # the process cwd (navig chdirs into the active space).
    from navig.platform.paths import resolve_user_path

    root = resolve_user_path(project)
    if not root.exists():
        typer.echo(f"Path not found: {root}")
        raise typer.Exit(1)
    wts = worktree_snapshot(root)
    pairs = conflict_pairs(root) if conflicts else []
    if json_out:
        _print_json({"project": str(root), "worktrees": wts, "conflicts": pairs})
        return
    if not wts:
        typer.echo(f"No worktrees found under {root}")
        return
    _table(
        ["Worktree", "Branch", "±", "Dirty", "Last commit"],
        [
            [
                w["name"][:28],
                (w["branch"] or "detached")[:24],
                f"+{w['ahead']}/-{w['behind']}",
                "[yellow]●[/yellow]" if w["dirty"] else "[dim]○[/dim]",
                (w["last_commit"]["subject"] or "")[:36],
            ]
            for w in wts
        ],
        no_wrap={2, 3},
    )
    if conflicts:
        if not pairs:
            typer.echo("\n[green]No merge conflicts across worktrees.[/green]")
        else:
            _table(
                ["A", "B", "Status"],
                [
                    [p.get("a", "")[:18], p.get("b", "")[:18], p.get("status", "")[:20]]
                    for p in pairs
                ],
                no_wrap={2},
            )
    typer.echo(f"\n{len(wts)} worktree(s). Next: navig agentctl tasks")


@agentctl_app.command("tasks")
def tasks_cmd(
    source: str = typer.Option("", "--source", "-s", help="Filter: board | work."),
    json_out: bool = typer.Option(False, "--json", help="Output as JSON."),
):
    """Unified tasks from the board and the work queue."""
    from navig_agentctl.snapshots import task_snapshot

    rows = task_snapshot()
    if source:
        rows = [r for r in rows if r.get("source") == source]
    if json_out:
        _print_json(rows)
        return
    if not rows:
        typer.echo("No task records found.")
        return
    _table(
        ["Ref", "Source", "Status", "Title", "Owner"],
        [
            [
                r["ref"][:26],
                r["source"],
                (r["status"] or "")[:10],
                (r["title"] or "")[:40],
                (r["owner"] or "")[:16],
            ]
            for r in rows
        ],
        no_wrap={0, 1, 2},
    )
    typer.echo(f"\n{len(rows)} task(s). Next: navig agentctl sessions")


def _binding_count() -> int:
    """Active task claims for the status overview (store down → 0, never raise)."""
    try:
        from navig_agentctl.registry import get_agentctl_store

        return len(get_agentctl_store().bindings(active_only=True))
    except Exception:  # noqa: BLE001 — status must not die over the ledger
        return 0


@agentctl_app.command("status")
def status_cmd(
    json_out: bool = typer.Option(False, "--json", help="Output as JSON."),
):
    """One-line overview: sessions, worktrees (cwd repo), tasks."""
    from navig_agentctl.snapshots import session_snapshot, task_snapshot, worktree_snapshot

    from navig.platform.paths import invocation_cwd

    sessions = session_snapshot()
    tasks = task_snapshot()
    wts = worktree_snapshot(invocation_cwd())
    active = sum(1 for s in sessions if s["state"] == "active")
    blocked = sum(1 for t in tasks if t.get("gate") == "waiting")
    summary = {
        "sessions_total": len(sessions),
        "sessions_active": active,
        "worktrees": len(wts),
        "tasks_total": len(tasks),
        "tasks_waiting": blocked,
        "bindings_active": _binding_count(),
    }
    if json_out:
        _print_json(summary)
        return
    _table(
        ["Metric", "Value"],
        [
            ["Sessions (active / total)", f"{active} / {len(sessions)}"],
            ["Worktrees (this repo)", str(len(wts))],
            ["Tasks (waiting / total)", f"{blocked} / {len(tasks)}"],
            ["Active task claims", str(summary["bindings_active"])],
        ],
        no_wrap={1},
    )
    typer.echo("\nNext: navig agentctl sessions  ·  worktrees --project <path>  ·  tasks")


@agentctl_app.command("bindings")
def bindings_cmd(
    all_rows: bool = typer.Option(False, "--all", help="Include released bindings (the ledger)."),
    json_out: bool = typer.Option(False, "--json", help="Output as JSON."),
):
    """Active task <-> session claims (one claim per task — no duplicate execution)."""
    from navig_agentctl.registry import get_agentctl_store

    rows = get_agentctl_store().bindings(active_only=not all_rows)
    if json_out:
        _print_json(rows)
        return
    if not rows:
        typer.echo("No active task claims." if not all_rows else "No binding history.")
        typer.echo("Claim one: navig agentctl bind board:<id> --session <session-id>")
        return
    _table(
        ["Task", "Session", "Bound", "Released", "Note"],
        [
            [
                r["task_ref"][:34],
                r["session_id"][:24],
                (r["bound_at"] or "")[:19],
                (r["released_at"] or "")[:19] if all_rows else "",
                (r.get("note") or "")[:28],
            ]
            for r in rows
        ],
        no_wrap={0},
    )
    typer.echo(
        f"{len(rows)} claim(s). Next: navig agentctl sessions (who holds it) "
        "· unbind <task-ref> to release"
    )


@agentctl_app.command("bind")
def bind_cmd(
    task_ref: str = typer.Argument(..., help="board:<id> or work:<slug>"),
    session: str = typer.Option(..., "--session", "-s", help="Session id holding the task."),
    note: str = typer.Option("", "--note", help="Optional free-text note (max 300 chars)."),
    json_out: bool = typer.Option(False, "--json", help="Output as JSON."),
):
    """Claim a task for a session. Rebinding MOVES the owner (one claim per task)."""
    import re as _re

    from navig.console_helper import console
    from navig_agentctl.registry import get_agentctl_store

    if not _re.fullmatch(r"(?:board|work):[A-Za-z0-9._-]{1,120}", task_ref):
        typer.echo("task_ref must look like 'board:<id>' or 'work:<slug>'")
        raise typer.Exit(1)
    if not session.strip() or any(ord(c) < 32 for c in session):
        typer.echo("session must be a non-empty id without control characters")
        raise typer.Exit(1)
    if len(note) > 300:
        typer.echo("note must be at most 300 chars")
        raise typer.Exit(1)
    store = get_agentctl_store()
    store.bind(task_ref, session.strip(), note=note)
    binding = store.binding_for(task_ref)
    if json_out:
        _print_json(binding)
        return
    console.print(f"[green]✓[/green] claimed {task_ref} for {session.strip()}")
    typer.echo("Next: navig agentctl bindings  · unbind to release")


@agentctl_app.command("unbind")
def unbind_cmd(
    task_ref: str = typer.Argument(..., help="board:<id> or work:<slug>"),
    json_out: bool = typer.Option(False, "--json", help="Output as JSON."),
):
    """Release a task claim (the ledger keeps the history)."""
    import re as _re

    from navig.console_helper import console
    from navig_agentctl.registry import get_agentctl_store

    if not _re.fullmatch(r"(?:board|work):[A-Za-z0-9._-]{1,120}", task_ref):
        typer.echo("task_ref must look like 'board:<id>' or 'work:<slug>'")
        raise typer.Exit(1)
    store = get_agentctl_store()
    was = store.binding_for(task_ref) is not None
    store.release(task_ref)
    if json_out:
        _print_json({"ok": True, "released": was, "task_ref": task_ref})
        return
    if was:
        console.print(f"[green]✓[/green] released {task_ref}")
    else:
        console.print(f"[yellow]○[/yellow] no active claim on {task_ref}")
    typer.echo("Next: navig agentctl bindings --all (ledger)")


# ── Session lanes: the four-column conductor ─────────────────────────────────


def _fail(exc: Exception, json_out: bool) -> None:
    """Typed failure, never a traceback in the operator's terminal."""
    code = getattr(exc, "code", "ERROR")
    message = getattr(exc, "message", str(exc))
    details = getattr(exc, "details", {}) or {}
    if json_out:
        _print_json({"ok": False, "error": {"code": code, "message": message, "details": details}})
    else:
        from navig.console_helper import console

        console.print(f"[red]✗ {code}[/red] {message}")
    raise typer.Exit(1)


def _attach_ide(port: int, product: str, json_out: bool):
    from navig_agentctl import conductor, vscode

    try:
        return conductor.attach_ide(port=port, product=product)
    except vscode.VSCodeError as exc:
        _fail(exc, json_out)
        raise


def _store():
    from navig_agentctl.registry import get_agentctl_store

    return get_agentctl_store()


def _print_board(data: dict) -> None:
    from navig.console_helper import console

    for lane in ("building", "in_process", "review", "later"):
        label = {
            "building": "Building",
            "in_process": "In Process",
            "review": "Review",
            "later": "Later",
        }[lane]
        items = data["lanes"][lane]
        console.print(f"\n[bold]{label}[/bold]  [dim]{len(items)}[/dim]")
        if not items:
            console.print("  [dim]empty[/dim]")
            continue
        rows = []
        for item in items:
            verdict = item.get("review") or {}
            if verdict:
                status = (
                    "[green]SESSION CAN BE CLOSED SAFELY[/green]"
                    if verdict.get("verdict") == "safe_to_close"
                    else f"[red]{str(verdict.get('statement') or 'blocked')[:64]}[/red]"
                )
            else:
                status = (item.get("detail") or "")[:48] or "[dim]—[/dim]"
            rows.append(
                [
                    str(item.get("title") or "")[:46],
                    (item.get("session_id") or "")[:8] or "[dim]—[/dim]",
                    status,
                ]
            )
        _table(["Session", "Id", "State"], rows, no_wrap={1})
    wip = data["wip"]
    console.print(
        f"\nWIP {wip['active']}/{wip['limit']}"
        + (" [red](over limit)[/red]" if wip.get("over_limit") else "")
        + f"  ·  next: {data['next_action']}"
    )


@agentctl_app.command("lanes")
def lanes_cmd(
    scan: bool = typer.Option(False, "--scan", help="Refresh the board from the VS Code window first."),
    port: int = typer.Option(0, "--port", help="CDP port of the VS Code window (default: discover)."),
    product: str = typer.Option("", "--product", help="Require this IDE product (vscode, cursor, …)."),
    limit: int = typer.Option(5, "--limit", help="Max sessions actually running in column 2 (default 5)."),
    json_out: bool = typer.Option(False, "--json", help="Output as JSON."),
):
    """The four-column board: Building · In Process (WIP) · Review · Later."""
    from navig_agentctl import conductor

    store = _store()
    if scan:
        ide = _attach_ide(port, product, json_out)
        try:
            conductor.sync_board(ide, store)
        except Exception as exc:  # noqa: BLE001 — typed error surface
            _fail(exc, json_out)
        finally:
            ide.disconnect()
    data = conductor.board(store, wip_limit=limit)
    if json_out:
        _print_json({"ok": True, "board": data})
        return
    _print_board(data)


@agentctl_app.command("scan")
def scan_cmd(
    port: int = typer.Option(0, "--port", help="CDP port of the VS Code window (default: discover)."),
    product: str = typer.Option("", "--product", help="Require this IDE product."),
    json_out: bool = typer.Option(False, "--json", help="Output as JSON."),
):
    """Read the four editor columns into the lane ledger (read-only)."""
    from navig_agentctl import conductor

    store = _store()
    ide = _attach_ide(port, product, json_out)
    try:
        snapshot = conductor.sync_board(ide, store)
    except Exception as exc:  # noqa: BLE001
        _fail(exc, json_out)
        return
    finally:
        ide.disconnect()
    if json_out:
        _print_json(
            {
                "ok": True,
                "items": len(snapshot["items"]),
                "layout": snapshot["layout"],
                "board": conductor.board(store),
            }
        )
        return
    data = conductor.board(store)
    from navig.console_helper import console

    console.print(
        f"[green]✓[/green] {len(snapshot['items'])} session tab(s) read from "
        f"{len(snapshot['layout']['groups'])} editor column(s)"
    )
    _print_board(data)


@agentctl_app.command("dispatch")
def dispatch_cmd(
    limit: int = typer.Option(5, "--limit", help="Max sessions actually running in column 2 (default 5)."),
    max_dispatches: int = typer.Option(0, "--max", help="Dispatch at most N (0 = fill the budget)."),
    yes: bool = typer.Option(False, "--yes", help="Actually send the finish prompt (default: dry run)."),
    only: list[str] = typer.Option(None, "--only", help="Only tabs whose title contains this (repeatable)."),
    port: int = typer.Option(0, "--port", help="CDP port of the VS Code window."),
    product: str = typer.Option("", "--product", help="Require this IDE product."),
    json_out: bool = typer.Option(False, "--json", help="Output as JSON."),
):
    """Send the finish instruction to Building sessions, up to the WIP budget."""
    from navig_agentctl import conductor

    store = _store()
    ide = _attach_ide(port, product, json_out)
    try:
        report = conductor.dispatch(
            ide,
            store,
            limit=limit,
            dry_run=not yes,
            max_dispatches=max_dispatches,
            only=only,
        )
    except Exception as exc:  # noqa: BLE001
        _fail(exc, json_out)
        return
    finally:
        ide.disconnect()
    if json_out:
        _print_json({"ok": True, "report": report})
        return
    from navig.console_helper import console

    if report["dry_run"]:
        for plan in report["planned"]:
            console.print(f"[dim]would dispatch[/dim] {plan['title']}")
        for skipped in report["skipped"]:
            console.print(f"[yellow]skip[/yellow] {skipped.get('title', '')} ({skipped['reason']})")
        console.print("[dim]dry run — re-run with --yes to send[/dim]")
        return
    for done in report["dispatched"]:
        console.print(f"[green]✓[/green] dispatched {done['title']} ({done['session_id'][:8]})")
        move = done.get("tab_moved") or {}
        if move.get("moved"):
            console.print(
                f"  [dim]moved to column {int(move['to_group']) + 1} "
                f"via {move.get('method', '?')} in {move.get('seconds', 0)}s[/dim]"
            )
        else:
            console.print(
                f"  [yellow]tab not moved[/yellow] ({move.get('reason', 'unknown')}) — "
                "ledger lane is In Process"
            )
    for skipped in report["skipped"]:
        if skipped.get("title"):
            console.print(f"[yellow]skip[/yellow] {skipped['title']} ({skipped['reason']})")
    console.print(
        f"\nWIP {report['wip']['active']}/{report['wip']['limit']}. "
        "Next: navig agentctl conduct --yes"
    )


@agentctl_app.command("observe")
def observe_cmd(
    port: int = typer.Option(0, "--port", help="CDP port of the VS Code window."),
    product: str = typer.Option("", "--product", help="Require this IDE product."),
    json_out: bool = typer.Option(False, "--json", help="Output as JSON."),
):
    """Settle finished In Process turns into Review (a dispatched message is not done)."""
    from navig_agentctl import conductor

    store = _store()
    ide = _attach_ide(port, product, json_out)
    try:
        report = conductor.observe(ide, store)
    except Exception as exc:  # noqa: BLE001
        _fail(exc, json_out)
        return
    finally:
        ide.disconnect()
    if json_out:
        _print_json({"ok": True, "report": report, "board": conductor.board(store)})
        return
    from navig.console_helper import console

    for row in report["settled"]:
        console.print(f"[green]✓[/green] settled {row['title']}")
    for row in report["waiting"]:
        console.print(f"[dim]○ waiting[/dim] {row['title']} ({row['reason']})")
    for row in report["unresolved"]:
        console.print(f"[yellow]? unresolved[/yellow] {row.get('title', '')} ({row['reason']})")
    console.print("\nNext: navig agentctl review")


@agentctl_app.command("review")
def review_cmd(
    item: str = typer.Argument("", help="Item id or session id (omit = unreviewed Review cards)."),
    review_all: bool = typer.Option(False, "--all", help="Review every card, not only Review."),
    move: bool = typer.Option(False, "--move", help="Also move the tab into its verdict's column."),
    port: int = typer.Option(0, "--port", help="CDP port of the VS Code window."),
    product: str = typer.Option("", "--product", help="Require this IDE product."),
    json_out: bool = typer.Option(False, "--json", help="Output as JSON."),
):
    """Run the review engine; the verdict is SESSION CAN BE CLOSED SAFELY or why not."""
    from navig_agentctl import conductor

    store = _store()
    ide = _attach_ide(port, product, json_out) if move else None
    items = [item] if item else []
    if item:
        row = store.lane(item) or next(
            (r for r in store.lanes() if r.get("session_id") == item), None
        )
        if row is None:
            typer.echo(f"Unknown item: {item}")
            raise typer.Exit(1)
        items = [str(row["item_id"])]
    try:
        reviews = conductor.review_items(
            store, item_ids=items, review_all=review_all, ide=ide, move=move
        )
    except Exception as exc:  # noqa: BLE001
        _fail(exc, json_out)
        return
    finally:
        if ide is not None:
            ide.disconnect()
    if json_out:
        _print_json({"ok": True, "reviews": reviews})
        return
    from navig.console_helper import console

    for verdict in reviews:
        color = "green" if verdict["verdict"] == "safe_to_close" else "red"
        summary = verdict.get("summary") or {}
        console.print(f"[{color}]{verdict['statement']}[/{color}]")
        if summary.get("headline"):
            console.print(f"[bold]{summary['headline']}[/bold]")
        if summary.get("about"):
            console.print(f"  [dim]{summary['about']}[/dim]")
        for bullet in (summary.get("bullets") or [])[:6]:
            console.print(f"  [green]•[/green] {bullet}")
        if summary.get("verified"):
            console.print(f"  [dim]verified · {summary['verified']}[/dim]")
        if summary.get("remaining"):
            console.print(f"  [yellow]remaining · {summary['remaining']}[/yellow]")
        for blocker in verdict["blockers"]:
            console.print(f"  [dim]{blocker['code']}[/dim] {blocker['message']}")
        moved = verdict.get("tab_move") or {}
        if moved.get("moved"):
            console.print(
                f"  [dim]filed in column {int(moved['to_group']) + 1} "
                f"via {moved.get('method', '?')}[/dim]"
            )
        elif moved:
            console.print(f"  [yellow]tab not moved[/yellow] ({moved.get('reason', 'unknown')})")
        opened = verdict.get("card_open") or {}
        if opened.get("opened"):
            console.print(f"  [dim]card · {verdict.get('card_path')}[/dim]")
    if not reviews:
        console.print("[dim]nothing to review[/dim]")
    console.print("\nNext: navig agentctl lanes")


@agentctl_app.command("conduct")
def conduct_cmd(
    limit: int = typer.Option(5, "--limit", help="Max sessions actually running in column 2 (default 5)."),
    max_dispatches: int = typer.Option(5, "--max-dispatches", help="Dispatch at most N this run."),
    max_minutes: float = typer.Option(20.0, "--max-minutes", help="Time ceiling for this run."),
    attempts: int = typer.Option(3, "--attempts", help="Close attempts allowed per card."),
    yes: bool = typer.Option(False, "--yes", help="Actually run it (default: plan only)."),
    only: list[str] = typer.Option(None, "--only", help="Only tabs whose title contains this (repeatable)."),
    port: int = typer.Option(0, "--port", help="CDP port of the VS Code window."),
    product: str = typer.Option("", "--product", help="Require this IDE product."),
    json_out: bool = typer.Option(False, "--json", help="Output as JSON."),
):
    """The process: organize the columns, start work, wait, review, repeat — bounded."""
    from navig_agentctl import conductor

    store = _store()
    ide = _attach_ide(port, product, json_out)
    try:
        report = conductor.conduct(
            ide,
            store,
            limit=limit,
            max_dispatches=max_dispatches,
            max_minutes=max_minutes,
            dry_run=not yes,
            only=only,
            attempts_cap=attempts,
        )
    except Exception as exc:  # noqa: BLE001
        _fail(exc, json_out)
        return
    finally:
        ide.disconnect()
    if json_out:
        _print_json({"ok": True, "report": report})
        return
    from navig.console_helper import console

    for round_ in report["dispatch"]:
        for done in round_.get("dispatched", []):
            console.print(f"[green]✓[/green] dispatched {done['title']}")
    for verdict in report["reviews"]:
        color = "green" if verdict["verdict"] == "safe_to_close" else "red"
        console.print(f"[{color}]{verdict['statement']}[/{color}]")
        summary = verdict.get("summary") or {}
        if summary.get("headline"):
            console.print(f"  [bold]{summary['headline']}[/bold]")
        for bullet in (summary.get("bullets") or [])[:4]:
            console.print(f"  [green]•[/green] {bullet}")
        for blocker in verdict["blockers"]:
            console.print(f"  [dim]{blocker['code']}[/dim] {blocker['message']}")
    if report["dry_run"]:
        console.print("[dim]dry run — re-run with --yes to execute[/dim]")
    _print_board(report["board"])


@agentctl_app.command("nudge")
def nudge_cmd(
    max_attempts: int = typer.Option(2, "--max-attempts", help="Nudges allowed per card."),
    yes: bool = typer.Option(False, "--yes", help="Actually send the nudge (default: plan only)."),
    only: list[str] = typer.Option(None, "--only", help="Only tabs whose title contains this (repeatable)."),
    port: int = typer.Option(0, "--port", help="CDP port of the VS Code window."),
    product: str = typer.Option("", "--product", help="Require this IDE product."),
    json_out: bool = typer.Option(False, "--json", help="Output as JSON."),
):
    """Ask a session that stopped without SESSION CLOSED to finish and close itself."""
    from navig_agentctl import conductor

    store = _store()
    ide = _attach_ide(port, product, json_out)
    try:
        report = conductor.nudge(
            ide, store, max_attempts=max_attempts, dry_run=not yes, only=only
        )
    except Exception as exc:  # noqa: BLE001
        _fail(exc, json_out)
        return
    finally:
        ide.disconnect()
    if json_out:
        _print_json({"ok": True, "report": report})
        return
    from navig.console_helper import console

    for plan in report["planned"]:
        console.print(f"[dim]would nudge[/dim] {plan['title']} (attempt {plan['attempt']})")
    for done in report["nudged"]:
        console.print(f"[green]✓[/green] nudged {done['title']} (attempt {done['attempt']})")
    for skipped in report["skipped"]:
        console.print(f"[yellow]skip[/yellow] {skipped.get('title', '')} ({skipped['reason']})")
    if report["dry_run"]:
        console.print("[dim]dry run — re-run with --yes to send[/dim]")


@agentctl_app.command("resolve")
def resolve_cmd(
    limit: int = typer.Option(5, "--limit", help="Max sessions actually running in column 2 (default 5)."),
    max_minutes: float = typer.Option(120.0, "--max-minutes", help="Time ceiling for this run."),
    max_dispatches: int = typer.Option(0, "--max-dispatches", help="Dispatch at most N (0 = no cap)."),
    attempts: int = typer.Option(3, "--attempts", help="Close attempts allowed per card."),
    yes: bool = typer.Option(False, "--yes", help="Actually run it (default: plan only)."),
    only: list[str] = typer.Option(None, "--only", help="Only tabs whose title contains this (repeatable)."),
    port: int = typer.Option(0, "--port", help="CDP port of the VS Code window."),
    product: str = typer.Option("", "--product", help="Require this IDE product."),
    json_out: bool = typer.Option(False, "--json", help="Output as JSON."),
):
    """Resolve EVERY card: dispatch Building, nudge until SESSION CLOSED, review, repeat.

    The loop ends only when Building is empty and nothing is in flight, when no further
    nudge is allowed, or at the time ceiling — never because one card stopped early.
    """
    from navig_agentctl import conductor

    store = _store()
    ide = _attach_ide(port, product, json_out)
    try:
        report = conductor.conduct(
            ide,
            store,
            limit=limit,
            max_dispatches=max_dispatches,
            max_minutes=max_minutes,
            dry_run=not yes,
            only=only,
            auto=True,
            attempts_cap=attempts,
        )
    except Exception as exc:  # noqa: BLE001
        _fail(exc, json_out)
        return
    finally:
        ide.disconnect()
    if json_out:
        _print_json({"ok": True, "report": report})
        return
    from navig.console_helper import console

    for round_ in report["dispatch"]:
        for done in round_.get("dispatched", []):
            console.print(f"[green]✓[/green] dispatched {done['title']}")
    for nudge_round in report["nudges"]:
        for done in nudge_round.get("nudged", []):
            console.print(f"[cyan]↻[/cyan] nudged {done['title']} (attempt {done['attempt']})")
    for verdict in report["reviews"]:
        color = "green" if verdict["verdict"] == "safe_to_close" else "red"
        console.print(f"[{color}]{verdict['statement']}[/{color}]")
        for bullet in (verdict.get("summary") or {}).get("bullets", [])[:3]:
            console.print(f"  [green]•[/green] {bullet}")
    if report["dry_run"]:
        console.print("[dim]dry run — re-run with --yes to execute[/dim]")
    _print_board(report["board"])


@agentctl_app.command("lane")
def lane_cmd(
    item: str = typer.Argument(..., help="Item id, session id, or a unique title substring."),
    lane: str = typer.Argument(..., help="building | in_process | review | later"),
    no_move: bool = typer.Option(False, "--no-move", help="Update the ledger without moving the tab."),
    port: int = typer.Option(0, "--port", help="CDP port of the VS Code window."),
    product: str = typer.Option("", "--product", help="Require this IDE product."),
    json_out: bool = typer.Option(False, "--json", help="Output as JSON."),
):
    """Move one card between lanes — ledger AND the actual editor column (verified)."""
    from navig_agentctl import lanes as lanes_mod

    store = _store()
    try:
        canonical = lanes_mod.validate_lane(lane)
    except lanes_mod.LaneError as exc:
        typer.echo(str(exc))
        raise typer.Exit(1) from exc
    row = store.lane(item)
    if row is None:
        by_session = next((r for r in store.lanes() if r.get("session_id") == item), None)
        if by_session is not None:
            row = by_session
    if row is None:
        needle = item.strip().lower()
        matches = [r for r in store.lanes() if needle and needle in (r.get("title") or "").lower()]
        if len(matches) == 1:
            row = matches[0]
        elif len(matches) > 1:
            typer.echo(f"Ambiguous title ({len(matches)} cards): " + ", ".join(
                str(r.get("title")) for r in matches[:5]
            ))
            raise typer.Exit(1)
    if row is None:
        typer.echo(f"Unknown item: {item}")
        raise typer.Exit(1)
    item_id = str(row["item_id"])
    store.move_lane(item_id, canonical, detail=f"operator set {canonical}", source="owner")
    data = store.lane(item_id) or {}
    move: dict | None = None
    if not no_move:
        ide = _attach_ide(port, product, json_out)
        try:
            from navig_agentctl import conductor

            move = conductor._tab_move(
                ide, str(row.get("title") or ""), lanes_mod.group_for_lane(canonical)
            )
        finally:
            ide.disconnect()
    if json_out:
        _print_json({"ok": True, "item": data, "tab_move": move})
        return
    typer.echo(f"Moved {data.get('title', item_id)} → {canonical}")
    if move is not None:
        if move.get("moved"):
            typer.echo(
                f"  tab filed in column {int(move['to_group']) + 1} "
                f"via {move.get('method', '?')} ({move.get('seconds', 0)}s)"
            )
        else:
            typer.echo(f"  tab not moved ({move.get('reason', 'unknown')})")


@agentctl_app.command("organize")
def organize_cmd(
    attempts: int = typer.Option(3, "--attempts", help="Close attempts allowed per card."),
    yes: bool = typer.Option(False, "--yes", help="Actually move tabs (default: plan only)."),
    port: int = typer.Option(0, "--port", help="CDP port of the VS Code window."),
    product: str = typer.Option("", "--product", help="Require this IDE product."),
    json_out: bool = typer.Option(False, "--json", help="Output as JSON."),
):
    """Organize the columns: column 2 = only the sessions actually working (cap 8).

    Idle sessions go back to the Building queue; a session that closed itself goes to
    Review; a card past its attempt ceiling files into Review, blocked.
    """
    from navig_agentctl import conductor

    store = _store()
    ide = _attach_ide(port, product, json_out)
    try:
        report = conductor.organize(
            ide, store, attempts_cap=attempts, dry_run=not yes
        )
    except Exception as exc:  # noqa: BLE001
        _fail(exc, json_out)
        return
    finally:
        ide.disconnect()
    if json_out:
        _print_json({"ok": True, "report": report})
        return
    from navig.console_helper import console

    for kept in report["kept"]:
        console.print(f"[green]●[/green] working {kept['title']}")
    for moved in report["requeued"]:
        console.print(f"[cyan]↩[/cyan] idle → queue {moved['title']} ({moved['reason']})")
    for moved in report["filed"]:
        console.print(f"[green]✓[/green] filed {moved['title']} → {moved['to']} ({moved['reason']})")
    for blocked in report["blocked"]:
        console.print(f"[red]✗[/red] blocked {blocked['title']} (did not close)")
    if report["dry_run"]:
        console.print("[dim]dry run — re-run with --yes to move tabs[/dim]")


@agentctl_app.command("questions")
def questions_cmd(
    json_out: bool = typer.Option(False, "--json", help="Output as JSON."),
    port: int = typer.Option(0, "--port", help="CDP port of the VS Code window."),
    product: str = typer.Option("", "--product", help="Require this IDE product."),
):
    """Sessions waiting on a human answer, with the question they are asking."""
    from navig_agentctl import conductor

    ide = _attach_ide(port, product, json_out)
    try:
        waiting = conductor.questions(ide)
    except Exception as exc:  # noqa: BLE001
        _fail(exc, json_out)
        return
    finally:
        ide.disconnect()
    if json_out:
        _print_json({"ok": True, "questions": waiting})
        return
    from navig.console_helper import console

    if not waiting:
        console.print("[green]no session is waiting on an answer[/green]")
        return
    for row in waiting:
        console.print(f"[cyan]?[/cyan] [bold]{row['title']}[/bold]  ({row['session_id'][:8]})")
        tail = (row.get("question") or "").strip().splitlines()
        for line in tail[-6:]:
            console.print(f"  [dim]{line}[/dim]")
        console.print(
            "  [dim]answer:[/dim] navig agentctl answer --title "
            f"\"{row['title']}\" --option \"<option text>\" --yes"
        )


@agentctl_app.command("answer")
def answer_cmd(
    title: str = typer.Option(..., "--title", help="Session title (unique match)."),
    option: str = typer.Option("", "--option", help="Option text to select (prefix match)."),
    text: str = typer.Option("", "--text", help="Custom free-text answer (Other)."),
    yes: bool = typer.Option(False, "--yes", help="Actually answer (default: report only)."),
    port: int = typer.Option(0, "--port", help="CDP port of the VS Code window."),
    product: str = typer.Option("", "--product", help="Require this IDE product."),
    json_out: bool = typer.Option(False, "--json", help="Output as JSON."),
):
    """Answer one session's open question card, verified (never guesses an option)."""
    from navig_agentctl import conductor

    engine = _attach_ide(port, product, json_out)
    try:
        if not yes:
            waiting = [row for row in conductor.questions(engine) if title.lower() in str(row.get("title") or "").lower()]
            _print_json({"ok": True, "dry_run": True, "matches": waiting})
            return
        result = conductor.answer_question(
            engine, title=title, option=option, text=text
        )
    except Exception as exc:  # noqa: BLE001
        _fail(exc, json_out)
        return
    finally:
        engine.disconnect()
    if json_out:
        _print_json({"ok": True, "answer": result})
        return
    from navig.console_helper import console

    console.print(f"[green]✓[/green] answered {result['title']} ({result.get('option') or result.get('text')})")


@agentctl_app.command("capabilities")
def capabilities_cmd(
    json_out: bool = typer.Option(False, "--json", help="Output as JSON."),
):
    """What the conductor can and cannot do — declared, never implied."""
    from navig_agentctl import conductor

    data = conductor.capabilities()
    if json_out:
        _print_json(data)
        return
    for section, entries in data.items():
        typer.echo(f"\n{section}:")
        for action, status in entries.items():
            if isinstance(status, dict):
                typer.echo(f"  {action}:")
                for key, value in status.items():
                    mark = "✓" if value == "supported" else "○"
                    typer.echo(f"    {mark} {key}: {value}")
            else:
                mark = "✓" if status == "supported" else "○"
                typer.echo(f"  {mark} {action}: {status}")


# Agent Monitor verbs: runs · show · ack · run · hooks
from navig_agentctl import monitor_commands  # noqa: E402

monitor_commands.register(agentctl_app)
