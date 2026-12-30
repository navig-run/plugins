"""Vacation mode: the campaign keeps working while nobody is watching it.

The operator is away from the keyboard for hours at a time, and the testers keep
writing. Vacation mode is what stops that from being a black hole: every inbound
message is stored, classified into one of fifteen intents, and answered by a
draft that waits for an approval — never by an automatic reply. Two exceptions
exist because doing nothing is unsafe:

* an explicit opt-out (or "you have the wrong person") records a suppression
  immediately, because respect is not something to be approved;
* nothing else is ever sent without the owner.

Everything here is built to survive a restart and an offline machine: intake
writes before it classifies, the state machine only advances through named
states, and ``recover`` turns a half-finished send into a visible question
instead of a silent double-send. Quiet hours are a configuration, not a sleep.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from .store import DistributionStore, get_store

# ── vocabulary ──────────────────────────────────────────────────────────────

#: Fifteen intents, and no attempt to hide the ones we cannot answer. A message
#: that matches nothing is ``other``, which is a real answer: it means a human
#: has to read it, and the digest will say so.
INTENTS = (
    "wants_to_join",
    "already_joined",
    "installed",
    "cannot_access_link",
    "invitation_problem",
    "login_problem",
    "crash_or_bug",
    "wants_ios",
    "wants_android",
    "general_question",
    "feedback_submitted",
    "not_interested",
    "opt_out",
    "spam",
    "needs_owner",
)

#: Rows written before the taxonomy settled keep their meaning when they are read.
LEGACY_INTENTS = {
    "asks_link": "wants_to_join",
    "asks_how_to_install": "wants_to_join",
    "asks_requirements": "general_question",
    "asks_payment": "general_question",
    "asks_status": "general_question",
    "sends_link": "general_question",
    "reports_bug": "crash_or_bug",
    "reports_success": "feedback_submitted",
    "already_tester": "already_joined",
    "interested": "wants_to_join",
    "language_barrier": "needs_owner",
    "wrong_person": "opt_out",
    "other": "needs_owner",
}

#: The one intent that closes the door by itself: doing nothing with "stop" is unsafe,
#: and a suppression needs nobody's approval. Everything else drafts for the owner.
AUTO_ACTIONS = ("opt_out",)

#: Short, human, and honest: no promises about dates, no invented links, and a plain
#: invitation to correct us. A draft is a proposal to the owner, not a finished reply.
DRAFT_TEMPLATES = {
    "wants_to_join": "Great — the group is here: https://groups.google.com/g/gaze-testers . Join with the Gmail you want counted, then open the testing link and tap Become a tester. Ping me when you are in.",
    "already_joined": "Then we are set — thank you. If you switched Google accounts since, tell me and I will re-check.",
    "installed": "Good to hear. Keep it installed for a couple of weeks if you can — the testing clock only counts while you stay opted in.",
    "cannot_access_link": "Sorry about that. Try the group first (https://groups.google.com/g/gaze-testers), then the testing link again; if it still refuses, tell me which message you see and I will fix it.",
    "invitation_problem": "The invitation goes to the Gmail you joined the group with. Tell me that address and I will check whether it is on the tester list.",
    "login_problem": "Which screen does the login stop on, and do you sign in with Google or an email? A screenshot of the exact error helps and I will look.",
    "crash_or_bug": "Thank you for reporting it. Which phone and Android version, and what were you doing when it broke? A screenshot helps and I will fix it.",
    "wants_ios": "The iOS build is on TestFlight, and it needs an invitation before it installs. Send me the Apple ID you use there and I will add you when the next build is out.",
    "wants_android": "You need an Android phone with Android 8 or newer, a Google account in the group, and Play Store installed. Join here first: https://groups.google.com/g/gaze-testers",
    "general_question": "Thanks for asking — tell me a little more and I will answer properly.",
    "feedback_submitted": "Feedback received, thank you — it is read even when it does not get a reply.",
    "not_interested": "Understood, thanks for answering. I will not write about this again.",
    "spam": "Thanks, but I am not buying installs or users; I test apps myself and ask the same of testers.",
}

#: Keyword rules, most safety-critical first. Each rule is (intent, patterns,
#: confidence, rule name). Patterns are plain substrings unless prefixed ``re:``.
RULES: tuple[tuple[str, tuple[str, ...], float, str], ...] = (
    ("opt_out", (
        "stop messaging", "stop writing", "do not message", "don't message",
        "dont message", "unsubscribe", "leave me alone", "remove me",
        "wrong number", "wrong person", "i don't know you", "i dont know you",
        "не пиши", "отстань", "отпиши", "ты кто", "не туда",
        r"re:^\s*stop[.!\s]*$",
    ), 0.95, "opt-out or mistaken identity"),
    ("not_interested", (
        "not interested", "no thanks", "no thank you", "not for me",
        "не интересно", "не надо",
    ), 0.9, "decline wording"),
    ("spam", (
        "paid service", "real users", "buy installs", "buy users", "cheap installs",
        "promote your app", "we provide users", "we can provide", "install service",
        "review service", "boost your app", "продвижение", "накрутка",
    ), 0.9, "sells installs or reviews"),
    ("already_joined", (
        "already a tester", "already opted", "i'm already in", "im already in",
        "already joined", "already installed", "я уже",
    ), 0.85, "claims existing enrolment"),
    ("installed", (
        "i installed", "installed it", "have installed", "already using",
        "установил", "установлена",
    ), 0.8, "reports an install"),
    ("cannot_access_link", (
        "link doesn't work", "link does not work", "link not working", "invalid link",
        "can't open the link", "cant open the link", "page not found", "link expired",
        "ссылка не работает",
    ), 0.9, "the link refuses them"),
    ("invitation_problem", (
        "no invitation", "didn't get the invite", "didnt get the invite",
        "invite didn't arrive", "not invited", "no invite", "приглашение не пришло",
    ), 0.85, "invitation never arrived"),
    ("login_problem", (
        "can't log in", "cant log in", "cannot log in", "login fails", "login error",
        "can't sign in", "cant sign in", "не могу войти",
    ), 0.85, "cannot sign in"),
    ("crash_or_bug", (
        "crash", "crashes", "doesn't work", "does not work", "not working",
        "bug", "error", "freeze", "black screen", "не работает", "вылетает",
    ), 0.85, "reports a defect"),
    ("wants_ios", (
        "ios", "iphone", "testflight", "app store", "apple id",
    ), 0.8, "asks for the Apple build"),
    ("wants_android", (
        "android", "play store", "apk", "android version",
    ), 0.8, "asks for the Android build"),
    ("feedback_submitted", (
        "left feedback", "submitted feedback", "sent feedback", "feedback sent",
        "left a review", "оставил отзыв",
    ), 0.85, "says feedback was submitted"),
    ("wants_to_join", (
        "i'm in", "im in", "count me", "sign me up", "i want to join", "want to join",
        "interested", "yes please", "send me the link", "send link", "where do i join",
        "how do i join", "how do i install", "how to install", "give me the link",
        "ok let's do it", "ok lets do it", "давай", "согласен", "как установить",
    ), 0.8, "wants to take part"),
    ("general_question", (
        "requirements", "what do i need", "when production", "any update",
        "what's the status", "whats the status", "any news", "how much",
        "do you pay", "will you pay", "payment", "какие требования", "сколько платишь",
    ), 0.7, "a question without a stated intent"),
)

_SAFE_ID = re.compile(r"^[A-Za-z0-9_.:@+-]{1,64}$")
_DEFAULT_CONFIG = {
    "enabled": False,
    "quiet_hours": {"start": "23:00", "end": "08:00", "timezone": "Europe/Paris"},
    "daily_cap": 20,
    "digest_at": "09:00",
}

# ── small helpers ───────────────────────────────────────────────────────────


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _day_window(day: str | None, cfg: dict[str, Any] | None = None) -> tuple[str, str, str]:
    """The owner's calendar day as ``(YYYY-MM-DD, utc_start, utc_end)``.

    Rows are stamped in UTC (``_now``); "today" is the owner's day in the configured zone.
    Matching a UTC stamp against a local date string miscounted every night between local
    midnight and the UTC rollover, so the day is turned into a UTC range instead.
    """
    quiet = (cfg or _DEFAULT_CONFIG).get("quiet_hours") or {}
    try:
        zone = ZoneInfo(quiet.get("timezone") or "Europe/Paris")
    except (ValueError, KeyError):
        zone = ZoneInfo("Europe/Paris")
    if day:
        local_day = date.fromisoformat(day)
    else:
        local_day = datetime.now(timezone.utc).astimezone(zone).date()
    start = datetime.combine(local_day, datetime.min.time(), tzinfo=zone)
    end = datetime.combine(local_day + timedelta(days=1), datetime.min.time(), tzinfo=zone)

    def _utc(moment: datetime) -> str:
        return moment.astimezone(timezone.utc).replace(microsecond=0).isoformat()

    return local_day.isoformat(), _utc(start), _utc(end)


def _new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(8)}"


def _parse_time(value: str) -> tuple[int, int]:
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", (value or "").strip())
    if not match:
        raise ValueError(f"expected HH:MM, got {value!r}")
    hour, minute = int(match.group(1)), int(match.group(2))
    if not (0 <= hour < 24 and 0 <= minute < 60):
        raise ValueError(f"not a clock time: {value!r}")
    return hour, minute


def _clean_text(text: str) -> str:
    return " ".join((text or "").split()).strip()


def _normalise_intent(intent: str | None) -> str:
    """Accept today's vocabulary and the names rows were written with before it."""
    value = (intent or "").strip().lower()
    value = LEGACY_INTENTS.get(value, value)
    if value not in INTENTS:
        raise ValueError(f"unknown intent {intent!r}; expected one of {', '.join(INTENTS)}")
    return value


