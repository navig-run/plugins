"""The calendar's single execution owner: once a minute, decide what is due and deliver it.

The proactive engine calls :func:`tick`. Nothing else schedules calendar messages — there is
no cron job per entry, no timer in a client, and the Planner's own reminders are never
re-announced here.

A message goes out in four steps, each of which can be interrupted without a duplicate:

1. **Decide** — :func:`navig_calendar.planning.plan` on freshly read state (settings, today's
   entries, what was already claimed). Decided and sent in the same tick, so permission,
   quiet hours, the daily budget and each entry's status are checked immediately before
   delivery, not when some job was queued.
2. **Claim** — one ``intents`` row per logical message, inserted before anything is sent.
   A second worker, or this one after a restart, finds the row and stops.
3. **Deliver** — the Feed first (the record), then the user's private Telegram chat if they
   opted in. The two outcomes are stored separately.
4. **Record** — ``recorded`` (Feed only), ``accepted`` (Telegram took it), ``muted``,
   ``failed`` or ``ambiguous``. Only an explicit refusal is retried, with a bounded backoff
   and only to Telegram; an unknown outcome is never retried blindly, and the Feed row is
   never written twice.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any

from navig_calendar import agenda, coaching, compose, planning, timecalc
from navig_calendar.i18n import language_for
from navig_calendar.store import get_store

logger = logging.getLogger(__name__)

__all__ = ["Delivery", "Outcome", "set_delivery", "status", "tick", "tick_principal"]

RETRY_BACKOFF = (timedelta(minutes=2), timedelta(minutes=10), timedelta(minutes=30))
STALE_CLAIM = timedelta(minutes=3)
UPCOMING = timedelta(hours=36)
PREP_AHEAD_DAYS = (1, 3)  # look 24–72 hours ahead
PREP_PER_DAY = 2
TYPE_BRIEFING = "calendar_briefing"
TYPE_REMINDER = "calendar_reminder"
_TYPE_OF = {"event_soon": TYPE_REMINDER, "snooze": TYPE_REMINDER, "test": TYPE_REMINDER}


@dataclass(frozen=True)
class Outcome:
    """What one channel did with one message."""

    state: str  # recorded | accepted | failed | ambiguous | muted | off | not_configured | unsafe
    detail: str = ""
    ref: str = ""  # feed row id
    chat_id: int | None = None
    message_id: int | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"state": self.state}
        if self.detail:
            out["detail"] = self.detail[:200]
        return out


class Delivery:
    """The transport seam. The gateway installs the real one (:mod:`navig_calendar.outbound`);
    tests install a fake — nothing in this module knows how a message physically leaves."""

    async def feed(self, principal: str, type_key: str, message: compose.Message, intent: dict[str, Any]) -> tuple[Outcome, bool]:
        """Record the message in the Feed. Returns ``(outcome, telegram_allowed)`` —
        the second is the notification matrix's Telegram switch for this type."""
        raise NotImplementedError

    async def telegram(self, principal: str, message: compose.Message, intent: dict[str, Any], settings: dict[str, Any]) -> Outcome:
        """Send the card to the user's private chat."""
        raise NotImplementedError


class _NoDelivery(Delivery):
    """Outside a running brain there is nowhere to deliver to — say so, send nothing."""

    async def feed(self, principal, type_key, message, intent):  # noqa: ANN001, ANN201
        return Outcome("not_configured", "no running brain"), False

    async def telegram(self, principal, message, intent, settings):  # noqa: ANN001, ANN201
        return Outcome("not_configured", "no running brain")


_DELIVERY: Delivery = _NoDelivery()
_PREP_SEEN: dict[str, str] = {}
_LAST: dict[str, Any] = {"at": None, "error": None, "sent": 0}


def set_delivery(delivery: Delivery | None) -> None:
    global _DELIVERY
    _DELIVERY = delivery or _NoDelivery()


def _now() -> datetime:
    """The watcher's one clock read — a simulation replaces it by passing ``now``."""
    return datetime.now(timezone.utc)


