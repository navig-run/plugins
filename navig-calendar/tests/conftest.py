import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

# navig_calendar is editable-installed against the MAIN checkout; put THIS worktree's
# package first so tests exercise the code under test, not the installed copy.
_HERE = Path(__file__).resolve()
sys.path.insert(0, str(_HERE.parents[1]))
# The SDK and core this tree ships, for the same reason (present in the monorepo only).
for _sibling in (_HERE.parents[3] / "registry" / "sdk" / "python", _HERE.parents[3] / "core"):
    if _sibling.is_dir() and str(_sibling) not in sys.path:
        sys.path.insert(1, str(_sibling))

OWNER = "owner"
OPERATOR_ID = 4242


# ── synthetic calendars ──────────────────────────────────────────────────────


def fold(line: str) -> str:
    """RFC 5545 folding at 75 OCTETS, never inside a UTF-8 sequence."""
    raw = line.encode("utf-8")
    if len(raw) <= 75:
        return line
    parts, chunk, size = [], "", 0
    limit = 75
    for char in line:
        width = len(char.encode("utf-8"))
        if size + width > limit:
            parts.append(chunk)
            chunk, size, limit = "", 0, 74  # continuation lines carry a leading space
        chunk += char
        size += width
    parts.append(chunk)
    return "\r\n ".join(parts)


def escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def vevent(uid: str, summary: str, *, start: str, end: str | None = None, description: str = "",
           all_day: bool = True, tzid: str | None = None, extra: tuple[str, ...] = (),
           klass: str = "PRIVATE", transp: str = "TRANSPARENT") -> list[str]:
    lines = ["BEGIN:VEVENT", f"UID:{uid}", "DTSTAMP:20261201T100000Z"]
    if all_day:
        lines.append(f"DTSTART;VALUE=DATE:{start}")
        if end:
            lines.append(f"DTEND;VALUE=DATE:{end}")
    else:
        param = f";TZID={tzid}" if tzid else ""
        lines.append(f"DTSTART{param}:{start}")
        if end:
            lines.append(f"DTEND{param}:{end}")
    lines.append(f"SUMMARY:{escape(summary)}")
    if description:
        lines.append(f"DESCRIPTION:{escape(description)}")
    lines += [f"TRANSP:{transp}", f"CLASS:{klass}", *extra, "END:VEVENT"]
    return lines


def calendar_text(name: str, events: list[list[str]], *, prodid: str = "-//TEST//2027//RU") -> bytes:
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", f"PRODID:{prodid}", "CALSCALE:GREGORIAN", f"X-WR-CALNAME:{name}"]
    for event in events:
        lines += event
    lines.append("END:VCALENDAR")
    return ("\r\n".join(fold(line) for line in lines) + "\r\n").encode("utf-8")


def _days(first: date, last: date, weekdays: tuple[int, ...], fill: int, total: int, must: tuple[date, ...]) -> list[date]:
    """*total* distinct days in ``[first, last]``: the *must* days, every day on the given
    weekdays, then every fourth *fill* weekday until the count is reached."""
    chosen = list(dict.fromkeys(must))
    span = [first + timedelta(days=n) for n in range((last - first).days + 1)]
    for day in span:
        if len(chosen) < total and day.weekday() in weekdays and day not in chosen:
            chosen.append(day)
    for day in [d for d in span if d.weekday() == fill][::4]:
        if len(chosen) < total and day not in chosen:
            chosen.append(day)
    assert len(chosen) == total, (len(chosen), total)
    return sorted(chosen)


WORK_DAYS = _days(date(2026, 12, 19), date(2027, 12, 28), (0, 1), 3, 121, (date(2026, 12, 19), date(2027, 12, 28)))
LIFE_DAYS = _days(date(2026, 12, 19), date(2027, 12, 31), (5, 6), 2, 119, (date(2026, 12, 19), date(2027, 12, 31)))


def year_calendar(kind: str) -> bytes:
    """A synthetic stand-in for one of the private files: the same shape (all-day, one day
    each, private, transparent, folded Cyrillic descriptions with escaped commas, no RRULE),
    the same counts and the same first and last day — and none of their content."""
    days = WORK_DAYS if kind == "work" else LIFE_DAYS
    name = "Работа 2027 — синтетика" if kind == "work" else "Жизнь 2027 — синтетика"
    events = []
    for index, day in enumerate(days, start=1):
        next_day = day + timedelta(days=1)
        events.append(
            vevent(
                f"{kind}-{index:04d}@synthetic.navig",
                f"{'Рабочая цель' if kind == 'work' else 'Личный план'} №{index}",
                start=day.strftime("%Y%m%d"), end=next_day.strftime("%Y%m%d"),
                description=(
                    f"Первый шаг для пункта {index}, проверить входные данные. "
                    f"Затем записать результат, и только после этого закрыть пункт {index}."
                ),
            )
        )
    return calendar_text(name, events)


# ── isolation ────────────────────────────────────────────────────────────────


class Clock:
    """The one clock every module under test reads."""

    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def set(self, moment: datetime) -> None:
        self.now = moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)

    def advance(self, **delta: float) -> datetime:
        self.now += timedelta(**delta)
        return self.now