# ── classification ──────────────────────────────────────────────────────────


def classify(text: str) -> dict[str, Any]:
    """Which of the fifteen intents a message is, with the rule that decided it.

    A rule only wins when it is unambiguous; two intents claiming the same
    message is a reason to hand it to a human, so the later, weaker rule loses.
    """
    body = (text or "").strip()
    lowered = body.lower()
    if not lowered:
        return {"intent": "needs_owner", "confidence": 0.0, "matched_by": "empty message"}
    hits: list[tuple[str, float, str]] = []
    for intent, patterns, confidence, name in RULES:
        found = [
            p for p in patterns
            if (re.search(p[3:], lowered) if p.startswith('re:') else p in lowered)
        ]
        if found:
            hits.append((intent, confidence, f"{name}: {found[0]!r}"))
    if len({hit[0] for hit in hits}) > 1:
        # Two different intents in one message: no silent guess about which wins.
        strong = [hit for hit in hits if hit[1] >= 0.9]
        if len({hit[0] for hit in strong}) > 1:
            return {"intent": "needs_owner", "confidence": 0.3,
                    "matched_by": "conflicting rules: " + ", ".join(f"{h[0]}" for h in strong)}
        if strong:
            intent, confidence, name = strong[0]
            return {"intent": intent, "confidence": confidence,
                    "matched_by": f"{name} (out of {len(hits)} intents)"}
    if hits:
        intent, confidence, name = hits[0]
        return {"intent": intent, "confidence": confidence, "matched_by": name}
    if re.search(r"[\u0400-\u04FF\u0600-\u06FF\u4e00-\u9fff]", body):
        return {"intent": "needs_owner", "confidence": 0.4,
                "matched_by": "non-Latin script, no matching rule"}
    return {"intent": "needs_owner", "confidence": 0.0, "matched_by": "no rule matched"}