def _unanswered_optional(principal: str) -> int:
    """How many optional nudges in a row got no reaction of any kind."""
    store = get_store()
    last_activity = store.last_activity(principal) or ""
    streak = 0
    for intent in store.recent_intents(principal, 6, planning.OPTIONAL_KINDS):
        if intent["state"] not in ("recorded", "accepted", "ambiguous"):
            continue
        if intent["answered_at"] or intent["created_at"] < last_activity:
            break
        streak += 1
    return streak


def _overall(feed: Outcome, telegram: Outcome | None) -> str:
    if telegram is not None and telegram.state in ("accepted", "failed", "ambiguous"):
        return telegram.state
    if feed.state == "recorded":
        return "recorded"
    return "muted" if feed.state == "muted" else "failed"


async def _send(
    principal: str, intent: dict[str, Any], message: compose.Message, settings: dict[str, Any],
    *, feed_only: bool, now: datetime,
) -> dict[str, Any]:
    store = get_store()
    type_key = _TYPE_OF.get(intent["kind"], TYPE_BRIEFING)
    try:
        feed, telegram_allowed = await _DELIVERY.feed(principal, type_key, message, intent)
    except Exception as exc:  # noqa: BLE001 - a transport bug is an outcome, not a crash
        logger.warning("calendar: feed delivery raised: %s", exc)
        feed, telegram_allowed = Outcome("failed", f"{type(exc).__name__}: {exc}"), False
    telegram: Outcome | None = None
    if feed_only:
        telegram = Outcome("muted", "quiet hours")
    elif not settings.get("telegram"):
        telegram = Outcome("off", "Telegram delivery is not switched on for the calendar")
    elif not telegram_allowed:
        telegram = Outcome("muted", "switched off in notification settings")
    else:
        try:
            telegram = await _DELIVERY.telegram(principal, message, intent, settings)
        except Exception as exc:  # noqa: BLE001 - we cannot know whether it left
            logger.warning("calendar: telegram delivery raised: %s", exc)
            telegram = Outcome("ambiguous", f"{type(exc).__name__}: {exc}")
    outcomes = {"feed": feed.to_dict(), "telegram": telegram.to_dict()}
    fields: dict[str, Any] = {
        "outcomes": outcomes, "state": _overall(feed, telegram), "attempts": int(intent.get("attempts") or 0) + 1,
        "title": message.title, "body": message.body, "feed_id": feed.ref or intent.get("feed_id") or "",
    }
    if telegram.state == "accepted":
        fields.update(tg_chat_id=telegram.chat_id, tg_message_id=telegram.message_id)
    if telegram.state == "failed":
        attempt = fields["attempts"]
        fields["next_retry_at"] = (
            timecalc.to_utc_iso(now + RETRY_BACKOFF[attempt - 1]) if attempt <= len(RETRY_BACKOFF) else None
        )
    store.update_intent(intent["id"], fields)
    return {**intent, **fields}


