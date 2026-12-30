"""Act on one received email from outside Gmail: read it, archive it, draft a reply, put its
deadline in the calendar, choose what its sender may notify about.

Shared by the Telegram buttons (:mod:`navig_email.tg`) and the NAVIG OS Feed
(:mod:`navig_email.deck_routes.mailroom`), so both surfaces do the same thing.

Nothing here sends: a drafted reply lands in the outbox awaiting approval. One-time-code,
recovery and security mail is never read out or answered from here; those notices only link
to the mailbox.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from navig_email import outbox as ob
from navig_email.store import MailroomStore

logger = logging.getLogger("navig_email")

#: The Feed recognises this route and shows the email's own actions in place of a plain button.
FEED_ROUTE = "/email/mailroom/message/act"
BODY_CHARS = 20_000
#: Drafts kept in memory so a page can ask how its draft is doing.
_MAX_DRAFTS = 50
_UNSUPPORTED = "This mailbox type cannot do that from here. Open the email instead."
_REUSABLE = (ob.DRAFT, ob.PENDING_APPROVAL)


class MessageError(RuntimeError):
    """A refusal a person can read."""


def feed_actions(items: list[dict[str, Any]], *, limit: int = 0) -> list[dict[str, Any]]:
    """The Feed's action rows for a notice: which email each block of it is about.

    Ids and a link only; the subject is left out of sensitive mail because it can hold the code.
    """
    from navig_email import notice

    out: list[dict[str, Any]] = []
    for item in items[-(limit or notice.LISTED):]:
        message = str(item.get("id") or "")
        if not message:
            continue
        sensitive = bool(notice._sensitive(item))
        subject = "" if sensitive else str(item.get("subject") or "")[:140]
        out.append({
            "id": f"mail-{message}",
            "label": f"Archive: {subject}" if subject else "Archive the email",
            "route": FEED_ROUTE,
            "body": {
                "action": "archive",
                "message": message,
                "thread": str(item.get("thread_id") or ""),
                "account": str(item.get("mailbox") or item.get("account") or ""),
                "subject": subject,
                "url": str(item.get("url") or ""),
                "sensitive": sensitive,
            },
        })
    return out


async def move(message: str, account: str, *, archive: bool) -> None:
    """Take *message* out of the inbox, or put it back."""
    await _change(message, account, **({"remove": ["INBOX"]} if archive else {"add": ["INBOX"]}))


async def mark(message: str, account: str, *, unread: bool) -> None:
    """Mark *message* read in its mailbox, or unread again."""
    await _change(message, account, **({"add": ["UNREAD"]} if unread else {"remove": ["UNREAD"]}))


async def _change(message: str, account: str, **change: list[str]) -> None:
    from navig_email import account as accounts

    if not message:
        raise MessageError("That message is gone.")
    try:
        connector = await accounts.connector(account or None)
        result = await connector.modify_message(message, **change)
    except AttributeError as exc:
        raise MessageError(_UNSUPPORTED) from exc
    except Exception as exc:  # noqa: BLE001 — a dead connector is a message, not a crash
        raise MessageError(str(exc)) from exc
    if not getattr(result, "success", False):
        raise MessageError(str(getattr(result, "error", "") or "unknown error"))


async def _fetch(message: str, account: str) -> dict[str, Any]:
    """The email as the mailbox holds it. Refused for codes, recovery and security mail."""
    from navig_email import account as accounts, gmail, priority

    if not message:
        raise MessageError("That message is gone.")
    try:
        connector = await accounts.connector(account or None)
        resource = await connector.fetch(message)
    except AttributeError as exc:
        raise MessageError(_UNSUPPORTED) from exc
    except Exception as exc:  # noqa: BLE001
        raise MessageError(str(exc)) from exc
    if resource is None:
        raise MessageError("That message is gone.")
    mail = gmail._shape(resource)
    if priority.classify(mail):
        raise MessageError("This email carries a code or a security link. Open it in the mailbox.")
    return mail


async def read(message: str, account: str) -> dict[str, Any]:
    """The email's text, what it asks for, and what its sender may notify about."""
    from navig_email import ask, filters

    mail = await _fetch(message, account)
    body = str(mail["body"] or "")
    asked = ask.read(mail)
    return {
        "subject": mail["subject"], "from": mail["from"], "to": mail["to"], "date": str(mail["date"]),
        "url": mail["url"], "body": body[:BODY_CHARS], "cut": len(body) > BODY_CHARS,
        "no_reply": ask.automatic(body), "notify": filters.mode(mail["from"]),
        "ask": {"headline": ask.headline(mail, asked), "due": asked["due"], "time": asked["time"],
                "site": ask.service(mail["from"])[1]} if asked else None,
        "calendar": calendar_ready(),
    }


# ── the sender's filter ─────────────────────────────────────────────────────


async def set_filter(message: str, account: str, mode: str) -> str:
    """Set the filter for whoever sent *message*. Returns the sender's address."""
    from navig_email import filters
    from navig_email.messages import address

    mail = await _fetch(message, account)
    try:
        filters.set_mode(mail["from"], mode)
    except ValueError as exc:
        raise MessageError(str(exc)) from exc
    return address(mail["from"])


# ── the calendar ────────────────────────────────────────────────────────────


def calendar_ready() -> bool:
    """Whether the Calendar plugin is installed and switched on."""
    try:
        import navig_calendar.agenda  # noqa: F401
        from navig.modules.registry import get_registry

        return bool(get_registry().is_enabled("calendar"))
    except Exception:  # noqa: BLE001 — not installed, or its switch cannot be read: off
        return False


