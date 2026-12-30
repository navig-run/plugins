"""Mailroom buttons on Telegram: ``mr:<opaque token>`` → an action kept server-side.

A button carries only a random 12-character token. What it does, on which job or item, which
text version it approves, and until when it is valid live in ``mailroom.db`` (``cb_tokens``) —
never in the message, never in a URL. So:

* a forwarded or copied button is useless outside the operator's authorised chat (core checks
  the user and chat before any plugin sees a press, and a token bound to a chat refuses others);
* a token expires (24 h for anything that sends, 14 days for save / dismiss);
* sending, approving and cancelling tokens are **single-use** — a second press answers
  "already done" instead of acting twice; "Send now" asks for a confirming second tap;
* an approval token carries the content hash shown in that message: if the text was edited
  since, the approval is refused (the outbox's own rule).
"""

from __future__ import annotations

import json
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from navig_email import outbox as ob
from navig_email.store import MailroomStore, get_store

logger = logging.getLogger("navig_email")

PREFIX = "mr:"
SEND_TTL = timedelta(hours=24)
ITEM_TTL = timedelta(days=14)
#: Actions that change what is sent, or spend a one-time code: single-use, short-lived.
SINGLE_USE = {"ob.cancel", "ob.send_now_confirm", "ob.approve", "ob.delay", "otp.use", "otp.drop"}
#: Reveal a one-time code as a popup. The code lives only in this token's row (local store),
#: is answered as an alert — never a message — and is kept out of the result and audit columns.
REVEAL = "otp.show"
REVEAL_TTL = timedelta(minutes=30)
#: Puts a card back as it was. Its row holds the card's text, so it is wiped on expiry too.
BACK = "em.back"
#: Telegram allows 4096 per message; the heading and page number need the rest.
PAGE_CHARS = 3400
#: How long an expired token row is kept, so a late press is answered "expired" (with the
#: reason) instead of a bare "no longer valid". Only its action and dates are kept: an expired
#: reveal has its code wiped at once by :func:`purge_expired`.
TOMBSTONE = timedelta(days=30)

#: The tones the reply button offers. Each tone is an instruction, not a ``styles/`` file,
#: so the buttons work in a space whose voice folder the operator never edited.
TONES: dict[str, str] = {
    "plain": "Clear, short, neutral. No flourish, no apology padding.",
    "firm": "Firm and unambiguous: name the boundary, then the next step. Courteous, never soft.",
    "pirate": ("In the voice of a pirate captain — 'arr', 'matey', nautical asides — with every fact, "
               "date and name exactly right."),
}

