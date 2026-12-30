"""The "don't forget" loop: one review card grouped by project.

The digest is intentionally narrow — due, overdue, and snoozes that expire
within a day. A task with no due date is not nagged; it appears in
``navig tasks list`` when the operator looks. This is the difference between a
useful review and a notification the operator mutes.

Buttons per task: Done · Snooze 1d · Delegate · Open. The card handler rebuilds
the digest from the store, so a press hours later is still correct.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import Any

from . import config as C
from .engine import describe_task
from .store import TasksStore
from .timeutil import as_utc, human_when, iso, parse_iso, utcnow

#: A snooze this close to waking is worth showing before it disappears.
SNOOZE_HORIZON = timedelta(hours=24)


def _end_of_day(moment: datetime) -> datetime:
    local = as_utc(moment).astimezone()
    return datetime.combine(local.date(), time(23, 59)).astimezone()


def _bucket(task: dict[str, Any], now: datetime, end_of_day: datetime) -> str | None:
    if task["status"] == "snoozed":
        until = parse_iso(task.get("snooze_until"))
        if until is not None and until <= now + SNOOZE_HORIZON:
            return "snoozed"
        return None
    if task["status"] != "open":
        return None
    due = parse_iso(task.get("due_at"))
    if due is None:
        return None
    if due < now:
        return "overdue"
    if due <= end_of_day:
        return "due"
    return None


def _reason(task: dict[str, Any], bucket: str, now: datetime) -> str:
    if bucket == "snoozed":
        until = parse_iso(task.get("snooze_until"))
        if until is not None and until <= now:
            return "snooze expired — due again"
        return f"wakes {human_when(until, now=now)}"
    due = parse_iso(task.get("due_at"))
    if bucket == "overdue":
        return human_when(due, now=now)
    if due is not None:
        return f"due {due.astimezone():%H:%M}"
    return "due"


def _campaign_summaries(
    store: TasksStore, tasks: list[dict[str, Any]], *, now: datetime
) -> dict[str, dict[str, Any]]:
    """Progress for the campaigns represented in this digest (never a shell run)."""
    from . import campaign as CAM

    out: dict[str, dict[str, Any]] = {}
    for task in tasks:
        campaign_id = str(task.get("campaign_id") or "").strip()
        if not campaign_id or campaign_id in out:
            continue
        row = store.get_campaign(campaign_id)
        if row is not None:
            out[campaign_id] = CAM.campaign_summary(store, row, now=now)
    return out


def review_digest(
    store: TasksStore,
    *,
    project: str | None = None,
    now: datetime | None = None,
    limit: int = 12,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Due/overdue/snooze-expiring tasks grouped by project, capped for one card.

    A task that belongs to a campaign also carries the campaign's phase and
    progress; each project gets a `campaigns` list for the card's
    "Campaign status" section.
    """
    moment = now or utcnow()
    end = _end_of_day(moment)
    if project:
        rows = store.list_tasks(project_id=C.slugify(project), status=("open", "snoozed"))
    else:
        rows = store.list_tasks(status=("open", "snoozed"), limit=5000)
    campaigns = _campaign_summaries(store, rows, now=moment)
    grouped: dict[str, list[dict[str, Any]]] = {}
    for task in rows:
        bucket = _bucket(task, moment, end)
        if bucket is None:
            continue
        brief = campaigns.get(str(task.get("campaign_id") or ""))
        grouped.setdefault(task["project_id"], []).append(
            {
                **task,
                "bucket": bucket,
                "reason": _reason(task, bucket, moment),
                "summary": describe_task(task, now=moment),
                "campaign": brief,
            }
        )
    projects = []
    total = 0
    truncated = False
    for project_id in sorted(grouped):
        tasks = grouped[project_id]
        order = {"overdue": 0, "due": 1, "snoozed": 2}
        tasks.sort(
            key=lambda row: (
                order.get(row["bucket"], 3),
                -int(row.get("priority") or 2),
                row.get("due_at") or "",
            )
        )
        selected = tasks
        if total + len(selected) > limit:
            selected = selected[: max(0, limit - total)]
            truncated = True
        if not selected:
            continue
        total += len(selected)
        seen: dict[str, dict[str, Any]] = {}
        for row in selected:
            campaign_id = str(row.get("campaign_id") or "")
            if campaign_id and campaign_id not in seen:
                seen[campaign_id] = campaigns.get(campaign_id) or {}
        projects.append(
            {
                "id": project_id,
                "title": (store.get_project(project_id) or {}).get("title") or project_id,
                "tasks": selected,
                "campaigns": [brief for brief in seen.values() if brief],
                "overdue": sum(1 for row in selected if row["bucket"] == "overdue"),
                "due": sum(1 for row in selected if row["bucket"] == "due"),
                "snoozed": sum(1 for row in selected if row["bucket"] == "snoozed"),
            }
        )
    return {
        "generated_at": iso(moment),
        "projects": projects,
        "total": total,
        "truncated": truncated,
        "limit": limit,
    }


