"""Turn a due item into words — the same words for the Feed and for Telegram.

A message is built once, as a :class:`Message`: a title, plain lines, the entries it is
about and the short factual reason it is being sent now. Each surface then renders that one
object (the Feed as text with actions, Telegram as a card with buttons), so the two can
never say different things about the same moment.

The shape of a useful message is fixed here: one relevant observation, one achievable next
step, and an offer or a prepared result. No motivational filler, no "did you do it?".
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from navig_calendar import coaching
from navig_calendar.i18n import fmt_day, t
from navig_calendar.planning import Due

__all__ = ["HIGHLIGHTS", "Message", "build", "day_lines", "item_line", "ordered"]

HIGHLIGHTS = 3
_ORDER = {"started": 0, "partial": 1, "planned": 2, "blocked": 3, "done": 4, "skipped": 5, "dropped": 6}


@dataclass
class Message:
    kind: str
    title: str
    lines: list[str] = field(default_factory=list)
    items: list[dict[str, Any]] = field(default_factory=list)  # entries that get their own button
    focus: dict[str, Any] | None = None  # the one entry a single-item message is about
    reason: str = ""
    evidence: list[dict[str, Any]] = field(default_factory=list)
    offer: str = ""  # the closing offer / question, when there is one

    @property
    def body(self) -> str:
        text = "\n".join(line for line in self.lines)
        return f"{text}\n\n{self.offer}".strip() if self.offer else text.strip()


def ordered(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What to look at first: things in motion, then things most often put off."""
    return sorted(
        items,
        key=lambda i: (_ORDER.get(i["status"], 9), -int(i.get("postponed") or 0), i.get("start") or "", i["title"]),
    )


def _clock(item: dict[str, Any]) -> str:
    start = item.get("start")
    return datetime.fromisoformat(start).strftime("%H:%M") if start else ""


def item_line(item: dict[str, Any], lang: str, *, index: int | None = None) -> str:
    """One entry on one line: ``2. 10:00 Title — started``."""
    prefix = f"{index}. " if index is not None else "• "
    when = _clock(item)
    text = f"{prefix}{when + ' ' if when else ''}{item['title']}"
    if item["status"] != "planned":
        text += f" — {t('status.' + item['status'], lang)}"
    return text


def day_lines(items: list[dict[str, Any]], lang: str, *, limit: int = 12) -> list[str]:
    """A day's entries as lines — goals numbered, everything else bulleted."""
    if not items:
        return [t("view.empty", lang)]
    shown = ordered(items)[:limit]
    lines = [item_line(item, lang, index=i + 1) for i, item in enumerate(shown)]
    if len(items) > limit:
        lines.append(t("brief.more", lang, n=len(items) - limit))
    return lines


def _briefing(due: Due, items: dict[str, dict[str, Any]], lang: str, prepared: dict[str, str], missed: list[dict[str, Any]]) -> Message:
    day = date.fromisoformat(due.local_date)
    everything = [items[k] for k in due.occ_keys if k in items]
    goals = ordered([i for i in everything if i.get("actionable")])
    fixed = sorted([i for i in everything if not i.get("actionable")], key=lambda i: i.get("start") or "")
    title_key = "brief.catchup_title" if due.extra.get("late") else "brief.title"
    message = Message("briefing", t(title_key, lang, date=fmt_day(day, lang)), reason=due.reason, evidence=list(due.evidence))
    top = goals[:HIGHLIGHTS]
    if goals:
        message.lines.append(t("brief.planned", lang, n=len(goals)))
        message.lines += [item_line(item, lang, index=i + 1) for i, item in enumerate(top)]
        if len(goals) > len(top):
            message.lines.append(t("brief.more", lang, n=len(goals) - len(top)))
    if fixed:
        message.lines.append(t("brief.fixed", lang))
        message.lines += [item_line(item, lang) for item in fixed[:5]]
    if top:
        lead = top[0]
        step = coaching.first_step(lead)
        if step and step != lead["title"]:
            message.lines.append(t("brief.first_move", lang, step=step))
        if len(goals) > 1 or fixed:
            message.lines.append(t("brief.busy", lang, title=lead["title"], minutes=10))
        for item in top:
            if item["key"] in prepared:
                message.lines.append(t("brief.prepared", lang, title=prepared[item["key"]]))
                break
    if missed:
        days = sorted(m["date"] for m in missed)
        message.lines.append(
            t("brief.missed", lang, n=len(missed), first=fmt_day(days[0], lang), last=fmt_day(days[-1], lang))
        )
    message.items = top
    return message


