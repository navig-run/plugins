"""The calendar in Telegram — the same agenda as NAVIG OS, through the bot that already exists.

No second bot, poller, webhook or token: this module only plugs into three seams core
provides — plugin chat commands (``/today`` …), plugin inline buttons (the ``cal:`` prefix)
and the plugin free-text hook. Every action goes through :mod:`navig_calendar.agenda`, the
same service the OS calls, so a tap here is visible there on the next refresh.

**Buttons carry a handle, not an id.** ``callback_data`` is ``cal:<verb>:<handle>[:<arg>]``.
The handle is a short random token stored server-side with who it was issued to (principal
and chat), which occurrence it is about, the revision that occurrence had, and an expiry.
A press is honoured only when all of these still hold:

* the presser is the operator, in their own private chat, and that chat is the one the
  handle was issued to — a forwarded or copied card does nothing for anyone else;
* the handle has not expired;
* the occurrence still has the revision the card showed. If it changed elsewhere (the OS, a
  second tap, a replay of the same press), nothing is applied and the card is redrawn with
  the current state.

Nothing here is ever sent to a group, a channel or a shared destination.
"""

from __future__ import annotations

import html
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any

from navig_calendar import agenda, coaching, compose, identity, timecalc
from navig_calendar.i18n import fmt_day, fmt_month, language_for, t
from navig_calendar.store import get_store

logger = logging.getLogger(__name__)

PREFIX = "cal:"
MODULE = "calendar"
HANDLE_TTL = timedelta(days=7)
PAGE = 8
_SHORT = 28
COMMANDS = ("today", "tomorrow", "week", "month", "next", "calendar")

Rows = list[list[dict[str, Any]]]


@dataclass
class View:
    """One rendered card: a title, a meta line, text lines and button rows."""

    title: str
    lines: list[str] = field(default_factory=list)
    rows: Rows = field(default_factory=list)
    meta: str = ""
    footer: str = ""

    def html(self) -> str:
        parts = [f"<b>{html.escape(self.title)}</b>"]
        if self.meta:
            parts.append(f"<i>{html.escape(self.meta)}</i>")
        if self.lines:
            parts.append("\n".join(html.escape(line) for line in self.lines))
        if self.footer:
            parts.append(f"<i>{html.escape(self.footer)}</i>")
        return "\n\n".join(parts)[:4000]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _module_on() -> bool:
    """The Calendar module's switch. Unreadable means off — off means off."""
    try:
        from navig.modules.registry import get_registry  # noqa: PLC0415

        return bool(get_registry().is_enabled(MODULE))
    except Exception:  # noqa: BLE001
        return False


def _short(text: str, limit: int = _SHORT) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _handle(principal: str, chat_id: int, *, key: str = "", intent_id: str = "", revision: int = 0) -> str:
    return get_store().mint_handle(
        principal, chat_id, occ_key=key, intent_id=intent_id, revision=revision,
        expires_at=timecalc.to_utc_iso(_utc_now() + HANDLE_TTL),
    )


def _btn(label: str, verb: str, handle: str, arg: str = "") -> dict[str, Any]:
    data = f"{PREFIX}{verb}:{handle}" + (f":{arg}" if arg else "")
    return {"text": label, "callback_data": data[:64]}


# ── views ────────────────────────────────────────────────────────────────────


def _item_buttons(principal: str, chat_id: int, item: dict[str, Any], lang: str, intent_id: str = "") -> Rows:
    if item.get("source") == "planner":
        return []
    h = _handle(principal, chat_id, key=item["key"], intent_id=intent_id, revision=item["revision"])
    rows: Rows = []
    if item["status"] in ("done", "skipped", "dropped"):
        rows.append([_btn(t("btn.reopen", lang), "r", h)])
    else:
        rows.append([_btn("✓ " + t("btn.done", lang), "d", h), _btn(t("btn.started", lang), "s", h), _btn(t("btn.blocked", lang), "b", h)])
        rows.append([_btn(t("btn.help", lang), "h", h), _btn(t("btn.snooze", lang), "z", h), _btn(t("btn.move", lang), "m", h)])
        rows.append([_btn(t("btn.skip", lang), "k", h), _btn(t("btn.pause", lang), "p", h)])
    rows.append([_btn("« " + t("btn.all_today", lang), "v", _handle(principal, chat_id, intent_id=intent_id), "t0")])
    return rows