# ── configuration ───────────────────────────────────────────────────────────


def config(*, store: DistributionStore | None = None) -> dict[str, Any]:
    store = store or get_store()
    stored = store.get_setting("vacation.config", None) or {}
    merged = json.loads(json.dumps(_DEFAULT_CONFIG))
    merged.update({k: v for k, v in stored.items() if k in _DEFAULT_CONFIG})
    return merged


def save_config(*, enabled: bool | None = None, quiet_start: str | None = None,
                quiet_end: str | None = None, timezone_name: str | None = None,
                daily_cap: int | None = None, digest_at: str | None = None,
                store: DistributionStore | None = None) -> dict[str, Any]:
    store = store or get_store()
    current = config(store=store)
    quiet = dict(current.get("quiet_hours") or {})
    if quiet_start is not None:
        _parse_time(quiet_start)
        quiet["start"] = quiet_start.strip()
    if quiet_end is not None:
        _parse_time(quiet_end)
        quiet["end"] = quiet_end.strip()
    if timezone_name is not None:
        ZoneInfo(timezone_name)  # fail loudly on a typo, not at 3am
        quiet["timezone"] = timezone_name
    if digest_at is not None:
        _parse_time(digest_at)
        current["digest_at"] = digest_at.strip()
    if enabled is not None:
        current["enabled"] = bool(enabled)
    if daily_cap is not None:
        if int(daily_cap) < 1:
            raise ValueError("daily_cap must be at least 1")
        current["daily_cap"] = int(daily_cap)
    current["quiet_hours"] = quiet
    store.set_setting("vacation.config", current)
    return current