async def _coach_line(principal: str, due: planning.Due, message: compose.Message, settings: dict[str, Any], lang: str, now: datetime) -> bool:
    """Let the agent refine an optional coaching message. Returns False to stay silent.

    Only in a coach mode, only when a model is configured, and only for a message that is
    actually about to be sent — never per minute, never per future entry. Any failure
    leaves the deterministic message untouched.
    """
    if settings.get("mode") not in ("coach", "coach_research") or due.kind not in ("checkin", "briefing"):
        return True
    try:
        from navig.agent.proactive import agenda_coach  # noqa: PLC0415
    except ImportError:
        return True
    store = get_store()
    day = now.astimezone(timecalc.zone(settings["timezone_effective"])).date().isoformat()
    used = int(store.kv_get(principal, f"model:{day}", "0") or 0)
    if used >= agenda_coach.MAX_CALLS_PER_DAY or not agenda_coach.available():
        return True
    entries = message.items or ([message.focus] if message.focus else [])
    if not entries:
        return True
    refs = {f"e{i + 1}": entry for i, entry in enumerate(entries)}
    context = {
        "kind": due.kind, "language": lang, "reason": due.reason,
        "entries": [
            {
                "ref": ref, "title": coaching.redact(e["title"]), "description": coaching.redact(e.get("description") or "")[:1500],
                "status": e["status"], "postponed": e.get("postponed", 0), "progress": coaching.redact(e.get("progress") or ""),
                "blocker": coaching.redact(e.get("blocker") or ""), "next_step": coaching.redact(e.get("next_step") or ""),
            }
            for ref, e in refs.items()
        ],
        "notes": [n["text"] for n in store.list_notes(principal, 8)] if "notes" in (settings.get("sources") or []) else [],
    }
    store.kv_set(principal, f"model:{day}", str(used + 1))
    try:
        decision = await agenda_coach.decide(context)
    except Exception:  # noqa: BLE001 - the agent layer must never cost the user their message
        logger.debug("calendar: coach decision failed", exc_info=True)
        return True
    if decision is None:
        return True
    if decision.action == "silent" and due.optional:
        message.reason = f"{message.reason} Held back: {decision.rationale}".strip()
        return False
    from navig_calendar.i18n import t  # noqa: PLC0415

    if decision.action == "suggest_step" and decision.next_step:
        if due.kind == "checkin":
            message.lines = [t("check.body", lang, minutes=10, step=decision.next_step)]
        else:
            # Replace the deterministic first move with the agent's, or add it when there was none.
            old = t("brief.first_move", lang, step=coaching.first_step(entries[0]))
            new = t("brief.first_move", lang, step=decision.next_step)
            message.lines = [new if line == old else line for line in message.lines]
            if new not in message.lines:
                message.lines.append(new)
    elif decision.action == "ask" and decision.question:
        message.offer = decision.question
    if decision.rationale:
        message.reason = f"{message.reason} Agent: {decision.rationale}".strip()
    message.evidence = [*message.evidence, {"type": "agent", "action": decision.action, "refs": list(decision.occurrence_refs)}]
    return True


async def _prepare_ahead(principal: str, settings: dict[str, Any], local_day: date, now: datetime) -> None:
    """Look 24–72 hours ahead and leave something useful on entries that need preparation.

    Private, unattended and read-only: it writes a note against the occurrence and tells
    nobody. At most ``PREP_PER_DAY`` entries a day, once per entry.
    """
    if settings.get("mode") not in ("coach", "coach_research"):
        return
    store = get_store()
    done_key = f"prep:{local_day.isoformat()}"
    done = int(store.kv_get(principal, done_key, "0") or 0)
    if done >= PREP_PER_DAY:
        return
    # Looked at once an hour, not once a minute: what is 24-72 hours away does not change
    # that fast, and this is the only part of a tick that reads three days of entries.
    hour_key = f"{local_day.isoformat()}T{now.astimezone(timecalc.zone(settings['timezone_effective'])).hour:02d}"
    if _PREP_SEEN.get(principal) == hour_key:
        return
    _PREP_SEEN[principal] = hour_key
    ahead = agenda.occurrences(
        principal, local_day + timedelta(days=PREP_AHEAD_DAYS[0]), local_day + timedelta(days=PREP_AHEAD_DAYS[1]),
        include_planner=False,
    )
    for item in ahead:
        if done >= PREP_PER_DAY:
            break
        if not item.get("actionable") or item["status"] not in planning.OPEN or item.get("prepared"):
            continue
        if not planning.coachable(item, settings, local_day):
            continue
        prepared = coaching.checklist(item)
        if prepared is None or prepared["content"].count("\n") < 1:
            continue  # one line is not preparation — it is the title again
        try:
            from navig.agent.proactive import agenda_coach  # noqa: PLC0415

            richer = await agenda_coach.prepare(
                {
                    "title": coaching.redact(item["title"]),
                    "description": coaching.redact(item.get("description") or "")[:2000],
                    "language": language_for(settings), "date": item["date"],
                    "private": bool(item.get("private")),
                    "research": settings.get("mode") == "coach_research" and "web" in (settings.get("sources") or []),
                }
            )
            if richer:
                prepared = {**prepared, **richer}
        except Exception:  # noqa: BLE001 - no agent layer, no provider, or it failed: the checklist stands
            logger.debug("calendar: agent preparation unavailable", exc_info=True)
        store.add_prepared(principal, item["key"], prepared)
        store.add_history(principal, item["key"], "coach", "prepared", {"kind": prepared.get("kind"), "origin": prepared.get("origin")})
        done += 1
    store.kv_set(principal, done_key, str(done))


