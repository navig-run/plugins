"""Terse English brightness requests → an :class:`Intent`.

Deliberately conservative: a phrase NAVIG is not sure about returns ``None`` and falls
through to the agent (which reads the bundled skill), rather than guessing and dimming
the wrong thing.  That is why every rule needs either a screen noun, or a message
short enough to be unambiguous, and why unexpected content words are never silently
accepted.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: A bare "dim" / "brighten" moves this many points.
STEP = 20
#: "a bit darker" / "a little brighter".
SMALL_STEP = 10
#: "much darker" / "a lot brighter".
BIG_STEP = 30

#: Nouns that unambiguously mean a monitor (``brightness`` is tracked separately:
#: "increase the brightness" is a valid terse request, "the brightness of the sun" is not).
_SCREEN_NOUNS = frozenset(
    {"screen", "screens", "display", "displays", "monitor", "monitors", "panel", "panels"}
)
_BRIGHTNESS_WORDS = frozenset({"brightness", "backlight"})
_POSITIONS = frozenset({"left", "right", "top", "bottom", "primary"})
_QUESTION_WORDS = frozenset(
    {
        "what", "whats", "how", "which", "show", "status", "current", "check", "tell",
        "list", "read", "are", "is", "it", "me", "my", "the", "of", "on", "now",
        "please", "brightness", "backlight", "percent", "percentage", "level",
        # Adjectives in a question ("how bright…", "is it too dark?") are not a request
        # to change anything; they must not push the message into the dim/bright path.
        "bright", "dark", "dim",
    }
)
_VERBS = frozenset(
    {
        "dim", "dimmer", "darker", "darken", "lower", "reduce", "turn", "go", "bring",
        "bright", "brighter", "brighten", "lighter", "raise", "increase",
        "set", "put", "make", "change", "restore", "reset", "undo", "keep",
    }
)
_FILLER = frozenset(
    {
        "a", "an", "the", "and", "or", "to", "by", "of", "on", "at", "for", "with",
        "from", "in", "up", "down", "it", "them", "my", "our", "your", "me", "please",
        "just", "now", "bit", "little", "slightly", "somewhat", "lot", "lots", "much",
        "more", "less", "way", "far", "very", "really", "so", "too", "all", "everything",
        "every", "both", "each", "percent", "percentage", "level", "navig", "hey", "ok",
        "okay", "thanks", "thank", "you",
    }
)
#: The whole vocabulary a message may use when it names no screen at all ("dim it").
_TERSE = _VERBS | _FILLER | _POSITIONS | _SCREEN_NOUNS | _BRIGHTNESS_WORDS


@dataclass(frozen=True)
class Intent:
    """One brightness request. ``level`` is absolute, ``delta`` relative (signed)."""

    action: str  # status | restore | set | step
    level: int | None = None
    delta: int | None = None
    selectors: tuple[str, ...] = ()


def _fold(text: str) -> str:
    return (
        text.casefold()
        .replace("\u2019", "'")
        .replace("\u2018", "'")
        .replace("\u2013", "-")
        .replace("\u2014", "-")
    )


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+|#\d+", text)


def _amount(text: str) -> tuple[int | None, int | None, list[str]]:
    """``(level, delta, consumed tokens)`` from "to 30 %" / "by 20" / "dim 5" / "set x 5"."""
    rules = (
        (r"\bby\s+(\d{1,3})\s*%?", "delta", lambda m: ["by", m.group(1)]),
        (r"\bto\s+(\d{1,3})\s*%?", "level", lambda m: ["to", m.group(1)]),
        (r"(\d{1,3})\s*(?:%|percent\b|per\s+cent\b)", "level", lambda m: [m.group(1), "percent"]),
        (
            r"\b(?:dim|dimmer|bright|brighten|brightness|backlight|set|level)\s+(?:to\s+)?(\d{1,3})\b",
            "level",
            lambda m: [m.group(0).split()[0], m.group(1)],
        ),
    )
    for pattern, kind, consumed_of in rules:
        match = re.search(pattern, text)
        if not match:
            continue
        value = int(match.group(1))
        if not 0 <= value <= 100:
            continue
        consumed = consumed_of(match)
        if kind == "delta":
            return None, value, consumed
        return value, None, consumed

    # "set benq 40": the verb opens the request and the LAST number in its tail is the
    # level ("set monitor 3 45" = monitor 3, 45 %) — never the selector's own number.
    match = re.search(r"\b(set|put|make|change)\b[^.]{0,40}", text)
    if match:
        numbers = re.findall(r"\b(\d{1,3})\b", match.group(0))
        if numbers:
            value = int(numbers[-1])
            if 0 <= value <= 100:
                return value, None, [match.group(1), str(value)]
    return None, None, []


def _selectors(text: str, consumed: list[str]) -> tuple[str, ...]:
    skip = {token for token in consumed if token}
    tokens = _words(text)
    out: list[str] = []
    for index, token in enumerate(tokens):
        if token in skip:
            # Only skip the token ONCE per consumed occurrence: "set 30" must not
            # swallow the selector "30" in another position.
            skip.discard(token)
            continue
        if (
            token in _FILLER
            or token in _SCREEN_NOUNS
            or token in _BRIGHTNESS_WORDS
            or token in _VERBS
            or token in _QUESTION_WORDS
        ):
            continue
        cleaned = token.lstrip("#")
        if cleaned and cleaned not in out:
            out.append(cleaned)
    return tuple(out)


def _step_size(words: list[str], base: int) -> int:
    if {"bit", "little", "slightly", "somewhat"} & set(words):
        return SMALL_STEP
    if {"lot", "lots", "much", "way", "far"} & set(words):
        return BIG_STEP
    return base


def _allowed(words: list[str], has_screen: bool) -> bool:
    """Whether this message is close enough to a brightness request to act on it.

    A message naming a screen is in. So is a terse one ("dim", "a bit dimmer") or one
    that OPENS with an action verb and a target we cannot validate here ("dim the
    benq") — the caller resolves selectors against the connected panels, and an
    unknown one (a smart light named "lights", say) falls through to the agent rather
    than being answered as a monitor error.
    """
    if has_screen:
        return True
    if all(word in _TERSE or word.isdigit() for word in words):
        return True
    return any(word in _VERBS for word in words[:2])


def _is_status(text: str, words: list[str], has_screen: bool) -> bool:
    # A complaint ("too bright") or a command ("dim…") is a request to CHANGE, not a
    # status question — even though "screen too bright" contains only status words.
    if _too_bright(text) or _too_dark(text) or _dim_verbs(text):
        return False
    asked = bool(
        re.search(r"\b(what|whats|how|which|show|status|current|check|tell|list|read)\b", text)
    )
    bare = set(words) <= (_SCREEN_NOUNS | _BRIGHTNESS_WORDS | _FILLER | _QUESTION_WORDS)
    if not (has_screen or (bare and set(words) & _BRIGHTNESS_WORDS)):
        return False
    if not (asked or bare):
        return False
    # A sentence about something else ("…of the sun") is not a request for this screen.
    residue = [
        word
        for word in words
        if word not in _SCREEN_NOUNS
        and word not in _BRIGHTNESS_WORDS
        and word not in _QUESTION_WORDS
        and word not in _FILLER
        and word not in _POSITIONS
        and not word.isdigit()
    ]
    return not residue


def _too_bright(text: str) -> bool:
    return bool(
        re.search(r"\b(too|so|very|really|extremely)\s+(bright|brightly)\b", text)
        or re.search(r"\bblinding\b|\beye[- ]?strain\b", text)
    )


def _too_dark(text: str) -> bool:
    return bool(re.search(r"\b(too|so|very|really|extremely)\s+(dark|dim)\b", text))


def _dim_verbs(text: str) -> bool:
    return bool(
        re.search(r"\b(dim|dimmer|darker|darken|lower|reduce)\b", text)
        or re.search(r"\b(turn|go|bring)\b[^.]{0,24}\bdown\b", text)
    )


def _bright_verbs(text: str) -> bool:
    return bool(
        re.search(r"\b(bright|brighter|brighten|lighter|raise|increase)\b", text)
        or re.search(r"\b(turn|go|bring)\b[^.]{0,24}\bup\b", text)
    )


def _dim(
    level: int | None, delta: int | None, words: list[str], selectors: tuple[str, ...]
) -> Intent:
    if level is not None:
        return Intent("set", level=level, selectors=selectors)
    return Intent("step", delta=-(delta or _step_size(words, STEP)), selectors=selectors)


def _bright(
    level: int | None, delta: int | None, words: list[str], selectors: tuple[str, ...]
) -> Intent:
    if level is not None:
        return Intent("set", level=level, selectors=selectors)
    return Intent("step", delta=(delta or _step_size(words, STEP)), selectors=selectors)


def parse(text: str) -> Intent | None:
    """Parse *text* into an :class:`Intent`, or return ``None`` when unsure."""
    raw = (text or "").strip()
    if not raw or raw.startswith("/"):
        return None
    folded = _fold(raw)
    words = _words(folded)
    if not words:
        return None
    has_screen = any(word in _SCREEN_NOUNS for word in words)
    level, delta, consumed = _amount(folded)
    selectors = _selectors(folded, consumed)

    if _is_status(folded, words, has_screen):
        return Intent("status", selectors=selectors)

    if re.search(r"\b(restore|reset|undo|bring back)\b", folded):
        if _allowed(words, has_screen):
            return Intent("restore", selectors=selectors)
        return None

    for triggers, build in (
        ((_too_bright, _dim_verbs), _dim),
        ((_too_dark, _bright_verbs), _bright),
    ):
        too_much, verbs = triggers
        if too_much(folded) or verbs(folded):
            if not _allowed(words, has_screen):
                return None
            return build(level, delta, words, selectors)

    if (
        level is not None
        and re.search(r"\b(brightness|backlight|set|put|make|change|level)\b", folded)
        and (has_screen or set(words) & _BRIGHTNESS_WORDS or selectors)
        and _allowed(words, has_screen)
    ):
        return Intent("set", level=level, selectors=selectors)

    return None