def is_quiet(now: datetime, cfg: dict[str, Any] | None = None) -> bool:
    """Whether ``now`` falls inside the configured quiet hours (wrapping midnight)."""
    cfg = cfg or _DEFAULT_CONFIG
    quiet = cfg.get("quiet_hours") or {}
    try:
        start = _parse_time(quiet.get("start", "23:00"))
        end = _parse_time(quiet.get("end", "08:00"))
        zone = ZoneInfo(quiet.get("timezone") or "Europe/Paris")
    except (ValueError, KeyError):
        return False
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    local = now.astimezone(zone)
    minutes = local.hour * 60 + local.minute
    start_m, end_m = start[0] * 60 + start[1], end[0] * 60 + end[1]
    if start_m == end_m:
        return False
    if start_m < end_m:
        return start_m <= minutes < end_m
    return minutes >= start_m or minutes < end_m


def quiet_now(*, now: datetime | None = None,
              store: DistributionStore | None = None) -> bool:
    return is_quiet(now or datetime.now(timezone.utc), config(store=store))


# ── intake ──────────────────────────────────────────────────────────────────


#: The same replies for the people who write in Russian. Kept beside the English ones so a
#: missing translation is visible in review instead of silently falling back mid-thread.
DRAFT_TEMPLATES_RU = {
    "wants_to_join": "Отлично — группа здесь: https://groups.google.com/g/gaze-testers . Зайдите с тем Gmail, который должен считаться, потом откройте ссылку на тест и нажмите «Стать тестировщиком». Напишите, когда зайдёте.",
    "already_joined": "Тогда всё в порядке, спасибо. Если с тех пор сменили Google-аккаунт — скажите, я перепроверю.",
    "installed": "Хорошо, спасибо. Если можете — оставьте установленным на пару недель: срок теста идёт, только пока вы в нём.",
    "cannot_access_link": "Извините за неудобство. Сначала группа (https://groups.google.com/g/gaze-testers), потом ещё раз ссылка на тест; если снова не пускает — напишите, что именно видите, и я поправлю.",
    "invitation_problem": "Приглашение приходит на тот Gmail, с которым вы вошли в группу. Напишите этот адрес, и я проверю, есть ли он в списке тестировщиков.",
    "login_problem": "На каком экране останавливается вход и вы входите через Google или по почте? Скриншот ошибки поможет, и я посмотрю.",
    "crash_or_bug": "Спасибо, что сообщили. Какой телефон и версия Android, и что вы делали, когда сломалось? Скриншот поможет — я исправлю.",
    "wants_ios": "Сборка для iOS в TestFlight, и без приглашения она не установится. Пришлите Apple ID, который там используете, и я добавлю вас к следующей сборке.",
    "wants_android": "Нужен телефон на Android 8 или новее, Google-аккаунт в группе и Play Маркет. Сначала зайдите в группу: https://groups.google.com/g/gaze-testers",
    "general_question": "Спасибо за вопрос — напишите чуть подробнее, и я отвечу по существу.",
    "feedback_submitted": "Отзыв получен, спасибо — его читают, даже если не отвечают.",
    "not_interested": "Понял, спасибо за ответ. Больше про это писать не буду.",
    "spam": "Спасибо, но я не покупаю установки и пользователей; я тестирую приложения сам и прошу того же от тестировщиков.",
}

#: Which templates to use for which language. Empty/unknown falls back to English.
DRAFT_TEMPLATES_BY_LANGUAGE = {"ru": DRAFT_TEMPLATES_RU}


def _detect_language(text: str) -> str:
    """A crude, honest script test: Cyrillic means Russian until told otherwise."""
    if re.search(r"[\u0400-\u04FF]", text or ""):
        return "ru"
    return ""