def _gather(principal: str, settings: dict[str, Any], now: datetime, last_tick: datetime | None) -> dict[str, Any]:
    """Read the state a decision needs and decide. Reads only — nothing is claimed or sent,
    which is what lets the same function answer "what would happen at 09:00 tomorrow?"."""
    store = get_store()
    tz = timecalc.zone(settings["timezone_effective"])
    day = now.astimezone(tz).date()
    today = agenda.occurrences(principal, day, day)
    horizon = now + UPCOMING
    upcoming: list[dict[str, Any]] = []
    if store.has_timed_events(principal):
        since = now - planning.START_GRACE  # an entry that has just begun can still be announced
        upcoming = [
            i for i in agenda.occurrences(principal, since.astimezone(tz).date(), (horizon.astimezone(tz)).date(), include_planner=False)
            if not i["all_day"] and i.get("start_utc") and since < (timecalc.from_utc_iso(i["start_utc"]) or since) <= horizon
        ]
    snoozed: list[dict[str, Any]] = []
    for row in store.commitments_with_snooze(principal, timecalc.to_utc_iso(now)):
        try:
            snoozed.append(agenda.occurrence(principal, row["occ_key"], detail=False))
        except agenda.CalendarError:
            continue  # the entry is gone; its snooze goes with it
    missed: list[dict[str, Any]] = []
    if last_tick is not None and now - last_tick >= planning.DOWNTIME:
        first_missed = max(last_tick.astimezone(tz).date(), day - timedelta(days=planning.CATCHUP_DAYS))
        if first_missed < day:
            missed = [
                i for i in agenda.occurrences(principal, first_missed, day - timedelta(days=1), include_planner=False)
                if i.get("actionable") and i["status"] in planning.OPEN and planning.coachable(i, settings, day)
            ]
    week: list[dict[str, Any]] = []
    if (
        settings.get("mode") in ("coach", "coach_research") and settings.get("weekly_enabled")
        and day.weekday() == int(settings.get("weekly_day", 6))
    ):
        week = agenda.occurrences(principal, day - timedelta(days=6), day, include_planner=False)
    dues = planning.plan(
        settings, now, today,
        claimed_today=store.intents_on(principal, day.isoformat()),
        upcoming_timed=upcoming, snoozed=snoozed, last_tick=last_tick, missed=missed,
        unanswered_optional=lambda: _unanswered_optional(principal), week=week,
    )
    return {"today": today, "upcoming": upcoming, "snoozed": snoozed, "missed": missed, "week": week, "dues": dues}


def dry_run(principal: str, at: datetime | None = None) -> list[dict[str, Any]]:
    """What would be sent at *at* — composed in full, with nothing claimed and nothing sent."""
    now = at or _now()
    store = get_store()
    settings = agenda.get_prefs(principal)
    tz = timecalc.zone(settings["timezone_effective"])
    last_tick = timecalc.from_utc_iso(store.kv_get(principal, "last_tick")) if at is None else None
    gathered = _gather(principal, settings, now, last_tick)
    lang = language_for(settings)
    items: dict[str, dict[str, Any]] = {}
    for name in ("week", "today", "upcoming", "snoozed", "missed"):
        items.update({i["key"]: i for i in gathered[name]})
    out = []
    for due in gathered["dues"]:
        missed = [items[k] for k in due.extra.get("missed", []) if k in items]
        message = compose.build(due, items, lang, missed=missed, now_local=now.astimezone(tz))
        if message is None:
            continue
        out.append(
            {
                "kind": due.kind, "at": timecalc.to_utc_iso(due.due_at),
                "at_local": due.due_at.astimezone(tz).isoformat(), "title": message.title,
                "body": message.body, "reason": message.reason, "optional": due.optional,
                "telegram": bool(settings.get("telegram")) and not due.feed_only,
            }
        )
    return out


