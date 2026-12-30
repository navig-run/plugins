"""Telegram cards for the review loop and the approval gate.

Prefix ``tsk`` (short, unique, three bytes of the 64-byte callback budget):

* the review card — the top three due tasks by name (the name opens it, **✓ Done**
  completes it), paged three at a time, then one row per campaign;
* a task menu (Complete / Snooze / Details) and its detail card.

Task buttons carry ``<task id>~<version>~<page>``: a button drawn before the task
changed, or by an older build without a version, shows the task as it is now and
changes nothing.
* an approval card — **Approve / Reject**, bound to the exact snapshot in the
  approval row, plus the reason prompt Reject uses.

Everything is sent through core's card framework when it exists. Without it the
CLI and the deck still work; only the buttons are missing.
"""

from __future__ import annotations

import hashlib
import html
from typing import Any

from . import config as C
from .store import get_store
from .timeutil import human_when, parse_iso, utcnow

PREFIX = "tsk"

#: Short button copy — Telegram shrinks four buttons into one row.
_LABELS = {"done": "✓ Done", "snooze": "⏰ +1d", "delegate": "🤖 Agent", "open": "↗ Open"}

#: Tasks per page: three named buttons are still readable on a phone.
_PAGE_SIZE = 3


# ── screens ─────────────────────────────────────────────────────────────────


def _card_module():
    from navig.telegram import cards

    return cards


