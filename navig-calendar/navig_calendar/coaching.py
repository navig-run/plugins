"""The coach's deterministic floor — useful with no AI provider at all.

Everything here works from what the entry itself says: its title, its description, its
state. No model, no network. When a model IS available the agent layer may write a better
next step (``navig.agent.proactive.agenda_coach``); this module is what it falls back to,
and what keeps "Help me" from ever answering "no AI configured".

It never invents: a step is a piece of the user's own description, and when there is no
description it says so and asks one question instead of making something up.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

__all__ = ["Reply", "checklist", "first_step", "interpret", "redact", "steps_of", "trim_for"]

_SPLIT = re.compile(r"(?:\r?\n)+|\s*[;•]\s*|(?<=[.!?…])\s+(?=[A-ZА-ЯЁ0-9«\"(])")
_BULLET = re.compile(r"^\s*(?:[-*–—·]|\d+[.)])\s*")
#: Anything that looks like a credential is never copied into a note, a card or a prompt.
_SECRET = re.compile(
    r"(?<![\w/+=-])(?:[A-Za-z0-9+/_=-]{32,}|[0-9a-fA-F]{24,}|sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,})(?![\w/+=-])"
)

_NUMBER_WORDS = {
    "five": 5, "ten": 10, "fifteen": 15, "twenty": 20, "thirty": 30, "forty": 40, "sixty": 60,
    "пять": 5, "десять": 10, "пятнадцать": 15, "двадцать": 20, "тридцать": 30, "сорок": 40,
    "cinq": 5, "dix": 10, "quinze": 15, "vingt": 20, "trente": 30, "quarante": 40,
}
_MINUTES = re.compile(
    r"(\d{1,3}|" + "|".join(_NUMBER_WORDS) + r")\s*(?:min\b|mins\b|minutes?\b|мин\b|минут\w*|минут)",
    re.IGNORECASE,
)
_HALF_HOUR = re.compile(r"half an hour|полчаса|une demi[- ]heure", re.IGNORECASE)
_HOUR = re.compile(r"\b(?:an|one|1)\s+hour\b|\bчас\b|\bune heure\b", re.IGNORECASE)

_PROBLEM = re.compile(
    r"ошибк|не работает|не получ|сломал|упал|падает|баг\b|error|fail|broken|doesn'?t work|crash|bug\b|"
    r"erreur|échec|ne marche pas|plant",
    re.IGNORECASE,
)
_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("pause", re.compile(r"^\s*(?:pause|пауза|стоп|stop)\b", re.IGNORECASE)),
    ("resume", re.compile(r"^\s*(?:resume|продолж\w*|reprends?|reprendre)\b", re.IGNORECASE)),
    ("help", re.compile(r"\b(?:help me|help|помоги\w*|подскажи\w*|aide[- ]moi|aide)\b", re.IGNORECASE)),
    ("skip", re.compile(r"\b(?:skip|not today|пропущу|пропуст\w*|не сегодня|pas aujourd'hui|je passe)\b", re.IGNORECASE)),
    ("blocked", re.compile(r"\b(?:blocked|stuck|застрял\w*|мешает|не могу|bloqu[ée]e?|coinc[ée]e?)\b", re.IGNORECASE)),
    ("done", re.compile(
        r"^\s*(?:done|finished|готово|сделал\w*|сделано|закончил\w*|выполнил\w*|fait|termin[ée]e?|fini)\b",
        re.IGNORECASE)),
    ("started", re.compile(r"\b(?:started|i'?m on it|начал\w*|приступил\w*|в процессе|commenc[ée]e?|j'y suis)\b", re.IGNORECASE)),
)
_PROGRESS = re.compile(
    r"\b(?:провер\w+|протестир\w+|написал\w*|отправил\w*|сделал\w*|checked|tested|wrote|sent|"
    r"vérifi[ée]e?|test[ée]e?|envoy[ée]e?)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Reply:
    """What a free-text reply means for an entry. ``kind`` is ``None`` when it is not ours."""

    kind: str | None
    minutes: int | None = None
    progress: str = ""
    blocker: str = ""


def redact(text: str) -> str:
    """*text* with anything credential-shaped replaced — safe to store and to show."""
    return _SECRET.sub("[redacted]", text or "")


def steps_of(item: dict[str, Any]) -> list[str]:
    """The entry's own description, cut into the pieces a person would do one at a time."""
    description = redact(str(item.get("description") or "")).strip()
    if not description:
        return []
    steps: list[str] = []
    for piece in _SPLIT.split(description):
        clean = _BULLET.sub("", piece or "").strip(" \t-–—")
        if len(clean) >= 3 and clean not in steps:
            steps.append(clean)
    return steps[:12]