#: The tones the reply button offers. Each tone is an instruction, not a ``styles/`` file,
#: so the buttons work in a space whose voice folder the operator never edited.
TONES: dict[str, str] = {
    "plain": "Clear, short, neutral. No flourish, no apology padding.",
    "firm": "Firm and unambiguous: name the boundary, then the next step. Courteous, never soft.",
    "pirate": ("In the voice of a pirate captain — 'arr', 'matey', nautical asides — with every fact, "
               "date and name exactly right."),
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def make(action: str, args: dict[str, Any], *, chat_id: str = "", ttl: timedelta | None = None,
         store: MailroomStore | None = None) -> str:
    """A ``callback_data`` string for *action* (≤ 64 bytes, as Telegram requires)."""
    s = store or get_store()
    token = secrets.token_urlsafe(9)  # 12 chars
    life = ttl or (SEND_TTL if action.startswith(("ob.", "otp.")) else ITEM_TTL)
    s._write(
        "INSERT INTO cb_tokens (token, action, args_json, chat_id, single_use, expires_at) VALUES (?, ?, ?, ?, ?, ?)",
        (token, action, json.dumps(args, sort_keys=True), str(chat_id or ""), int(action in SINGLE_USE),
         _iso(_now() + life)),
    )
    return PREFIX + token


def button(text: str, action: str, args: dict[str, Any], **kw: Any) -> dict[str, str]:
    return {"text": text, "callback_data": make(action, args, **kw)}


def purge_expired(store: MailroomStore | None = None) -> int:
    """Wipe the code of every expired reveal and the text kept for Back, and drop tokens a month past expiry.

    Runs on every watcher pass. Returns how many rows were dropped.
    """
    s = store or get_store()
    s._write(
        "UPDATE cb_tokens SET args_json = '{}' WHERE action IN (?, ?) AND expires_at < ? AND args_json != '{}'",
        (REVEAL, BACK, _iso(_now())),
    )
    cur = s._write("DELETE FROM cb_tokens WHERE expires_at < ?", (_iso(_now() - TOMBSTONE),))
    return cur.rowcount


# ── keyboards ──────────────────────────────────────────────────────────────


def ref(item: dict[str, Any]) -> dict[str, str]:
    """Which email a button is about: the press must act in the mailbox that holds it."""
    return {"msg": str(item["id"]), "account": str(item.get("mailbox") or "")}


def outbox_keyboard(job: dict[str, Any], event: str, *, include_view: bool = True) -> list[list[dict[str, str]]]:
    """Only the buttons that make sense for the job's current state.

    ``include_view=False`` is for a card that already shows the body (its own View
    action expands in place), so offering the old "View" — which sends a SECOND
    message — would duplicate what the operator is reading.
    """
    jid = job["job_id"]
    rows: list[list[dict[str, str]]] = []
    state = job.get("state")
    if state == ob.SCHEDULED:
        rows.append(([] if not include_view else [button("View", "ob.view", {"job": jid})])
                    + [button("Send now", "ob.send_now", {"job": jid})])
        rows.append([button("Delay 1 h", "ob.delay", {"job": jid, "by": "1h"}),
                     button("Cancel", "ob.cancel", {"job": jid})])
    elif state == ob.PENDING_APPROVAL:
        rows.append(([] if not include_view else [button("View", "ob.view", {"job": jid})])
                    + [button("Approve · send in 15 min", "ob.approve", {"job": jid, "hash": job["content_hash"]})])
        rows.append([button("Cancel", "ob.cancel", {"job": jid})])
    elif state in (ob.NEEDS_REVIEW, ob.FAILED, ob.OUTCOME_UNKNOWN, ob.SENT, ob.DRAFT):
        if include_view:
            rows.append([button("View", "ob.view", {"job": jid})])
    if job.get("body") and state in (ob.SCHEDULED, ob.PENDING_APPROVAL, ob.NEEDS_REVIEW, ob.FAILED, ob.DRAFT):
        # The two questions a mail card raises — "is this legit?" and "what do I answer?" —
        # answered on the card, in the owner's voice, without leaving Telegram.
        rows.append([button("🧠 Read it for me", "ob.read", {"job": jid})])
        rows.append([button(f"Reply · {tone}", "ob.reply", {"job": jid, "tone": tone}) for tone in TONES])
    if ob.pause_level() == "" and job.get("origin") == "policy" and state == ob.SCHEDULED:
        rows.append([button("Pause automatic replies", "ob.pause", {})])
    return rows


def mail_rows(item: dict[str, Any]) -> list[list[dict[str, str]]]:
    """The actions for one received email."""
    from navig_email import ask, message_actions as mail
    from navig_email.event import t

    this = ref(item)
    url = str(item.get("url") or "")
    open_row = [{"text": t("btn_open"), "url": url}] if url else []
    asked = ask.read(item)
    first = [button(t("btn_read"), "em.read", this)]
    if asked and asked["due"] and mail.calendar_ready():
        first.append(button(t("btn_calendar"), "em.calendar", this))
    second = [button(t("btn_archive"), "em.hide", this), button(t("btn_filter"), "em.filter", this)]
    if not ask.automatic(str(item.get("body") or item.get("snippet") or "")):
        second.insert(0, button(t("btn_reply"), "em.reply", {**this, "thread": str(item.get("thread_id") or "")}))
    service, site = ask.service(str(item.get("from") or ""))
    if asked and site:
        open_row.insert(0, {"text": t("btn_site", service=service), "url": site})
    open_row.append(button(t("btn_close"), "em.close", {}))
    return [row for row in (first, second, open_row) if row]


def item_buttons(item_id: str, kind: str) -> list[dict[str, str]]:
    """Save / Dismiss for one briefing item (the link buttons come from the briefing renderer)."""
    return [button("Save", "bi.save", {"item": item_id}), button("Dismiss", "bi.dismiss", {"item": item_id})]


# ── handling a press ───────────────────────────────────────────────────────


def _resolve(token: str, store: MailroomStore) -> dict[str, Any] | None:
    row = store._read_one("SELECT * FROM cb_tokens WHERE token = ?", (token,))
    return dict(row) if row is not None else None


def _claim(token: str, store: MailroomStore) -> bool:
    """Atomically mark a single-use token used. False when someone (a double tap) got there first."""
    cur = store._write("UPDATE cb_tokens SET used_at = ? WHERE token = ? AND used_at IS NULL", (_iso(_now()), token))
    return cur.rowcount == 1


async def handle(channel: Any, callback_query: dict[str, Any], data: str, *, store: MailroomStore | None = None) -> None:
    """The ``mr:`` handler registered with core (navig.telegram.plugin_callbacks)."""
    from navig.telegram.plugin_callbacks import answer

    s = store or get_store()
    token = data[len(PREFIX):]
    row = _resolve(token, s)
    chat = str(((callback_query.get("message") or {}).get("chat") or {}).get("id") or "")
    if row is None:
        await answer(channel, callback_query, "This button is no longer valid — its card is too old.", alert=True)
        return
    if row["expires_at"] < _iso(_now()):
        if row["action"] == REVEAL:
            s._write("UPDATE cb_tokens SET args_json = '{}' WHERE token = ?", (token,))
            minutes = int(REVEAL_TTL.total_seconds() // 60)
            text = f"Codes are kept for {minutes} minutes — this one is gone."
        else:
            text = "This button expired — open the mailroom in NAVIG OS."
        await answer(channel, callback_query, text, alert=True)
        return
    if row["chat_id"] and row["chat_id"] != chat:
        await answer(channel, callback_query, "This button belongs to another chat.", alert=True)
        return
    if row["single_use"]:
        if row["used_at"] or not _claim(token, s):
            await answer(channel, callback_query, f"Already done{': ' + row['result'] if row['result'] else ''}.")
            return
    args = json.loads(row["args_json"] or "{}")
    if row["action"] == REVEAL:
        code = str(args.get("code") or "")
        s.audit(f"telegram.{REVEAL}", actor="telegram", ref="", summary="code revealed")
        await answer(channel, callback_query, f"🔑 {code}" if code else "That code is gone.", alert=True)
        return
    try:
        result = await _act(channel, callback_query, row["action"], args, chat=chat, store=s)
    except ob.OutboxError as exc:
        result = f"Not done: {exc}"
    s._write("UPDATE cb_tokens SET result = ? WHERE token = ?", (result[:200], token))
    s.audit(f"telegram.{row['action']}", actor="telegram", ref=str(args.get("job") or args.get("item") or ""),
            summary=result[:200])
    await answer(channel, callback_query, result)


async def _send(channel: Any, chat: str, text: str, keyboard: list[list[dict[str, str]]] | None = None) -> None:
    payload: dict[str, Any] = {"chat_id": chat, "text": text[:4000], "disable_web_page_preview": True}
    if keyboard:
        payload["reply_markup"] = {"inline_keyboard": keyboard}
    await channel._api_call("sendMessage", payload)


def _letter(job: dict[str, Any]) -> str:
    """The one message the model may see — this job row, never the mailbox around it."""
    return (f"From: {job.get('from_addr') or '?'}\nTo: {job.get('to_addrs') or '?'}\n"
            f"Subject: {job.get('subject') or '(no subject)'}\n\n{str(job.get('body') or '')[:6000]}")


def _ai_config(job: dict[str, Any]) -> tuple[str | None, bool]:
    """``(model, allow_cloud)`` from the space's ``mailroom.ai`` block.

    The privacy gate belongs to the space, not to this button: an unpinned space keeps
    the mailroom local and the press answers "no AI here" instead of quietly shipping the
    letter to a cloud provider. A job created without a space obeys the install's block.
    """
    root = str(job.get("space_root") or "")
    block: dict[str, Any] = {}
    if root:
        from pathlib import Path

        from navig_email.space import MailroomPaths

        p = Path(root)
        if p.is_dir():
            block = MailroomPaths(p).ai
    if not block:
        from navig.config import ConfigManager

        ai = (ConfigManager().get("mailroom") or {}).get("ai")
        block = ai if isinstance(ai, dict) else {}
    from navig.core.coerce import coerce_bool  # `navig config set … false` stores a string

    return (str(block.get("model") or "").strip() or None,
            coerce_bool(block.get("allow_cloud"), default=False))


def _ai(system: str, job: dict[str, Any], *, mode: str = "chat") -> str:
    """One guarded generation over this job. Never raises into a button press."""
    from navig_email import llm_guard

    model, allow_cloud = _ai_config(job)
    try:
        text, _provider = llm_guard.generate(
            [{"role": "system", "content": system}, {"role": "user", "content": _letter(job)}],
            mode=mode, model=model, allow_cloud=allow_cloud)
    except llm_guard.CloudRefused:  # the privacy gate, not a bug
        return ("No AI on this mailroom yet — every model it can reach runs somewhere else. "
                "Allow a cloud provider in mailroom.ai.allow_cloud, or pin mailroom.ai.model "
                "at a local one, and this button reads the letter.")
    except Exception as exc:  # noqa: BLE001 — a model outage is a sentence, not a traceback
        return f"The model did not answer: {exc}"
    return (text or "").strip() or "The model said nothing."


async def _act(channel: Any, cq: dict[str, Any], action: str, args: dict[str, Any], *, chat: str,
               store: MailroomStore) -> str:
    if action == "ob.view":
        job = ob.require(args["job"], store)
        text = (f"To: {job['to_addrs']}\nFrom: {job['from_addr']}\nSubject: {job['subject']}\n"
                f"State: {job['state'].lower().replace('_', ' ')}\n\n{job['body']}")
        await _send(channel, chat, text, outbox_keyboard(job, "view") if job["state"] in (ob.SCHEDULED, ob.PENDING_APPROVAL) else None)
        return "Shown below."
    if action == "ob.send_now":
        job = ob.require(args["job"], store)
        if job["state"] != ob.SCHEDULED:
            return f"It is {job['state'].lower().replace('_', ' ')} — nothing to send now."
        confirm = [[button("Yes, send it now", "ob.send_now_confirm", {"job": job["job_id"]}, chat_id=chat),
                    button("No", "ob.view", {"job": job["job_id"]}, chat_id=chat)]]
        await _send(channel, chat, f"Send “{job['subject']}” to {job['to_addrs']} now?", confirm)
        return "Confirm below."
    if action == "ob.send_now_confirm":
        job = ob.reschedule(args["job"], ob.now_utc(), actor="telegram", store=store)
        stats = await ob.tick(only=job["job_id"], store=store)
        final = ob.require(job["job_id"], store)
        return {ob.SENT: "Sent (confirmed by the provider).", ob.OUTCOME_UNKNOWN: "Sent? Unknown — checking Sent first.",
                ob.FAILED: "Not sent: " + final.get("last_error", ""),
                ob.NEEDS_REVIEW: "Not sent — needs a look: " + final.get("last_error", "")}.get(
            final["state"], f"{final['state'].lower()} ({stats})")
    if action == "ob.cancel":
        ob.cancel(args["job"], actor="telegram", store=store)
        return "Cancelled — it will not be sent."
    if action == "ob.delay":
        job = ob.require(args["job"], store)
        base = max(ob.parse_iso(job.get("not_before")) or ob.now_utc(), ob.now_utc())
        job = ob.reschedule(job["job_id"], base + ob.parse_delay(args.get("by") or "1h"), actor="telegram", store=store)
        return f"Moved to {job['not_before'][11:16]} UTC."
    if action == "ob.approve":
        job = ob.approve(args["job"], content_hash_seen=args.get("hash", ""), actor="telegram", store=store)
        return f"Approved — sends at {job['not_before'][11:16]} UTC unless cancelled."
    if action == "ob.pause":
        ob.set_pause("auto", actor="telegram", store=store)
        return "Automatic replies paused. Queued ones stay cancellable. Resume from NAVIG."
    if action == "ob.read":
        job = ob.require(args["job"], store)
        text = _ai("You triage a mailbox for its owner. Read the one message below and answer in at most "
                   "6 short lines: (1) is it genuine or a mass/phishing-style mail, with the one detail that "
                   "decides it; (2) what it actually wants; (3) the single next action, or 'nothing'. "
                   "No preamble, no restating the subject.", job)
        await _send(channel, chat, f"🧠 {str(job.get('subject') or '(no subject)')[:120]}\n\n{text}")
        return "Read it above."
    if action == "ob.reply":
        job = ob.require(args["job"], store)
        tone = str(args.get("tone") or "plain")
        text = _ai("Write the reply the owner would send. Reply with the message body only — no subject, "
                   "no 'Here is'. Tone: " + TONES.get(tone, TONES["plain"]), job)
        await _send(channel, chat, f"✍️ Draft reply · {tone}\n\n{text}")
        return "Draft above — nothing is sent until you send it."
    if action in ("bi.save", "bi.dismiss"):
        status = "saved" if action == "bi.save" else "dismissed"
        cur = store._write("UPDATE digest_items SET status = ? WHERE item_id = ?", (status, args["item"]))
        if not cur.rowcount:
            return "That item is gone."
        return "Saved — its email will be kept." if status == "saved" else "Dismissed."
    if action == "em.dismiss":
        return await _dismiss(channel, cq)
    if action == "em.close":
        return await _close(channel, cq)
    if action == "em.pick":
        return await _pick(channel, cq, args)
    if action == "em.archive_all":
        return await _archive_all(channel, cq, args)
    if action == "em.hide":
        done = await _hide(args)
        if done == _t("done_archive"):
            await _swap(channel, cq, button(_t("btn_unarchive"), "em.unhide", args))
        return done
    if action == "em.unhide":
        done = await _hide(args, archive=False)
        if done == _t("done_unarchive"):
            await _swap(channel, cq, button(_t("btn_archive"), "em.hide", args))
        return done
    if action == "em.read":
        return await _read(channel, cq, args, chat=chat)
    if action == BACK:
        return await _restore(channel, cq, args)
    if action == "em.calendar":
        return await _calendar(channel, cq, args, chat=chat)
    if action == "em.filter":
        return await _filter_menu(channel, cq, args)
    if action == "em.filter_set":
        return await _filter_set(channel, cq, args)
    if action == "em.reply":
        return await _draft_from_message(channel, chat, args, store)
    if action in ("otp.use", "otp.drop"):
        from navig_email.otp import cards

        return await cards.act(action, args)
    return "Unknown action."


async def _close(channel: Any, cq: dict[str, Any]) -> str:
    """Delete the pressed message; the press has already marked its Feed row read.

    Telegram lets a bot delete a message for 48 hours. An older one is folded to one line.
    """
    message = cq.get("message") or {}
    where = {"chat_id": (message.get("chat") or {}).get("id"), "message_id": message.get("message_id")}
    if channel is None or where["chat_id"] is None:
        return ""
    try:
        if await channel._api_call("deleteMessage", where):
            return ""
    except Exception:  # noqa: BLE001 — folded below instead
        logger.debug("card not deleted", exc_info=True)
    await _edit(channel, cq, [], text=_t("closed"))
    return ""


async def _dismiss(channel: Any, cq: dict[str, Any]) -> str:
    """Take the card out of the chat; the email itself is not touched."""
    pressed = str(cq.get("data") or "")
    others = [row for row in _rows(cq) if not any(b.get("callback_data") == pressed for b in row)]
    # A digest sent by an earlier version has a row for each email: only the pressed one goes.
    if pressed and any(b.get("callback_data") for row in others for b in row):
        await _edit(channel, cq, others)
        return ""
    return await _close(channel, cq)


async def _pick(channel: Any, cq: dict[str, Any], args: dict[str, Any]) -> str:
    """Which email of a list to read: a button for each, the newest first."""
    rows = [[button(mail["name"], "em.read", {k: mail[k] for k in ("msg", "account")})]
            for mail in args.get("mails") or []]
    back = {"text": _t("btn_back"), "callback_data": make(BACK, {"rows": _rows(cq)})}
    await _edit(channel, cq, [*rows, [back]])
    return ""


async def _archive_all(channel: Any, cq: dict[str, Any], args: dict[str, Any]) -> str:
    """Archive every email of the card, then close it. A card that could not be cleared stays."""
    results = [await _hide(mail) for mail in args.get("mails") or []]
    failed = [text for text in results if text != _t("done_archive")]
    if failed:
        return failed[0]
    await _close(channel, cq)
    return _t("done_archive")


def _t(key: str, **fields: Any) -> str:
    from navig_email.event import t

    return t(key, **fields)


def _rows(cq: dict[str, Any]) -> list[list[dict[str, Any]]]:
    return ((cq.get("message") or {}).get("reply_markup") or {}).get("inline_keyboard") or []


async def _edit(channel: Any, cq: dict[str, Any], rows: list[list[dict[str, Any]]], **text: Any) -> bool:
    """Change the pressed card in place: its buttons, and its text when one is given."""
    message = cq.get("message") or {}
    payload = {"chat_id": (message.get("chat") or {}).get("id"), "message_id": message.get("message_id"),
               "reply_markup": {"inline_keyboard": rows}, **text}
    if text:
        payload["link_preview_options"] = {"is_disabled": True}
    try:
        done = await channel._api_call("editMessageText" if text else "editMessageReplyMarkup", payload)
    except Exception:  # noqa: BLE001 — the press is still answered
        logger.debug("card edit failed", exc_info=True)
        return False
    return done is not None


async def _swap(channel: Any, cq: dict[str, Any], new: dict[str, str]) -> None:
    """Replace the pressed button, so the card shows what was done and offers the way back."""
    pressed = cq.get("data")
    rows = [[new if b.get("callback_data") == pressed else b for b in row] for row in _rows(cq)]
    if pressed and rows:
        await _edit(channel, cq, rows)


def _pages(body: str) -> list[str]:
    """*body* in parts Telegram accepts, cut at a line or a word."""
    rest, out = body.strip(), []
    while len(rest) > PAGE_CHARS:
        cut = max(rest.rfind("\n", PAGE_CHARS // 2, PAGE_CHARS), rest.rfind(" ", PAGE_CHARS // 2, PAGE_CHARS))
        cut = cut if cut > 0 else PAGE_CHARS
        out.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip()
    return [*out, rest]


async def _read(channel: Any, cq: dict[str, Any], args: dict[str, Any], *, chat: str) -> str:
    """The whole email in this same card, page by page, with Back to the notification."""
    import re

    from navig_email import message_actions as mail
    from navig_email._compat import escape_html as esc
    from navig_email.event import when

    try:
        found = await mail.read(str(args.get("msg") or ""), str(args.get("account") or ""))
    except mail.MessageError as exc:
        return str(exc)
    back = args.get("back")
    if not back:
        message = cq.get("message") or {}
        back = make(BACK, {"text": message.get("text") or "", "entities": message.get("entities") or [],
                           "rows": _rows(cq)}, chat_id=chat)
    pages = _pages(re.sub(r"\n{3,}", "\n\n", found["body"]) or "—")
    if found["cut"]:
        pages[-1] += "\n\n" + _t("read_cut")
    page = min(max(int(args.get("page") or 0), 0), len(pages) - 1)
    head = " · ".join(p for p in (found["from"], when(found["date"]),
                                  f"{page + 1}/{len(pages)}" if len(pages) > 1 else "") if p)
    text = f"<b>{esc(found['subject'][:200])}</b>\n<i>{esc(head[:300])}</i>\n\n{esc(pages[page])}"

    def turn(label: str, to: int) -> dict[str, str]:
        return button(label, "em.read", {**args, "page": to, "back": back}, chat_id=chat)

    arrows = [turn("◀", page - 1)] if page else []
    if page + 1 < len(pages):
        arrows.append(turn("▶", page + 1))
    foot = [{"text": _t("btn_back"), "callback_data": back}]
    if found["url"]:
        foot.append({"text": _t("btn_open"), "url": found["url"]})
    rows = [row for row in (arrows, foot) if row]
    if not await _edit(channel, cq, rows, text=text, parse_mode="HTML"):
        return "Could not show the email here. Open it in the mailbox."
    return ""


async def _restore(channel: Any, cq: dict[str, Any], args: dict[str, Any]) -> str:
    """Put the notification back exactly as it was, or only its buttons."""
    text = {"text": args["text"], "entities": args.get("entities") or []} if args.get("text") else {}
    await _edit(channel, cq, args.get("rows") or [], **text)
    return ""


async def _calendar(channel: Any, cq: dict[str, Any], args: dict[str, Any], *, chat: str) -> str:
    from datetime import date

    from navig_email import message_actions as mail

    try:
        from navig_calendar.identity import principal_for_telegram

        kind = ((cq.get("message") or {}).get("chat") or {}).get("type")
        owner = principal_for_telegram((cq.get("from") or {}).get("id"), chat,
                                       is_group=kind in ("group", "supergroup", "channel"))
    except ImportError:
        return _t("no_calendar")
    try:
        day = await mail.add_to_calendar(str(args.get("msg") or ""), str(args.get("account") or ""), owner)
    except mail.MessageError as exc:
        return str(exc)
    await _swap(channel, cq, button(_t("btn_in_calendar"), "em.calendar", args))
    return _t("done_calendar", due=f"{date.fromisoformat(day):%d.%m.%Y}")


async def _filter_menu(channel: Any, cq: dict[str, Any], args: dict[str, Any]) -> str:
    """Show the sender's choices in place of the buttons; the text stays."""
    from navig_email import filters

    rows = _rows(cq)
    back = make(BACK, {"rows": rows})
    choices = [[button(_t(f"filter_{mode}"), "em.filter_set", {**args, "mode": mode, "rows": rows})]
               for mode in filters.MODES]
    await _edit(channel, cq, [*choices, [{"text": _t("btn_back"), "callback_data": back}]])
    return ""


async def _filter_set(channel: Any, cq: dict[str, Any], args: dict[str, Any]) -> str:
    from navig_email import message_actions as mail

    mode = str(args.get("mode") or "")
    try:
        sender = await mail.set_filter(str(args.get("msg") or ""), str(args.get("account") or ""), mode)
    except mail.MessageError as exc:
        return str(exc)
    await _edit(channel, cq, args.get("rows") or [])
    return _t(f"done_filter_{mode}", sender=sender)


async def _hide(args: dict[str, Any], *, archive: bool = True) -> str:
    """Archive one matched message, or put it back in the inbox."""
    from navig_email import message_actions as mail

    try:
        await mail.move(str(args.get("msg") or ""), str(args.get("account") or ""), archive=archive)
    except mail.MessageError as exc:
        return str(exc)
    return _t("done_archive" if archive else "done_unarchive")


async def _draft_from_message(channel: Any, chat: str, args: dict[str, Any], store: MailroomStore) -> str:
    """Generate a reply draft into the outbox, then show it with approve/cancel buttons."""
    from navig_email import message_actions as mail

    try:
        job = await mail.draft_reply(
            str(args.get("msg") or ""), str(args.get("thread") or ""), str(args.get("account") or ""),
            actor="telegram", store=store,
        )
    except mail.MessageError as exc:
        return str(exc)
    await _send(
        channel,
        chat,
        f"Draft reply — {job.get('subject') or '(no subject)'}\n\n{job.get('body') or ''}",
        outbox_keyboard(job, "draft"),
    )
    return "Draft ready above: approve to send, or edit it in the mailroom."