def review_screen(
    digest: dict[str, Any],
    *,
    now: Any = None,
    page: int = 0,
    approvals: list[dict[str, Any]] | None = None,
    notice: str = "",
) -> Any:
    """The review card.

    One row per task — its name opens it, ``✓ Done`` completes it — then one row per
    campaign, a pager and Open all when the queue needs more than one page, and the
    framework's own Refresh / Close row. *notice* says what the last press did.

    ``approvals`` are the rows waiting for a human yes. They come first, because
    they are the only thing on this card that blocks a machine: a task due today
    waits for nobody, an unapproved action holds a whole run.
    """
    cards = _card_module()
    approvals = list(approvals or [])
    tasks = _flat_tasks(digest)
    pages = max(1, (len(tasks) + _PAGE_SIZE - 1) // _PAGE_SIZE)
    page = max(0, min(int(page or 0), pages - 1))
    window = tasks[page * _PAGE_SIZE : (page + 1) * _PAGE_SIZE]

    rows: list[tuple[Any, ...]] = []
    if approvals:
        first = approvals[0]
        rows.append(
            (
                cards.CardButton(
                    f"🔐 Approve {len(approvals)}" if len(approvals) > 1 else "🔐 Approve",
                    callback_data=cards.encode(PREFIX, "open", first["id"]),
                ),
            )
        )
    for _project, task in window:
        marker = "⏰" if task.get("bucket") == "overdue" else "•"
        rows.append(
            (
                cards.CardButton(
                    f"{marker} {_short(task.get('title'), 26)}",
                    callback_data=cards.encode(PREFIX, "open", _task_key(task, page)),
                ),
                cards.CardButton(
                    "✓ Done",
                    callback_data=cards.encode(PREFIX, "done", _task_key(task, page)),
                ),
            )
        )
    for project in digest.get("projects") or []:
        for campaign in project.get("campaigns") or []:
            rows.append(campaign_buttons(campaign, cards=cards))
    if pages > 1:
        rows.append(_pager_row(page, pages, cards=cards))
        rows.append(
            (cards.CardButton("📂 Open all", callback_data=cards.encode(PREFIX, "all", str(page))),)
        )

    title = (
        f"📋 NAVIG · {digest.get('total', 0)} task{'' if digest.get('total', 0) == 1 else 's'} due"
    )
    if approvals:
        title += f" · 🔐 {len(approvals)}"
    if pages > 1:
        title += f" · {page + 1}/{pages}"
    if notice:
        title = f"{notice} · {title}"
    return _screen(
        cards,
        title=title,
        body=_review_body(digest, window, page=page, pages=pages, approvals=approvals),
        kind=cards.SUMMARY,
        rows=tuple(rows),
        open_label="Refresh",
        open_action="review",
        rich_body=_review_rich(digest, window, page=page, pages=pages, approvals=approvals),
    )


def _flat_tasks(digest: dict[str, Any]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Every due task with the project it belongs to, in digest order."""
    return [
        (project, task)
        for project in digest.get("projects") or []
        for task in project.get("tasks") or []
    ]


def _version(task: dict[str, Any]) -> str:
    stamp = f"{task.get('updated_at')}|{task.get('status')}|{task.get('due_at')}"
    return hashlib.sha1(stamp.encode("utf-8")).hexdigest()[:6]


def _task_key(task: dict[str, Any], page: int = 0) -> str:
    return f"{task['id']}~{_version(task)}~{page}"


def _split_key(key: str) -> tuple[str, str, int]:
    """``(task id, version, page)``; an old button has only the id (or a page number)."""
    parts = str(key or "").split("~")
    if len(parts) == 3 and parts[2].isdigit():
        return parts[0], parts[1], int(parts[2])
    return parts[0], "", int(parts[0]) if parts[0].isdigit() else 0


def _due_local(value: Any) -> str:
    moment = parse_iso(value)
    return f"due {moment.astimezone():%d %b %H:%M}" if moment else ""


def _task_line(task: dict[str, Any]) -> str:
    marker = "⏰" if task.get("bucket") == "overdue" else "•"
    owner = " [agent]" if task.get("owner") == "agent" else ""
    campaign = task.get("campaign") or {}
    phase = f" · {campaign.get('title')} / {campaign.get('phase')}" if campaign else ""
    facts = [task.get("reason") if task.get("bucket") != "due" else "", _due_local(task.get("due_at"))]
    facts = " · ".join(str(f) for f in facts if f)
    return f"  {marker} {task.get('title')}{owner}{phase}" + (f" — {facts}" if facts else "")


def _short(text: Any, limit: int = 30) -> str:
    """A button label that stays one line: whitespace collapsed, cut on a word."""
    words = " ".join(str(text or "").split())
    if len(words) <= limit:
        return words
    cut = words[:limit].rsplit(" ", 1)[0].rstrip(",;:·—-")
    return (cut or words[:limit].rstrip()) + "…"


# ── the rich projection ─────────────────────────────────────────────────────
#
# A card carries two bodies: the plain one above (what a chat without rich
# messages receives) and this one, which uses the block vocabulary a rich
# message has — headings, ordered lists, tables, folds, marks, timestamps,
# callouts. Clicking the same button edits the card in place, so the rich body
# is what the operator sees for the whole life of the card.


def _esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""), quote=False)


def _screen(cards: Any, **fields: Any) -> Any:
    """Build a Screen, dropping the rich body when the installed core predates it.

    The plugin is deployed on its own, but a wheel reinstall can leave it running
    against an older core. A card without a rich body is a plain card; a TypeError
    at send time is no card at all.
    """
    try:
        return cards.Screen(**fields)
    except TypeError:
        fields.pop("rich_body", None)
        return cards.Screen(**fields)


def _due(value: Any) -> str:
    """A due date the client renders in the operator's own timezone."""
    moment = parse_iso(value)
    if moment is None:
        return ""
    return f' <tg-time unix="{int(moment.timestamp())}" format="wDT">due</tg-time>'


def _review_rich(
    digest: dict[str, Any],
    window: list[tuple[dict[str, Any], dict[str, Any]]],
    *,
    page: int = 0,
    pages: int = 1,
    approvals: list[dict[str, Any]] | None = None,
) -> str:
    """The review card as a rich message: the queue, then the campaigns below a fold."""
    tasks = _flat_tasks(digest)
    overdue = sum(1 for _p, task in tasks if task.get("bucket") == "overdue")
    total = digest.get("total", len(tasks))
    count = f"{total} task{'' if total == 1 else 's'}"
    if overdue:
        head = f"<aside>🗂 {count} need you · <mark>{overdue} overdue</mark></aside>"
    else:
        head = f"<aside>🗂 {count} need you</aside>"
    parts = [head]
    if approvals:
        noun = "approval" if len(approvals) == 1 else "approvals"
        parts.append(
            f"<aside>🔐 <b>{len(approvals)} {noun} waiting for your yes</b> — "
            f"{_esc(approvals[0].get('kind') or 'an action')}</aside>"
        )

    current = None
    parts.append("<ol>")
    for offset, (project, task) in enumerate(window):
        title = _esc(task.get("title"))
        owner = " · <i>agent</i>" if task.get("owner") == "agent" else ""
        campaign = task.get("campaign") or {}
        phase = (
            f" · {_esc(campaign.get('title'))}/{_esc(campaign.get('phase'))}" if campaign else ""
        )
        reason = f" — {_esc(task['reason'])}" if task.get("reason") else ""
        if project is not current:
            current = project
            parts.append(f"</ol><h3>📁 {_esc(project.get('title') or project.get('id'))}</h3><ol>")
        mark = "<b>" if task.get("bucket") == "overdue" else ""
        close = "</b>" if mark else ""
        parts.append(
            f"<li>{mark}{title}{close}{owner}{phase}{reason}{_due(task.get('due_at'))}</li>"
        )
    parts.append("</ol>")

    campaigns = [
        campaign
        for project in digest.get("projects") or []
        for campaign in project.get("campaigns") or []
    ]
    if campaigns:
        rows = "".join(
            f"<tr><td>▸ {_esc(campaign.get('title'))}</td>"
            f"<td>{_esc(campaign.get('phase'))}</td>"
            f"<td>{(campaign.get('current') or {}).get('done', 0)}/"
            f"{(campaign.get('current') or {}).get('total', 0)}</td>"
            f"<td>{_esc(campaign.get('state') or 'planned')}</td></tr>"
            for campaign in campaigns
        )
        parts.append(
            "<details><summary>Campaigns · "
            f"{len(campaigns)}</summary><table bordered striped>"
            "<tr><th>Campaign</th><th>Phase</th><th>Done</th><th>State</th></tr>"
            f"{rows}</table></details>"
        )

    remaining = len(tasks) - page * _PAGE_SIZE - len(window)
    if remaining > 0:
        parts.append(f"<p>…and {remaining} more</p>")
    hint = "<p>Tap a task to open it, <b>✓ Done</b> to finish it."
    if pages > 1:
        hint += f" Page {page + 1} of {pages}."
    if digest.get("truncated"):
        hint += f" <i>More than {_esc(digest.get('limit', 12))} are waiting — see</i> <code>navig tasks list</code>."
    parts.append(hint + "</p>")
    return "".join(parts)


def _pager_row(page: int, pages: int, *, cards: Any) -> tuple[Any, ...]:
    """◀ 2/5 ▶ — the ends are inert labels, so a stale press cannot page past them."""
    back = (
        cards.CardButton("◀", callback_data=cards.encode(PREFIX, "page", str(page - 1)))
        if page > 0
        else None
    )
    forward = (
        cards.CardButton("▶", callback_data=cards.encode(PREFIX, "page", str(page + 1)))
        if page < pages - 1
        else None
    )
    counter = cards.CardButton(
        f"{page + 1} / {pages}",
        callback_data=cards.encode(PREFIX, "page", str(page)),
    )
    return tuple(button for button in (back, counter, forward) if button is not None)


def _review_body(
    digest: dict[str, Any],
    window: list[tuple[dict[str, Any], dict[str, Any]]],
    *,
    page: int = 0,
    pages: int = 1,
    approvals: list[dict[str, Any]] | None = None,
) -> str:
    """What the page reads: the counts, this page's tasks, and the campaigns."""
    tasks = _flat_tasks(digest)
    overdue = sum(1 for _p, task in tasks if task.get("bucket") == "overdue")
    total = digest.get("total", len(tasks))
    head = f"🗂 {total} task{'' if total == 1 else 's'} need you"
    if overdue:
        head += f" · {overdue} overdue"
    lines = [head, ""]
    if approvals:
        waiting = f"🔐 {len(approvals)} approval{'' if len(approvals) == 1 else 's'} waiting"
        summary = approvals[0].get("kind") or "an action"
        lines.append(f"{waiting} — {summary}")
        lines.append("")

    current = None
    for project, task in window:
        if project is not current:
            current = project
            lines.append(f"📁 {project.get('title') or project.get('id')}")
        lines.append(_task_line(task))
    remaining = len(tasks) - page * _PAGE_SIZE - len(window)
    if remaining > 0:
        lines.append(f"…and {remaining} more")

    for project in digest.get("projects") or []:
        for campaign in project.get("campaigns") or []:
            state = campaign.get("state") or "planned"
            progress = campaign.get("current") or {}
            lines.append(
                f"▸ {campaign.get('title')} · {campaign.get('phase')} · "
                f"{progress.get('done', 0)}/{progress.get('total', 0)} done"
                f" ({progress.get('percent', 0)}%) · {state}"
            )

    if digest.get("truncated"):
        lines.append("")
        lines.append(f"More than {digest.get('limit', 12)} are waiting — see navig tasks list.")

    lines.append("")
    hint = "Tap a task to open it · ✓ Done finishes it"
    if pages > 1:
        hint += f" · page {page + 1} of {pages}"
    lines.append(hint)
    return "\n".join(lines).strip()


def campaign_buttons(campaign: dict[str, Any], *, cards: Any = None) -> tuple[Any, ...]:
    """Open always; Advance only when the phase is permitted; Pause only when live."""
    cards = cards or _card_module()
    buttons = [
        cards.CardButton(
            "Open campaign",
            callback_data=cards.encode(PREFIX, "campaign", campaign["id"]),
        )
    ]
    if campaign.get("can_advance"):
        buttons.append(
            cards.CardButton(
                "Advance phase",
                callback_data=cards.encode(PREFIX, "advance", campaign["id"]),
            )
        )
    if campaign.get("can_pause"):
        buttons.append(
            cards.CardButton(
                "Pause",
                callback_data=cards.encode(PREFIX, "pause", campaign["id"]),
            )
        )
    return tuple(buttons)


def _campaign_rich(
    campaign: dict[str, Any],
    progress: dict[str, Any],
    *,
    current: dict[str, Any],
    tasks: list[dict[str, Any]] | None = None,
    approvals: list[dict[str, Any]] | None = None,
) -> str:
    """The campaign as a rich message: the goal, the numbers as a table, the tasks folded."""
    overall = progress.get("overall") or {}
    parts: list[str] = []
    if campaign.get("goal"):
        parts.append(f"<blockquote>{_esc(campaign['goal'])}</blockquote>")
    if approvals:
        noun = "approval" if len(approvals) == 1 else "approvals"
        parts.append(
            f"<aside>🔐 <b>{len(approvals)} {noun} waiting for your yes</b> — "
            f"{_esc(approvals[0].get('kind') or 'an action')}</aside>"
        )
    rows = [
        (
            "Phase",
            f"{_esc(progress.get('phase'))} — {current.get('done', 0)}/"
            f"{current.get('total', 0)} done ({current.get('percent', 0)}%)",
        ),
        (
            "Overall",
            f"{overall.get('done', 0)}/{overall.get('total', 0)} done"
            + (f" · {overall['cancelled']} cancelled" if overall.get("cancelled") else "")
            + f" · {_esc(campaign.get('state'))}",
        ),
        ("Checkpoint", f"round {_esc((campaign.get('checkpoint') or {}).get('round') or '—')}"),
    ]
    if campaign.get("blocker"):
        rows.append(("Blocker", f"<mark>{_esc(campaign['blocker'])}</mark>"))
    parts.append(
        "<table bordered striped>"
        + "".join(f"<tr><th>{_esc(key)}</th><td>{value}</td></tr>" for key, value in rows)
        + "</table>"
    )
    open_tasks = [task for task in (tasks or []) if task.get("status") in ("open", "snoozed")][:6]
    if open_tasks:
        items = "".join(
            f"<li>{_esc(task.get('title'))} <i>({_esc(task.get('status'))})</i></li>"
            for task in open_tasks
        )
        parts.append(
            f"<details><summary>Tasks in this phase · {len(open_tasks)}</summary>"
            f"<ol>{items}</ol></details>"
        )
    if progress.get("advance_blocker") and not progress.get("can_advance"):
        parts.append(f"<p><mark>Next:</mark> {_esc(progress['advance_blocker'])}</p>")
    return "".join(parts)


def campaign_screen(
    campaign: dict[str, Any],
    progress: dict[str, Any],
    *,
    tasks: list[dict[str, Any]] | None = None,
    now: Any = None,
    approvals: list[dict[str, Any]] | None = None,
) -> Any:
    """The campaign's phase, progress, budgets and what can happen next."""
    cards = _card_module()
    approvals = list(approvals or [])
    current = next(
        (row for row in progress.get("phases") or [] if row["phase"] == progress.get("phase")),
        {"done": 0, "total": 0, "percent": 0},
    )
    budget = progress.get("budget") or {}
    tokens = budget.get("tokens") or {}
    time_budget = budget.get("time") or {}
    overall = progress.get("overall") or {}
    lines = []
    if campaign.get("goal"):
        lines += [str(campaign["goal"]), ""]
    lines += [
        f"Phase: {progress.get('phase')} — {current.get('done', 0)}/{current.get('total', 0)}"
        f" done ({current.get('percent', 0)}%)",
        f"Overall: {overall.get('done', 0)}/{overall.get('total', 0)} done"
        + (f" · {overall['cancelled']} cancelled" if overall.get("cancelled") else "")
        + f" · {campaign.get('state')}",
    ]
    if tokens.get("limit"):
        lines.append(f"Tokens: {tokens.get('used', 0)}/{tokens.get('limit')}")
    if time_budget.get("limit_seconds"):
        lines.append(
            f"Time: {time_budget.get('elapsed_seconds', 0)}s/{time_budget.get('limit_seconds')}s"
        )
    if budget.get("failures", {}).get("limit"):
        failures = budget["failures"]
        lines.append(f"Failures: {failures.get('used', 0)}/{failures.get('limit')}")
    checkpoint_round = (campaign.get("checkpoint") or {}).get("round")
    lines.append(f"Checkpoint: round {checkpoint_round or '—'}")
    if campaign.get("blocker"):
        lines.append(f"Blocker: {campaign.get('blocker')}")
    if progress.get("advance_blocker") and not progress.get("can_advance"):
        lines.append(f"Next: {progress['advance_blocker']}")
    open_tasks = [task for task in (tasks or []) if task.get("status") in ("open", "snoozed")][:6]
    if open_tasks:
        lines.append("")
        lines.append(f"Tasks in this phase · {len(open_tasks)} shown")
        for number, task in enumerate(open_tasks, start=1):
            lines.append(f"  {number}. {task.get('title')} ({task.get('status')})")
    summary = {
        "id": campaign["id"],
        "can_advance": progress.get("can_advance"),
        "can_pause": progress.get("can_pause"),
    }
    rows: list[tuple[Any, ...]] = []
    if approvals:
        rows.append(
            (
                cards.CardButton(
                    f"🔐 Approve {len(approvals)}" if len(approvals) > 1 else "🔐 Approve",
                    callback_data=cards.encode(PREFIX, "open", approvals[0]["id"]),
                ),
            )
        )
    rows.append(campaign_buttons(summary, cards=cards))
    if approvals:
        lines += ["", f"🔐 Approvals waiting: {len(approvals)}"]
    return _screen(
        cards,
        title=f"Campaign · {campaign.get('title')}",
        body="\n".join(lines),
        kind=cards.DETAIL,
        rows=tuple(rows),
        open_label="Back to review",
        open_action="review",
        rich_body=_campaign_rich(
            campaign, progress, current=current, tasks=tasks, approvals=approvals
        ),
    )


def _kv_table(rows: list[tuple[str, str]]) -> str:
    """A key/value sheet as a rich table — two columns, no header.

    A sheet is what a detail card is: ``Project / Owner / Due / Repeats`` on the
    left, the fact on the right. That is a table, not four lines a reader has to
    re-align in their head.
    """
    cells = "".join(f"<tr><td>{_esc(label)}</td><td>{value}</td></tr>" for label, value in rows)
    return f"<table bordered>{cells}</table>"


def _task_rich(task: dict[str, Any], *, project_title: str = "", now: Any = None) -> str:
    """The expanded task as a rich message: a status callout, a sheet, the note behind a fold."""
    moment = now or utcnow()
    status = _esc(str(task.get("status") or "—").replace("_", " "))
    priority = _esc(task.get("priority") or "—")
    parts = [f"<aside>📌 <mark>{status}</mark> · priority {priority}</aside>"]

    when = parse_iso(task.get("due_at"))
    stamp = _due(task.get("due_at")).strip()
    if stamp:
        # The client renders the real moment in the operator's zone; the relative
        # word ("1d overdue") is the part no timestamp can say.
        due_cell = f"{stamp} · {_esc(human_when(when, now=moment))}"
    else:
        due_cell = "—"
    sheet = [
        ("Project", _esc(project_title or task.get("project_id") or "—")),
        ("Owner", _esc(task.get("owner") or "—")),
        ("Due", due_cell),
    ]
    if task.get("recurrence"):
        sheet.append(("Repeats", _esc(task["recurrence"])))
    parts.append(_kv_table(sheet))

    notes = str(task.get("notes") or "").strip()
    if notes:
        if len(notes) > 240:
            parts.append(f"<details><summary>Notes</summary><p>{_esc(notes)}</p></details>")
        else:
            parts.append(f"<blockquote>{_esc(notes)}</blockquote>")

    tags = [str(tag) for tag in (task.get("tags") or [])]
    if tags:
        parts.append("<p>" + " ".join(f"<code>{_esc(tag)}</code>" for tag in tags) + "</p>")

    links = [str(link) for link in (task.get("links") or []) if str(link).strip()]
    if links:
        items = "".join(f'<li><a href="{_esc(link)}">{_esc(link)}</a></li>' for link in links)
        parts.append(f"<ul>{items}</ul>")
    return "\n".join(parts)


def task_menu_screen(
    task: dict[str, Any], *, project_title: str = "", page: int = 0, notice: str = ""
) -> Any:
    """What tapping a task offers: Complete, Snooze, Details."""
    cards = _card_module()
    key = _task_key(task, page)
    lines = [
        f"Project: {project_title or task.get('project_id')}",
        f"Status: {task.get('status')}",
        f"Due: {_due_local(task.get('due_at'))[4:] or '—'}",
    ]
    buttons = tuple(
        cards.CardButton(label, callback_data=cards.encode(PREFIX, action, key))
        for label, action in (
            ("✓ Complete", "done"), ("⏰ Snooze 1d", "snooze"), ("Details", "details")
        )
    )
    title = str(task.get("title") or "Task")
    return cards.Screen(
        title=f"{notice} · {title}" if notice else title,
        body="\n".join(lines),
        kind=cards.DETAIL,
        rows=(buttons,),
    )


def task_screen(
    task: dict[str, Any], *, project_title: str = "", now: Any = None, page: int = 0
) -> Any:
    """The expanded task: enough context to decide without leaving the chat."""
    cards = _card_module()
    moment = now or utcnow()
    due = parse_iso(task.get("due_at"))
    lines = [
        f"Project: {project_title or task.get('project_id')}",
        f"Status: {task.get('status')} · owner {task.get('owner')}",
        f"Due: {task.get('due_at') or '—'} ({human_when(due, now=moment)})",
        f"Priority: {task.get('priority')} · recurrence {task.get('recurrence')}",
    ]
    if task.get("notes"):
        lines += ["", str(task["notes"])]
    if task.get("tags"):
        lines.append("Tags: " + ", ".join(str(item) for item in task["tags"]))
    if task.get("links"):
        lines.append("Links:")
        lines += [f"  {link}" for link in task["links"]]
    key = _task_key(task, page)
    rows = (
        tuple(
            cards.CardButton(label, callback_data=cards.encode(PREFIX, action, key))
            for label, action in (
                ("Done", "done"), ("Snooze 1d", "snooze"), ("Delegate to agent", "delegate")
            )
        ),
    )
    return _screen(
        cards,
        title=str(task.get("title") or "Task"),
        body="\n".join(lines),
        kind=cards.DETAIL,
        rows=rows,
        rich_body=_task_rich(task, project_title=project_title, now=moment),
    )


def _approval_rich(
    approval: dict[str, Any], public: dict[str, Any], context: dict[str, Any]
) -> str:
    """The approval as a rich message: what it is, its context, and the payload behind a fold."""
    kind = _esc(approval.get("kind") or "approval")
    summary = str(public.get("summary") or "").strip()
    parts = [f"<aside>🔐 <mark>{kind}</mark></aside>"]
    if summary:
        parts.append(f"<blockquote>{_esc(summary)}</blockquote>")

    sheet = [
        ("Project", _esc(context.get("project_title") or context.get("project") or "—")),
        ("Kind", kind),
    ]
    if context.get("task_title"):
        sheet.append(("Task", _esc(str(context["task_title"]))))
    if context.get("message_subject"):
        sheet.append(("Email", _esc(str(context["message_subject"]))))
    parts.append(_kv_table(sheet))

    preview = public.get("config_preview") or {}
    if preview:
        import json

        body = json.dumps(preview, ensure_ascii=False, indent=2)[:1500]
        parts.append(
            "<details><summary>What will run</summary>"
            f"<pre><code>{_esc(body)}</code></pre></details>"
        )
    return "\n".join(parts)


def approval_screen(approval: dict[str, Any]) -> Any:
    """What the operator approves: the exact command/URL/draft and its context."""
    from .actions import public_approval

    cards = _card_module()
    public = public_approval(approval)
    payload = approval.get("payload") or {}
    context = payload.get("context") or {}
    lines = [
        f"{public.get('summary') or approval.get('kind')}",
        f"Project: {context.get('project_title') or context.get('project') or '—'}",
        f"Kind: {approval.get('kind')}",
    ]
    if context.get("task_title"):
        lines.append(f"Task: {context['task_title']}")
    if context.get("message_subject"):
        lines.append(f"Email: {context['message_subject']}")
    preview = public.get("config_preview") or {}
    if preview:
        import json

        lines += ["", json.dumps(preview, ensure_ascii=False, indent=2)[:1500]]
    rows = (
        (
            cards.CardButton(
                "Approve",
                callback_data=cards.encode(PREFIX, "approve", approval["id"]),
            ),
            cards.CardButton(
                "Reject",
                callback_data=cards.encode(PREFIX, "reject", approval["id"]),
            ),
        ),
    )
    return _screen(
        cards,
        title=f"Approval needed · {approval.get('kind')}",
        body="\n".join(line for line in lines if line is not None),
        kind=cards.DETAIL,
        rows=rows,
        rich_body=_approval_rich(approval, public, context),
    )


# ── transport ───────────────────────────────────────────────────────────────


def resolve_chat(chat: str | int | None = None, config: dict[str, Any] | None = None) -> str | None:
    if chat is not None and str(chat).strip():
        return str(chat).strip()
    configured = C.review(config).get("chat")
    if configured:
        return configured
    try:
        from navig.messaging.notify_operator import resolve_operator_chat_id

        resolved = resolve_operator_chat_id()
    except Exception:  # noqa: BLE001 — no bot configured is reported, never guessed
        resolved = None
    return str(resolved) if resolved else None


async def send_screen(
    screen: Any,
    context: Any,
    *,
    sender: Any = None,
    chat: str | int | None = None,
    config: dict[str, Any] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Send one card; a missing chat or a transport failure is returned, not raised."""
    if dry_run:
        from navig.telegram.cards import render

        text, keyboard = render(screen, context)
        return {"sent": False, "dry_run": True, "text": text, "keyboard": keyboard}
    chat_id = resolve_chat(chat, config)
    if not chat_id:
        return {
            "sent": False,
            "error": "no Telegram chat — set telegram.allowed_users (the bot's DM) "
            "or automations.review.chat",
        }
    try:
        if sender is not None:
            sent = sender(chat_id, screen, context)
        else:
            from navig.telegram.cards import send_card

            sent = send_card(chat_id, screen, context)
        import inspect

        if inspect.isawaitable(sent):
            sent = await sent
    except Exception as exc:  # noqa: BLE001 — report the refusal, keep the store consistent
        return {"sent": False, "chat": chat_id, "error": f"{type(exc).__name__}: {exc}"}
    payload = dict(sent) if isinstance(sent, dict) else {}
    return {
        "sent": True,
        "chat": chat_id,
        "message_id": payload.get("message_id"),
        "text": screen.text(),
    }


async def send_review_card(
    digest: dict[str, Any],
    *,
    now: Any = None,
    sender: Any = None,
    chat: str | int | None = None,
    config: dict[str, Any] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    context = _card_module().Context(PREFIX, "review")
    return await send_screen(
        review_screen(digest, now=now),
        context,
        sender=sender,
        chat=chat,
        config=config,
        dry_run=dry_run,
    )


async def _publish(
    type_key: str, title: str, body: str, send: Any, *, dry_run: bool, priority: str = "normal"
) -> dict[str, Any]:
    """Record one card in the Feed and send it while *type_key* is on for Telegram."""
    if dry_run:
        return await send()
    try:
        from navig.notify.publish import publish
    except ImportError:  # an older core (or standalone): the card as before
        return await send()
    box: dict[str, Any] = {}

    async def _telegram() -> bool:
        box["receipt"] = await send()
        return bool(box["receipt"].get("sent"))

    outcome = await publish(
        type_key,
        title,
        body,
        telegram_async=_telegram,
        priority=priority,
        links=[{"label": "Open Tasks", "app": "tasks"}],
    )
    receipt = box.get("receipt") or {
        "sent": False,
        "filed": True,
        "reason": f"telegram is off or paused for {type_key} — filed in NAVIG OS",
    }
    return {**receipt, "feed_id": outcome.get("feed_id")}


async def send_notice(
    title: str,
    body: str,
    *,
    sender: Any = None,
    chat: str | int | None = None,
    config: dict[str, Any] | None = None,
    dry_run: bool = False,
    key: str = "notice",
    type_key: str = "report",
) -> dict[str, Any]:
    """A one-way card (newsletter brief, trigger notification): content + Close.

    ``type_key`` is the notification type whose switch it follows.
    """
    cards = _card_module()
    screen = cards.Screen(title=title, body=body, kind=cards.RESULT)

    async def _send() -> dict[str, Any]:
        return await send_screen(
            screen,
            cards.Context(PREFIX, key),
            sender=sender,
            chat=chat,
            config=config,
            dry_run=dry_run,
        )

    return await _publish(type_key, title, body, _send, dry_run=dry_run)


async def send_approval(
    approval: dict[str, Any],
    *,
    sender: Any = None,
    chat: str | int | None = None,
    config: dict[str, Any] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    cards = _card_module()
    screen = approval_screen(approval)

    async def _send() -> dict[str, Any]:
        return await send_screen(
            screen,
            cards.Context(PREFIX, approval["id"]),
            sender=sender,
            chat=chat,
            config=config,
            dry_run=dry_run,
        )

    return await _publish(
        "approval", screen.title, screen.body, _send, dry_run=dry_run, priority="high"
    )


# ── handler ─────────────────────────────────────────────────────────────────


def _result(title: str, body: str = "", *, back: bool = True) -> Any:
    cards = _card_module()
    rows = ((cards.CardButton("Back to review", action="review"),),) if back else ()
    return cards.Screen(title=title, body=body, kind=cards.RESULT, rows=rows)


def _pending_approvals(store: Any, campaign_id: str | None = None) -> list[dict[str, Any]]:
    """The approvals waiting for a human yes — all of them, or one campaign's.

    An approval row is a frozen snapshot of an action plus the context it was made
    in, so the campaign's own approvals are the rows whose snapshot names it. A
    notification badge that counts the wrong ones is worse than no badge.
    """
    try:
        rows = store.list_approvals(limit=20)
    except Exception:  # a card must not fail because the inbox could not be read
        return []
    if campaign_id is None:
        return rows[:5]
    wanted = str(campaign_id)
    return [row for row in rows if wanted in str(row)][:5]


def _review_card(now: Any = None, page: int = 0, notice: str = "", detail: str = "") -> Any:
    from . import review

    store = get_store()
    digest = review.review_digest(store, now=now)
    approvals = _pending_approvals(store)
    if not digest.get("total") and not approvals:
        if notice:
            return _result(f"{notice} · Nothing due", detail, back=False)
        return _result("Nothing due", "The review queue is empty.", back=False)
    screen = review_screen(
        digest, now=now, page=page, approvals=approvals, notice=notice
    )
    if not detail:
        return screen
    from dataclasses import replace

    fields = {"body": f"{detail}\n\n{screen.body}"}
    if getattr(screen, "rich_body", None):
        fields["rich_body"] = f"<aside>{_esc(detail)}</aside>{screen.rich_body}"
    return replace(screen, **fields)


def _all_tasks(page: int, now: Any = None) -> Any:
    """Every due task as one list; Back returns to the page it came from."""
    from . import review

    digest = review.review_digest(get_store(), now=now, limit=200)
    lines: list[str] = []
    current = None
    for project, task in _flat_tasks(digest):
        if project is not current:
            current = project
            lines.append(f"📁 {project.get('title') or project.get('id')}")
        lines.append(_task_line(task))
    cards = _card_module()
    back = cards.CardButton("Back to review", callback_data=cards.encode(PREFIX, "page", str(page)))
    return cards.Screen(
        title=f"📂 All due tasks · {digest.get('total', 0)}",
        body="\n".join(lines) or "Nothing is due.",
        kind=cards.RESULT,
        rows=((back,),),
    )


def _task_menu(key: str, notice: str = "", page: int = 0) -> Any:
    store = get_store()
    task = store.find_task(key)
    if task is None:
        return _result("This task is gone", f"No task matches {key}.", back=False)
    project = store.get_project(task["project_id"]) or {}
    return task_menu_screen(task, project_title=project.get("title", ""), page=page, notice=notice)


def _task_detail(key: str, now: Any = None, page: int = 0) -> Any:
    store = get_store()
    task = store.find_task(key)
    if task is None:
        return _result("This task is gone", f"No task matches {key}.", back=False)
    project = store.get_project(task["project_id"]) or {}
    return task_screen(task, project_title=project.get("title", ""), now=now, page=page)


async def handle(action: Any) -> Any:
    """The registered ``tsk`` card handler (sync or async press)."""
    from . import actions

    store = get_store()
    key = action.key
    now = utcnow()

    if action.action in ("campaign", "advance", "pause", "resume"):
        return _campaign_action(store, action.action, key, now)

    if key.startswith("ap-"):
        if action.action == "reason":
            return _reject(key, action.text)
        if action.action == "approve":
            try:
                approval = await actions.approve(store, key, now=now)
            except actions.ActionError as exc:
                return _result("Approval failed", str(exc))
            status = approval.get("status")
            detail = (approval.get("result") or {}).get("detail") or ""
            title = (
                "✓ Approved and executed" if status == "executed" else "Approval ran with a problem"
            )
            return _result(title, f"{key}\n{detail}".strip(), back=False)
        if action.action == "reject":
            cards = _card_module()
            cards.await_text_reply(action, "reason")
            return _result(
                "Reject this action?",
                "Reply with one line for the record. Nothing will run.",
                back=False,
            )
        if action.action in ("open", "view", "back"):
            approval = store.find_approval(key)
            if approval is None:
                return _result("This approval is gone", key, back=False)
            return approval_screen(approval)
        return _result("This approval is out of date", key, back=False)

    if action.action == "reason":
        return _reject(key, action.text)

    task_id, version, page = _split_key(key)
    if action.action == "all":
        return _all_tasks(page, now)
    if action.action == "page" or key == "review" or action.action in ("review", "back"):
        return _review_card(now, page=page)

    if action.action == "open":
        return _task_menu(task_id, page=page)
    if action.action == "details":
        return _task_detail(task_id, now, page)
    if action.action in ("done", "snooze", "delegate", "cancel"):
        task = store.find_task(task_id)
        if task is None:
            return _result("This task is gone", f"No task matches {task_id}.", back=False)
        if not version:
            return _task_menu(task_id, "From an older card — press again", page)
        if version != _version(task):
            return _task_menu(task_id, "Not changed — this task changed since", page)
        return _task_action(store, action.action, task["id"], page, now)
    return _result("This card is out of date", "Open the task again in NAVIG.", back=True)


def _task_action(store: Any, verb: str, key: str, page: int, now: Any) -> Any:
    """Apply one decision and redraw the review on the page it was pressed from."""
    from . import engine

    try:
        if verb == "done":
            task = engine.complete_task(store, key, now=now)
            notice, detail = "✓ Done", str(task.get("title") or key)
            if task.get("recurred"):
                detail += f"\nNext due: {task.get('next_due')}"
        elif verb == "snooze":
            task = engine.snooze_task(store, key, duration="1d", now=now)
            notice = "Snoozed 1 day"
            detail = f"{task.get('title')}\nWakes {task.get('snooze_until')}"
        elif verb == "delegate":
            task = engine.delegate_task(store, key, now=now)
            notice, detail = "Delegated to the agent", str(task.get("title") or key)
        else:
            task = engine.cancel_task(store, key, reason="cancelled from a card", now=now)
            notice, detail = "Cancelled", str(task.get("title") or key)
    except Exception as exc:  # noqa: BLE001 — a stale card must explain itself
        return _result(f"Could not {verb} it", str(exc))
    return _review_card(now, page=page, notice=notice, detail=detail)


def _campaign_action(store: Any, verb: str, key: str, now: Any) -> Any:
    """Open / advance / pause / resume from the review or campaign card."""
    from . import campaign as CAM

    campaign = store.find_campaign(key)
    if campaign is None:
        return _result("This campaign is gone", f"No campaign matches {key}.", back=False)
    if verb == "campaign":
        show = CAM.show_campaign(store, campaign["id"], now=now)
        return campaign_screen(
            show["campaign"],
            show["progress"],
            tasks=show["tasks"],
            now=now,
            approvals=_pending_approvals(store, campaign["id"]),
        )
    try:
        if verb == "advance":
            moved = CAM.advance_campaign(store, campaign["id"], now=now)
            return _result(
                f"✓ Advanced to {moved['to']}",
                f"{campaign.get('title')}\nPhase {moved['from']} → {moved['to']}",
            )
        if verb == "pause":
            CAM.pause_campaign(store, campaign["id"], now=now)
            return _result("Campaign paused", str(campaign.get("title") or campaign["id"]))
        CAM.resume_campaign(store, campaign["id"], now=now)
        return _result("Campaign resumed", str(campaign.get("title") or campaign["id"]))
    except Exception as exc:  # noqa: BLE001 — a stale card must explain itself
        return _result("Campaign refused", str(exc), back=True)


def _reject(key: str, note: str) -> Any:
    from . import actions

    if not note.strip():
        return _result("Reject this action?", "No reason was given.", back=False)
    try:
        actions.reject(get_store(), key, reason=note.strip())
    except actions.ActionError as exc:
        return _result("Could not reject it", str(exc), back=False)
    return _result("✓ Rejected", f"{key}\nNothing ran.", back=False)


__all__ = [
    "PREFIX",
    "approval_screen",
    "campaign_buttons",
    "campaign_screen",
    "handle",
    "resolve_chat",
    "review_screen",
    "send_approval",
    "send_notice",
    "send_review_card",
    "send_screen",
    "task_screen",
]