def first_step(item: dict[str, Any]) -> str:
    """The next concrete thing to do: the user's own next step, else the first piece of
    the description, else the title itself."""
    chosen = str(item.get("next_step") or "").strip()
    if chosen:
        return redact(chosen)
    steps = steps_of(item)
    return steps[0] if steps else redact(str(item.get("title") or ""))


def trim_for(item: dict[str, Any], minutes: int) -> tuple[str, list[str]]:
    """A version of the entry that fits *minutes*: one step now, the rest as a proposal.

    Roughly one described step per ten minutes; never fewer than one. What does not fit is
    returned, not dropped — the caller stores it so nothing the user planned is lost.
    """
    steps = steps_of(item)
    if not steps:
        return redact(str(item.get("title") or "")), []
    fits = max(1, int(minutes) // 10)
    now = steps[:fits]
    return ("; ".join(now) if len(now) > 1 else now[0]), steps[fits:]


def checklist(item: dict[str, Any]) -> dict[str, Any] | None:
    """A practice checklist built from the description — or ``None`` when there is nothing
    to build it from (the caller then asks one question instead of inventing steps)."""
    steps = steps_of(item)
    if not steps:
        return None
    return {
        "kind": "checklist",
        "title": str(item.get("title") or ""),
        "content": "\n".join(f"- [ ] {step}" for step in steps),
        "origin": "deterministic",
        "sources": [{"type": "entry", "ref": item.get("key"), "label": "the entry's own description"}],
    }


def _minutes(text: str) -> int | None:
    match = _MINUTES.search(text)
    if match:
        raw = match.group(1).lower()
        value = int(raw) if raw.isdigit() else _NUMBER_WORDS.get(raw)
        return value if value and 1 <= value <= 600 else None
    if _HALF_HOUR.search(text):
        return 30
    if _HOUR.search(text):
        return 60
    return None


def interpret(text: str) -> Reply:
    """Read a short free-text reply. Deliberately narrow: anything it does not recognise is
    ``Reply(None)`` — "not mine" — so ordinary chat is never swallowed by the calendar."""
    clean = redact((text or "").strip())
    if not clean or len(clean) > 600:
        return Reply(None)
    minutes = _minutes(clean)
    if minutes is not None:
        return Reply("minutes", minutes=minutes)
    if _PROBLEM.search(clean):
        # "Both logins checked, the one with the key fails" is two facts: what was done,
        # and what is in the way. They are stored apart — a result is not a resolution.
        clauses = [c.strip() for c in re.split(r"\s*(?:[,;]|\bно\b|\bbut\b|\bmais\b)\s*", clean) if c.strip()]
        problem = [c for c in clauses if _PROBLEM.search(c)]
        rest = [c for c in clauses if not _PROBLEM.search(c)]
        return Reply("blocked", progress=", ".join(rest), blocker=", ".join(problem) or clean)
    for kind, pattern in _PATTERNS:
        if pattern.search(clean):
            return Reply(kind, progress=clean if kind in ("done", "started") else "", blocker=clean if kind == "blocked" else "")
    if _PROGRESS.search(clean):
        return Reply("progress", progress=clean)
    return Reply(None)