@pytest.fixture
def clock(monkeypatch):
    from navig_calendar import agenda, tg, watcher

    fake = Clock(datetime(2026, 12, 19, 8, 0, tzinfo=timezone.utc))
    monkeypatch.setattr(agenda, "_utc_now", fake)
    monkeypatch.setattr(tg, "_utc_now", fake)
    monkeypatch.setattr(watcher, "_now", fake)
    return fake


@pytest.fixture
def cal(tmp_path, monkeypatch, clock):
    """An isolated calendar: its own data dir, a fresh store, the operator bound, the
    module on, and Europe/Paris as the user's zone. Yields the service module."""
    from navig_calendar import agenda, deck_routes, identity, store, tg, watcher

    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(tmp_path / "config"))
    store.reset_store()
    agenda._PREVIEWS.clear()
    agenda._LISTENERS.clear()
    monkeypatch.setattr(identity, "_operator_id", lambda: OPERATOR_ID)
    monkeypatch.setattr(deck_routes, "_module_on", lambda: True)
    monkeypatch.setattr(tg, "_module_on", lambda: True)
    try:  # never let a test reach a real model, whatever keys this machine has
        from navig.agent.proactive import agenda_coach

        monkeypatch.setattr(agenda_coach, "available", lambda: False)
    except ImportError:
        pass
    from navig_calendar import outbound

    watcher.set_delivery(None)
    outbound.bind_gateway(None)  # a gateway bound by one test must not look "running" to the next
    agenda.set_prefs(OWNER, {"timezone": "Europe/Paris", "language": "en", "show_planner": False})
    yield agenda
    watcher.set_delivery(None)
    outbound.bind_gateway(None)
    store.reset_store()


def import_bytes(agenda, data: bytes, filename: str = "cal.ics", principal: str = OWNER, **commit):
    preview = agenda.preview_import(principal, data, filename, calendar_id=commit.pop("calendar_id", None))
    commit.setdefault("actionable", True)
    return preview, agenda.commit_import(principal, preview["token"], **commit)


# ── fake transports ──────────────────────────────────────────────────────────


class FakeDelivery:
    """Records what would have left the process; outcomes are scripted per test."""

    def __init__(self) -> None:
        self.feed_rows: dict[str, dict] = {}  # keyed by dedupe — the Feed's own idempotency
        self.feed_calls = 0
        self.telegram_sent: list[dict] = []
        self.telegram_script: list[str] = []  # outcomes to return next; default accepted
        self.telegram_allowed = True
        self.feed_state = "recorded"
        self._message_id = 1000

    async def feed(self, principal, type_key, message, intent):
        from navig_calendar.watcher import Outcome

        self.feed_calls += 1
        key = f"{principal}:{intent.get('logical_key')}"
        row = self.feed_rows.setdefault(key, {"id": f"feed-{len(self.feed_rows) + 1}"})
        row.update(type=type_key, title=message.title, body=message.body, principal=principal, kind=message.kind)
        return Outcome(self.feed_state, ref=row["id"]), self.telegram_allowed

    async def telegram(self, principal, message, intent, settings):
        from navig_calendar.watcher import Outcome

        state = self.telegram_script.pop(0) if self.telegram_script else "accepted"
        if state == "raise":
            raise TimeoutError("network gone mid-request")
        if state != "accepted":
            return Outcome(state, "scripted")
        self._message_id += 1
        self.telegram_sent.append(
            {"principal": principal, "title": message.title, "body": message.body, "kind": message.kind,
             "intent": intent.get("id"), "logical_key": intent.get("logical_key"), "message_id": self._message_id}
        )
        return Outcome("accepted", chat_id=OPERATOR_ID, message_id=self._message_id)


@pytest.fixture
def delivery(cal):
    from navig_calendar import watcher

    fake = FakeDelivery()
    watcher.set_delivery(fake)
    return fake


class FakeChannel:
    """The slice of the gateway's Telegram channel the calendar uses."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self._message_id = 500
        self._session = object()

    async def _api_call(self, method: str, payload: dict):
        self.calls.append((method, payload))
        if method == "sendMessage":
            self._message_id += 1
            return {"message_id": self._message_id, "chat": {"id": payload["chat_id"]}}
        return True

    def last(self, method: str) -> dict:
        return next(p for m, p in reversed(self.calls) if m == method)

    def buttons(self, method: str = "sendMessage") -> list[dict]:
        rows = self.last(method).get("reply_markup", {}).get("inline_keyboard", [])
        return [button for row in rows for button in row]

    def press(self, label_part: str, method: str = "sendMessage") -> str:
        return next(b["callback_data"] for b in self.buttons(method) if label_part in b["text"])


@pytest.fixture
def channel():
    return FakeChannel()


def callback(data: str, *, user: int = OPERATOR_ID, chat: int = OPERATOR_ID, message_id: int = 501, chat_type: str = "private") -> dict:
    return {
        "id": "cbq-1", "from": {"id": user}, "data": data,
        "message": {"message_id": message_id, "chat": {"id": chat, "type": chat_type}},
    }