def _put(principal: str, fields: dict[str, Any], key: str) -> str:
    """Create the entry, or move the one this email already has. Returns its day."""
    from navig_calendar import agenda

    entry = agenda.create_event(principal, fields, idempotency_key=key)
    if entry["date"] != fields["start"]:
        entry = agenda.update_event(principal, entry["event_id"], {"start": fields["start"], "all_day": True})
    return str(entry["date"])


async def add_to_calendar(message: str, account: str, principal: str | None, day: str = "") -> str:
    """Put the email in the owner's own calendar on its deadline, or on *day*. Returns the day.

    An all-day entry: a deadline is a day to be ready by. Pressing twice keeps one entry.
    """
    import hashlib

    from navig_email import ask, event

    if not calendar_ready():
        raise MessageError(event.t("no_calendar"))
    if principal is None:
        raise MessageError(event.t("calendar_owner"))
    mail = await _fetch(message, account)
    asked = ask.read(mail)
    start = day or (asked["due"] if asked else "")
    if not start:
        raise MessageError(event.t("no_due"))
    title = ask.headline(mail, asked) if asked else str(mail["subject"] or "")
    notes = [event.t("ask_due", due=ask.due_text(asked)) if asked and asked["due"] else "",
             asked["quote"] if asked else "", str(mail["url"] or "")]
    fields = {"title": title or "Email", "start": start, "all_day": True,
              "description": "\n".join(line for line in notes if line)}
    key = "mail:" + hashlib.sha1(f"{account.lower()}|{message}".encode()).hexdigest()[:24]
    try:
        return await asyncio.to_thread(_put, principal, fields, key)
    except ValueError as exc:  # the calendar's own refusals, readable
        raise MessageError(str(exc)) from exc


async def draft_reply(
    message: str, thread: str, account: str, *, actor: str, store: MailroomStore | None = None
) -> dict[str, Any]:
    """Write a reply into the outbox, awaiting approval, and return its job."""
    from navig_email import account as accounts, compose
    from navig_email.overview import resolve_space

    paths = resolve_space(None)
    if paths is None:
        raise MessageError("No mailroom space — set mailroom.paper_space, then try again.")
    thread = thread or message
    if not thread:
        raise MessageError("That message is gone.")
    mailbox = account or None
    try:
        connector = await accounts.connector(mailbox)
        my_email = accounts.connected_email(mailbox) or str((await accounts.profile(connector)).get("email", ""))
        draft = await compose.draft_reply(
            connector,
            thread,
            paths=paths,
            my_email=my_email,
            style="plain",
            model=paths.ai_model or None,
            allow_cloud=paths.ai_allow_cloud,
            account=my_email,
            save=False,
            fallback_model=str(paths.ai.get("fallback_model") or "") or None,
        )
    except Exception as exc:  # noqa: BLE001 — no model, dead connector, bad thread: all a message
        raise MessageError(f"Draft not generated: {exc}") from exc
    if draft.errors or not draft.text.strip():
        raise MessageError("Draft not generated: " + "; ".join(draft.errors or ["the model returned nothing"]))
    job = ob.create(
        account=my_email,
        to=draft.to or "",
        subject=draft.subject or "",
        body=draft.text,
        thread_id=thread,
        reply_to_msg=draft.reply_to_msg,
        in_reply_to=draft.in_reply_to,
        references=draft.references,
        origin="user",
        paths=paths,
        style=draft.style,
        model=draft.provider,
        actor=actor,
        store=store,
    )
    return ob.submit(job["job_id"], actor=actor, store=store)


# ── drafting in the background ──────────────────────────────────────────────
# A model can take minutes and the desktop app gives a request 15 seconds, so the Feed starts a
# draft and then asks for it.

_drafts: dict[tuple[str, str], dict[str, Any]] = {}


def _waiting_job(thread: str, account: str) -> str:
    """A reply to this thread that already waits for approval: a second press opens it."""
    if not thread:
        return ""
    for job in ob.list_jobs(states=list(_REUSABLE), limit=200):
        if job.get("thread_id") == thread and (not account or job.get("account", "").lower() == account.lower()):
            return str(job["job_id"])
    return ""


def draft_status(message: str, thread: str, account: str) -> dict[str, Any]:
    """``{state: none | drafting | ready | failed, job_id?, error?}``"""
    known = _drafts.get((account.lower(), message))
    if known and known["state"] == "drafting":
        return dict(known)
    job_id = _waiting_job(thread or message, account)
    if job_id:
        return {"state": "ready", "job_id": job_id}
    # A finished draft that is no longer waiting was approved or dropped: nothing to resume.
    return dict(known) if known and known["state"] == "failed" else {"state": "none"}


def start_draft(message: str, thread: str, account: str, *, actor: str) -> dict[str, Any]:
    """Start a draft, or join the one already running or waiting."""
    if not message:
        raise MessageError("That message is gone.")
    now = draft_status(message, thread, account)
    if now["state"] in ("drafting", "ready"):
        return now
    key = (account.lower(), message)
    while len(_drafts) >= _MAX_DRAFTS:
        _drafts.pop(next(iter(_drafts)))
    _drafts[key] = {"state": "drafting"}

    async def _run() -> None:
        try:
            job = await draft_reply(message, thread, account, actor=actor)
            _drafts[key] = {"state": "ready", "job_id": job["job_id"]}
        except (MessageError, ob.OutboxError) as exc:
            _drafts[key] = {"state": "failed", "error": str(exc)}
        except BaseException:
            _drafts[key] = {"state": "failed", "error": "Draft not generated."}
            raise

    task = asyncio.get_running_loop().create_task(_run(), name="mail-draft-reply")
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return {"state": "drafting"}


_tasks: set[asyncio.Task[None]] = set()