def _draft_for(intent: str, sender: str, language: str = "") -> str:
    templates = DRAFT_TEMPLATES_BY_LANGUAGE.get((language or "").strip().lower(), DRAFT_TEMPLATES)
    template = templates.get(intent)
    if not template:
        return ""
    name = (sender or "").strip().split(" ")[0]
    return f"{name}, {template}" if name else template



    template = DRAFT_TEMPLATES.get(intent)
    if not template:
        return ""
    name = (sender or "").strip().split(" ")[0]
    return f"{name}, {template}" if name else template


def intake(text: str, *, platform: str = "telegram", account: str = "",
           chat_id: str = "", sender: str = "", identity: str = "",
           received_at: str | None = None, store: DistributionStore | None = None,
           intent: str | None = None, external_id: str = "",
           language: str = "") -> dict[str, Any]:
    """Store one inbound message and decide what may happen to it.

    The row is written before anything else, so a crash leaves a message that a
    human can see rather than one that never existed. Opt-outs suppress the
    person immediately; every other message gets a draft in state ``drafted``
    that only an approval can turn into a send.
    """
    store = store or get_store()
    body = _clean_text(text)
    if not body:
        raise ValueError("cannot intake an empty message")
    if chat_id and not _SAFE_ID.match(chat_id):
        raise ValueError(f"refusing a chat id that is not an id: {chat_id!r}")
    verdict = classify(body) if intent is None else {
        "intent": _normalise_intent(intent), "confidence": 1.0, "matched_by": "stated by operator",
    }
    picked = verdict["intent"]
    state = "new"
    note = ""
    if picked in AUTO_ACTIONS:
        state = "suppressed"
        note = ("suppression recorded from an opt-out" if picked == "opt_out"
                else "suppression recorded: the sender says this is not them")
    spoken = (language or _detect_language(body)).strip().lower()
    if not spoken and identity:
        # The directory may already know what this person writes in.
        known = store._read_one("SELECT language FROM testers WHERE telegram_id = ?", (identity,))
        spoken = str((known["language"] if known else "") or "").strip().lower()
    draft = "" if picked in AUTO_ACTIONS else _draft_for(picked, sender, spoken)
    state = "drafted" if draft else state
    if picked == "needs_owner":
        # Nothing canned fits: the honest state is "a person has to read this".
        draft = ""
        state = "needs_owner"
        note = "no rule fitted: a person has to read it"
    message_id = (_message_key(platform, account, chat_id, external_id) if external_id
                  else _new_id("msg"))
    row = {
        "id": message_id,
        "platform": platform,
        "account": account,
        "chat_id": chat_id,
        "sender": sender,
        "identity": identity,
        "text": body,
        "intent": picked,
        "confidence": float(verdict["confidence"]),
        "matched_by": verdict["matched_by"],
        "received_at": (received_at or _now()),
        "state": state,
        "draft_text": draft,
        "note": note,
        "created_at": _now(),
    }
    store.upsert("intake_messages", {"id": message_id},
                 {k: v for k, v in row.items() if k != "id"})
    if picked in AUTO_ACTIONS and identity:
        from . import testers  # local import: testers imports the store, not us

        try:
            # The intake knows the platform handle; suppression is recorded against
            # the directory identity when one exists, and skipped when it does not —
            # losing the message would be the only unforgivable outcome.
            found = testers.find_tester(identity, store=store)
            if found:
                testers.suppress(found["id"], scope="all",
                                 reason=f"vacation intake: {picked}",
                                 source="vacation", store=store)
        except Exception:  # noqa: BLE001 — an unknown identity must not lose the message
            pass
    return row


DIGEST_KEY = "vacation.last_digest"


def last_digest(*, store: DistributionStore | None = None) -> dict[str, Any]:
    """The digest that was actually sent last, so an unchanged day stays quiet."""
    store = store or get_store()
    return dict(store.get_setting(DIGEST_KEY, {}) or {})


def remember_digest(fingerprint: str, *, day: str,
                    store: DistributionStore | None = None) -> None:
    store = store or get_store()
    store.set_setting(DIGEST_KEY, {"fingerprint": fingerprint, "day": day, "at": _now()})