def _checkin(due: Due, items: dict[str, dict[str, Any]], lang: str) -> Message | None:
    focus = items.get(due.occ_keys[0]) if due.occ_keys else None
    if focus is None:
        return None
    message = Message(
        "checkin", t("check.title", lang, title=focus["title"]), focus=focus, items=[focus],
        reason=due.reason, evidence=list(due.evidence),
    )
    step, _rest = coaching.trim_for(focus, 10)
    if int(focus.get("postponed") or 0) >= 2:
        # Put off twice already: a different approach, not the same nudge a third time.
        message.lines.append(t("check.postponed", lang, n=focus["postponed"]))
    message.lines.append(t("check.body", lang, minutes=10, step=step))
    if coaching.steps_of(focus):
        message.offer = t("check.offer", lang)
    return message


def _review(due: Due, items: dict[str, dict[str, Any]], lang: str, weekly: bool) -> Message:
    goals = [items[k] for k in due.occ_keys if k in items]
    message = Message(
        "weekly" if weekly else "review", t("weekly.title" if weekly else "review.title", lang),
        reason=due.reason, evidence=list(due.evidence),
    )
    groups = (
        ("review.done", [g for g in goals if g["status"] == "done"]),
        ("review.partial", [g for g in goals if g["status"] in ("started", "partial")]),
        ("review.blocked", [g for g in goals if g["status"] == "blocked"]),
        # Silence is "unknown", never "not done": nothing was reported either way.
        ("review.unknown", [g for g in goals if g["status"] == "planned"]),
    )
    for key, group in groups:
        if group:
            message.lines.append(f"{t(key, lang)}: {len(group)}")
            message.lines += [f"• {g['title']}" for g in group[:4]]
            if len(group) > 4:
                message.lines.append(t("brief.more", lang, n=len(group) - 4))
    if weekly:
        blocked = [g for g in goals if g["status"] == "blocked"]
        postponed = sorted((g for g in goals if int(g.get("postponed") or 0) >= 2), key=lambda g: -g["postponed"])
        unknown = [g for g in goals if g["status"] == "planned"]
        if blocked:
            change = t("weekly.change.blocked", lang, title=blocked[0]["title"])
        elif postponed:
            change = t("weekly.change.postponed", lang, title=postponed[0]["title"], n=postponed[0]["postponed"])
        elif unknown:
            change = t("weekly.change.unknown", lang, n=len(unknown))
        else:
            change = t("weekly.change.keep", lang)
        message.lines.append(t("weekly.change", lang, change=change))
    else:
        message.offer = t("review.ask", lang)
    message.items = ordered([g for g in goals if g["status"] in ("planned", "started", "partial", "blocked")])[:HIGHLIGHTS]
    return message


def build(
    due: Due,
    items: dict[str, dict[str, Any]],
    lang: str,
    *,
    prepared: dict[str, str] | None = None,
    missed: list[dict[str, Any]] | None = None,
    now_local: datetime | None = None,
) -> Message | None:
    """The message for one due item, or ``None`` when there is nothing left worth saying
    (the entry was completed between the calculation and now)."""
    prepared = prepared or {}
    missed = missed or []
    if due.kind == "briefing":
        return _briefing(due, items, lang, prepared, missed)
    if due.kind == "checkin":
        return _checkin(due, items, lang)
    if due.kind in ("review", "weekly"):
        return _review(due, items, lang, weekly=due.kind == "weekly")
    if due.kind == "catchup":
        days = sorted(m["date"] for m in missed) or [due.local_date]
        return Message(
            "catchup", t("catchup.title", lang),
            [t("brief.missed", lang, n=len(missed), first=fmt_day(days[0], lang), last=fmt_day(days[-1], lang))],
            items=ordered(missed)[:HIGHLIGHTS], reason=due.reason, evidence=list(due.evidence),
        )
    focus = items.get(due.occ_keys[0]) if due.occ_keys else None
    if focus is None:
        return None
    if due.kind == "event_soon":
        key = "soon.title"
        if due.extra.get("tonight"):
            same_day = now_local is not None and focus["date"] == now_local.date().isoformat()
            key = "soon.tonight" if same_day else "soon.tomorrow"
        lines = [focus["location"]] if focus.get("location") else []
        return Message(
            "event_soon", t(key, lang, time=_clock(focus), title=focus["title"]), lines,
            focus=focus, items=[focus], reason=due.reason, evidence=list(due.evidence),
        )
    if due.kind == "snooze":
        step = coaching.first_step(focus)
        lines = [t("brief.first_move", lang, step=step)] if step and step != focus["title"] else []
        return Message(
            "snooze", t("snooze.title", lang, title=focus["title"]), lines,
            focus=focus, items=[focus], reason=due.reason, evidence=list(due.evidence),
        )
    return None