def item_view(principal: str, chat_id: int, item: dict[str, Any], lang: str, *, intent_id: str = "", note: str = "") -> View:
    """One entry: what it is, where it stands, and everything that can be done to it."""
    when = fmt_day(item["date"], lang)
    if item.get("start"):
        when += " · " + datetime.fromisoformat(item["start"]).strftime("%H:%M")
    else:
        when += " · " + t("date.all_day", lang)
    lines: list[str] = []
    if note:
        lines.append(note)
    description = coaching.redact(item.get("description") or "").strip()
    if description:
        lines.append(description[:900])
    for label, value in (
        (t("status." + item["status"], lang), ""),
        ("→", item.get("next_step") or ""),
        ("✎", item.get("progress") or ""),
        ("⚠", item.get("blocker") or ""),
    ):
        if label and (value or label == t("status." + item["status"], lang)):
            lines.append(f"{label} {coaching.redact(value)}".strip() if value else label)
    if item.get("snoozed_until"):
        until = timecalc.from_utc_iso(item["snoozed_until"])
        if until:
            lines.append("⏰ " + until.astimezone(agenda.user_zone(principal)).strftime("%H:%M"))
    return View(item["title"], lines, _item_buttons(principal, chat_id, item, lang, intent_id), meta=f"{item['calendar']} · {when}")


