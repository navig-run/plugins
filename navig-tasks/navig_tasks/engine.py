"""The task and automation engine: lifecycle, trigger firing, idempotency and events.

Design rules this module keeps:

* **Claim before doing.** Every fire writes a durable claim first
  (``INSERT OR IGNORE`` in SQLite), so two ``navig tasks tick`` processes at the
  same minute cannot both fire a trigger. A skipped occurrence is recoverable;
  a duplicate Telegram card or shell command is not.
* **Advance the schedule before running the action.** A crash mid-action skips
  one occurrence instead of repeating it forever.
* **Project scoping is a query, not a convention.** Every read takes
  ``project_id`` and every write stamps it.
* **Actions are gated.** Outbound/destructive kinds become an approval row and
  a card; nothing runs until ``navig tasks approve`` or the card's Approve.
"""

from __future__ import annotations

import hashlib
import logging
import hmac
import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from . import config as C
from .redact import redact_mapping
from .store import (
    ACTION_KINDS,
    TASK_OWNERS,
    TASK_STATUSES,
    TRIGGER_KINDS,
    TasksStore,
    priority_value,
)
from .timeutil import as_utc, human_when, iso, parse_duration, parse_iso, parse_when, utcnow

logger = logging.getLogger(__name__)

_RECURRENCE_DAYS = re.compile(r"^(?:every[- ]?)?(\d+)[- ]?(?:d|day|days)$", re.IGNORECASE)


class TasksError(ValueError):
    """A refusal the operator can act on (bad project, missing task, bad schedule)."""


@dataclass(frozen=True)
class FireContext:
    """What an action may read, already redacted for storage where needed."""

    project_id: str
    project_title: str = ""
    trigger: dict[str, Any] | None = None
    task: dict[str, Any] | None = None
    message: dict[str, Any] | None = None
    digest: dict[str, Any] | None = None
    campaign: dict[str, Any] | None = None
    extra: dict[str, Any] | None = None

    def as_mapping(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "project": self.project_id,
            "project_title": self.project_title or self.project_id,
        }
        if self.trigger:
            out.update(
                trigger=self.trigger.get("id", ""),
                trigger_kind=self.trigger.get("kind", ""),
            )
        if self.task:
            out.update(
                task=self.task.get("id", ""),
                task_title=self.task.get("title", ""),
                task_due=self.task.get("due_at") or "",
            )
            if self.task.get("campaign_id"):
                out.update(
                    campaign_id=self.task["campaign_id"],
                    campaign_phase=self.task.get("phase") or "",
                )
        if self.campaign:
            out.update(
                campaign_id=self.campaign.get("id", ""),
                campaign_title=self.campaign.get("title", ""),
                campaign_phase=self.campaign.get("phase") or "",
            )
        if self.message:
            out.update(
                message=self.message.get("id", ""),
                message_from=self.message.get("from", ""),
                message_subject=self.message.get("subject", ""),
            )
        if self.digest:
            out.update(
                digest_status=self.digest.get("status", ""),
                digest_path=self.digest.get("path", ""),
            )
        out.update(self.extra or {})
        return out


def new_id(prefix: str) -> str:
    """Short, callback-safe id: ``t-1a2b3c4d`` (10 chars for tasks)."""
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


# ── projections ─────────────────────────────────────────────────────────────


def project_row(store: TasksStore, project_id: str) -> dict[str, Any]:
    row = store.get_project(project_id)
    if row is None:
        raise TasksError(f"project not found: {project_id}")
    return row