def _rows(store: DistributionStore, state: str | None = None,
          intent: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
    clauses, params = [], []
    if state:
        clauses.append("state = ?")
        params.append(state)
    if intent:
        clauses.append("intent = ?")
        params.append(_normalise_intent(intent))
    sql = "SELECT * FROM intake_messages"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY received_at DESC LIMIT ?"
    params.append(int(limit))
    return [dict(row) for row in store._read_all(sql, tuple(params))]


def inbox(*, store: DistributionStore | None = None, limit: int = 50) -> list[dict[str, Any]]:
    """Messages nobody has acted on yet — the queue, oldest first."""
    store = store or get_store()
    rows = store._read_all(
        "SELECT * FROM intake_messages WHERE state IN ('new', 'drafted') "
        "ORDER BY received_at ASC LIMIT ?", (int(limit),))
    return [dict(row) for row in rows]


def pending_owner(*, store: DistributionStore | None = None,
                  limit: int = 50) -> list[dict[str, Any]]:
    """Messages a person has to read: no rule fitted, or a send was interrupted."""
    rows = _rows(store or get_store(), state="needs_owner", limit=limit)
    return list(reversed(rows))


def drafts(*, store: DistributionStore | None = None, limit: int = 50) -> list[dict[str, Any]]:
    return list(reversed(_rows(store or get_store(), state="drafted", limit=limit)))


def mark_sent(message_id: str, *, detail: str = "",
              store: DistributionStore | None = None) -> dict[str, Any]:
    """Close a message after a human approved and sent it.

    The caller proves the send; this only records it. A message that is not in
    ``drafted`` cannot be closed twice — a double-send has to be impossible.
    """
    store = store or get_store()
    row = store._read_one("SELECT * FROM intake_messages WHERE id = ?", (message_id,))
    if row is None:
        raise KeyError(f"no intake message {message_id!r}")
    if row["state"] != "drafted":
        raise ValueError(f"message {message_id!r} is {row['state']!r}, not 'drafted'")
    store._write("UPDATE intake_messages SET state = 'answered', answered_at = ?, note = ? "
                 "WHERE id = ?", (_now(), detail or row["note"], message_id))
    return {"id": message_id, "state": "answered"}


def edit(message_id: str, text: str, *, source: str = "operator",
         store: DistributionStore | None = None) -> dict[str, Any]:
    """Replace a draft's words. The new words need their own reading before sending.

    Nothing is sent here, and nothing carries over: the state returns to ``drafted``
    so the card shows the edited text and the owner presses Send on *that*, not on
    what they read a minute ago.
    """
    store = store or get_store()
    body = _clean_text(text)
    if not body:
        raise ValueError("an edited draft cannot be empty")
    row = store._read_one("SELECT * FROM intake_messages WHERE id = ?", (message_id,))
    if row is None:
        raise KeyError(f"no intake message {message_id!r}")
    if row["state"] in {"answered", "suppressed"}:
        raise ValueError(f"message is {row['state']}; it cannot be re-edited")
    store._write("UPDATE intake_messages SET draft_text = ?, state = 'drafted', note = ? "
                 "WHERE id = ?", (body, f"edited by {source}: needs a fresh read", message_id))
    return {"id": message_id, "draft_text": body, "state": "drafted"}


def hand_to_owner(message_id: str, *, reason: str,
                  store: DistributionStore | None = None) -> dict[str, Any]:
    store = store or get_store()
    row = store._read_one("SELECT * FROM intake_messages WHERE id = ?", (message_id,))
    if row is None:
        raise KeyError(f"no intake message {message_id!r}")
    store._write("UPDATE intake_messages SET state = 'needs_owner', note = ? WHERE id = ?",
                 (reason, message_id))
    return {"id": message_id, "state": "needs_owner"}


def recover(*, store: DistributionStore | None = None) -> dict[str, Any]:
    """After a restart: a message caught mid-send becomes a question, not a guess.

    Messages are only ever moved to ``sending`` by a worker that then confirms.
    On restart the confirmation is gone, so the honest state is ``needs_owner``
    with a note saying we cannot tell whether it went out.
    """
    store = store or get_store()
    stuck = store._read_one("SELECT COUNT(*) AS n FROM intake_messages WHERE state = 'sending'")
    count = int(stuck["n"] if stuck else 0)
    if count:
        store._write("UPDATE intake_messages SET state = 'needs_owner', "
                     "note = 'interrupted mid-send: delivery unknown' WHERE state = 'sending'")
    cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).replace(microsecond=0).isoformat()
    stale = store._read_one(
        "SELECT COUNT(*) AS n FROM intake_messages WHERE state = 'drafted' "
        "AND received_at < ?", (cutoff,))
    return {"recovered": count, "stale_drafts": int(stale["n"] if stale else 0)}