def next_delivery(principal: str, now: datetime | None = None, days: int = 8) -> dict[str, Any] | None:
    """The next message this configuration would produce, by asking the planner about each
    of the coming days' set times. ``None`` when nothing is scheduled in that window."""
    now = now or _now()
    settings = agenda.get_prefs(principal)
    if settings.get("mode") == "off" or settings.get("stopped"):
        return None
    tz = timecalc.zone(settings["timezone_effective"])
    local = now.astimezone(tz)
    clocks = sorted({settings["briefing_time"], settings["checkin_time"], settings["review_time"], settings["quiet_end"]})
    for offset in range(days):
        day = local.date() + timedelta(days=offset)
        for clock in clocks:
            moment = timecalc.to_instant(datetime.combine(day, timecalc.parse_clock(clock, "09:00")), tz) + timedelta(minutes=1)
            if moment <= now:
                continue
            found = dry_run(principal, moment)
            if found:
                return found[0]
    return None


def _calendar_ids(principal: str, occ_keys: list[str]) -> tuple[str, ...]:
    """The calendars behind a message's entries (Planner and removed entries have none)."""
    store = get_store()
    events = (store.get_event(principal, agenda.split_key(k)[0]) for k in occ_keys)
    return tuple(sorted({e["calendar_id"] for e in events if e}))