def ensure_project(
    store: TasksStore, value: str, *, config: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Resolve ``NAVIG``/``navig``/a configured key to one project row, creating it."""
    raw = str(value or "").strip()
    if not raw:
        raw = C.default_project(config) or ""
    if not raw:
        raise TasksError(
            "a project is required — pass --project, or set automations.default_project"
        )
    project_id = C.slugify(raw)
    existing = store.get_project(project_id)
    if existing is not None:
        return existing
    entry = C.projects(config).get(project_id) or {}
    row = {
        "id": project_id,
        "title": str(entry.get("title") or raw),
        "created_at": iso(utcnow()),
    }
    store.save_project(row)
    return row


def sync_projects(store: TasksStore, *, config: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Create a row for every ``automations.projects`` entry (idempotent)."""
    for project_id, entry in C.projects(config).items():
        if store.get_project(project_id) is None:
            store.save_project(
                {
                    "id": project_id,
                    "title": str(entry.get("title") or project_id),
                    "created_at": iso(utcnow()),
                }
            )
    return store.list_projects()


def project_ids(store: TasksStore, project: str | None, *, config: dict[str, Any] | None = None) -> list[str]:
    if project:
        return [ensure_project(store, project, config=config)["id"]]
    rows = store.list_projects()
    if not rows:
        sync_projects(store, config=config)
        rows = store.list_projects()
    return [row["id"] for row in rows]


def require_campaign(store: TasksStore, reference: str) -> dict[str, Any]:
    """Resolve a campaign by id, unique prefix or exact title."""
    campaign = store.find_campaign(reference)
    if campaign is None:
        raise TasksError(f"no campaign matches {reference!r}")
    return campaign


def campaign_phase(campaign: dict[str, Any], phase: str | None = None) -> str | None:
    """The requested phase if it belongs to the campaign, else its current one."""
    phases = [str(item) for item in campaign.get("phases") or []]
    requested = str(phase or "").strip()
    if requested:
        if requested not in phases:
            raise TasksError(
                f"phase {requested!r} is not one of {', '.join(phases) or '(none)'}"
            )
        return requested
    current = str(campaign.get("phase") or "").strip()
    if current in phases:
        return current
    return phases[0] if phases else None


# ── tasks ───────────────────────────────────────────────────────────────────


def normalize_recurrence(recurrence: str | None) -> tuple[str, timedelta | None]:
    """``once`` · ``daily`` · ``weekly`` · ``every-3-days`` → (stored form, interval)."""
    raw = str(recurrence or "once").strip().lower()
    if raw in ("", "once", "none", "no"):
        return "once", None
    if raw in ("daily", "day", "every-day", "every day"):
        return "daily", timedelta(days=1)
    if raw in ("weekly", "week", "every-week", "every week"):
        return "weekly", timedelta(weeks=1)
    match = _RECURRENCE_DAYS.match(raw)
    if match:
        days = int(match.group(1))
        if days >= 1:
            return f"every-{days}-days", timedelta(days=days)
    raise TasksError(
        f"unknown recurrence {recurrence!r} — use once, daily, weekly or every-3-days"
    )


def _clean_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(value, (list, tuple, set)):
        return [str(part).strip() for part in value if str(part).strip()]
    return [str(value).strip()] if str(value).strip() else []


def add_task(
    store: TasksStore,
    *,
    project: str,
    title: str,
    notes: str = "",
    due: str | None = None,
    recurrence: str = "once",
    priority: Any = "normal",
    owner: str = "me",
    tags: Any = None,
    links: Any = None,
    source: str = "cli",
    campaign: str | None = None,
    phase: str | None = None,
    now: datetime | None = None,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create one task, parsing a human due time and validating recurrence.

    ``campaign`` groups the task into a campaign and pins it to one of the
    campaign's phases; both are optional so every existing caller is unchanged.
    """
    moment = now or utcnow()
    clean_title = str(title or "").strip()
    if not clean_title:
        raise TasksError("a task needs a title")
    recurrence_value, _interval = normalize_recurrence(recurrence)
    project_row_data = ensure_project(store, project, config=config)
    campaign_row: dict[str, Any] | None = None
    phase_value: str | None = None
    if campaign:
        campaign_row = require_campaign(store, str(campaign))
        if campaign_row["project_id"] != project_row_data["id"]:
            raise TasksError(
                f"campaign {campaign_row['id']!r} belongs to project "
                f"{campaign_row['project_id']!r}, not {project_row_data['id']!r}"
            )
        phase_value = campaign_phase(campaign_row, phase)
    elif phase:
        raise TasksError("--phase only makes sense with --campaign")
    due_at = parse_when(due, now=moment)
    due_iso = iso(due_at) if due_at else None
    # Replays must not create the same task twice (2026-10-22: the 06:19 cabinet import
    # duplicated three tasks, and the review card showed both). A task is "the same"
    # when the project, the normalised title and the resolved due moment match — the
    # fields a re-import reproduces exactly. Existing rows are reused, never rewritten:
    # a legacy duplicate already on disk keeps its data.
    normalized_title = clean_title.casefold()
    for existing in store.list_tasks(
        project_id=project_row_data["id"], status=("open", "snoozed"), limit=500
    ):
        if (
            str(existing.get("title") or "").strip().casefold() == normalized_title
            and (existing.get("due_at") or "")[:16] == (due_iso or "")[:16]
        ):
            logger.debug("tasks: duplicate add suppressed (same project, title and due)")
            return existing
    owner_value = str(owner or "me").strip().lower()
    if owner_value not in TASK_OWNERS:
        owner_value = "me"
    task = {
        "id": new_id("t"),
        "project_id": project_row_data["id"],
        "title": clean_title,
        "notes": str(notes or "").strip(),
        "due_at": due_iso,
        "recurrence": recurrence_value,
        "status": "open",
        "priority": priority_value(priority),
        "owner": owner_value,
        "tags": _clean_list(tags),
        "links": _clean_list(links),
        "snooze_until": None,
        "done_at": None,
        "campaign_id": campaign_row["id"] if campaign_row else None,
        "phase": phase_value,
        "created_at": iso(moment),
        "updated_at": iso(moment),
        "source": str(source or "cli"),
    }
    store.save_task(task)
    store.add_event(
        "task.created",
        "ok",
        {
            "title": task["title"],
            "due_at": task["due_at"],
            "recurrence": task["recurrence"],
            "campaign": task["campaign_id"],
            "phase": task["phase"],
        },
        project_id=task["project_id"],
        task_id=task["id"],
        campaign_id=task["campaign_id"],
        at=iso(moment),
    )
    return task


def require_task(store: TasksStore, reference: str) -> dict[str, Any]:
    task = store.find_task(reference)
    if task is None:
        raise TasksError(f"no task matches {reference!r}")
    return task


def complete_task(
    store: TasksStore, reference: str, *, now: datetime | None = None
) -> dict[str, Any]:
    """Finish one occurrence. A recurring task reopens at its next future due time."""
    moment = now or utcnow()
    task = require_task(store, reference)
    if task["status"] == "cancelled":
        raise TasksError(f"task {task['id']} is cancelled")
    if task["status"] == "done":
        return {**task, "recurred": False, "already_done": True}
    # A recurring task is completed once per due occurrence, not once per button
    # press: the claim key includes the due time, so a double-tap cannot skip a
    # whole cycle by advancing the recurrence twice.
    occurrence = f"task.done:{task['id']}:{task.get('due_at') or ''}"
    if not store.claim(occurrence, iso(moment)):
        return {**task, "recurred": False, "already_done": True}
    recurrence, interval = normalize_recurrence(task.get("recurrence"))
    result = dict(task)
    result["recurred"] = False
    if interval is not None:
        # A second Done press a moment after the first must not skip the cycle
        # that was just scheduled: the task now points at its next occurrence,
        # which is in the future, and its done_at is seconds old.
        next_due = parse_iso(task.get("due_at"))
        last_done = parse_iso(task.get("done_at"))
        if (
            next_due is not None
            and next_due > moment
            and last_done is not None
            and (moment - last_done) <= timedelta(minutes=5)
        ):
            return {**task, "recurred": False, "already_done": True}
        base = parse_iso(task.get("due_at")) or moment
        next_due = base + interval
        while next_due <= moment:
            next_due += interval
        task.update(
            status="open",
            due_at=iso(next_due),
            snooze_until=None,
            done_at=iso(moment),
            recurrence=recurrence,
        )
        result["recurred"] = True
        result["next_due"] = task["due_at"]
    else:
        task.update(status="done", done_at=iso(moment), snooze_until=None)
    store.save_task(task)
    store.add_event(
        "task.done",
        "ok",
        {
            "title": task["title"],
            "recurred": result["recurred"],
            "next_due": task.get("due_at"),
        },
        project_id=task["project_id"],
        task_id=task["id"],
        at=iso(moment),
    )
    result.update(task)
    return result


def snooze_task(
    store: TasksStore,
    reference: str,
    *,
    duration: str = "1d",
    now: datetime | None = None,
) -> dict[str, Any]:
    moment = now or utcnow()
    task = require_task(store, reference)
    if task["status"] in ("done", "cancelled"):
        raise TasksError(f"task {task['id']} is {task['status']} and cannot be snoozed")
    delta = parse_duration(duration)
    until = moment + delta
    task.update(status="snoozed", snooze_until=iso(until))
    store.save_task(task)
    store.add_event(
        "task.snoozed",
        "ok",
        {"title": task["title"], "until": task["snooze_until"], "duration": duration},
        project_id=task["project_id"],
        task_id=task["id"],
        at=iso(moment),
    )
    return task


def delegate_task(
    store: TasksStore,
    reference: str,
    *,
    note: str = "",
    now: datetime | None = None,
) -> dict[str, Any]:
    moment = now or utcnow()
    task = require_task(store, reference)
    if task["status"] in ("done", "cancelled"):
        raise TasksError(f"task {task['id']} is {task['status']} and cannot be delegated")
    task.update(owner="agent", status="open", snooze_until=None)
    if note:
        task["notes"] = (task.get("notes") or "").strip()
        task["notes"] = f"{task['notes']}\n\nDelegated: {note}".strip()
    store.save_task(task)
    store.add_event(
        "task.delegated",
        "ok",
        {"title": task["title"], "note": note},
        project_id=task["project_id"],
        task_id=task["id"],
        at=iso(moment),
    )
    return task


def cancel_task(
    store: TasksStore, reference: str, *, reason: str = "", now: datetime | None = None
) -> dict[str, Any]:
    moment = now or utcnow()
    task = require_task(store, reference)
    task.update(status="cancelled", snooze_until=None)
    store.save_task(task)
    store.add_event(
        "task.cancelled",
        "ok",
        {"title": task["title"], "reason": reason},
        project_id=task["project_id"],
        task_id=task["id"],
        at=iso(moment),
    )
    return task


def update_task(
    store: TasksStore,
    reference: str,
    *,
    title: str | None = None,
    notes: str | None = None,
    due: str | None = None,
    priority: Any = None,
    owner: str | None = None,
    tags: Any = None,
    links: Any = None,
    campaign: str | None = None,
    phase: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    moment = now or utcnow()
    task = require_task(store, reference)
    if title is not None and str(title).strip():
        task["title"] = str(title).strip()
    if notes is not None:
        task["notes"] = str(notes).strip()
    if due is not None:
        task["due_at"] = iso(parse_when(due, now=moment)) if str(due).strip() else None
    if priority is not None:
        task["priority"] = priority_value(priority)
    if owner is not None and str(owner).lower() in TASK_OWNERS:
        task["owner"] = str(owner).lower()
    if tags is not None:
        task["tags"] = _clean_list(tags)
    if links is not None:
        task["links"] = _clean_list(links)
    if campaign is not None:
        raw_campaign = str(campaign).strip()
        if not raw_campaign:
            task["campaign_id"] = None
            task["phase"] = None
        else:
            campaign_row = require_campaign(store, raw_campaign)
            if campaign_row["project_id"] != task["project_id"]:
                raise TasksError(
                    f"campaign {campaign_row['id']!r} belongs to project "
                    f"{campaign_row['project_id']!r}, not {task['project_id']!r}"
                )
            task["campaign_id"] = campaign_row["id"]
            task["phase"] = campaign_phase(
                campaign_row,
                phase if phase is not None else task.get("phase"),
            )
    elif phase is not None:
        if not task.get("campaign_id"):
            raise TasksError("--phase only makes sense with --campaign")
        campaign_row = require_campaign(store, str(task["campaign_id"]))
        task["phase"] = campaign_phase(campaign_row, phase) if str(phase).strip() else None
    store.save_task(task)
    store.add_event(
        "task.updated",
        "ok",
        {
            "title": task["title"],
            "campaign": task.get("campaign_id"),
            "phase": task.get("phase"),
        },
        project_id=task["project_id"],
        task_id=task["id"],
        campaign_id=task.get("campaign_id"),
        at=iso(moment),
    )
    return task


def wake_snoozed(store: TasksStore, *, now: datetime | None = None) -> list[dict[str, Any]]:
    """Snoozed tasks whose window elapsed become open again (idempotent by status)."""
    moment = now or utcnow()
    woken: list[dict[str, Any]] = []
    for task in store.list_tasks(status="snoozed", limit=5000):
        until = parse_iso(task.get("snooze_until"))
        if until is None or until > moment:
            continue
        task.update(status="open", snooze_until=None)
        store.save_task(task)
        store.add_event(
            "task.woke",
            "ok",
            {"title": task["title"], "due_at": task.get("due_at")},
            project_id=task["project_id"],
            task_id=task["id"],
            at=iso(moment),
        )
        woken.append(task)
    return woken


def due_tasks(
    store: TasksStore,
    *,
    project_id: str | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    moment = now or utcnow()
    rows = store.list_tasks(project_id=project_id, status="open", limit=5000)
    out: list[dict[str, Any]] = []
    for task in rows:
        due = parse_iso(task.get("due_at"))
        if due is not None and due <= moment:
            out.append(task)
    return out


# ── triggers & actions ──────────────────────────────────────────────────────


def next_run_for(schedule: str, after: datetime | None = None) -> str:
    """The next fire of *schedule* after *after*, stored as UTC ISO."""
    moment = after or utcnow()
    from navig.scheduler.cron_service import CronParser

    local = as_utc(moment).astimezone().replace(tzinfo=None)
    nxt = CronParser.calculate_next(schedule, local)
    return iso(nxt)


def _validate_schedule(schedule: str) -> None:
    try:
        from navig.scheduler.cron_service import CronParser

        ok, reason = CronParser.validate(schedule)
    except Exception as exc:  # noqa: BLE001 — no scheduler in a partial install
        raise TasksError(f"the scheduler is unavailable: {exc}") from exc
    if not ok:
        raise TasksError(reason or f"invalid schedule: {schedule!r}")


def add_trigger(
    store: TasksStore,
    *,
    project: str,
    kind: str,
    config: dict[str, Any] | None = None,
    schedule: str | None = None,
    enabled: bool = True,
    actions: list[dict[str, Any]] | None = None,
    now: datetime | None = None,
    config_root: dict[str, Any] | None = None,
) -> dict[str, Any]:
    moment = now or utcnow()
    project_row_data = ensure_project(store, project, config=config_root)
    trigger_kind = str(kind or "").strip().lower()
    if trigger_kind not in TRIGGER_KINDS:
        raise TasksError(f"unknown trigger kind {kind!r} — use {', '.join(TRIGGER_KINDS)}")
    node = dict(config or {})
    if schedule:
        node["schedule"] = schedule
    next_run: str | None = None
    if trigger_kind in ("cron", "email_digest"):
        schedule_value = str(node.get("schedule") or "").strip()
        if not schedule_value:
            raise TasksError(f"a {trigger_kind} trigger needs a schedule")
        _validate_schedule(schedule_value)
        next_run = next_run_for(schedule_value, moment)
    trigger = {
        "id": new_id("x"),
        "project_id": project_row_data["id"],
        "kind": trigger_kind,
        "config": node,
        "enabled": 1 if enabled else 0,
        "next_run": next_run,
        "last_fired_at": None,
        "created_at": iso(moment),
        "updated_at": iso(moment),
    }
    store.save_trigger(trigger)
    store.add_event(
        "trigger.created",
        "ok",
        {"kind": trigger_kind, "schedule": node.get("schedule")},
        project_id=trigger["project_id"],
        trigger_id=trigger["id"],
        at=iso(moment),
    )
    created_actions = []
    for action in actions or []:
        created_actions.append(
            add_action(store, trigger=trigger["id"], kind=action.get("kind"),
                       config=action.get("config"), now=moment, config_root=config_root)
        )
    trigger = store.get_trigger(trigger["id"]) or trigger
    trigger["actions"] = created_actions
    return trigger


def add_action(
    store: TasksStore,
    *,
    trigger: str,
    kind: str,
    config: dict[str, Any] | None = None,
    enabled: bool = True,
    now: datetime | None = None,
    config_root: dict[str, Any] | None = None,
) -> dict[str, Any]:
    moment = now or utcnow()
    trigger_row = store.find_trigger(trigger)
    if trigger_row is None:
        raise TasksError(f"no trigger matches {trigger!r}")
    action_kind = str(kind or "").strip().lower()
    if action_kind not in ACTION_KINDS:
        raise TasksError(f"unknown action kind {kind!r} — use {', '.join(ACTION_KINDS)}")
    node = dict(config or {})
    if action_kind == "shell":
        command = str(node.get("command") or "").strip()
        if not command:
            raise TasksError("a shell action needs config.command")
        # The executor re-checks the live allowlist, so this row only records the
        # command; it never becomes a permission of its own.
    action = {
        "id": new_id("a"),
        "trigger_id": trigger_row["id"],
        "kind": action_kind,
        "config": node,
        "enabled": 1 if enabled else 0,
        "created_at": iso(moment),
        "updated_at": iso(moment),
    }
    store.save_action(action)
    store.add_event(
        "action.created",
        "ok",
        {"kind": action_kind},
        project_id=trigger_row["project_id"],
        trigger_id=trigger_row["id"],
        at=iso(moment),
    )
    return action


def set_trigger_enabled(store: TasksStore, reference: str, enabled: bool) -> dict[str, Any]:
    trigger = store.find_trigger(reference)
    if trigger is None:
        raise TasksError(f"no trigger matches {reference!r}")
    values: dict[str, Any] = {"enabled": 1 if enabled else 0}
    if enabled and trigger["kind"] in ("cron", "email_digest") and not trigger.get("next_run"):
        values["next_run"] = next_run_for(str(trigger["config"].get("schedule") or ""))
    store.update_trigger(trigger["id"], values)
    return store.get_trigger(trigger["id"]) or trigger


def set_action_enabled(store: TasksStore, reference: str, enabled: bool) -> dict[str, Any]:
    action = store.find_action(reference)
    if action is None:
        raise TasksError(f"no action matches {reference!r}")
    store.save_action({**action, "enabled": 1 if enabled else 0})
    return store.get_action(action["id"]) or action


def remove_trigger(store: TasksStore, reference: str) -> dict[str, Any]:
    """Delete a trigger and its actions. The event log keeps what it did."""
    trigger = store.find_trigger(reference)
    if trigger is None:
        raise TasksError(f"no trigger matches {reference!r}")
    actions = store.list_actions(trigger_id=trigger["id"])
    for action in actions:
        store.delete_action(action["id"])
    store.delete_trigger(trigger["id"])
    store.add_event(
        "trigger.removed",
        "ok",
        {"kind": trigger["kind"], "actions": len(actions)},
        project_id=trigger["project_id"],
        trigger_id=trigger["id"],
    )
    return trigger


# ── fire ────────────────────────────────────────────────────────────────────


def _action_runner_kwargs(
    *,
    sender: Any,
    chat: str | int | None,
    email_source: Any,
    router: Any,
    agent_runner: Any,
    shell_runner: Any,
    http_client: Any,
    email_drafter: Any,
) -> dict[str, Any]:
    return {
        "sender": sender,
        "chat": chat,
        "email_source": email_source,
        "router": router,
        "agent_runner": agent_runner,
        "shell_runner": shell_runner,
        "http_client": http_client,
        "email_drafter": email_drafter,
    }


async def fire_trigger(
    store: TasksStore,
    trigger: dict[str, Any],
    *,
    now: datetime,
    context: FireContext,
    dry_run: bool = False,
    config: dict[str, Any] | None = None,
    sender: Any = None,
    chat: str | int | None = None,
    agent_runner: Any = None,
    shell_runner: Any = None,
    http_client: Any = None,
    email_drafter: Any = None,
) -> dict[str, Any]:
    """Run one trigger's actions (or park them as approvals)."""
    from . import actions as A

    actions = store.list_actions(trigger_id=trigger["id"], enabled=True)
    results: list[dict[str, Any]] = []
    if not actions:
        store.add_event(
            "trigger.fired",
            "no_actions",
            {"trigger": trigger["id"]},
            project_id=trigger["project_id"],
            trigger_id=trigger["id"],
            at=iso(now),
        )
        return {"trigger": trigger["id"], "actions": [], "fired": True}

    mapping = context.as_mapping()
    for action in actions:
        if dry_run:
            results.append({"action": action["id"], "kind": action["kind"], "status": "dry_run"})
            continue
        if action["kind"] == "agent_run" and mapping.get("campaign_id"):
            from . import campaign as CAM

            refusal = CAM.enforce_agent_budget(
                store, mapping["campaign_id"], action="agent_run", now=now
            )
            if refusal is not None:
                store.add_event(
                    "action.budget_blocked",
                    "blocked",
                    {
                        "action": action["id"],
                        "campaign": refusal["campaign"]["id"],
                        "reason": refusal["blocker"],
                    },
                    project_id=trigger["project_id"],
                    trigger_id=trigger["id"],
                    task_id=context.task["id"] if context.task else None,
                    campaign_id=refusal["campaign"]["id"],
                    at=iso(now),
                )
                results.append(
                    {
                        "action": action["id"],
                        "kind": action["kind"],
                        "status": "blocked",
                        "ok": False,
                        "blocker": refusal["blocker"],
                        "detail": refusal["detail"],
                        "campaign": refusal["campaign"]["id"],
                    }
                )
                continue
        if A.requires_approval(action):
            approval = A.create_approval(store, action, trigger, mapping, now=now)
            try:
                receipt = await A.send_approval_card(
                    approval, sender=sender, chat=chat, config=config
                )
            except Exception as exc:  # noqa: BLE001 — the approval still exists in NAVIG
                receipt = {"sent": False, "error": f"{type(exc).__name__}: {exc}"}
            store.add_event(
                "action.pending_approval",
                "pending" if receipt.get("sent") else "pending_no_card",
                {
                    "action": action["kind"],
                    "approval": approval["id"],
                    "card": receipt,
                },
                project_id=trigger["project_id"],
                trigger_id=trigger["id"],
                at=iso(now),
            )
            results.append(
                {
                    "action": action["id"],
                    "kind": action["kind"],
                    "status": "pending_approval",
                    "approval": approval["id"],
                    "card_sent": bool(receipt.get("sent")),
                }
            )
            continue
        result = await A.execute_action(
            action,
            mapping,
            store=store,
            now=now,
            config=config,
            sender=sender,
            chat=chat,
            agent_runner=agent_runner,
            shell_runner=shell_runner,
            http_client=http_client,
            email_drafter=email_drafter,
        )
        store.add_event(
            "action.result",
            "ok" if result.get("ok") else "failed",
            {"action": action["kind"], "result": result},
            project_id=trigger["project_id"],
            trigger_id=trigger["id"],
            at=iso(now),
        )
        results.append({"action": action["id"], "kind": action["kind"], **result})
    store.add_event(
        "trigger.fired",
        "ok",
        {"actions": len(actions)},
        project_id=trigger["project_id"],
        trigger_id=trigger["id"],
        at=iso(now),
    )
    return {"trigger": trigger["id"], "actions": results, "fired": True}


async def _fire_scheduled(
    store: TasksStore,
    trigger: dict[str, Any],
    *,
    now: datetime,
    config: dict[str, Any] | None,
    dry_run: bool,
    **runners: Any,
) -> dict[str, Any]:
    node = trigger.get("config") or {}
    schedule = str(node.get("schedule") or "").strip()
    if not schedule:
        store.add_event(
            "trigger.error",
            "failed",
            {"reason": "no schedule configured"},
            project_id=trigger["project_id"],
            trigger_id=trigger["id"],
            at=iso(now),
        )
        return {"fired": False, "reason": "no schedule configured"}
    slot = trigger.get("next_run")
    due = parse_iso(slot)
    if due is None:
        store.update_trigger(trigger["id"], {"next_run": next_run_for(schedule, now)})
        return {"fired": False, "reason": "schedule initialised"}
    if due > now:
        return {"fired": False, "reason": "not due"}
    if dry_run:
        return {"fired": False, "would_fire": True, "trigger": trigger["id"], "slot": slot}
    if not store.claim(f"sched:{trigger['id']}:{slot}", iso(now)):
        return {"fired": False, "reason": "already claimed"}
    # Claim the next slot BEFORE doing anything: a crash skips one occurrence
    # rather than repeating this one.
    store.update_trigger(
        trigger["id"],
        {"next_run": next_run_for(schedule, now), "last_fired_at": iso(now)},
    )
    context = FireContext(
        project_id=trigger["project_id"],
        project_title=C.project_title(trigger["project_id"], config),
        trigger=trigger,
    )
    summary: dict[str, Any] = {"fired": True, "trigger": trigger["id"]}
    if trigger["kind"] == "email_digest":
        from . import email_digest

        digest = await email_digest.run(
            trigger,
            project_title=context.project_title,
            now=now,
            config=config,
            sender=runners.get("sender"),
            chat=runners.get("chat"),
            email_source=runners.get("email_source"),
            router=runners.get("router"),
            dry_run=dry_run,
        )
        summary["digest"] = {key: value for key, value in digest.items() if key != "brief"}
        context = FireContext(
            project_id=trigger["project_id"],
            project_title=context.project_title,
            trigger=trigger,
            digest=digest,
        )
        store.add_event(
            "digest.result",
            str(digest.get("status") or "unknown"),
            {
                "path": digest.get("path"),
                "reason": digest.get("reason"),
                "items": digest.get("items"),
                "sent": digest.get("sent"),
            },
            project_id=trigger["project_id"],
            trigger_id=trigger["id"],
            at=iso(now),
        )
    result = await fire_trigger(
        store,
        trigger,
        now=now,
        context=context,
        config=config,
        sender=runners.get("sender"),
        chat=runners.get("chat"),
        agent_runner=runners.get("agent_runner"),
        shell_runner=runners.get("shell_runner"),
        http_client=runners.get("http_client"),
        email_drafter=runners.get("email_drafter"),
    )
    summary.update(result)
    return summary


def _task_matches(task: dict[str, Any], node: dict[str, Any]) -> bool:
    tag = str(node.get("tag") or "").strip().lower()
    if tag and tag not in [str(item).lower() for item in task.get("tags") or []]:
        return False
    priority = node.get("priority")
    if priority is not None and priority_value(priority) != priority_value(task.get("priority")):
        return False
    owner = str(node.get("owner") or "").strip().lower()
    if owner and owner not in (task.get("owner"), "any"):
        return False
    return True


async def tick(
    store: TasksStore,
    *,
    now: datetime | None = None,
    project: str | None = None,
    dry_run: bool = False,
    config: dict[str, Any] | None = None,
    sender: Any = None,
    chat: str | int | None = None,
    email_source: Any = None,
    router: Any = None,
    agent_runner: Any = None,
    shell_runner: Any = None,
    http_client: Any = None,
    email_drafter: Any = None,
    ensure_schedule: bool = False,
) -> dict[str, Any]:
    """One scheduler pass — safe to run every minute from cron.

    It wakes snoozes, fires due ``task_due`` triggers, fires due scheduled
    triggers, and (only when ``config.poll`` is true) polls email. Every fire is
    claimed before it acts, so two ticks at the same minute fire once.
    """
    moment = now or utcnow()
    summary: dict[str, Any] = {
        "at": iso(moment),
        "woken": 0,
        "fired": 0,
        "approvals": 0,
        "digests": [],
        "would_fire": [],
        "errors": [],
    }
    if not dry_run:
        woken = wake_snoozed(store, now=moment)
        summary["woken"] = len(woken)
    if ensure_schedule and not dry_run:
        try:
            from . import schedule

            summary["schedule"] = schedule.ensure_review_schedule(config=config, once=True)
        except Exception as exc:  # noqa: BLE001 — scheduling must not fail the tick
            summary["errors"].append(f"schedule: {exc}")

    try:
        ids = project_ids(store, project, config=config)
    except TasksError as exc:
        summary["errors"].append(str(exc))
        return summary
    runners = _action_runner_kwargs(
        sender=sender, chat=chat, email_source=email_source, router=router,
        agent_runner=agent_runner, shell_runner=shell_runner, http_client=http_client,
        email_drafter=email_drafter,
    )
    action_runners = {
        key: runners[key]
        for key in ("sender", "chat", "agent_runner", "shell_runner", "http_client",
                    "email_drafter")
    }
    scheduled_runners = {
        **action_runners,
        "email_source": email_source,
        "router": router,
    }
    for project_id in ids:
        triggers = store.list_triggers(project_id=project_id, enabled=True)
        for trigger in triggers:
            if trigger["kind"] == "task_due":
                due = due_tasks(store, project_id=project_id, now=moment)
                node = trigger.get("config") or {}
                for task in due:
                    if not _task_matches(task, node):
                        continue
                    if dry_run:
                        summary["would_fire"].append(
                            {"trigger": trigger["id"], "task": task["id"], "kind": "task_due"}
                        )
                        continue
                    key = f"task_due:{trigger['id']}:{task['id']}:{task.get('due_at') or ''}"
                    if not store.claim(key, iso(moment)):
                        continue
                    context = FireContext(
                        project_id=project_id,
                        project_title=C.project_title(project_id, config),
                        trigger=trigger,
                        task=task,
                        campaign=(
                            store.get_campaign(task["campaign_id"])
                            if task.get("campaign_id")
                            else None
                        ),
                    )
                    try:
                        result = await fire_trigger(
                            store, trigger, now=moment, context=context, config=config,
                            **action_runners,
                        )
                    except Exception as exc:  # noqa: BLE001 — continue with the next task
                        summary["errors"].append(f"{trigger['id']}/{task['id']}: {exc}")
                        store.add_event(
                            "trigger.error", "failed", {"reason": str(exc)},
                            project_id=project_id, trigger_id=trigger["id"],
                            task_id=task["id"], at=iso(moment),
                        )
                        continue
                    summary["fired"] += 1 if result.get("fired") else 0
                    summary["approvals"] += sum(
                        1 for item in result.get("actions") or []
                        if item.get("status") == "pending_approval"
                    )
            elif trigger["kind"] in ("cron", "email_digest"):
                try:
                    result = await _fire_scheduled(
                        store, trigger, now=moment, config=config, dry_run=dry_run,
                        **scheduled_runners,
                    )
                except Exception as exc:  # noqa: BLE001 — one broken trigger must not stop the tick
                    summary["errors"].append(f"{trigger['id']}: {exc}")
                    store.add_event(
                        "trigger.error", "failed", {"reason": str(exc)},
                        project_id=trigger["project_id"], trigger_id=trigger["id"],
                        at=iso(moment),
                    )
                    continue
                if result.get("would_fire"):
                    summary["would_fire"].append(
                        {"trigger": trigger["id"], "kind": trigger["kind"],
                         "slot": result.get("slot")}
                    )
                if result.get("fired"):
                    summary["fired"] += 1
                if result.get("digest"):
                    summary["digests"].append(result["digest"])
                summary["approvals"] += sum(
                    1 for item in result.get("actions") or []
                    if item.get("status") == "pending_approval"
                )
            elif trigger["kind"] == "email":
                node = trigger.get("config") or {}
                if not node.get("poll") or dry_run:
                    continue
                try:
                    result = await _poll_email(
                        store, trigger, now=moment, config=config,
                        email_source=email_source, **action_runners,
                    )
                    summary["fired"] += result.get("fired", 0)
                except Exception as exc:  # noqa: BLE001 — a mail poll must not stop the tick
                    summary["errors"].append(f"email poll {trigger['id']}: {exc}")
    return summary


async def _poll_email(
    store: TasksStore,
    trigger: dict[str, Any],
    *,
    now: datetime,
    config: dict[str, Any] | None,
    email_source: Any = None,
    **runners: Any,
) -> dict[str, Any]:
    """Optional email polling. The preferred path is the watch bridge (``ingest_event``)."""
    from . import email_digest

    messages = await email_digest.search_emails(trigger, email_source=email_source)
    seed_key = f"email-seeded:{trigger['id']}"
    if not store.get_setting(seed_key):
        for message in messages:
            store.claim(f"email:{trigger['id']}:{_message_key(message)}", iso(now))
        store.set_setting(seed_key, iso(now))
        return {"fired": 0, "seeded": len(messages)}
    fired = 0
    for message in messages:
        if not _message_matches(trigger.get("config") or {}, "email", message):
            continue
        key = f"email:{trigger['id']}:{_message_key(message)}"
        if not store.claim(key, iso(now)):
            continue
        context = FireContext(
            project_id=trigger["project_id"],
            project_title=C.project_title(trigger["project_id"], config),
            trigger=trigger,
            message=message,
        )
        result = await fire_trigger(
            store, trigger, now=now, context=context, config=config, **runners
        )
        fired += 1 if result.get("fired") else 0
    return {"fired": fired}


def _message_key(message: dict[str, Any]) -> str:
    for key in ("id", "message_id", "uid"):
        value = str(message.get(key) or "").strip()
        if value:
            return value
    digest = hashlib.sha256(
        json.dumps(message, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()
    return digest[:16]


def _message_matches(node: dict[str, Any], kind: str, message: dict[str, Any]) -> bool:
    matcher = node.get("matcher") if isinstance(node.get("matcher"), dict) else node
    if not isinstance(matcher, dict):
        return True
    sender = str(matcher.get("source") or matcher.get("from") or "").strip().lower()
    if sender and sender not in str(message.get("from") or "").lower():
        return False
    labels = [str(item).lower() for item in message.get("labels") or []]
    label = str(matcher.get("label") or "").strip().lower()
    if label and label not in labels:
        return False
    subject = str(matcher.get("subject") or "").strip().lower()
    if subject and subject not in str(message.get("subject") or "").lower():
        return False
    text = str(matcher.get("text") or matcher.get("contains") or "").strip().lower()
    if text:
        haystack = " ".join(
            str(message.get(key) or "") for key in ("title", "text", "subject", "snippet", "body")
        ).lower()
        if text not in haystack:
            return False
    chat = str(matcher.get("chat") or "").strip()
    if chat and chat != str(message.get("chat_id") or message.get("chat") or ""):
        return False
    return True


async def ingest_event(
    store: TasksStore,
    kind: str,
    payload: dict[str, Any],
    *,
    project: str | None = None,
    now: datetime | None = None,
    config: dict[str, Any] | None = None,
    sender: Any = None,
    chat: str | int | None = None,
    agent_runner: Any = None,
    shell_runner: Any = None,
    http_client: Any = None,
    email_drafter: Any = None,
    router: Any = None,
    email_source: Any = None,
) -> dict[str, Any]:
    """Feed an already-received email/Telegram message into matching triggers.

    This is the bridge the mail watch calls. Idempotent on the source message id,
    so replaying the same batch cannot fire twice.
    """
    moment = now or utcnow()
    event_kind = str(kind or "").strip().lower()
    if event_kind not in ("email", "telegram"):
        raise TasksError("event kind must be email or telegram")
    messages: list[dict[str, Any]]
    if isinstance(payload.get("messages"), list):
        messages = [dict(item) for item in payload["messages"] if isinstance(item, dict)]
    elif isinstance(payload.get("message"), dict):
        messages = [dict(payload["message"])]
    else:
        messages = [dict(payload)]
    triggers = store.list_triggers(kind=event_kind, enabled=True)
    if project:
        project_id = ensure_project(store, project, config=config)["id"]
        triggers = [row for row in triggers if row["project_id"] == project_id]
    fired = 0
    skipped = 0
    for trigger in triggers:
        for message in messages:
            if not _message_matches(trigger.get("config") or {}, event_kind, message):
                skipped += 1
                continue
            key = f"{event_kind}:{trigger['id']}:{_message_key(message)}"
            if not store.claim(key, iso(moment)):
                skipped += 1
                continue
            context = FireContext(
                project_id=trigger["project_id"],
                project_title=C.project_title(trigger["project_id"], config),
                trigger=trigger,
                message=message,
            )
            result = await fire_trigger(
                store,
                trigger,
                now=moment,
                context=context,
                config=config,
                sender=sender,
                chat=chat,
                agent_runner=agent_runner,
                shell_runner=shell_runner,
                http_client=http_client,
                email_drafter=email_drafter,
            )
            fired += 1 if result.get("fired") else 0
    return {"kind": event_kind, "messages": len(messages), "fired": fired, "skipped": skipped}


async def fire_webhook(
    store: TasksStore,
    trigger_reference: str,
    payload: dict[str, Any],
    *,
    provided_secret: str = "",
    now: datetime | None = None,
    config: dict[str, Any] | None = None,
    sender: Any = None,
    chat: str | int | None = None,
    agent_runner: Any = None,
    shell_runner: Any = None,
    http_client: Any = None,
    email_drafter: Any = None,
) -> dict[str, Any]:
    """Fire one webhook trigger, with an optional shared secret."""
    moment = now or utcnow()
    trigger = store.find_trigger(trigger_reference)
    if trigger is None:
        raise TasksError(f"no trigger matches {trigger_reference!r}")
    if trigger["kind"] != "webhook":
        raise TasksError(f"trigger {trigger['id']} is {trigger['kind']}, not webhook")
    if not trigger["enabled"]:
        raise TasksError(f"trigger {trigger['id']} is disabled")
    node = trigger.get("config") or {}
    expected = str(node.get("secret") or "").strip()
    if expected and not hmac.compare_digest(str(provided_secret or ""), expected):
        raise PermissionError("webhook secret does not match")
    event_id = str(
        payload.get("id")
        or payload.get("event_id")
        or hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()[:16]
    )
    if not store.claim(f"webhook:{trigger['id']}:{event_id}", iso(moment)):
        return {"fired": False, "reason": "already received", "trigger": trigger["id"]}
    context = FireContext(
        project_id=trigger["project_id"],
        project_title=C.project_title(trigger["project_id"], config),
        trigger=trigger,
        extra={"event": event_id, "payload": redact_mapping(payload)},
    )
    result = await fire_trigger(
        store, trigger, now=moment, context=context, config=config, sender=sender, chat=chat,
        agent_runner=agent_runner, shell_runner=shell_runner, http_client=http_client,
        email_drafter=email_drafter,
    )
    return {"trigger": trigger["id"], **result}


async def run_trigger_now(
    store: TasksStore,
    reference: str,
    *,
    now: datetime | None = None,
    dry_run: bool = False,
    config: dict[str, Any] | None = None,
    sender: Any = None,
    chat: str | int | None = None,
    email_source: Any = None,
    router: Any = None,
    agent_runner: Any = None,
    shell_runner: Any = None,
    http_client: Any = None,
    email_drafter: Any = None,
) -> dict[str, Any]:
    """Fire one trigger by hand; the schedule is left untouched."""
    moment = now or utcnow()
    trigger = store.find_trigger(reference)
    if trigger is None:
        raise TasksError(f"no trigger matches {reference!r}")
    if not trigger["enabled"]:
        raise TasksError(f"trigger {trigger['id']} is disabled")
    context = FireContext(
        project_id=trigger["project_id"],
        project_title=C.project_title(trigger["project_id"], config),
        trigger=trigger,
        extra={"manual": True},
    )
    if trigger["kind"] == "email_digest":
        from . import email_digest

        digest = await email_digest.run(
            trigger,
            project_title=context.project_title,
            now=moment,
            config=config,
            sender=sender,
            chat=chat,
            email_source=email_source,
            router=router,
            dry_run=dry_run,
        )
        context = FireContext(
            project_id=trigger["project_id"],
            project_title=context.project_title,
            trigger=trigger,
            digest=digest,
        )
    result = await fire_trigger(
        store, trigger, now=moment, context=context, dry_run=dry_run, config=config,
        sender=sender, chat=chat, agent_runner=agent_runner, shell_runner=shell_runner,
        http_client=http_client, email_drafter=email_drafter,
    )
    return {"trigger": trigger["id"], "kind": trigger["kind"], **result}


def overview(store: TasksStore, *, now: datetime | None = None) -> dict[str, Any]:
    moment = now or utcnow()
    projects = store.list_projects()
    tasks = store.list_tasks(status=TASK_STATUSES, limit=5000)
    due = [task for task in tasks if task["status"] == "open" and _is_due(task, moment)]
    campaigns = store.list_campaigns(limit=5000)
    return {
        "projects": len(projects),
        "tasks": {
            "total": len(tasks),
            "open": sum(1 for task in tasks if task["status"] == "open"),
            "snoozed": sum(1 for task in tasks if task["status"] == "snoozed"),
            "done": sum(1 for task in tasks if task["status"] == "done"),
            "cancelled": sum(1 for task in tasks if task["status"] == "cancelled"),
            "due": len(due),
            "overdue": sum(1 for task in due if _is_overdue(task, moment)),
        },
        "campaigns": {
            "total": len(campaigns),
            "active": sum(1 for row in campaigns if row.get("state") == "active"),
            "blocked": sum(1 for row in campaigns if row.get("state") == "blocked"),
            "done": sum(1 for row in campaigns if row.get("state") == "done"),
        },
        "triggers": {
            "total": len(store.list_triggers()),
            "enabled": len(store.list_triggers(enabled=True)),
        },
        "actions": {"total": len(store.list_actions())},
        "approvals": {"pending": len(store.list_approvals(status="pending"))},
        "projects_rows": [
            {
                "id": project["id"],
                "title": project["title"],
                "open": store.count_tasks(project_id=project["id"], status="open"),
                "snoozed": store.count_tasks(project_id=project["id"], status="snoozed"),
            }
            for project in projects
        ],
    }


def _is_due(task: dict[str, Any], now: datetime) -> bool:
    due = parse_iso(task.get("due_at"))
    return due is not None and due <= now


def _is_overdue(task: dict[str, Any], now: datetime) -> bool:
    due = parse_iso(task.get("due_at"))
    return due is not None and due < now


def describe_task(task: dict[str, Any], *, now: datetime | None = None) -> str:
    """One review line: title, owner and human timing."""
    moment = now or utcnow()
    bits = [task.get("title") or "(untitled)"]
    if task.get("owner") == "agent":
        bits.append("agent")
    bits.append(human_when(parse_iso(task.get("due_at")), now=moment))
    return " · ".join(bits)


__all__ = [
    "FireContext",
    "TasksError",
    "add_action",
    "add_task",
    "add_trigger",
    "cancel_task",
    "complete_task",
    "delegate_task",
    "describe_task",
    "due_tasks",
    "ensure_project",
    "fire_trigger",
    "fire_webhook",
    "ingest_event",
    "new_id",
    "next_run_for",
    "normalize_recurrence",
    "overview",
    "project_ids",
    "remove_trigger",
    "require_task",
    "run_trigger_now",
    "set_action_enabled",
    "set_trigger_enabled",
    "snooze_task",
    "sync_projects",
    "tick",
    "update_task",
    "wake_snoozed",
]