def usage(day: str | None = None, *, store: DistributionStore | None = None) -> dict[str, Any]:
    """How much of today's send allowance is left (the cap counts closed messages)."""
    store = store or get_store()
    cfg = config(store=store)
    stamp, lo, hi = _day_window(day, cfg)
    row = store._read_one(
        "SELECT COUNT(*) AS n FROM intake_messages WHERE answered_at >= ? AND answered_at < ?",
        (lo, hi))
    sent = int(row["n"] if row else 0)
    cap = int(cfg.get("daily_cap") or 20)
    return {"day": stamp, "sent": sent, "cap": cap, "remaining": max(0, cap - sent),
            "quiet": quiet_now(store=store)}


def digest(day: str | None = None, *, store: DistributionStore | None = None) -> dict[str, Any]:
    """What the owner needs to know at a glance, computed from stored rows only."""
    store = store or get_store()
    stamp, lo, hi = _day_window(day, config(store=store))
    rows = store._read_all(
        "SELECT intent, state, COUNT(*) AS n FROM intake_messages "
        "WHERE received_at >= ? AND received_at < ? GROUP BY intent, state", (lo, hi))
    pending = store._read_one(
        "SELECT COUNT(*) AS n FROM intake_messages WHERE state IN ('drafted', 'needs_owner')")
    by_intent: dict[str, int] = {}
    by_state: dict[str, int] = {}
    for row in rows:
        by_intent[row["intent"]] = by_intent.get(row["intent"], 0) + int(row["n"])
        by_state[row["state"]] = by_state.get(row["state"], 0) + int(row["n"])
    need_a_person = store._read_one(
        "SELECT COUNT(*) AS n FROM intake_messages WHERE state = 'needs_owner'")
    return {
        "day": stamp,
        "waiting": _waiting(store),
        "received": sum(by_intent.values()),
        "by_intent": dict(sorted(by_intent.items(), key=lambda kv: -kv[1])),
        "by_state": dict(sorted(by_state.items())),
        "pending_owner": int(pending["n"] if pending else 0),
        "need_a_person": int(need_a_person["n"] if need_a_person else 0),
        "floors": digest_floors(store=store),
        "usage": usage(stamp, store=store),
        "config": config(store=store),
    }


#: A reply or message waiting longer than this is called out in the digest.
AGEING = timedelta(days=2)


def _waiting(store: DistributionStore) -> dict[str, Any]:
    """What is waiting on the owner, whenever it arrived, and how long it has waited."""
    rows = store._read_all(
        "SELECT state, received_at FROM intake_messages WHERE state IN ('drafted', 'needs_owner')")
    cutoff = (datetime.now(timezone.utc) - AGEING).replace(microsecond=0).isoformat()
    stamps = [str(row["received_at"]) for row in rows]
    oldest = min(stamps, default="")
    zone = ZoneInfo((config(store=store)["quiet_hours"]).get("timezone") or "Europe/Paris")
    try:
        oldest_day = datetime.fromisoformat(oldest.replace("Z", "+00:00")).astimezone(zone)
        since = f"{oldest_day:%d %b}"
    except ValueError:
        since = ""
    return {
        "drafted": sum(1 for row in rows if row["state"] == "drafted"),
        "needs_owner": sum(1 for row in rows if row["state"] == "needs_owner"),
        "ageing": sum(1 for stamp in stamps if stamp < cutoff),
        "oldest_day": since,
    }


#: The platforms each campaign actually ships on — SCHEMA has no iOS app.
FLOOR_PLATFORMS: tuple[tuple[str, str, int], ...] = (
    ("gaze", "android", 12),
    ("gaze", "ios", 12),
    ("schema", "android", 12),
)


def digest_floors(*, store: DistributionStore | None = None) -> list[str]:
    """One readable line per floor, from the recorded readings and nothing else."""
    from . import verify as roster_verification  # local import keeps the digest cheap

    store = store or get_store()
    lines: list[str] = []
    for project, platform, required in FLOOR_PLATFORMS:
        try:
            streak = roster_verification.continuity(platform, project_id=project,
                                                    required=required, store=store)
        except Exception as exc:  # noqa: BLE001 — a broken reading must not hide the digest
            lines.append(f"{project.upper()} {platform}: verification unavailable "
                         f"({type(exc).__name__})")
            continue
        if streak["readings"] == 0:
            lines.append(f"{project.upper()} {platform}: nothing read yet")
            continue
        state = "floor met" if streak["floor_met"] else f"floor not met ({streak['people']}/{required})"
        lines.append(f"{project.upper()} {platform}: {streak['people']} opted in · {state}")
    return lines