def review_text(digest: dict[str, Any]) -> str:
    """Plain-text body for the Telegram card (no markdown parsing on the wire)."""
    if not digest.get("total"):
        return "Nothing is due. Enjoy the quiet."
    lines = [f"{digest['total']} task(s) need you", ""]
    for project in digest.get("projects") or []:
        lines.append(str(project.get("title") or project.get("id")))
        for task in project.get("tasks") or []:
            marker = "!" if task.get("bucket") == "overdue" else "·"
            owner = " [agent]" if task.get("owner") == "agent" else ""
            campaign = task.get("campaign") or {}
            phase = (
                f" · {campaign.get('title')} / {campaign.get('phase')}"
                if campaign
                else ""
            )
            lines.append(
                f"  {marker} {task['title']}{owner}{phase} — {task['reason']}"
            )
        campaigns = project.get("campaigns") or []
        if campaigns:
            lines.append("  Campaign status")
            for campaign in campaigns:
                state = campaign.get("state") or "planned"
                current = campaign.get("current") or {}
                lines.append(
                    f"    ▸ {campaign.get('title')} · {campaign.get('phase')} · "
                    f"{current.get('done', 0)}/{current.get('total', 0)} done"
                    f" ({current.get('percent', 0)}%) · {state}"
                )
        lines.append("")
    if digest.get("truncated"):
        lines.append(f"More than {digest.get('limit', 12)} are waiting — see navig tasks list.")
    return "\n".join(lines).strip()


async def send_review(
    store: TasksStore,
    *,
    project: str | None = None,
    now: datetime | None = None,
    limit: int | None = None,
    config: dict[str, Any] | None = None,
    sender: Any = None,
    chat: str | int | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Build and send (or preview) the review card. Never raises for a missing chat."""
    moment = now or utcnow()
    review_cfg = C.review(config)
    count = int(limit or review_cfg["limit"])
    digest = review_digest(
        store, project=project, now=moment, limit=max(1, min(20, count)), config=config
    )
    text = review_text(digest)
    if not digest["total"]:
        return {"sent": False, "reason": "nothing due", "digest": digest, "text": text}
    if dry_run:
        preview = _preview(store, digest, now=moment)
        return {"sent": False, "dry_run": True, "digest": digest, "text": text, **preview}
    from . import telegram_cards

    box: dict[str, Any] = {}

    async def _telegram() -> bool:
        box["receipt"] = await telegram_cards.send_review_card(
            digest, now=moment, sender=sender, chat=chat, config=config
        )
        return bool(box["receipt"].get("sent"))

    try:  # a core with the Feed: recorded in NAVIG OS, Telegram per `tasks_due`'s switch
        from navig.notify.publish import publish
    except ImportError:  # an older core (or standalone): the card as before
        publish = None
    if publish is None:
        await _telegram()
        return {"digest": digest, "text": text, **box["receipt"]}
    lines = text.splitlines()
    outcome = await publish(
        "tasks_due",
        lines[0] if lines else "Tasks due",
        "\n".join(lines[1:]).strip(),
        telegram_async=_telegram,
        links=[{"label": "Open Tasks", "app": "tasks"}],
    )
    receipt = box.get("receipt") or {
        "sent": False,
        "reason": "telegram is off for tasks_due — filed in NAVIG OS",
    }
    return {"digest": digest, "text": text, **receipt, "feed_id": outcome.get("feed_id")}


def _preview(store: TasksStore, digest: dict[str, Any], *, now: datetime) -> dict[str, Any]:
    from . import telegram_cards

    try:
        screen = telegram_cards.review_screen(digest, now=now)
        from navig.telegram.cards import Context, render

        text, keyboard = render(screen, Context(telegram_cards.PREFIX, "review"))
        return {"card_text": text, "keyboard": keyboard}
    except Exception:  # noqa: BLE001 — a partial install can still preview the text
        return {"card_text": review_text(digest), "keyboard": []}


__all__ = [
    "SNOOZE_HORIZON",
    "review_digest",
    "review_text",
    "send_review",
]
