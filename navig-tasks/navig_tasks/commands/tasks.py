"""``navig tasks`` — the operator's whole task and automation surface.

House style: Rich tables with a semantic glyph, one wrappable column, a closing
next-step nudge, and ``--json`` on everything a script might parse. Every
mutation prints what actually happened; a Telegram send that could not happen is
reported as a failure, never as success.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
from typing import Annotated, Any

import typer
from rich.markup import escape
from rich.table import Table

from navig import console_helper as ch

from .. import actions as A
from .. import campaign as CP
from .. import config as C
from .. import email_digest, engine, review, schedule as S
from .. import worker as W
from ..store import ACTION_KINDS, TRIGGER_KINDS, get_store, priority_label
from ..timeutil import parse_iso, utcnow

tasks_app = typer.Typer(
    name="tasks",
    help="Project-scoped tasks, triggers, actions and the review loop.",
    no_args_is_help=True,
)
triggers_app = typer.Typer(name="triggers", help="Scheduled and event-driven triggers.")
actions_app = typer.Typer(name="actions", help="What a trigger does — approvals gate the risky ones.")
campaigns_app = typer.Typer(
    name="campaigns",
    help="Multi-phase objectives: budgets, checkpoints, a verifier and receipts.",
)
tasks_app.add_typer(triggers_app, name="triggers")
tasks_app.add_typer(actions_app, name="actions")
tasks_app.add_typer(campaigns_app, name="campaigns")

CMD = "navig tasks"

_STATUS = {
    "open": "[green]● open[/green]",
    "snoozed": "[yellow]◐ snoozed[/yellow]",
    "done": "[dim]✓ done[/dim]",
    "cancelled": "[red]✕ cancelled[/red]",
}


# ── helpers ─────────────────────────────────────────────────────────────────


def _emit(data: Any, as_json: bool) -> bool:
    if as_json:
        ch.emit_json(data)
        return True
    return False


def _fail(exc: Exception) -> None:
    ch.error(str(exc))
    raise typer.Exit(1)


def _run(coro: Any) -> Any:
    """Run one coroutine from sync CLI code, or from a thread when a loop is live."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        return pool.submit(asyncio.run, coro).result(timeout=120)
    finally:
        pool.shutdown(wait=False)


def _project(project: str | None) -> str:
    value = (project or C.default_project() or "").strip()
    if not value:
        ch.error("A project is required. Pass --project <name> or set automations.default_project.")
        raise typer.Exit(2)
    return value


def _store():
    return get_store()


def _json(text: str | None, what: str) -> dict[str, Any]:
    if not text:
        return {}
    try:
        node = json.loads(text)
    except ValueError as exc:
        ch.error(f"{what} is not valid JSON: {exc}")
        raise typer.Exit(2) from exc
    if not isinstance(node, dict):
        ch.error(f"{what} must be a JSON object")
        raise typer.Exit(2)
    return node


def _when(value: str | None) -> str:
    moment = parse_iso(value)
    if moment is None:
        return "[dim]—[/dim]"
    local = moment.astimezone()
    overdue = moment < utcnow()
    text = local.strftime("%d %b %H:%M")
    return f"[red]{text}[/red]" if overdue else text


def _task_table(rows: list[dict[str, Any]]) -> Table:
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("", no_wrap=True)
    table.add_column("ID", style="cyan", no_wrap=True)
    table.add_column("Project", no_wrap=True)
    table.add_column("Campaign", no_wrap=True)
    table.add_column("Title")
    table.add_column("Due", no_wrap=True)
    table.add_column("Owner", no_wrap=True)
    table.add_column("Every", no_wrap=True)
    table.add_column("Next step", no_wrap=True)
    for task in rows:
        owner = "agent" if task.get("owner") == "agent" else "me"
        recurrence = task.get("recurrence") or "once"
        campaign = (
            f"{task['campaign_id']}/{task.get('phase') or '—'}"
            if task.get("campaign_id")
            else "—"
        )
        table.add_row(
            _STATUS.get(task.get("status"), str(task.get("status"))),
            task.get("id", ""),
            task.get("project_id", ""),
            campaign,
            task.get("title", ""),
            _when(task.get("due_at")),
            owner,
            "—" if recurrence == "once" else recurrence,
            "done" if task.get("status") == "open" else "show",
        )
    return table


def _print_task(task: dict[str, Any]) -> None:
    ch.success(f"{task['id']} · {task['title']}")
    ch.info(f"  Project: {task['project_id']} · owner {task['owner']} · {priority_label(task['priority'])}")
    ch.info(f"  Due: {task.get('due_at') or '—'} · recurrence {task.get('recurrence')}")
    if task.get("tags"):
        ch.info(f"  Tags: {', '.join(str(tag) for tag in task['tags'])}")
    if task.get("links"):
        for link in task["links"]:
            ch.info(f"  Link: {link}")
    if task.get("notes"):
        ch.console.print(f"\n[dim]{task['notes']}[/dim]")


# ── overview ────────────────────────────────────────────────────────────────


@tasks_app.command("status")
def tasks_status(
    as_json: Annotated[bool, typer.Option("--json", help="Emit the summary as JSON.")] = False,
) -> None:
    """Cross-project counts: tasks, due work, triggers and pending approvals."""
    data = engine.overview(_store())
    if _emit(data, as_json):
        return
    ch.header("Tasks")
    tasks = data["tasks"]
    ch.console.print(
        f"  {tasks['open']} open · {tasks['due']} due ({tasks['overdue']} overdue) · "
        f"{tasks['snoozed']} snoozed · {tasks['done']} done"
    )
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Project", style="bold", no_wrap=True)
    table.add_column("Open", no_wrap=True)
    table.add_column("Snoozed", no_wrap=True)
    for row in data["projects_rows"]:
        table.add_row(row["title"], str(row["open"]), str(row["snoozed"]))
    if data["projects_rows"]:
        ch.console.print(table)
    ch.console.print(
        f"\n  [dim]{data['triggers']['enabled']}/{data['triggers']['total']} triggers enabled · "
        f"{data['approvals']['pending']} approval(s) waiting[/dim]"
    )
    ch.console.print(f"  [dim]See what needs you now:[/dim] [cyan]{CMD} review[/cyan]")