def _message_key(platform: str, account: str, chat_id: str, external_id: str) -> str:
    """A stable id for a platform message, so a second sync stores nothing twice."""
    digest = hashlib.sha1(
        f"{platform}|{account}|{chat_id}|{external_id}".encode("utf-8")).hexdigest()
    return f"msg_{digest[:20]}"


def sync(messages: Iterable[dict[str, Any]], *, account: str = "",
         store: DistributionStore | None = None,
         contacts_only: bool = True) -> dict[str, Any]:
    """Take a batch of inbound platform messages into the intake, idempotently.

    ``contacts_only`` (the default, and the only safe one) drops every message from a
    chat the campaign has no business reading: the account is a real person's Telegram,
    and a family conversation is not campaign data. Pass ``contacts_only=False`` only
    when auditing what the transport actually sees, never on a schedule.

    Of the senders that survive that filter, a message ends up with a draft only when
    the directory knows the person and they are not suppressed; everyone else is parked
    on the owner's desk, because drafting a reply to a stranger is how a campaign turns
    into a nuisance.
    """
    store = store or get_store()
    from . import testers  # local import: testers imports the store, not us

    report = {"seen": 0, "stored": 0, "duplicate": 0, "drafted": 0,
              "suppressed": 0, "unknown": 0, "skipped": 0, "not_a_contact": 0}
    for message in messages:
        report["seen"] += 1
        text = str(message.get("text") or "").strip()
        if not text:
            report["skipped"] += 1
            continue
        platform = str(message.get("platform") or "telegram")
        chat_id = str(message.get("chat_id") or "")
        identity = str(message.get("identity") or message.get("sender_id") or "")
        external_id = str(message.get("id") or "")
        key = (_message_key(platform, account, chat_id, external_id) if external_id else "")
        if contacts_only:
            known = (testers.find_tester(identity, store=store) if identity else None) \
                or testers.find_tester(chat_id, store=store)
            if known is None:
                report["not_a_contact"] += 1
                continue
        if key and store._read_one("SELECT id FROM intake_messages WHERE id = ?", (key,)):
            report["duplicate"] += 1
            continue
        row = intake(text, platform=platform, account=account, chat_id=chat_id,
                     sender=str(message.get("sender") or ""), identity=identity,
                     received_at=message.get("received_at"), store=store,
                     external_id=external_id)
        report["stored"] += 1
        found = testers.find_tester(identity, store=store) if identity else None
        if found is None:
            store._write("UPDATE intake_messages SET state = 'needs_owner', draft_text = '', "
                         "note = ? WHERE id = ?",
                         ("unknown sender: verify who this is before answering", row["id"]))
            report["unknown"] += 1
            continue
        if testers.is_suppressed(found):
            store._write("UPDATE intake_messages SET state = 'suppressed', draft_text = '', "
                         "note = 'sender is opted out or suppressed' WHERE id = ?", (row["id"],))
            report["suppressed"] += 1
            continue
        if row["state"] == "drafted":
            report["drafted"] += 1
        elif row["state"] == "suppressed":
            report["suppressed"] += 1
    stale = triage(store=store)
    report["triage"] = stale
    return report


#: A message older than this is history, not a conversation: reading a week of
#: backlog must not put week-old replies in front of the owner as if they were new.
DRAFT_WINDOW_HOURS = 48


def triage(*, hours: int = DRAFT_WINDOW_HOURS, store: DistributionStore | None = None) -> dict[str, Any]:
    """Move old drafts to the owner's desk; keep the words, drop the urgency."""
    store = store or get_store()
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=max(1, int(hours)))).replace(
        microsecond=0).isoformat()
    rows = store._read_all(
        "SELECT id FROM intake_messages WHERE state = 'drafted' AND received_at < ?", (cutoff,))
    for row in rows:
        store._write(
            "UPDATE intake_messages SET state = 'needs_owner', note = ? WHERE id = ?",
            (f"older than {int(hours)}h: check the thread before answering", row["id"]))
    return {"moved": len(rows), "hours": int(hours), "before": cutoff}