def list_view(
    principal: str, chat_id: int, title: str, items: list[dict[str, Any]], lang: str,
    *, scope: str, page: int = 0, show_dates: bool = False,
) -> View:
    """A page of entries with one button each — never a year in one message."""
    pages = max(1, (len(items) + PAGE - 1) // PAGE)
    page = max(0, min(page, pages - 1))
    shown = items[page * PAGE : (page + 1) * PAGE]
    lines = []
    rows: Rows = []
    for index, item in enumerate(shown, start=page * PAGE + 1):
        prefix = f"{fmt_day(item['date'], lang)} · " if show_dates else ""
        lines.append(prefix + compose.item_line(item, lang, index=index))
        if item.get("source") != "planner":
            h = _handle(principal, chat_id, key=item["key"], revision=item["revision"])
            rows.append([_btn(f"{index} · {_short(item['title'])}", "o", h)])
    if not shown:
        lines.append(t("view.empty", lang))
    nav = _handle(principal, chat_id)
    pager = []
    if page > 0:
        pager.append(_btn("‹ " + t("btn.prev", lang), "v", nav, f"{scope}{page - 1}"))
    if page < pages - 1:
        pager.append(_btn(t("btn.next", lang) + " ›", "v", nav, f"{scope}{page + 1}"))
    if pager:
        rows.append(pager)
    footer = t("view.page", lang, page=page + 1, pages=pages) if pages > 1 else ""
    return View(title, lines, rows, footer=footer)


def scope_view(principal: str, chat_id: int, scope: str, page: int, lang: str, now: datetime | None = None) -> View:
    """``t`` today · ``m`` tomorrow · ``w`` week · ``M`` month · ``n`` next up."""
    tz = agenda.user_zone(principal)
    today = (now or _utc_now()).astimezone(tz).date()
    if scope == "m":
        day = today + timedelta(days=1)
        return list_view(principal, chat_id, t("view.tomorrow", lang, date=fmt_day(day, lang)), agenda.day(principal, day), lang, scope="m", page=page)
    if scope == "w":
        items = agenda.occurrences(principal, today, today + timedelta(days=6))
        return list_view(principal, chat_id, t("view.week", lang, date=fmt_day(today, lang)), items, lang, scope="w", page=page, show_dates=True)
    if scope == "M":
        last = (today.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
        items = agenda.occurrences(principal, today, last)
        return list_view(principal, chat_id, t("view.month", lang, month=fmt_month(today, lang)), items, lang, scope="M", page=page, show_dates=True)
    if scope == "n":
        items = [
            i for i in agenda.occurrences(principal, today, today + timedelta(days=60))
            if i["status"] in ("planned", "started", "partial", "blocked")
        ][:PAGE]
        return list_view(principal, chat_id, t("view.next", lang), items, lang, scope="n", show_dates=True)
    items = agenda.day(principal, today)
    return list_view(principal, chat_id, t("brief.title", lang, date=fmt_day(today, lang)), items, lang, scope="t", page=page)


def message_view(principal: str, chat_id: int, message: compose.Message, lang: str, intent_id: str = "") -> View:
    """A proactive message as a card: its text, a button per highlighted entry, Why now?"""
    rows: Rows = []
    if message.focus is not None and message.kind in ("checkin", "event_soon", "snooze"):
        rows = _item_buttons(principal, chat_id, message.focus, lang, intent_id)[:-1]
    else:
        for index, item in enumerate(message.items, start=1):
            if item.get("source") == "planner":
                continue
            h = _handle(principal, chat_id, key=item["key"], intent_id=intent_id, revision=item["revision"])
            rows.append([_btn(f"{index} · {_short(item['title'])}", "o", h)])
    foot = _handle(principal, chat_id, intent_id=intent_id)
    rows.append([_btn(t("btn.all_today", lang), "v", foot, "t0"), _btn(t("btn.why", lang), "y", foot), _btn(t("btn.pause", lang), "p", foot)])
    lines = list(message.lines)
    if message.offer:
        lines.append(message.offer)
    return View(message.title, lines, rows)


def pause_view(principal: str, chat_id: int, lang: str) -> View:
    settings = agenda.get_prefs(principal)
    h = _handle(principal, chat_id)
    lines = [t("hub.mode", lang, mode=t("mode." + settings["mode"], lang))]
    if settings.get("paused_until"):
        lines.append(t("hub.paused", lang, date=fmt_day(settings["paused_until"], lang)))
    rows: Rows = [
        [_btn(t("btn.pause_today", lang), "p1", h), _btn(t("btn.pause_3d", lang), "p3", h), _btn(t("btn.pause_week", lang), "p7", h)],
        [_btn(t("btn.resume", lang), "pr", h), _btn("« " + t("btn.back", lang), "v", h, "t0")],
    ]
    return View(t("btn.pause", lang), lines, rows)


def hub_view(principal: str, chat_id: int, lang: str) -> View:
    settings = agenda.get_prefs(principal)
    lines = []
    if not agenda.calendars(principal):
        lines.append(t("hub.none", lang))
    else:
        lines.append(t("hub.mode", lang, mode=t("mode." + settings["mode"], lang)))
        if settings.get("paused_until"):
            lines.append(t("hub.paused", lang, date=fmt_day(settings["paused_until"], lang)))
        if not settings.get("telegram"):
            lines.append(t("hub.delivery_off", lang))
    lines.append(t("hub.usage", lang))
    h = _handle(principal, chat_id)
    rows: Rows = [[_btn(t("date.today", lang), "v", h, "t0"), _btn(t("view.next", lang), "v", h, "n0"), _btn(t("btn.pause", lang), "p", h)]]
    return View(t("hub.title", lang), lines, rows)


def progress_view(principal: str, chat_id: int, lang: str, now: datetime | None = None) -> View:
    """This month, grounded in what was actually recorded. Silence is "no word yet"."""
    tz = agenda.user_zone(principal)
    today = (now or _utc_now()).astimezone(tz).date()
    first = today.replace(day=1)
    last = (first.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    goals = [i for i in agenda.occurrences(principal, first, last, include_planner=False) if i.get("actionable")]
    past = [g for g in goals if g["date"] <= today.isoformat()]
    line = t(
        "progress.line", lang,
        done=sum(1 for g in past if g["status"] == "done"),
        partial=sum(1 for g in past if g["status"] in ("started", "partial")),
        blocked=sum(1 for g in past if g["status"] == "blocked"),
        unknown=sum(1 for g in past if g["status"] == "planned"),
        ahead=sum(1 for g in goals if g["date"] > today.isoformat()),
    )
    h = _handle(principal, chat_id)
    return View(t("progress.title", lang, month=fmt_month(today, lang)), [line], [[_btn(t("date.today", lang), "v", h, "t0")]])


def help_view(principal: str, chat_id: int, item: dict[str, Any], lang: str, minutes: int | None = None) -> View:
    """"Help me": the entry cut into steps — or one honest question when there is nothing
    to cut. With a time budget, one step that fits and the rest kept as a proposal."""
    store = get_store()
    note = ""
    if minutes is not None:
        step, rest = coaching.trim_for(item, minutes)
        note = t("help.five", lang, minutes=minutes, step=step)
        if rest:
            note += "\n" + t("help.rest", lang)
            agenda.act(principal, item["key"], "next_step", surface="telegram", value="; ".join(rest)[:500])
        store.add_history(principal, item["key"], "telegram", "help", {"kind": "step", "minutes": int(minutes)})
        item = agenda.occurrence(principal, item["key"], detail=False)
    else:
        prepared = coaching.checklist(item)
        if prepared is None:
            note = t("help.none", lang)
        else:
            if not any(p["kind"] == "checklist" for p in store.prepared_for(principal, item["key"])):
                store.add_prepared(principal, item["key"], prepared)
                store.add_history(principal, item["key"], "telegram", "help", {"kind": "checklist"})
            steps = coaching.steps_of(item)
            note = t("help.steps", lang) + ":\n" + "\n".join(f"{i}. {s}" for i, s in enumerate(steps, start=1))
            item = agenda.occurrence(principal, item["key"], detail=False)
    view = item_view(principal, chat_id, item, lang, note=note)
    view.title = t("help.title", lang, title=item["title"])
    return view


def refreshed_view(principal: str, chat_id: int, intent: dict[str, Any], lang: str) -> View:
    """A card that was already sent, redrawn after its entries changed somewhere else.

    The original words stay; under them, each entry that is no longer simply "planned"
    says where it stands now, and only entries still open keep a button.
    """
    entries = []
    for key in intent.get("occ_keys") or []:
        try:
            entries.append(agenda.occurrence(principal, key, detail=False))
        except agenda.CalendarError:
            continue
    lines = [intent["body"]] if intent.get("body") else []
    changed = [e for e in entries if e["status"] != "planned"]
    if changed:
        lines.append("")
        lines += [f"{'✓' if e['status'] == 'done' else '•'} {e['title']} — {t('status.' + e['status'], lang)}" for e in changed[:8]]
    rows: Rows = []
    for index, item in enumerate([e for e in entries if e["status"] in ("planned", "started", "partial", "blocked")][: compose.HIGHLIGHTS], start=1):
        h = _handle(principal, chat_id, key=item["key"], intent_id=intent["id"], revision=item["revision"])
        rows.append([_btn(f"{index} · {_short(item['title'])}", "o", h)])
    foot = _handle(principal, chat_id, intent_id=intent["id"])
    rows.append([_btn(t("btn.all_today", lang), "v", foot, "t0"), _btn(t("btn.why", lang), "y", foot), _btn(t("btn.pause", lang), "p", foot)])
    return View(intent.get("title") or t("hub.title", lang), lines, rows)


async def refresh_cards(channel: Any, principal: str, key: str) -> int:
    """Redraw the recent cards that mention *key* — after a change made in the OS or the
    Feed, so the chat does not keep offering "Done" on something already done. Best effort:
    a card Telegram will no longer let us edit is simply left as it was."""
    store = get_store()
    cutoff = timecalc.to_utc_iso(_utc_now() - timedelta(hours=36))
    lang = language_for(agenda.get_prefs(principal))
    done = 0
    for intent in store.intents_touching(principal, key, 5):
        # `due_at` is the moment the message was meant for — the same clock `cutoff` is on.
        if not intent.get("tg_message_id") or not intent.get("tg_chat_id") or intent["due_at"] < cutoff:
            continue
        chat_id = int(intent["tg_chat_id"])
        if identity.principal_for_telegram(chat_id, chat_id) != principal:
            continue  # the card's chat is no longer the owner's private chat: leave it alone
        try:
            await _show(channel, chat_id, refreshed_view(principal, chat_id, intent, lang), int(intent["tg_message_id"]))
            done += 1
        except Exception:  # noqa: BLE001 - an uneditable message is not an error worth surfacing
            logger.debug("calendar: could not refresh a card", exc_info=True)
    return done


# ── transport ────────────────────────────────────────────────────────────────


async def _show(channel: Any, chat_id: int, view: View, message_id: int | None = None) -> dict[str, Any] | None:
    """Send a card, or redraw one in place. Returns the Message for a send."""
    payload: dict[str, Any] = {
        "chat_id": chat_id, "text": view.html(), "parse_mode": "HTML",
        "reply_markup": {"inline_keyboard": view.rows}, "disable_web_page_preview": True,
    }
    if message_id is not None:
        payload["message_id"] = message_id
        await channel._api_call("editMessageText", payload)  # noqa: SLF001 - the channel's documented call seam
        return None
    return await channel._api_call("sendMessage", payload)  # noqa: SLF001


async def _toast(channel: Any, callback_query: dict[str, Any], text: str, alert: bool = False) -> None:
    try:
        await channel._api_call(  # noqa: SLF001
            "answerCallbackQuery",
            {"callback_query_id": callback_query.get("id", ""), "text": text[:190], "show_alert": alert},
        )
    except Exception:  # noqa: BLE001 - an expired query id is not worth failing the press
        logger.debug("calendar: answerCallbackQuery failed", exc_info=True)


# ── commands ─────────────────────────────────────────────────────────────────


async def _command(channel: Any, chat_id: int, user_id: int | None, is_group: bool, scope: str) -> None:
    principal = identity.principal_for_telegram(user_id, chat_id, is_group=is_group)
    if principal is None:
        await channel._api_call("sendMessage", {"chat_id": chat_id, "text": t("toast.forbidden", language_for())})  # noqa: SLF001
        return
    lang = language_for(agenda.get_prefs(principal))
    if not agenda.calendars(principal) and scope != "hub":
        await _show(channel, chat_id, hub_view(principal, chat_id, lang))
        return
    view = hub_view(principal, chat_id, lang) if scope == "hub" else scope_view(principal, chat_id, scope, 0, lang)
    await _show(channel, chat_id, view)


async def cmd_today(channel: Any, chat_id: int, user_id: int | None = None, is_group: bool = False) -> None:
    await _command(channel, chat_id, user_id, is_group, "t")


async def cmd_tomorrow(channel: Any, chat_id: int, user_id: int | None = None, is_group: bool = False) -> None:
    await _command(channel, chat_id, user_id, is_group, "m")


async def cmd_week(channel: Any, chat_id: int, user_id: int | None = None, is_group: bool = False) -> None:
    await _command(channel, chat_id, user_id, is_group, "w")


async def cmd_month(channel: Any, chat_id: int, user_id: int | None = None, is_group: bool = False) -> None:
    await _command(channel, chat_id, user_id, is_group, "M")


async def cmd_next(channel: Any, chat_id: int, user_id: int | None = None, is_group: bool = False) -> None:
    await _command(channel, chat_id, user_id, is_group, "n")


async def cmd_calendar(channel: Any, chat_id: int, user_id: int | None = None, is_group: bool = False, text: str = "") -> None:
    """``/calendar`` — the hub; ``pause [days]``, ``resume``, ``progress``, ``status``."""
    principal = identity.principal_for_telegram(user_id, chat_id, is_group=is_group)
    if principal is None:
        await channel._api_call("sendMessage", {"chat_id": chat_id, "text": t("toast.forbidden", language_for())})  # noqa: SLF001
        return
    lang = language_for(agenda.get_prefs(principal))
    words = (text or "").split()[1:]
    verb = words[0].lower() if words else ""
    if verb == "pause":
        days = int(words[1]) if len(words) > 1 and words[1].isdigit() else 1
        until = _pause(principal, max(1, min(days, 60)))
        await channel._api_call("sendMessage", {"chat_id": chat_id, "text": t("toast.paused", lang, date=fmt_day(until, lang))})  # noqa: SLF001
        return
    if verb == "resume":
        agenda.set_prefs(principal, {"paused_until": "", "stopped": False})
        await channel._api_call("sendMessage", {"chat_id": chat_id, "text": t("toast.resumed", lang)})  # noqa: SLF001
        return
    if verb == "progress":
        await _show(channel, chat_id, progress_view(principal, chat_id, lang))
        return
    await _show(channel, chat_id, hub_view(principal, chat_id, lang))


def _pause(principal: str, days: int) -> date:
    """Hold every calendar message through the next *days* local days."""
    tz = agenda.user_zone(principal)
    until = _utc_now().astimezone(tz).date() + timedelta(days=days - 1)
    agenda.set_prefs(principal, {"paused_until": until.isoformat()})
    return until


# ── buttons ──────────────────────────────────────────────────────────────────

_ACTION_OF = {"d": "done", "s": "started", "b": "blocked", "k": "skip", "r": "reopen", "z": "snooze"}


async def handle(channel: Any, callback_query: dict[str, Any], data: str) -> None:
    """One press. Verified, applied through the service, and the card redrawn in place."""
    sender = (callback_query.get("from") or {}).get("id")
    message = callback_query.get("message") or {}
    chat = message.get("chat") or {}
    chat_id, message_id = chat.get("id"), message.get("message_id")
    parts = data[len(PREFIX):].split(":")
    verb, token, arg = (parts + ["", "", ""])[:3]
    lang = language_for()
    stored = get_store().get_handle(token) if token else None
    is_group = str(chat.get("type") or "private") != "private"
    principal = identity.principal_for_telegram(sender, chat_id, is_group=is_group)
    if principal is None or stored is None or stored["principal"] != principal or int(stored["chat_id"]) != int(chat_id or 0):
        # Unknown handle, somebody else's chat, a forwarded card: one answer, no detail.
        await _toast(channel, callback_query, t("toast.expired" if principal else "toast.forbidden", lang), alert=True)
        return
    lang = language_for(agenda.get_prefs(principal))
    if stored["expires_at"] < timecalc.to_utc_iso(_utc_now()):
        await _toast(channel, callback_query, t("toast.expired", lang), alert=True)
        return
    intent_id = stored["intent_id"]
    if intent_id:
        from navig_calendar import watcher  # noqa: PLC0415

        watcher.mark_answered(principal, intent_id)
    key = stored["occ_key"]

    try:
        if verb == "v":
            scope, page = (arg[:1] or "t"), int(arg[1:] or 0) if arg[1:].isdigit() else 0
            await _show(channel, chat_id, scope_view(principal, chat_id, scope, page, lang), message_id)
            await _toast(channel, callback_query, "")
            return
        if verb == "y":
            intent = get_store().get_intent(principal, intent_id) if intent_id else None
            reason = (intent or {}).get("reason") or t("view.empty", lang)
            await _toast(channel, callback_query, f"{t('why.title', lang)}\n{reason}", alert=True)
            return
        if verb in ("p", "p1", "p3", "p7", "pr"):
            if verb == "p":
                await _show(channel, chat_id, pause_view(principal, chat_id, lang), message_id)
                await _toast(channel, callback_query, "")
                return
            if verb == "pr":
                agenda.set_prefs(principal, {"paused_until": "", "stopped": False})
                toast = t("toast.resumed", lang)
            else:
                toast = t("toast.paused", lang, date=fmt_day(_pause(principal, int(verb[1:])), lang))
            await _show(channel, chat_id, pause_view(principal, chat_id, lang), message_id)
            await _toast(channel, callback_query, toast)
            return
        if not key:
            await _toast(channel, callback_query, t("toast.expired", lang), alert=True)
            return
        item = agenda.occurrence(principal, key, detail=False)
        if verb == "o":
            await _show(channel, chat_id, item_view(principal, chat_id, item, lang, intent_id=intent_id), message_id)
            await _toast(channel, callback_query, "")
            return
        if verb == "h":
            await _show(channel, chat_id, help_view(principal, chat_id, item, lang), message_id)
            await _toast(channel, callback_query, "")
            return
        if verb == "m":
            h = _handle(principal, chat_id, key=key, intent_id=intent_id, revision=item["revision"])
            rows: Rows = [
                [_btn(t("btn.tomorrow", lang), "mt", h), _btn(t("btn.next_week", lang), "mw", h)],
                [_btn("« " + t("btn.back", lang), "o", h)],
            ]
            view = item_view(principal, chat_id, item, lang, intent_id=intent_id)
            view.rows = rows
            await _show(channel, chat_id, view, message_id)
            await _toast(channel, callback_query, "")
            return
        # Everything below changes the entry: it must still be the entry the card showed.
        if int(stored["revision"]) != int(item["revision"]):
            await _show(channel, chat_id, item_view(principal, chat_id, item, lang, intent_id=intent_id), message_id)
            await _toast(channel, callback_query, t("toast.stale", lang))
            return
        if verb in ("mt", "mw"):
            updated = agenda.act(
                principal, key, "move", surface="telegram", value="tomorrow" if verb == "mt" else "next_week",
                expected_revision=item["revision"],
            )
            toast = t("toast.moved", lang, date=fmt_day(updated["date"], lang))
        elif verb in _ACTION_OF:
            action = _ACTION_OF[verb]
            updated = agenda.act(principal, key, action, surface="telegram", value=30 if action == "snooze" else None, expected_revision=item["revision"])
            if action == "snooze":
                until = timecalc.from_utc_iso(updated["snoozed_until"]) or _utc_now()
                toast = t("toast.snoozed", lang, time=until.astimezone(agenda.user_zone(principal)).strftime("%H:%M"))
            else:
                toast_key = {"done": "toast.done", "started": "toast.started", "blocked": "toast.blocked", "skip": "toast.skipped", "reopen": "toast.reopened"}[action]
                toast = t(toast_key, lang, title=_short(updated["title"], 60))
        else:
            await _toast(channel, callback_query, "")
            return
        await _show(channel, chat_id, item_view(principal, chat_id, updated, lang, intent_id=intent_id), message_id)
        await _toast(channel, callback_query, toast)
    except agenda.Conflict as exc:
        current = exc.current or agenda.occurrence(principal, key, detail=False)
        await _show(channel, chat_id, item_view(principal, chat_id, current, lang, intent_id=intent_id), message_id)
        await _toast(channel, callback_query, t("toast.stale", lang))
    except agenda.NotFound:
        await _toast(channel, callback_query, t("toast.gone", lang), alert=True)
    except agenda.CalendarError as exc:
        await _toast(channel, callback_query, str(exc), alert=True)


# ── free-text replies ────────────────────────────────────────────────────────

RECENT = timedelta(minutes=45)


def _target(principal: str, chat_id: int, reply_to: int | None, now: datetime) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Which message a reply answers, and which open entries that message was about.

    A reply to one of our cards names it exactly. Without a reply, only the most recent card
    counts, and only while it is fresh — an hour-old briefing does not own today's chat.
    """
    store = get_store()
    intent = store.intent_by_message(chat_id, reply_to) if reply_to else None
    if intent is None and not reply_to:
        for candidate in store.recent_intents(principal, 3):
            created = timecalc.from_utc_iso(candidate["created_at"])
            if candidate.get("tg_chat_id") == chat_id and created and now - created <= RECENT:
                intent = candidate
                break
    if intent is None or intent["principal"] != principal:
        return None, []
    entries = []
    for key in intent["occ_keys"]:
        try:
            item = agenda.occurrence(principal, key, detail=False)
        except agenda.CalendarError:
            continue
        if item["status"] in ("planned", "started", "partial", "blocked"):
            entries.append(item)
    return intent, entries


async def on_message(event: Any) -> None:
    """The ``telegram:message`` hook. Claims a message only when it is a recognisable reply
    about a calendar card; everything else continues down the normal chat chain untouched."""
    context = getattr(event, "context", None) or {}
    channel, chat_id, user_id = context.get("channel"), context.get("chat_id"), context.get("user_id")
    text = str(context.get("text") or "")
    if not _module_on():
        return
    principal = identity.principal_for_telegram(user_id, chat_id, is_group=bool(context.get("is_group")))
    if principal is None or channel is None:
        return
    reply = coaching.interpret(text)
    reply_to = (context.get("metadata") or {}).get("reply_to")
    now = _utc_now()
    intent, entries = _target(principal, int(chat_id), reply_to, now)
    if intent is None or (reply.kind is None and not reply_to):
        return
    settings = agenda.get_prefs(principal)
    lang = language_for(settings)
    from navig_calendar import watcher  # noqa: PLC0415

    watcher.mark_answered(principal, intent["id"])
    if reply.kind in ("pause", "resume"):
        if reply.kind == "pause":
            await channel._api_call("sendMessage", {"chat_id": chat_id, "text": t("toast.paused", lang, date=fmt_day(_pause(principal, 1), lang))})  # noqa: SLF001
        else:
            agenda.set_prefs(principal, {"paused_until": "", "stopped": False})
            await channel._api_call("sendMessage", {"chat_id": chat_id, "text": t("toast.resumed", lang)})  # noqa: SLF001
        event.cancel = True
        return
    if not entries:
        return
    if len(entries) > 1:
        named = [e for e in entries if e["title"].lower() in text.lower()]
        if len(named) == 1:
            entries = named
        else:
            # Genuinely ambiguous: ask once, with the entries as buttons.
            rows: Rows = [
                [_btn(_short(e["title"]), "o", _handle(principal, int(chat_id), key=e["key"], intent_id=intent["id"], revision=e["revision"]))]
                for e in entries[:6]
            ]
            await _show(channel, int(chat_id), View(t("ask.which", lang), [], rows))
            event.cancel = True
            return
    item = entries[0]
    key = item["key"]
    if reply.kind == "minutes":
        await _show(channel, int(chat_id), help_view(principal, int(chat_id), item, lang, minutes=reply.minutes))
    elif reply.kind == "help":
        await _show(channel, int(chat_id), help_view(principal, int(chat_id), item, lang))
    elif reply.kind == "blocked":
        if reply.progress:
            agenda.act(principal, key, "progress", surface="telegram", value=reply.progress)
        updated = agenda.act(principal, key, "blocked", surface="telegram", value=reply.blocker)
        note = t("reply.blocked", lang, text=reply.blocker)
        if reply.progress:
            note = t("reply.progress", lang, text=reply.progress) + "\n" + note
        note += "\n" + t("reply.draft_offer", lang)
        await _show(channel, int(chat_id), item_view(principal, int(chat_id), updated, lang, intent_id=intent["id"], note=note))
    elif reply.kind in ("done", "started", "skip"):
        updated = agenda.act(principal, key, reply.kind, surface="telegram")
        toast_key = {"done": "toast.done", "started": "toast.started", "skip": "toast.skipped"}[reply.kind]
        await _show(channel, int(chat_id), item_view(principal, int(chat_id), updated, lang, intent_id=intent["id"], note=t(toast_key, lang, title=item["title"])))
    else:
        # A direct reply we cannot classify is still the user telling us something about
        # this entry: keep their words as progress, change nothing else.
        updated = agenda.act(principal, key, "progress", surface="telegram", value=coaching.redact(text)[:500])
        await _show(channel, int(chat_id), item_view(principal, int(chat_id), updated, lang, intent_id=intent["id"], note=t("reply.progress", lang, text=coaching.redact(text)[:200])))
    event.cancel = True