async def tick_principal(principal: str, now: datetime | None = None) -> list[dict[str, Any]]:
    """Decide and deliver for one person. Returns the intents this tick touched."""
    now = now or _now()
    store = get_store()
    settings = agenda.get_prefs(principal)
    tz = timecalc.zone(settings["timezone_effective"])
    local = now.astimezone(tz)
    day = local.date()
    touched: list[dict[str, Any]] = []
    last_raw = store.kv_get(principal, "last_tick")
    last_tick = timecalc.from_utc_iso(last_raw)
    store.kv_set(principal, "last_tick", timecalc.to_utc_iso(now))
    if settings.get("mode") == "off" or settings.get("stopped") or not store.list_calendars(principal):
        return touched

    # A claim with no outcome is a send that was interrupted (a restart, a crash). We cannot
    # know whether Telegram took it, so it is NOT sent again; the Feed row is re-recorded
    # under the same key, which is idempotent, so the message is at least on record.
    for stale in store.intents_in_state(principal, ("claimed",)):
        created = timecalc.from_utc_iso(stale["created_at"])
        if created is None or now - created < STALE_CLAIM:
            continue
        message = compose.Message(stale["kind"], stale["title"] or stale["kind"], [stale["body"]] if stale["body"] else [], reason=stale["reason"])
        feed = Outcome("failed", "interrupted before delivery")
        if stale["title"]:
            try:
                feed, _ = await _DELIVERY.feed(principal, _TYPE_OF.get(stale["kind"], TYPE_BRIEFING), message, stale)
            except Exception as exc:  # noqa: BLE001
                feed = Outcome("failed", str(exc))
        store.update_intent(
            stale["id"],
            {
                "state": "ambiguous", "feed_id": feed.ref,
                "outcomes": {"feed": feed.to_dict(), "telegram": {"state": "ambiguous", "detail": "interrupted before the outcome was recorded"}},
            },
        )
        touched.append({**stale, "state": "ambiguous"})

    gathered = _gather(principal, settings, now, last_tick)
    today, upcoming, snoozed, missed, dues = (
        gathered["today"], gathered["upcoming"], gathered["snoozed"], gathered["missed"], gathered["dues"]
    )
    by_key = {i["key"]: i for i in today}
    week_items = {i["key"]: i for i in gathered["week"]}
    lang = language_for(settings)
    for due in dues:
        items = {
            **week_items, **by_key, **{i["key"]: i for i in upcoming},
            **{i["key"]: i for i in snoozed}, **{i["key"]: i for i in missed},
        }
        prepared = {
            k: (store.prepared_for(principal, k)[0]["title"] or items[k]["title"])
            for k in due.occ_keys if k in items and items[k].get("prepared")
        }
        due_missed = [items[k] for k in due.extra.get("missed", []) if k in items]
        message = compose.build(due, items, lang, prepared=prepared, missed=due_missed, now_local=local)
        if message is None:
            continue
        intent = store.claim_intent(
            principal,
            {
                "kind": due.kind, "logical_key": due.logical_key, "local_date": due.local_date,
                "due_at": timecalc.to_utc_iso(due.due_at), "occ_keys": list(due.occ_keys),
                "reason": message.reason, "evidence": message.evidence, "optional": due.optional,
            },
        )
        if intent is None:
            continue  # another worker — or an earlier run of this one — already owns it
        speak = await _coach_line(principal, due, message, settings, lang, now)
        if not speak:
            store.update_intent(intent["id"], {"state": "skipped", "reason": message.reason})
            touched.append({**intent, "state": "skipped"})
            continue
        store.update_intent(intent["id"], {"title": message.title, "body": message.body, "reason": message.reason, "evidence": message.evidence})
        sent = await _send(
            principal, {**intent, "title": message.title}, message, settings, feed_only=due.feed_only, now=now
        )
        if due.kind == "snooze":
            for key in due.occ_keys:
                store.write_commitment(principal, key, agenda.split_key(key)[0], {"snooze_until": None}, surface="system", action="snooze_fired")
        touched.append(sent)

    # Bounded retries: only a message Telegram explicitly refused, only to Telegram, and
    # only while it is still the day it was meant for.
    for failed in store.intents_in_state(principal, ("failed",)):
        retry_at = timecalc.from_utc_iso(failed.get("next_retry_at"))
        if failed["local_date"] != day.isoformat() or failed["attempts"] > len(RETRY_BACKOFF):
            store.update_intent(failed["id"], {"state": "recorded" if failed["feed_id"] else "expired", "next_retry_at": None})
            continue
        if retry_at is None or retry_at > now or not settings.get("telegram"):
            continue
        # The world may have changed since the refusal. A held retry is not an attempt.
        if planning.delivery_held(settings, now, _calendar_ids(principal, failed["occ_keys"])):
            continue
        message = compose.Message(failed["kind"], failed["title"], [failed["body"]] if failed["body"] else [], reason=failed["reason"])
        message.items = [by_key[k] for k in failed["occ_keys"] if k in by_key and by_key[k]["status"] in planning.OPEN][: compose.HIGHLIGHTS]
        try:
            outcome = await _DELIVERY.telegram(principal, message, failed, settings)
        except Exception as exc:  # noqa: BLE001
            outcome = Outcome("ambiguous", str(exc))
        attempts = failed["attempts"] + 1
        fields: dict[str, Any] = {
            "attempts": attempts, "state": outcome.state if outcome.state in ("accepted", "ambiguous", "failed") else "recorded",
            "outcomes": {**failed["outcomes"], "telegram": outcome.to_dict()},
            "next_retry_at": timecalc.to_utc_iso(now + RETRY_BACKOFF[attempts - 1])
            if outcome.state == "failed" and attempts <= len(RETRY_BACKOFF) else None,
        }
        if outcome.state == "accepted":
            fields.update(tg_chat_id=outcome.chat_id, tg_message_id=outcome.message_id)
        store.update_intent(failed["id"], fields)
        touched.append({**failed, **fields})

    try:
        await _prepare_ahead(principal, settings, day, now)
    except Exception:  # noqa: BLE001 - preparation is a bonus; it never blocks a delivery
        logger.debug("calendar: look-ahead preparation failed", exc_info=True)
    if local.minute == 0:
        store.purge_handles(timecalc.to_utc_iso(now))
    return touched


async def tick(now: datetime | None = None) -> list[dict[str, Any]]:
    """One pass over everyone who has a calendar. Never raises."""
    touched: list[dict[str, Any]] = []
    try:
        for principal in get_store().principals():
            touched += await tick_principal(principal, now)
        _LAST.update(at=timecalc.to_utc_iso(now or _now()), error=None, sent=_LAST["sent"] + len(touched))
    except Exception as exc:  # noqa: BLE001 - the engine's loop must survive a calendar bug
        logger.exception("calendar watcher tick failed")
        _LAST.update(at=timecalc.to_utc_iso(now or _now()), error=f"{type(exc).__name__}: {exc}")
    return touched


def status() -> dict[str, Any]:
    """When the watcher last ran in THIS process, and whether that run failed."""
    return dict(_LAST)


def mark_answered(principal: str, intent_id: str) -> None:
    """The user reacted to a message — it no longer counts toward the silence streak."""
    from navig_sdk.store import utcnow  # noqa: PLC0415

    get_store().update_intent(intent_id, {"answered_at": utcnow()})