@tasks_app.command("projects")
def tasks_projects(
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """List projects and their open work."""
    store = _store()
    engine.sync_projects(store)
    rows = []
    for project in store.list_projects():
        rows.append(
            {
                **project,
                "open": store.count_tasks(project_id=project["id"], status="open"),
                "snoozed": store.count_tasks(project_id=project["id"], status="snoozed"),
            }
        )
    if _emit(rows, as_json):
        return
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("ID", style="cyan", no_wrap=True)
    table.add_column("Title")
    table.add_column("Open", no_wrap=True)
    table.add_column("Snoozed", no_wrap=True)
    for row in rows:
        table.add_row(row["id"], row["title"], str(row["open"]), str(row["snoozed"]))
    if not rows:
        ch.info("No projects yet")
    else:
        ch.console.print(table)
    ch.console.print(f"  [dim]Add one:[/dim] [cyan]{CMD} add \"…\" --project NAVIG[/cyan]")


# ── task lifecycle ──────────────────────────────────────────────────────────


@tasks_app.command("add")
def tasks_add(
    title: Annotated[str, typer.Argument(help="What needs doing.")],
    project: Annotated[str | None, typer.Option("--project", "-p", help="Project id or title.")] = None,
    due: Annotated[str | None, typer.Option("--due", "-d", help="today, tomorrow 09:00, in 3d, 2026-10-25 09:00")] = None,
    recurrence: Annotated[
        str,
        typer.Option("--every", "-e", "--recurrence", help="once, daily, weekly, every-3-days"),
    ] = "once",
    priority: Annotated[str, typer.Option("--priority", "-P", help="high, normal, low")] = "normal",
    owner: Annotated[str, typer.Option("--owner", help="me or agent")] = "me",
    notes: Annotated[str, typer.Option("--notes", "-n")] = "",
    tags: Annotated[str | None, typer.Option("--tags", help="Comma-separated.")] = None,
    links: Annotated[str | None, typer.Option("--link", help="Repeatable URL; comma-separated accepted.")] = None,
    source: Annotated[str, typer.Option("--source", help="Where it came from.")] = "cli",
    campaign: Annotated[str | None, typer.Option("--campaign", help="Campaign id or title.")] = None,
    phase: Annotated[str | None, typer.Option("--phase", help="Phase inside the campaign.")] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Create one task in a project, optionally inside a campaign phase."""
    try:
        task = engine.add_task(
            _store(),
            project=_project(project),
            title=title,
            notes=notes,
            due=due,
            recurrence=recurrence,
            priority=priority,
            owner=owner,
            tags=tags,
            links=links,
            source=source,
            campaign=campaign,
            phase=phase,
        )
    except Exception as exc:  # noqa: BLE001 — the CLI reports refusals, never tracebacks
        _fail(exc)
        return
    if _emit(task, as_json):
        return
    _print_task(task)
    if task.get("campaign_id"):
        ch.info(f"  Campaign: {task['campaign_id']} · phase {task.get('phase') or '—'}")
    ch.info(f"  [dim]Done already?[/dim] [cyan]{CMD} done {task['id']}[/cyan]")


@tasks_app.command("list")
def tasks_list(
    project: Annotated[str | None, typer.Option("--project", "-p")] = None,
    status: Annotated[str | None, typer.Option("--status", "-s", help="open, snoozed, done, cancelled")] = None,
    all_: Annotated[bool, typer.Option("--all", help="Include done/cancelled.")] = False,
    due: Annotated[bool, typer.Option("--due", help="Only tasks due now (overdue included).")] = False,
    campaign: Annotated[str | None, typer.Option("--campaign", help="Campaign id or title.")] = None,
    phase: Annotated[str | None, typer.Option("--phase", help="Only this campaign phase.")] = None,
    limit: Annotated[int, typer.Option("--limit", min=1, max=1000)] = 100,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """List tasks, newest due first."""
    store = _store()
    project_id = engine.ensure_project(store, project)["id"] if project else None
    campaign_id = CP.require_campaign(store, campaign)["id"] if campaign else None
    if status and status.lower() == "all":
        all_ = True
        status = None
    statuses: Any = status if status else None
    if not status and not all_:
        statuses = ("open", "snoozed")
    rows = store.list_tasks(
        project_id=project_id,
        campaign_id=campaign_id,
        phase=phase,
        status=statuses,
        include_done=all_,
        limit=limit,
    )
    if due:
        moment = utcnow()
        rows = [
            task for task in rows
            if task["status"] == "open"
            and (when := parse_iso(task.get("due_at"))) is not None
            and when <= moment
        ]
    if _emit(rows, as_json):
        return
    if not rows:
        ch.info("No tasks match")
        ch.info(f'Add one with: {CMD} add "Reply to the supplier" --project NAVIG --due tomorrow')
        return
    ch.console.print(_task_table(rows))
    ch.dim(f"  {len(rows)} task(s) · run {CMD} review to send the digest to Telegram")


@tasks_app.command("done")
def tasks_done(
    task: Annotated[str, typer.Argument(help="Task id or unique prefix.")],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Complete a task. A recurring task reopens at its next due time."""
    try:
        row = engine.complete_task(_store(), task)
    except Exception as exc:  # noqa: BLE001
        _fail(exc)
        return
    if _emit(row, as_json):
        return
    _print_task(row)
    if row.get("recurred"):
        ch.info(f"  Next occurrence: {row.get('next_due')}")
    else:
        ch.info(f"  [dim]Next:[/dim] [cyan]{CMD} list[/cyan]")


@tasks_app.command("snooze")
def tasks_snooze(
    task: Annotated[str, typer.Argument(help="Task id or unique prefix.")],
    for_: Annotated[str, typer.Option("--for", "-f", help="30m, 2h, 1d, 1w")] = "1d",
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Push a task out of the review queue for a while."""
    try:
        row = engine.snooze_task(_store(), task, duration=for_)
    except Exception as exc:  # noqa: BLE001
        _fail(exc)
        return
    if _emit(row, as_json):
        return
    ch.success(f"Snoozed {row['id']} for {for_}")
    ch.info(f"  Wakes: {row.get('snooze_until')}")
    ch.info(f"  [dim]Review again:[/dim] [cyan]{CMD} review[/cyan]")


@tasks_app.command("delegate")
def tasks_delegate(
    task: Annotated[str, typer.Argument(help="Task id or unique prefix.")],
    note: Annotated[str, typer.Option("--note", "-n")] = "",
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Hand a task to the agent; it stays in the review queue until done."""
    try:
        row = engine.delegate_task(_store(), task, note=note)
    except Exception as exc:  # noqa: BLE001
        _fail(exc)
        return
    if _emit(row, as_json):
        return
    ch.success(f"Delegated {row['id']} to the agent")
    ch.info(f"  [dim]Wire an agent_run trigger to actually run it:[/dim] [cyan]{CMD} actions[/cyan]")


@tasks_app.command("cancel")
def tasks_cancel(
    task: Annotated[str, typer.Argument(help="Task id or unique prefix.")],
    reason: Annotated[str, typer.Option("--reason")] = "",
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Cancel a task without deleting its history."""
    try:
        row = engine.cancel_task(_store(), task, reason=reason)
    except Exception as exc:  # noqa: BLE001
        _fail(exc)
        return
    if _emit(row, as_json):
        return
    ch.success(f"Cancelled {row['id']}")
    ch.info(f"  [dim]Undo by re-adding it, or[/dim] [cyan]{CMD} list --all[/cyan]")


@tasks_app.command("show")
def tasks_show(
    task: Annotated[str, typer.Argument(help="Task id or unique prefix.")],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Show one task with its recent events."""
    store = _store()
    row = store.find_task(task)
    if row is None:
        _fail(ValueError(f"no task matches {task!r}"))
        return
    events = [
        event
        for event in store.list_events(project_id=row["project_id"], limit=200)
        if event.get("task_id") == row["id"]
    ][:10]
    if _emit({"task": row, "events": events}, as_json):
        return
    _print_task(row)
    if events:
        table = Table(box=None, show_header=True, padding=(0, 2))
        table.add_column("When", no_wrap=True)
        table.add_column("Event", no_wrap=True)
        table.add_column("Status", no_wrap=True)
        table.add_column("Detail")
        for event in events:
            table.add_row(
                str(event.get("created_at", ""))[:19].replace("T", " "),
                str(event.get("kind", "")),
                str(event.get("status", "")),
                str(event.get("detail", ""))[:160],
            )
        ch.console.print(table)


# ── review & tick ───────────────────────────────────────────────────────────


@tasks_app.command("review")
def tasks_review(
    project: Annotated[str | None, typer.Option("--project", "-p")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Render the card; send nothing.")] = False,
    chat: Annotated[str | None, typer.Option("--chat", help="Telegram chat id override.")] = None,
    limit: Annotated[int | None, typer.Option("--limit", min=1, max=20)] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Send the review card: due, overdue and snoozes about to wake, grouped by project."""
    try:
        result = _run(
            review.send_review(
                _store(), project=project, limit=limit, chat=chat, dry_run=dry_run
            )
        )
    except Exception as exc:  # noqa: BLE001
        _fail(exc)
        return
    if _emit(result, as_json):
        if not dry_run and not result.get("sent") and result.get("reason") != "nothing due":
            raise typer.Exit(1)
        return
    if dry_run:
        ch.console.print(result.get("card_text") or result.get("text") or "")
        ch.dim("Dry run — nothing was sent.")
        return
    if not result.get("sent"):
        reason = result.get("reason") or result.get("error") or "not sent"
        if reason == "nothing due":
            ch.info("Nothing is due — no card sent")
            return
        ch.error(f"Review not sent: {reason}")
        raise typer.Exit(1)
    ch.success(f"Review sent to {result.get('chat')}")
    ch.info(f"  {result['digest']['total']} task(s) in the card")
    ch.info(f"  [dim]Snooze or complete from the card, or[/dim] [cyan]{CMD} list --due[/cyan]")


@tasks_app.command("tick")
def tasks_tick(
    project: Annotated[str | None, typer.Option("--project", "-p")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """One scheduler pass — safe to run from cron every minute."""
    try:
        result = _run(
            engine.tick(_store(), project=project, dry_run=dry_run, ensure_schedule=True)
        )
    except Exception as exc:  # noqa: BLE001
        _fail(exc)
        return
    if _emit(result, as_json):
        return
    ch.success(
        f"tick {result.get('at')} · {result.get('fired', 0)} fired · "
        f"{result.get('woken', 0)} woke · {result.get('approvals', 0)} approval(s)"
    )
    for digest in result.get("digests") or []:
        ch.info(f"  brief: {digest.get('status')} · {digest.get('items', 0)} item(s) · "
                f"{digest.get('path') or digest.get('reason') or ''}")
    for error in result.get("errors") or []:
        ch.warning(f"  {error}")
    if dry_run:
        ch.dim("Dry run — nothing fired.")


@tasks_app.command("run")
def tasks_run(
    trigger: Annotated[str, typer.Argument(help="Trigger id or unique prefix.")],
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Fire one trigger now, leaving its schedule untouched."""
    try:
        result = _run(engine.run_trigger_now(_store(), trigger, dry_run=dry_run))
    except Exception as exc:  # noqa: BLE001
        _fail(exc)
        return
    if _emit(result, as_json):
        return
    ch.success(f"Fired {result.get('trigger')}")
    for action in result.get("actions") or []:
        ch.info(f"  {action.get('kind')}: {action.get('status')} — {action.get('detail', '')}")
    if not result.get("actions"):
        ch.warning("  No actions configured for this trigger")
    if dry_run:
        ch.dim("Dry run — nothing outbound ran.")


@tasks_app.command("ingest")
def tasks_ingest(
    kind: Annotated[str, typer.Option("--kind", help="email or telegram")] = "email",
    payload: Annotated[str, typer.Option("--payload", help="JSON message or {messages:[...]}.")] = "{}",
    project: Annotated[str | None, typer.Option("--project", "-p")] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Feed a received message into matching triggers (the mail-watch bridge)."""
    node = _json(payload, "--payload")
    try:
        result = _run(engine.ingest_event(_store(), kind, node, project=project))
    except Exception as exc:  # noqa: BLE001
        _fail(exc)
        return
    if _emit(result, as_json):
        return
    ch.success(f"Ingested {result.get('messages', 0)} {result.get('kind')} message(s)")
    ch.info(f"  {result.get('fired', 0)} trigger(s) fired · {result.get('skipped', 0)} skipped")
    ch.info("  [dim]Live bridge:[/dim] POST /api/deck/tasks/events")


@tasks_app.command("log")
def tasks_log(
    limit: Annotated[int, typer.Option("--limit", min=1, max=500)] = 40,
    project: Annotated[str | None, typer.Option("--project", "-p")] = None,
    kind: Annotated[str | None, typer.Option("--kind")] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """The redacted event log: trigger fires, action results and approvals."""
    rows = _store().list_events(
        project_id=C.slugify(project) if project else None, kind=kind, limit=limit
    )
    if _emit(rows, as_json):
        return
    if not rows:
        ch.info("No events yet")
        return
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("When", no_wrap=True)
    table.add_column("Kind", no_wrap=True)
    table.add_column("Status", no_wrap=True)
    table.add_column("Project", no_wrap=True)
    table.add_column("Detail")
    for row in rows:
        detail = str(row.get("detail", ""))
        try:
            parsed = json.loads(detail)
            detail = json.dumps(parsed, ensure_ascii=False)
        except ValueError:
            pass
        table.add_row(
            str(row.get("created_at", ""))[:19].replace("T", " "),
            str(row.get("kind", "")),
            str(row.get("status", "")),
            str(row.get("project_id") or "—"),
            detail[:180],
        )
    ch.console.print(table)


@tasks_app.command("approvals")
def tasks_approvals(
    status: Annotated[str, typer.Option("--status", help="pending, approved, executed, rejected, all")] = "pending",
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """List approvals waiting for a human yes."""
    rows = _store().list_approvals(status=None if status == "all" else status)
    public = [A.public_approval(row) for row in rows]
    if _emit(public, as_json):
        return
    if not public:
        ch.info(f"No {status} approvals")
        return
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("ID", style="cyan", no_wrap=True)
    table.add_column("Kind", no_wrap=True)
    table.add_column("Status", no_wrap=True)
    table.add_column("Created", no_wrap=True)
    table.add_column("What")
    for row in public:
        table.add_row(
            row["id"],
            row.get("kind", ""),
            row.get("status", ""),
            str(row.get("created_at", ""))[:19].replace("T", " "),
            row.get("summary", ""),
        )
    ch.console.print(table)
    ch.dim(f"  Approve one with: {CMD} approve <ID>")


@tasks_app.command("approve")
def tasks_approve(
    approval: Annotated[str, typer.Argument(help="Approval id or unique prefix.")],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Approve and execute one pending action."""
    try:
        row = _run(A.approve(_store(), approval))
    except Exception as exc:  # noqa: BLE001
        _fail(exc)
        return
    if _emit(A.public_approval(row), as_json):
        return
    result = row.get("result") or {}
    ch.success(f"Approved {row['id']} · {row.get('status')}")
    if result.get("detail"):
        ch.info(f"  {result['detail']}")


@tasks_app.command("reject")
def tasks_reject(
    approval: Annotated[str, typer.Argument(help="Approval id or unique prefix.")],
    reason: Annotated[str, typer.Option("--reason")] = "",
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Reject one pending action; nothing runs."""
    try:
        row = A.reject(_store(), approval, reason=reason)
    except Exception as exc:  # noqa: BLE001
        _fail(exc)
        return
    if _emit(A.public_approval(row), as_json):
        return
    ch.success(f"Rejected {row['id']} — nothing ran")


@tasks_app.command("schedule")
def tasks_schedule(
    time_text: Annotated[str | None, typer.Option("--time", help="HH:MM (default automations.review.time).")] = None,
    force: Annotated[bool, typer.Option("--force", help="Replace the existing job.")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Install/refresh the daily review in NAVIG's cron."""
    result = S.ensure_review_schedule(time_text=time_text, force=force)
    if _emit(result, as_json):
        if not result.get("scheduled"):
            raise typer.Exit(1)
        return
    if result.get("scheduled"):
        ch.success(f"Daily review installed · {result['schedule']}")
        ch.info(f"  Job: {result.get('job') or '(existing)'}")
        ch.info("  [dim]The engine still needs its minute tick:[/dim]")
        ch.info(f"    [cyan]{result.get('tick_command')}[/cyan]")
        ch.info("  [dim]Check it:[/dim] [cyan]navig cron list[/cyan]")
        return
    ch.warning(f"Not scheduled: {result.get('reason')}")
    if result.get("how"):
        ch.info(f"  Run: {result['how']}")
    raise typer.Exit(1)


# ── triggers ────────────────────────────────────────────────────────────────


@triggers_app.command("list")
def triggers_list(
    project: Annotated[str | None, typer.Option("--project", "-p")] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """List triggers and what each one does."""
    store = _store()
    project_id = engine.ensure_project(store, project)["id"] if project else None
    rows = store.list_triggers(project_id=project_id)
    for row in rows:
        row["actions"] = store.list_actions(trigger_id=row["id"])
    if _emit(rows, as_json):
        return
    if not rows:
        ch.info("No triggers yet")
        ch.info(f'Add one: {CMD} triggers add -p NAVIG --kind cron --schedule "0 9 * * *" '
                f'--action notify_telegram --title "Morning check"')
        return
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("", no_wrap=True)
    table.add_column("ID", style="cyan", no_wrap=True)
    table.add_column("Project", no_wrap=True)
    table.add_column("Kind", no_wrap=True)
    table.add_column("Next", no_wrap=True)
    table.add_column("Actions", no_wrap=True)
    table.add_column("Config")
    for row in rows:
        config = row.get("config") or {}
        if config.get("schedule"):
            summary: Any = config["schedule"]
        elif config.get("matcher"):
            summary = json.dumps(config["matcher"], ensure_ascii=False)
        elif config.get("secret"):
            summary = "(secret)"
        else:
            summary = ""
        table.add_row(
            "[green]●[/green]" if row.get("enabled") else "[dim]○[/dim]",
            row["id"],
            row["project_id"],
            row["kind"],
            str(row.get("next_run") or "—")[:16].replace("T", " "),
            ", ".join(str(action.get("kind")) for action in row["actions"]) or "[dim]none[/dim]",
            json.dumps(summary, ensure_ascii=False) if isinstance(summary, dict) else str(summary),
        )
    ch.console.print(table)
    ch.dim(f"  Fire one now: {CMD} run <ID>")


@triggers_app.command("add")
def triggers_add(
    project: Annotated[str | None, typer.Option("--project", "-p")] = None,
    kind: Annotated[str, typer.Option("--kind", help=", ".join(TRIGGER_KINDS))] = "cron",
    schedule: Annotated[str | None, typer.Option("--schedule", help="Cron or 'daily at 09:00'.")] = None,
    config: Annotated[str, typer.Option("--config", help="Extra JSON config.")] = "{}",
    label: Annotated[str | None, typer.Option("--label", help="Email label matcher.")] = None,
    source: Annotated[str | None, typer.Option("--source", help="Email sender matcher.")] = None,
    max_items: Annotated[int | None, typer.Option("--max-items", help="Digest item cap.")] = None,
    alias: Annotated[str | None, typer.Option("--alias", help="Router alias for a digest.")] = None,
    secret: Annotated[str | None, typer.Option("--secret", help="Webhook shared secret.")] = None,
    action: Annotated[str | None, typer.Option("--action", help="Also create this action.")] = None,
    action_config: Annotated[str, typer.Option("--action-config")] = "{}",
    title: Annotated[str | None, typer.Option("--title", help="Title for a notify action.")] = None,
    body: Annotated[str | None, typer.Option("--body", help="Body template for a notify action.")] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Create a trigger, optionally with its first action."""
    node = _json(config, "--config")
    if label or source:
        node["matcher"] = {
            key: value for key, value in (("label", label), ("source", source)) if value
        }
    if max_items is not None:
        node["max_items"] = max_items
    if alias:
        node["alias"] = alias
    if secret:
        node["secret"] = secret
    actions = None
    if action:
        node = _json(action_config, "--action-config")
        if title:
            node["title"] = title
        if body:
            node["body"] = body
        actions = [{"kind": action, "config": node}]
    try:
        row = engine.add_trigger(
            _store(), project=_project(project), kind=kind, config=node, schedule=schedule,
            actions=actions,
        )
    except Exception as exc:  # noqa: BLE001
        _fail(exc)
        return
    if _emit(row, as_json):
        return
    ch.success(f"Created trigger {row['id']} · {row['kind']}")
    if row.get("next_run"):
        ch.info(f"  Next run: {row['next_run']}")
    if row.get("actions"):
        ch.info(f"  Action: {row['actions'][0].get('kind')}")
    ch.info(f"  [dim]Test it:[/dim] [cyan]{CMD} run {row['id']} --dry-run[/cyan]")


@triggers_app.command("remove")
def triggers_remove(
    trigger: Annotated[str, typer.Argument(help="Trigger id or unique prefix.")],
    yes: Annotated[bool, typer.Option("--yes", "-y")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Remove a trigger and its actions."""
    store = _store()
    row = store.find_trigger(trigger)
    if row is None:
        _fail(ValueError(f"no trigger matches {trigger!r}"))
        return
    if not yes:
        ch.warning(f"About to remove {row['id']} ({row['kind']}) and its actions")
        ch.info("  Re-run with --yes to confirm")
        raise typer.Exit(2)
    store.delete_trigger(row["id"])
    if _emit({"removed": row["id"], "trigger": row}, as_json):
        return
    ch.success(f"Removed {row['id']}")


@triggers_app.command("enable")
def triggers_enable(
    trigger: Annotated[str, typer.Argument()],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Enable a trigger."""
    try:
        row = engine.set_trigger_enabled(_store(), trigger, True)
    except Exception as exc:  # noqa: BLE001
        _fail(exc)
        return
    if _emit(row, as_json):
        return
    ch.success(f"Enabled {row['id']}")


@triggers_app.command("disable")
def triggers_disable(
    trigger: Annotated[str, typer.Argument()],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Disable a trigger without removing it."""
    try:
        row = engine.set_trigger_enabled(_store(), trigger, False)
    except Exception as exc:  # noqa: BLE001
        _fail(exc)
        return
    if _emit(row, as_json):
        return
    ch.success(f"Disabled {row['id']}")


# ── actions ─────────────────────────────────────────────────────────────────


@actions_app.command("list")
def actions_list(
    trigger: Annotated[str | None, typer.Option("--trigger", "-t")] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """List actions, optionally for one trigger."""
    store = _store()
    trigger_id = None
    if trigger:
        row = store.find_trigger(trigger)
        if row is None:
            _fail(ValueError(f"no trigger matches {trigger!r}"))
            return
        trigger_id = row["id"]
    rows = store.list_actions(trigger_id=trigger_id)
    if _emit(rows, as_json):
        return
    if not rows:
        ch.info("No actions yet")
        return
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("", no_wrap=True)
    table.add_column("ID", style="cyan", no_wrap=True)
    table.add_column("Trigger", no_wrap=True)
    table.add_column("Kind", no_wrap=True)
    table.add_column("Gate", no_wrap=True)
    table.add_column("Config")
    for row in rows:
        gated = "approval" if A.requires_approval(row) else "safe"
        table.add_row(
            "[green]●[/green]" if row.get("enabled") else "[dim]○[/dim]",
            row["id"],
            row["trigger_id"],
            row["kind"],
            f"[yellow]{gated}[/yellow]" if gated == "approval" else f"[green]{gated}[/green]",
            json.dumps(row.get("config") or {}, ensure_ascii=False)[:160],
        )
    ch.console.print(table)


@actions_app.command("add")
def actions_add(
    trigger: Annotated[str, typer.Argument(help="Trigger id or unique prefix.")],
    kind: Annotated[str, typer.Option("--kind", help=", ".join(ACTION_KINDS))] = "notify_telegram",
    config: Annotated[str, typer.Option("--config")] = "{}",
    title: Annotated[str | None, typer.Option("--title")] = None,
    body: Annotated[str | None, typer.Option("--body")] = None,
    to: Annotated[str | None, typer.Option("--to", help="email_draft recipient.")] = None,
    subject: Annotated[str | None, typer.Option("--subject")] = None,
    account: Annotated[str | None, typer.Option("--account")] = None,
    prompt: Annotated[str | None, typer.Option("--prompt", help="agent_run prompt template.")] = None,
    agent: Annotated[str | None, typer.Option("--agent")] = None,
    url: Annotated[str | None, typer.Option("--url", help="http action URL.")] = None,
    method: Annotated[str | None, typer.Option("--method")] = None,
    command: Annotated[str | None, typer.Option("--command", help="shell action; must be allowlisted.")] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Add an action to a trigger. Risky kinds always need an approval card."""
    node = _json(config, "--config")
    for key, value in (
        ("title", title), ("body", body), ("to", to), ("subject", subject),
        ("account", account), ("prompt", prompt), ("agent", agent), ("url", url),
        ("method", method), ("command", command),
    ):
        if value:
            node[key] = value
    try:
        row = engine.add_action(_store(), trigger=trigger, kind=kind, config=node)
    except Exception as exc:  # noqa: BLE001
        _fail(exc)
        return
    if _emit(row, as_json):
        return
    gated = "needs approval" if A.requires_approval(row) else "safe to run"
    ch.success(f"Created action {row['id']} · {row['kind']} · {gated}")
    ch.info(f"  [dim]Test it:[/dim] [cyan]{CMD} run {row['trigger_id']} --dry-run[/cyan]")


@actions_app.command("remove")
def actions_remove(
    action: Annotated[str, typer.Argument(help="Action id or unique prefix.")],
    yes: Annotated[bool, typer.Option("--yes", "-y")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Remove one action."""
    store = _store()
    row = store.find_action(action)
    if row is None:
        _fail(ValueError(f"no action matches {action!r}"))
        return
    if not yes:
        ch.warning(f"About to remove {row['id']} ({row['kind']})")
        ch.info("  Re-run with --yes to confirm")
        raise typer.Exit(2)
    store.delete_action(row["id"])
    if _emit({"removed": row["id"], "action": row}, as_json):
        return
    ch.success(f"Removed {row['id']}")


@actions_app.command("enable")
def actions_enable(
    action: Annotated[str, typer.Argument()],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Enable an action."""
    try:
        row = engine.set_action_enabled(_store(), action, True)
    except Exception as exc:  # noqa: BLE001
        _fail(exc)
        return
    if _emit(row, as_json):
        return
    ch.success(f"Enabled {row['id']}")


@actions_app.command("disable")
def actions_disable(
    action: Annotated[str, typer.Argument()],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Disable an action."""
    try:
        row = engine.set_action_enabled(_store(), action, False)
    except Exception as exc:  # noqa: BLE001
        _fail(exc)
        return
    if _emit(row, as_json):
        return
    ch.success(f"Disabled {row['id']}")


# ── digest ──────────────────────────────────────────────────────────────────


@tasks_app.command("digest")
def tasks_digest(
    trigger: Annotated[str, typer.Argument(help="An email_digest trigger id or prefix.")],
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Build one newsletter brief by hand (same routine the trigger runs)."""
    store = _store()
    row = store.find_trigger(trigger)
    if row is None:
        _fail(ValueError(f"no trigger matches {trigger!r}"))
        return
    if row["kind"] != "email_digest":
        _fail(ValueError(f"{row['id']} is {row['kind']}, not email_digest"))
        return
    result = _run(
        email_digest.run(
            row,
            project_title=C.project_title(row["project_id"]),
            dry_run=dry_run,
        )
    )
    if _emit({k: v for k, v in result.items() if k != "brief"}, as_json):
        return
    ch.success(f"Digest {result.get('status')} · {result.get('items', 0)} email(s)")
    if result.get("path"):
        ch.info(f"  Saved: {result['path']}")
    if result.get("reason"):
        ch.warning(f"  {result['reason']}")
    if result.get("brief"):
        ch.console.print(result["brief"])


# ── campaigns ───────────────────────────────────────────────────────────────

_CAMPAIGN_STATE = {
    "planned": "[dim]○ planned[/dim]",
    "active": "[green]● active[/green]",
    "paused": "[yellow]Ⅱ paused[/yellow]",
    "done": "[green]✓ done[/green]",
    "blocked": "[red]✕ blocked[/red]",
}


def _json_or_file(value: str | None, what: str) -> Any:
    """An inline JSON value or ``@path/to/file.json``."""
    text = str(value or "").strip()
    if not text:
        return None
    if text.startswith("@"):
        import pathlib

        try:
            text = pathlib.Path(text[1:]).read_text(encoding="utf-8")
        except OSError as exc:
            ch.error(f"cannot read {what}: {exc}")
            raise typer.Exit(2) from exc
    try:
        return json.loads(text)
    except ValueError as exc:
        ch.error(f"{what} is not valid JSON: {exc}")
        raise typer.Exit(2) from exc


def _campaign_table(rows: list[dict[str, Any]]) -> Table:
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("", no_wrap=True)
    table.add_column("ID", style="cyan", no_wrap=True)
    table.add_column("Project", no_wrap=True)
    table.add_column("Title")
    table.add_column("Phase", no_wrap=True)
    table.add_column("Progress", no_wrap=True)
    table.add_column("Budget", no_wrap=True)
    table.add_column("Next step", no_wrap=True)
    for row in rows:
        current = row.get("current") or {}
        budget = row.get("budget") or {}
        tokens = budget.get("tokens") or {}
        budget_bits = []
        if tokens.get("limit"):
            budget_bits.append(f"{tokens.get('used', 0)}/{tokens.get('limit')} tok")
        elif tokens.get("used"):
            budget_bits.append(f"{tokens.get('used', 0)} tok")
        if (budget.get("time") or {}).get("limit_seconds"):
            budget_bits.append(f"{(budget.get('time') or {}).get('elapsed_seconds', 0)}s/"
                              f"{(budget.get('time') or {}).get('limit_seconds')}s")
        table.add_row(
            _CAMPAIGN_STATE.get(row.get("state"), str(row.get("state"))),
            row.get("id", ""),
            row.get("project_id", ""),
            row.get("title", ""),
            str(row.get("phase") or "—"),
            f"{current.get('done', 0)}/{current.get('total', 0)}"
            f" ({current.get('percent', 0)}%)",
            " · ".join(budget_bits) or "unlimited",
            (
                "advance"
                if row.get("can_advance")
                else "resume"
                if row.get("state") == "paused"
                else "show"
            ),
        )
    return table


@campaigns_app.command("create")
def campaigns_create(
    title: Annotated[str, typer.Argument(help="The campaign's title.")],
    project: Annotated[str | None, typer.Option("--project", "-p")] = None,
    goal: Annotated[str | None, typer.Option("--goal", "-g", help="Outcome statement.")] = None,
    phases: Annotated[str | None, typer.Option("--phases", help="Comma-separated phase names.")] = None,
    tokens: Annotated[int, typer.Option("--tokens", min=0, help="Token budget; 0 = unlimited.")] = 0,
    seconds: Annotated[int, typer.Option("--seconds", min=0, help="Wall-clock budget; 0 = unlimited.")] = 0,
    hours: Annotated[int | None, typer.Option("--hours", min=0, help="Wall-clock budget in hours.")] = None,
    failures: Annotated[int, typer.Option("--failures", min=0, help="Consecutive-failure cap; 0 = disabled.")] = 0,
    verify: Annotated[str | None, typer.Option("--verify", help="Shell proof; must exit 0.")] = None,
    template: Annotated[str | None, typer.Option("--template", help="Task template JSON or @file.")] = None,
    tasks: Annotated[str | None, typer.Option("--tasks", help="Comma-separated existing task ids.")] = None,
    campaign_id: Annotated[str | None, typer.Option("--id", help="Explicit campaign id/slug.")] = None,
    workspace: Annotated[str | None, typer.Option("--workspace", help="Verifier/checkpoint workspace.")] = None,
    start: Annotated[bool, typer.Option("--start", help="Activate and materialise tasks now.")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Create a multi-phase campaign. Budgets are spend caps, not round caps."""
    node = _json_or_file(template, "--template")
    try:
        campaign = CP.create_campaign(
            _store(),
            project=_project(project),
            title=title,
            goal=goal or "",
            phases=phases,
            tokens=tokens,
            seconds=seconds,
            hours=hours,
            failures=failures,
            verify=verify,
            template=node,
            tasks=tasks,
            campaign_id=campaign_id,
            workspace=workspace,
            start=start,
        )
    except Exception as exc:  # noqa: BLE001
        _fail(exc)
        return
    if _emit(campaign, as_json):
        return
    ch.success(f"Created campaign {campaign['id']} · {campaign['title']}")
    ch.info(f"  Project: {campaign['project_id']} · phases {', '.join(campaign['phases'])}")
    ch.info(f"  State: {campaign['state']} · phase {campaign.get('phase')}")
    if campaign.get("verify"):
        ch.info(f"  Verifier: {campaign['verify']}")
    if not start:
        ch.info(f"  [dim]Start it:[/dim] [cyan]{CMD} campaigns advance {campaign['id']}[/cyan]")
    ch.info(f"  [dim]Inspect:[/dim] [cyan]{CMD} campaigns show {campaign['id']}[/cyan]")


@campaigns_app.command("list")
def campaigns_list(
    project: Annotated[str | None, typer.Option("--project", "-p")] = None,
    state: Annotated[str | None, typer.Option("--state", "-s", help="planned, active, paused, done, blocked")] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """List campaigns with their phase progress and budget use."""
    rows = CP.list_campaigns(_store(), project=project, state=state)
    if _emit(rows, as_json):
        return
    if not rows:
        ch.info("No campaigns yet")
        ch.info(f'Create one: {CMD} campaigns create "Ship v1" --project NAVIG --phases "build,ship"')
        return
    ch.console.print(_campaign_table(rows))
    ch.dim(f"  {len(rows)} campaign(s) · show one: {CMD} campaigns show <ID>")


@campaigns_app.command("show")
def campaigns_show(
    campaign: Annotated[str, typer.Argument(help="Campaign id, unique prefix or title.")],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Show a campaign: phases, tasks, checkpoint, receipts and events."""
    store = _store()
    try:
        show = CP.show_campaign(store, campaign)
    except Exception as exc:  # noqa: BLE001
        _fail(exc)
        return
    if _emit(show, as_json):
        return
    row = show["campaign"]
    progress = show["progress"]
    ch.header(f"Campaign · {row['title']}")
    ch.info(f"  {row['id']} · {row['project_id']} · {_CAMPAIGN_STATE.get(row['state'], row['state'])}")
    if row.get("goal"):
        ch.console.print(f"  [dim]{row['goal']}[/dim]")
    if row.get("blocker"):
        ch.warning(f"  Blocker: {row['blocker']}")
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Phase", no_wrap=True)
    table.add_column("Done", no_wrap=True)
    table.add_column("Total", no_wrap=True)
    table.add_column("Open", no_wrap=True)
    table.add_column("Snoozed", no_wrap=True)
    table.add_column("%", no_wrap=True)
    for phase in progress["phases"]:
        marker = "▸ " if phase["phase"] == progress["phase"] else "  "
        table.add_row(
            f"{marker}{phase['phase']}",
            str(phase["done"]),
            str(phase["total"]),
            str(phase["open"]),
            str(phase["snoozed"]),
            f"{phase['percent']}%",
        )
    ch.console.print(table)
    if show["tasks"]:
        ch.console.print(_task_table(show["tasks"]))
    checkpoint = show.get("checkpoint") or {}
    if checkpoint:
        ch.info(
            f"  Checkpoint: round {checkpoint.get('round')} · {checkpoint.get('status')} ·"
            f" {show.get('checkpoint_path')}"
        )
    if show.get("receipts"):
        ch.dim(f"  Receipts: {len(show['receipts'])} (journal in --json)")
    ch.info(
        f"  [dim]Advance:[/dim] [cyan]{CMD} campaigns advance {row['id']}[/cyan]"
        f"  [dim]Checkpoint:[/dim] [cyan]{CMD} campaigns checkpoint {row['id']}[/cyan]"
    )


@campaigns_app.command("advance")
def campaigns_advance(
    campaign: Annotated[str, typer.Argument()],
    verify: Annotated[str | None, typer.Option("--verify", help="Verifier override for this advance.")] = None,
    timeout: Annotated[int, typer.Option("--timeout", min=1, max=3600)] = 120,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Move to the next phase: its tasks done, or the verifier exits 0."""
    try:
        result = CP.advance_campaign(
            _store(), campaign, command=verify, timeout_seconds=timeout
        )
    except Exception as exc:  # noqa: BLE001
        _fail(exc)
        return
    if _emit(result, as_json):
        return
    fresh = result["campaign"]
    ch.success(f"Advanced {fresh['id']}: {result['from']} → {result['to']}")
    current = result["progress"]["overall"]
    ch.info(f"  {current['done']}/{current['total']} task(s) done overall")
    ch.info(f"  [dim]Next:[/dim] [cyan]{CMD} campaigns show {fresh['id']}[/cyan]")


@campaigns_app.command("pause")
def campaigns_pause(
    campaign: Annotated[str, typer.Argument()],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Pause a campaign: the clock and its tasks stop advancing."""
    try:
        row = CP.pause_campaign(_store(), campaign)
    except Exception as exc:  # noqa: BLE001
        _fail(exc)
        return
    if _emit(row, as_json):
        return
    ch.success(f"Paused {row['id']}")
    ch.info(f"  [dim]Resume:[/dim] [cyan]{CMD} campaigns resume {row['id']}[/cyan]")


@campaigns_app.command("resume")
def campaigns_resume(
    campaign: Annotated[str, typer.Argument()],
    force: Annotated[bool, typer.Option("--force", help="Resume a checkpoint-blocked campaign.")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Resume from the last checkpoint and re-arm the campaign's due tasks."""
    try:
        result = CP.resume_campaign(_store(), campaign, force=force)
    except Exception as exc:  # noqa: BLE001
        _fail(exc)
        return
    if _emit(result, as_json):
        return
    row = result["campaign"]
    ch.success(f"Resumed {row['id']}")
    ch.info(f"  Re-armed {len(result['rearmed'])} task(s)")
    checkpoint = result.get("checkpoint") or {}
    if checkpoint:
        ch.info(f"  From checkpoint round {checkpoint.get('round')}")
    ch.info(f"  [dim]Next:[/dim] [cyan]{CMD} campaigns advance {row['id']}[/cyan]")


@campaigns_app.command("checkpoint")
def campaigns_checkpoint(
    campaign: Annotated[str, typer.Argument()],
    status: Annotated[str, typer.Option("--status", help="in_progress, done or blocked")] = "in_progress",
    round_no: Annotated[int | None, typer.Option("--round")] = None,
    done: Annotated[str | None, typer.Option("--done", help="Comma-separated finished items.")] = None,
    next_items: Annotated[str | None, typer.Option("--next", help="Comma-separated remaining items.")] = None,
    evidence: Annotated[str | None, typer.Option("--evidence", help="Comma-separated workspace paths.")] = None,
    risks: Annotated[str | None, typer.Option("--risks", help="Comma-separated risks.")] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Record the {round,status,done,next,evidence,risks} checkpoint."""
    try:
        result = CP.record_checkpoint(
            _store(),
            campaign,
            status=status,
            done=done,
            next=next_items,
            evidence=evidence,
            risks=risks,
            round_no=round_no,
        )
    except Exception as exc:  # noqa: BLE001
        _fail(exc)
        return
    if _emit(result, as_json):
        return
    payload = result["checkpoint"]
    ch.success(f"Checkpoint round {payload['round']} · {payload['status']}")
    ch.info(f"  {result['paths']['json']}")
    next_step = result["campaign"].get("state")
    ch.info(f"  Campaign state: {next_step}")
    ch.info(f"  [dim]Verify:[/dim] [cyan]{CMD} campaigns verify {result['campaign']['id']}[/cyan]")


@campaigns_app.command("verify")
def campaigns_verify(
    campaign: Annotated[str, typer.Argument()],
    command: Annotated[str | None, typer.Option("--command", help="Override the campaign verifier.")] = None,
    timeout: Annotated[int, typer.Option("--timeout", min=1, max=3600)] = 120,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Run the operator's shell proof; only exit 0 permits advance/completion."""
    try:
        result = CP.verify_campaign(
            _store(), campaign, command=command, timeout_seconds=timeout
        )
    except Exception as exc:  # noqa: BLE001
        _fail(exc)
        return
    if _emit(result, as_json):
        if not result["verify"].get("ok"):
            raise typer.Exit(1)
        return
    proof = result["verify"]
    if proof.get("ok"):
        ch.success(f"Verifier passed (exit 0) · {proof.get('command')}")
    else:
        ch.error(
            f"Verifier refused (exit {proof.get('exit_code')}"
            f"{' · timed out' if proof.get('timed_out') else ''})"
        )
        if proof.get("output_tail"):
            ch.console.print(f"[dim]{proof['output_tail']}[/dim]")
        raise typer.Exit(1)
    ch.info(f"  Via: {proof.get('via') or 'runner'}")


@campaigns_app.command("done")
def campaigns_done(
    campaign: Annotated[str, typer.Argument()],
    verify: Annotated[str | None, typer.Option("--verify", help="Verifier override for completion.")] = None,
    timeout: Annotated[int, typer.Option("--timeout", min=1, max=3600)] = 120,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Complete a campaign: tasks done (or verifier 0) and a checkpoint on record."""
    try:
        result = CP.complete_campaign(
            _store(), campaign, command=verify, timeout_seconds=timeout
        )
    except Exception as exc:  # noqa: BLE001
        _fail(exc)
        return
    if _emit(result, as_json):
        return
    row = result["campaign"]
    receipt = result["receipt"]
    ch.success(f"Campaign {row['id']} done · {row['title']}")
    overall = result["progress"]["overall"]
    ch.info(f"  {overall['done']}/{overall['total']} task(s) done")
    ch.info(f"  Receipt: {receipt.get('receipt_id')}")
    ch.info(f"  [dim]Journal:[/dim] [cyan]{CMD} campaigns show {row['id']} --json[/cyan]")


# ── the headless worker ─────────────────────────────────────────────────────


@tasks_app.command("worker")
def tasks_worker(
    once: Annotated[
        bool,
        typer.Option(
            "--once",
            help="Stop at the first candidate (no fall-through to the next campaign).",
        ),
    ] = False,
    campaign: Annotated[
        str | None,
        typer.Option("--campaign", help="Only this campaign (id, unique prefix or title)."),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Plan one run; claim, spawn and record nothing."),
    ] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Claim one active campaign and run ONE budgeted agent action.

    This is what cron calls: it exits after one pass, spends at most one agent
    run, records usage + a checkpoint + a receipt, and advances the phase only
    when the gate allows. It is off until automations.campaigns.auto_run is true.
    """
    try:
        result = W.run_once(
            _store(), campaign=campaign, dry_run=dry_run, once=once
        )
    except Exception as exc:  # noqa: BLE001
        _fail(exc)
        return
    if _emit(result, as_json):
        return
    status = result.get("status")
    label = result.get("campaign") or "no campaign"

    if status == "disabled":
        ch.warning("Campaign worker is off — nothing was claimed or run")
        ch.info(f"  {result.get('reason')}")
        ch.info("  [dim]Opt in deliberately, then schedule one pass every 5 minutes:[/dim]")
        ch.info(f"    [cyan]navig config set {W.OPT_IN_KEY} true[/cyan]")
        ch.info(
            '    [cyan]navig cron add "NAVIG campaign worker" "*/5 * * * *"'
            ' "navig tasks worker"[/cyan]'
        )
        return
    if status == "idle":
        ch.info(f"No active campaign · {result.get('reason')}")
        return
    if status == "skipped":
        ch.warning(f"Skipped {label}: {escape(str(result.get('reason') or ''))}")
        if result.get("advance_blocker"):
            ch.dim(f"  Phase gate: {escape(str(result['advance_blocker']))}")
        return
    if status == "planned":
        action = result.get("action") or {}
        ch.info(
            f"Dry run · {label} / {result.get('phase')} · task {result.get('task')}"
        )
        ch.info(f"  Agent {action.get('agent')} · timeout {action.get('timeout')}s")
        # The prompt carries operator text (a task title can hold brackets):
        # escape it so Rich renders it verbatim instead of parsing markup.
        ch.console.print(f"[dim]{escape(str(action.get('prompt') or ''))}[/dim]")
        ch.dim("Dry run — nothing was claimed, spawned, checkpointed or journaled.")
        return
    if status == "refused":
        reason = result.get("reason") or result.get("blocker") or "a budget is exhausted"
        ch.warning(f"Refused {label}: {escape(str(reason))}")
        ch.dim("  The campaign checkpoint and refusal receipt are already on record.")
        return
    if status == "advanced":
        ch.success(f"Advanced {label} → {escape(str(result.get('advanced_to')))}")
        ch.info(f"  {escape(str(result.get('reason') or ''))}")
        return
    if status == "ran":
        payload = result.get("result") or {}
        line = (
            f"{label} · {result.get('phase')} · task {result.get('task')} ·"
            f" {payload.get('status')}"
        )
        ok = bool(payload.get("ok"))
        if ok:
            ch.success(line)
        else:
            ch.error(line)
        ch.info(
            f"  Agent {payload.get('agent')} · {payload.get('tokens', 0)} token(s)"
            f" · exit {payload.get('exit_code') if payload.get('exit_code') is not None else '—'}"
        )
        detail = str(payload.get("detail") or "").strip()
        if detail:
            ch.info(f"  {escape(detail.splitlines()[-1][:220])}")
        checkpoint = result.get("checkpoint") or {}
        if checkpoint:
            ch.info(
                f"  Checkpoint round {checkpoint.get('round')} · {checkpoint.get('path')}"
            )
        receipt = result.get("receipt") or {}
        if receipt:
            ch.info(
                f"  Receipt {receipt.get('receipt_id')} · {receipt.get('outcome')}"
            )
        if result.get("blocked_after"):
            ch.warning(f"  Campaign blocked: {escape(str(result.get('blocker') or 'unknown'))}")
        if result.get("advanced_to"):
            ch.success(f"  Phase advanced to {escape(str(result['advanced_to']))}")
        elif result.get("advance_blocker"):
            ch.dim(f"  Phase gate: {escape(str(result['advance_blocker']))}")
        for error in result.get("errors") or []:
            ch.warning(f"  {escape(str(error))}")
        ch.info(f"  [dim]Inspect:[/dim] [cyan]{CMD} campaigns show {label}[/cyan]")
        if not ok:
            # The error glyph already said the run failed; the exit code says it to
            # whatever ran the worker (cron, a supervisor) instead of reporting success.
            raise typer.Exit(code=1)
        return
    ch.info(f"Worker · {status} · {result.get('reason')}")


__all__ = ["actions_app", "campaigns_app", "tasks_app", "triggers_app"]
