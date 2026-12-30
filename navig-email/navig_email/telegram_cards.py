"""Mailroom notices as in-place Telegram cards — View / Back / Close on one message.

``mail_notify`` used to attach a "View" button that sent a **second** message with the
job body; the notification and the view then sat in the chat as two copies, and the
"View" message had no way back. This is the same notice as a card:

* the notification itself is the **summary** (the title and every line it always had);
* **View** edits that message into the **detail** — the full job body plus the same
  state-aware action buttons (``mr:`` tokens, unchanged and still single-use);
* **Back** returns to the summary, **Close** collapses the card to one line.

The callback payload is only the event and the job id; the job itself is read from the
mailroom store when the press arrives, so a card left in the chat for a day shows the
job's current state rather than a snapshot.

Registered by ``navig_email.plugin.register()`` under the ``mail`` card prefix and the
plugin's own ``email`` module switch: while Email is off, a press answers "switched
off" and never reaches this module.
"""

from __future__ import annotations

from typing import Any

PREFIX = "mail"


def key_for(event: str, job_id: str) -> str:
    """The card key: the event names the headline, the job id finds the row."""
    return f"{event}:{job_id}"


def split_key(key: str) -> tuple[str, str]:
    event, _, job_id = str(key or "").partition(":")
    return event, job_id


def _thread_url(job: dict[str, Any]) -> str:
    from navig_email.mail_notify import gmail_thread_url

    return gmail_thread_url(job.get("account", ""), job.get("thread_id", ""))


def _event_for(event: str, job: dict[str, Any]) -> str:
    """A card made for an event this build no longer knows still renders honestly."""
    from navig_email.mail_notify import EVENTS

    return event if event in EVENTS else str(job.get("state") or "draft")


def _current_event(event: str, job: dict[str, Any]) -> str:
    """The event for the job's state NOW — a card opened a day later must not lie.

    The summary keeps the event the notification was sent with (Back returns to what
    the operator was told); the expanded view reports the job's current state, so a
    scheduled-then-sent message reads "Reply sent", not "Queued — not sent yet".
    """
    from navig_email import outbox as ob

    mapping = {
        ob.DRAFT: "draft",
        ob.PENDING_APPROVAL: "pending_approval",
        ob.SCHEDULED: "scheduled",
        ob.SENT: "sent",
        ob.FAILED: "failed",
        ob.OUTCOME_UNKNOWN: "outcome_unknown",
        ob.NEEDS_REVIEW: "needs_review",
        ob.CANCELLED: "cancelled",
    }
    return mapping.get(str(job.get("state") or "")) or _event_for(event, job)


_FIELDS = ("To", "From", "Subject", "Mode", "Sends at")


def _pairs(body_text: str) -> dict[str, str]:
    """The ``Label: value`` lines of the rendered notice, by label."""
    out: dict[str, str] = {}
    for line in str(body_text or "").splitlines():
        label, sep, value = line.partition(":")
        if sep and label.strip() in (*_FIELDS, "Status", "Note", "Job"):
            out[label.strip()] = value.strip()
    return out


def _paragraphs(text: str) -> str:
    """Escaped paragraphs for rich HTML — a mail body keeps its blank-line breaks."""
    from html import escape

    blocks = [block.strip() for block in str(text or "").split("\n\n") if block.strip()]
    return "".join(
        f"<p>{escape(block).replace(chr(10), '<br/>')}</p>" for block in blocks
    )


def _rich_body(body_text: str, *, full: str = "") -> str:
    """The notice as rich HTML: a field table, the state, the note, then the letter.

    The classic body is the same information one ``Label: value`` per line, which is
    what a client without rich messages renders. Rich clients get a table they can
    scan and the message folded away until it is asked for.
    """
    from html import escape as esc

    fields = _pairs(body_text)
    parts: list[str] = []
    rows = [
        f"<tr><th>{esc(label)}</th><td>{esc(fields[label])}</td></tr>"
        for label in _FIELDS
        if fields.get(label)
    ]
    if rows:
        parts.append(f"<table bordered striped>{''.join(rows)}</table>")
    if fields.get("Status"):
        parts.append(f"<p><b>Status:</b> {esc(fields['Status'])}</p>")
    if fields.get("Note"):
        parts.append(f"<blockquote>{esc(fields['Note'])}</blockquote>")
    if fields.get("Job"):
        parts.append(f"<p><code>job {esc(fields['Job'])}</code></p>")
    if full.strip():
        parts.append(
            f"<details><summary>Read the message</summary>{_paragraphs(full)}</details>"
        )
    return "\n".join(parts)


def _action_rows(event: str, job: dict[str, Any]) -> list[list[dict[str, str]]]:
    """The ``mr:`` buttons this job's state offers, plus the thread link.

    The old "View" button is deliberately excluded — the card's own View expands the
    same message; a second View would send another copy.
    """
    rows: list[list[dict[str, str]]] = []
    from navig_email.plugin import buttons_supported

    if job.get("job_id") and buttons_supported():
        try:
            from navig_email import tg

            rows.extend(tg.outbox_keyboard(job, event, include_view=False))
        except Exception:  # noqa: BLE001 — a token-store problem drops buttons, not the card
            pass
    url = _thread_url(job)
    if url:
        rows.append([{"text": "Open thread", "url": url}])
    return rows


def _screen(cards: Any, **fields: Any) -> Any:
    """Build the screen, dropping the rich body on a core that predates the field."""
    try:
        return cards.Screen(**fields)
    except TypeError:
        fields.pop("rich_body", None)
        return cards.Screen(**fields)


def summary_screen(event: str, job: dict[str, Any]) -> Any:
    """The notification itself: the title/body it has always carried, plus View/Close."""
    from navig.telegram import cards

    from .mail_notify import render

    _type, _priority, title, body = render(_event_for(event, job), job)
    return _screen(
        cards,
        title=title,
        body=body,
        rich_body=_rich_body(body),
        kind=cards.SUMMARY,
        rows=tuple(tuple(row) for row in _action_rows(event, job)),
        open_label="View",
    )


def detail_screen(event: str, job: dict[str, Any]) -> Any:
    """The expanded card: every line of the summary, then the message body itself."""
    from navig.telegram import cards

    from .mail_notify import render

    current = _current_event(event, job)
    _type, _priority, title, body = render(current, job)
    full = str(job.get("body") or "").strip()
    return _screen(
        cards,
        title=title,
        body=f"{body}\n\n{full}" if full else body,
        rich_body=_rich_body(body, full=full),
        kind=cards.DETAIL,
        rows=tuple(tuple(row) for row in _action_rows(current, job)),
    )


def _load_job(job_id: str) -> dict[str, Any] | None:
    try:
        from navig_email import outbox as ob

        return ob.get(job_id)
    except Exception:  # noqa: BLE001 — an unreadable store is an honest "gone" card
        return None


async def handle(action: Any) -> Any:
    """The registered ``mail`` card handler — sync work, async signature for the framework."""
    from navig.telegram.cards import result_screen

    event, job_id = split_key(action.key)
    job = _load_job(job_id)
    if job is None:
        return result_screen(
            "NAVIG Mailroom",
            "That message is no longer in the mailroom — it may have been cleared.",
        )
    if action.action in ("open", "view"):
        return detail_screen(event, job)
    if action.action == "back":
        return summary_screen(event, job)
    return result_screen(
        "NAVIG Mailroom",
        "That button is out of date — open the mailroom in NAVIG OS.",
    )


__all__ = [
    "PREFIX",
    "detail_screen",
    "handle",
    "key_for",
    "split_key",
    "summary_screen",
]
