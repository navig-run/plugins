"""The rules NLU: normalise an utterance, then match it against fixed intent rules.

No model, no network, no dependency. Three languages are covered at the *words*
level (English, French, Russian): each intent has explicit patterns per language,
and a matched rule extracts slots (device, value, duration, time, action).

The pipeline is deliberately deterministic:

1. :func:`normalize` — NFKC, punctuation to spaces, ``7.30`` → ``7:30``.
2. :func:`fold_map` — accent-free lowercase text plus, for every character, its
   index in the original string. Rules match the folded text; a slot that names a
   device is mapped back to the original spelling, so ``éteins la lumière`` sends
   ``lumière`` (not ``lumiere``) to the home control plane.
3. Rules run in order; a builder may return ``None`` to reject a partial match
   (``set the lamp to 3000`` is a colour temperature, not brightness, because the
   brightness builder refuses values above 100).

Durations and clock times are read by :mod:`navig_voice.when`, which accounts for every word
or answers nothing: a timer or an alarm is never set from half of what was said.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

UNKNOWN_INTENT = "unknown"
LANGUAGES: tuple[str, ...] = ("en", "fr", "ru")
DEFAULT_LANGUAGE = "en"

#: Every intent the engine can route. ``unknown`` is the helpful fallback.
INTENTS: tuple[str, ...] = (
    "home.power",
    "home.set",
    "home.vacuum",
    "home.climate",
    "home.scene",
    "timers.set",
    "timers.list",
    "timers.cancel",
    "alarms.set",
    "alarms.list",
    "alarms.cancel",
    "status",
    "time",
    "help",
    "persona.identity",
    "persona.greet",
    "persona.thanks",
    "profile.set_name",
    "notes.add",
    "notes.undo",
    "pc.open",
    "pc.volume",
    "pc.status",
    "media.play",
    "media.pause",
    "media.resume",
    "media.next",
    "media.previous",
    "media.stop",
    "media.volume",
    "media.status",
    "session.language",
    "session.stop",
    "chat.ask",
    "chat.translate",
    UNKNOWN_INTENT,
)

_LEADING_ARTICLES = (
    "the ",
    "a ",
    "an ",
    "le ",
    "la ",
    "les ",
    "l ",
    "un ",
    "une ",
    "des ",
    "du ",
    "mon ",
    "ma ",
    "mes ",
    "my ",
    "ton ",
    "ta ",
    "tes ",
    "ce ",
    "cette ",
    "cet ",
    "мой ",
    "моя ",
    "мою ",
    "мои ",
    "наш ",
    "наша ",
)

_TRAILING_POLITENESS = (
    " please",
    " now",
    " s il te plait",
    " s il vous plait",
    " пожалуйста",
    " would you",
)

_INTERROGATIVES = frozenset(
    {"what", "what s", "which", "who", "where", "comment", "pourquoi", "что", "кто", "где"}
)

# ── parsed utterance ──────────────────────────────────────────────────────


@dataclass(frozen=True)
class Parsed:
    """One utterance after normalisation and matching."""

    intent: str
    language: str = DEFAULT_LANGUAGE
    slots: Mapping[str, Any] = field(default_factory=dict)
    confidence: float = 0.0
    normalized: str = ""
    raw: str = ""

    @property
    def known(self) -> bool:
        return self.intent != UNKNOWN_INTENT

    def slot(self, name: str, default: Any = None) -> Any:
        return self.slots.get(name, default)


# ── normalisation ─────────────────────────────────────────────────────────


def normalize(text: str) -> str:
    """Case-preserving cleanup: NFKC, ``7.30`` → ``7:30``, punctuation → spaces."""
    value = unicodedata.normalize("NFKC", str(text or ""))
    value = value.replace("\u00a0", " ").replace("\u2009", " ").replace("\u202f", " ")
    for apostrophe in ("'", "’", "‘", "ʼ", "`", "´"):
        value = value.replace(apostrophe, " ")
    value = re.sub(r"(?<=\d)[.,](?=\d)", ":", value)
    value = re.sub(r"[!?;,\"«»„“”()\[\]{}…•·/\\]", " ", value)
    value = value.replace("-", " ").replace("—", " ").replace("–", " ")
    value = value.replace(".", " ")
    value = " ".join(value.split())
    return value.strip()


def fold_map(text: str) -> tuple[str, list[int]]:
    """Accent-free lowercase *text*, and the source index of every folded character.

    Latin accents are folded (``é`` → ``e``) so a French speaker may type either
    spelling. Cyrillic is **not** decomposed: NFKD turns ``й`` into ``и`` plus a
    combining breve, and stripping that would quietly rename half the Russian
    alphabet (``таймер`` → ``таимер``). ``ё`` is folded to ``е`` on purpose — both
    spellings are normal in Russian and users type the plain one.
    """
    folded: list[str] = []
    mapping: list[int] = []
    for index, character in enumerate(text):
        codepoint = ord(character)
        if 0x0400 <= codepoint <= 0x04FF:  # Cyrillic: keep the letters, fold case only
            for char in character.casefold():
                folded.append("е" if char == "ё" else char)
                mapping.append(index)
            continue
        decomposed = unicodedata.normalize("NFKD", character)
        base = "".join(char for char in decomposed if not unicodedata.combining(char))
        for char in base.casefold():
            folded.append(char)
            mapping.append(index)
    return "".join(folded), mapping


def fold(text: str) -> str:
    """Accent-free lowercase text, for matching and for word-number lookup."""
    return fold_map(text)[0]


def _source_span(original: str, mapping: list[int], start: int, end: int) -> str:
    """Map a span in folded text back to the original spelling."""
    if start < 0 or end <= start or not mapping:
        return ""
    first = mapping[min(start, len(mapping) - 1)]
    last = mapping[min(end, len(mapping)) - 1] + 1
    return original[first:last]


def detect_language(text: str) -> str:
    """A best-effort language: Cyrillic → ru, French function words → fr, else en."""
    lowered = fold(text)
    if re.search(r"[а-яё]", lowered):
        return "ru"
    if _FRENCH_MARKERS.search(lowered):
        return "fr"
    return "en"


def resolve_language(requested: str | None, text: str = "") -> str:
    """An explicit supported language, otherwise detect from *text*."""
    wanted = str(requested or "").strip().lower()
    if wanted in LANGUAGES:
        return wanted
    return detect_language(text)


_FRENCH_MARKERS = re.compile(
    r"\b(?:le|la|les|un|une|des|du|de|est|et|tu|je|pour|avec|dans|allume|allumer|eteins|"
    r"eteindre|lampe|lumiere|salon|chambre|cuisine|minuteur|reveil|merci|bonjour|salut|"
    r"bonsoir|quelle|quel|heure|maison|statut|etat|appareil|aspirateur|demarre|arrete|"
    r"regle|regler|mets|met|combien|veux|peux|appelle|nom|moi|lance|lancer)\b"
)

# ── word numbers ──────────────────────────────────────────────────────────

_EN_SMALL = (
    "zero",
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
    "ten",
    "eleven",
    "twelve",
    "thirteen",
    "fourteen",
    "fifteen",
    "sixteen",
    "seventeen",
    "eighteen",
    "nineteen",
)
_EN_TENS = ("", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety")

_FR_SMALL = (
    "zero",
    "un",
    "deux",
    "trois",
    "quatre",
    "cinq",
    "six",
    "sept",
    "huit",
    "neuf",
    "dix",
    "onze",
    "douze",
    "treize",
    "quatorze",
    "quinze",
    "seize",
)
_FR_TENS = {20: "vingt", 30: "trente", 40: "quarante", 50: "cinquante", 60: "soixante"}

_RU_SMALL = (
    "ноль",
    "один",
    "два",
    "три",
    "четыре",
    "пять",
    "шесть",
    "семь",
    "восемь",
    "девять",
    "десять",
    "одиннадцать",
    "двенадцать",
    "тринадцать",
    "четырнадцать",
    "пятнадцать",
    "шестнадцать",
    "семнадцать",
    "восемнадцать",
    "девятнадцать",
)
_RU_TENS = {20: "двадцать", 30: "тридцать", 40: "сорок", 50: "пятьдесят",
            60: "шестьдесят", 70: "семьдесят", 80: "восемьдесят", 90: "девяносто"}


def _en_words(number: int) -> str:
    if number < 20:
        return _EN_SMALL[number]
    tens, unit = divmod(number, 10)
    return _EN_TENS[tens] if not unit else f"{_EN_TENS[tens]} {_EN_SMALL[unit]}"


def _fr_words(number: int) -> str:
    if number < 17:
        return _FR_SMALL[number]
    if number < 20:
        return f"dix {_FR_SMALL[number - 10]}"
    if number < 70:
        tens, unit = divmod(number, 10)
        base = _FR_TENS[tens * 10]
        if unit == 0:
            return base
        if unit == 1:
            return f"{base} et un"
        return f"{base} {_FR_SMALL[unit]}"
    if number < 80:
        rest = number - 60
        if rest == 10:
            return "soixante dix"
        if rest == 11:
            return "soixante et onze"
        return f"soixante {_fr_words(rest)}"
    if number == 80:
        return "quatre vingts"
    return f"quatre vingt {_fr_words(number - 80)}"


def _ru_words(number: int) -> str:
    if number < 20:
        return _RU_SMALL[number]
    tens, unit = divmod(number, 10)
    return _RU_TENS[tens * 10] if not unit else f"{_RU_TENS[tens * 10]} {_RU_SMALL[unit]}"


def _number_table(language: str) -> dict[str, int]:
    """Goods→number for 0–99 plus the handful of spoken variants that occur."""
    builder = {"en": _en_words, "fr": _fr_words, "ru": _ru_words}[language]
    table: dict[str, int] = {}
    for number in range(100):
        phrase = " ".join(builder(number).split())
        table[phrase] = number
        if language == "fr":
            if number in (21, 31, 41, 51, 61):
                table[phrase.replace(" et ", " ")] = number
            if number == 80:
                table["quatre vingt"] = number
        if language == "en" and number == 1:
            table.update({"a": 1, "an": 1})
        if language == "ru":
            if number == 1:
                table.update({"одна": 1, "одну": 1})
            if number == 2:
                table["две"] = 2
    return table


NUMBER_WORDS: dict[str, dict[str, int]] = {
    "en": _number_table("en"),
    "fr": _number_table("fr"),
    "ru": _number_table("ru"),
}


def _language_order(language: str | None, text: str) -> list[str]:
    """Languages to try for word numbers: an explicit one, or every language."""
    wanted = str(language or "").strip().lower()
    if wanted in LANGUAGES:
        return [wanted]
    detected = detect_language(text)
    return [detected, *[code for code in LANGUAGES if code != detected]]


def parse_number(text: str, language: str = "auto") -> int | None:
    """Parse a number written with digits or words (0–99)."""
    phrase = " ".join(fold(normalize(text)).split())
    if not phrase:
        return None
    if re.fullmatch(r"\d+", phrase):
        return int(phrase)
    for code in _language_order(language, phrase):
        value = NUMBER_WORDS[code].get(phrase)
        if value is not None:
            return value
    return None


# ── durations and clock times ─────────────────────────────────────────────


def parse_duration(text: str, language: str = "auto") -> int | None:
    """A duration in seconds, or ``None`` unless every word was understood."""
    from navig_voice import when  # noqa: PLC0415 - it builds on this module

    return when.duration(fold(normalize(text)), language)


def parse_when(text: str, language: str = "auto") -> Any:
    """A :class:`navig_voice.when.Clock` ("tomorrow at half past seven"), or ``None``."""
    from navig_voice import when  # noqa: PLC0415 - it builds on this module

    return when.clock(fold(normalize(text)), language)


def parse_clock(text: str, language: str = "auto") -> tuple[int, int] | None:
    """A wall-clock time as ``(hour, minute)``; one tied to a day is not just a clock time."""
    found = parse_when(text, language)
    return None if found is None or found.days or found.daily or found.weekday is not None else (found.hour, found.minute)


# ── slot cleanup ──────────────────────────────────────────────────────────


def clean_device(text: str) -> str:
    """A device phrase ready for the home control plane: articles and politeness gone."""
    device = " ".join(str(text or "").split()).strip(" .,!?;:«»\"'")
    changed = True
    while changed and device:
        changed = False
        lowered = device.casefold()
        for article in _LEADING_ARTICLES:
            if lowered.startswith(article) and len(device) > len(article) + 1:
                device = device[len(article):].strip()
                changed = True
                break
    lowered = device.casefold()
    for suffix in _TRAILING_POLITENESS:
        if lowered.endswith(suffix):
            device = device[: -len(suffix)].strip()
            break
    return device[:120].strip()


def clean_label(text: str) -> str:
    """A short label for a timer or alarm."""
    label = " ".join(str(text or "").split()).strip(" .,!?;:«»\"'")
    for prefix in ("called ", "named ", "appele ", "nomme ", "под названием ", "pour "):
        if label.casefold().startswith(prefix):
            label = label[len(prefix):].strip()
    return label[:60]


_WAKE_PREFIXES = (
    "hey navig",
    "ok navig",
    "okay navig",
    "hey jarvis",
    "ok jarvis",
    "hey mycroft",
    "salut navig",
    "dis navig",
    "эй навиг",
    "хей навиг",
    "хэй навиг",
    "окей навиг",
    "привет навиг",
    "navig",
    "навиг",
)


def strip_wake_phrase(text: str) -> str:
    """Drop a leading wake phrase a transcription may include ("hey navig, turn on …")."""
    collapsed = " ".join(str(text or "").split())
    lowered = collapsed.casefold()
    for prefix in _WAKE_PREFIXES:
        if lowered == prefix:
            return ""
        if lowered.startswith(tuple(prefix + mark for mark in " ,.!:")):
            remainder = collapsed[len(prefix):].lstrip(" ,.!?:-")
            return remainder.strip()
    return collapsed


# ── rule plumbing ─────────────────────────────────────────────────────────


class _MatchView:
    """A regex match over folded text that can recover the original spelling of a group."""

    __slots__ = ("match", "folded", "original", "mapping")

    def __init__(self, match: re.Match[str], folded: str, original: str,
                 mapping: list[int]) -> None:
        self.match = match
        self.folded = folded
        self.original = original
        self.mapping = mapping

    def folded_group(self, name: str) -> str:
        try:
            value = self.match.group(name)
        except (IndexError, KeyError):
            return ""
        return " ".join((value or "").split())

    def group(self, name: str) -> str:
        try:
            start, end = self.match.span(name)
        except (IndexError, KeyError):
            return ""
        recovered = _source_span(self.original, self.mapping, start, end)
        return recovered if recovered.strip() else self.folded_group(name)


Builder = Callable[["_MatchView", str], dict[str, Any] | None]


@dataclass(frozen=True)
class Rule:
    """One intent pattern. The builder may reject the match by returning ``None``."""

    intent: str
    pattern: re.Pattern[str]
    build: Builder
    confidence: float = 0.9


def _compile(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern)


def _device_of(view: _MatchView, group: str = "device") -> str:
    device = clean_device(view.group(group))
    if device.casefold() in _INTERROGATIVES:
        return ""
    return device


def _int_of(text: str) -> int | None:
    if not re.fullmatch(r"\d+", text.strip()):
        return None
    return int(text.strip())


def _float_of(text: str) -> float | None:
    cleaned = re.sub(r"[,:]", ".", text.strip())
    try:
        return float(cleaned)
    except ValueError:
        return None


def _optional_label(view: _MatchView) -> str:
    return clean_label(view.group("label")) or clean_label(view.folded_group("label"))


# ── builders ──────────────────────────────────────────────────────────────


def _power_builder(match: _MatchView, language: str) -> dict[str, Any] | None:
    device = _device_of(match)
    action = match.folded_group("action").lower() or "on"
    if not device:
        return None
    if action in ("on", "off", "toggle"):
        return {"device": device, "action": action}
    return None


def _toggle_builder(match: _MatchView, language: str) -> dict[str, Any] | None:
    device = _device_of(match)
    return {"device": device, "action": "toggle"} if device else None


def _brightness_builder(match: _MatchView, language: str) -> dict[str, Any] | None:
    device = _device_of(match)
    value = _int_of(match.folded_group("value"))
    if not device or value is None or not 0 <= value <= 100:
        return None
    return {"device": device, "attribute": "brightness", "value": value}


def _auto_set_builder(match: _MatchView, language: str) -> dict[str, Any] | None:
    """``set X to N``: N ≤ 100 is brightness, 1000–12000 is colour temperature."""
    device = _device_of(match)
    value = _int_of(match.folded_group("value"))
    if not device or value is None:
        return None
    if 0 <= value <= 100:
        return {"device": device, "attribute": "brightness", "value": value}
    if 1000 <= value <= 12000:
        return {"device": device, "attribute": "temp", "value": value}
    return None


def _color_builder(match: _MatchView, language: str) -> dict[str, Any] | None:
    device = _device_of(match)
    value = match.folded_group("value").lower().lstrip("#")
    if not device or not re.fullmatch(r"[0-9a-f]{6}", value):
        return None
    return {"device": device, "attribute": "color", "value": f"#{value}"}


def _colour_temp_builder(match: _MatchView, language: str) -> dict[str, Any] | None:
    device = _device_of(match)
    value = _int_of(match.folded_group("value"))
    if not device or value is None or not 1000 <= value <= 12000:
        return None
    return {"device": device, "attribute": "temp", "value": value}


def _climate_builder(action: str) -> Builder:
    def build(match: _MatchView, language: str) -> dict[str, Any] | None:
        device = _device_of(match)
        if not device:
            return None
        raw = match.folded_group("value")
        if action == "temp":
            number = _float_of(raw)
            if number is None or not 0 <= number <= 50:
                return None
            return {"device": device, "action": "temp", "value": round(number, 1)}
        value = raw.strip()
        if not value:
            return None
        return {"device": device, "action": action, "value": value}

    return build


_VACUUM_SYNONYMS = {
    "start": "start",
    "begin": "start",
    "clean": "start",
    "pause": "pause",
    "hold": "pause",
    "stop": "stop",
    "halt": "stop",
    "dock": "dock",
    "home": "dock",
    "spot": "spot",
    "locate": "locate",
    "find": "locate",
}


def _vacuum_builder(match: _MatchView, language: str) -> dict[str, Any] | None:
    words = match.folded_group("action").lower().split()
    for word in words:
        action = _VACUUM_SYNONYMS.get(word)
        if action:
            return {"action": action}
    return None


def _fixed_vacuum(action: str) -> Builder:
    def build(match: _MatchView, language: str) -> dict[str, Any] | None:
        return {"action": action}

    return build


def _bare_power_builder(action: str) -> Builder:
    """A power command with no device yet — the engine asks for the device (IsRequested)."""

    def build(match: _MatchView, language: str) -> dict[str, Any] | None:
        return {"device": "", "action": action}

    return build


def _verb_power_builder(action: str) -> Builder:
    """A language whose power verb already encodes on/off ("allume", "eteins", "включи")."""

    def build(match: _MatchView, language: str) -> dict[str, Any] | None:
        device = _device_of(match)
        if not device:
            return None
        return {"device": device, "action": action}

    return build


def _name_builder(match: _MatchView, language: str) -> dict[str, Any] | None:
    name = clean_label(match.group("name")) or clean_label(match.folded_group("name"))
    return {"name": name} if name else None


def _cut(match: _MatchView, group: str, first: int, last: int | None = None) -> str:
    """Words *first* to *last* of a group, in the spelling that was heard."""
    return " ".join(match.group(group).split()[first:last])


def _timer_set_builder(match: _MatchView, language: str) -> dict[str, Any] | None:
    from navig_voice import when  # noqa: PLC0415 - it builds on this module

    said = match.folded_group("duration")
    found = when.duration_prefix(said, language)
    if found is None:
        seconds = when.duration(said, language)  # "set a timer for 5"
        return {"seconds": seconds, "label": _optional_label(match)} if seconds else None
    seconds, used = found
    label = _optional_label(match)
    if used < len(said.split()):
        # Words after the time name the timer only when they say so: "10 minutes for the pasta".
        rest = said.split()[used:]
        if label or rest[0] not in _LABEL_LEAD or len(rest) < 2:
            return None
        label = clean_label(_cut(match, "duration", used + 1))
    return {"seconds": seconds, "label": label}


#: What joins a time to the thing it is for.
_LABEL_LEAD = frozenset({"to", "for", "that", "about", "called", "named", "de", "d", "pour", "que", "qu", "appele",
                         "nomme", "для", "что", "чтобы", "о", "об", "про"})
_IN = frozenset({"in", "dans", "через"})


def _ask_builder(slot: str) -> Builder:
    """Everything but the time was said, so the assistant asks for it."""

    def build(match: _MatchView, language: str) -> dict[str, Any] | None:
        return {slot: ""}

    return build


def reminder_text(text: str) -> str:
    """What a time is for, without the word that joins them: "to call mum" → "call mum"."""
    words = text.split()
    while words and fold(words[0]) in _LABEL_LEAD:
        words = words[1:]
    return clean_label(" ".join(words))


#: The longest way to name a day: "the day after tomorrow".
_DAY_WORDS = 4


def _timed_label(match: _MatchView, group: str, first: tuple[Any, int], language: str) -> dict[str, Any] | None:
    """The time came first; what follows is the text, and may still name the day."""
    from navig_voice import when  # noqa: PLC0415 - it builds on this module

    time, used = first
    words = match.folded_group(group).split()
    end = len(words)
    for size in range(min(end - used - 1, _DAY_WORDS), 0, -1):  # "at 8 to call mum tomorrow"
        if words[end - size - 1] in when.ABOUT:
            continue
        dated = when.with_day(time, words[:used], words[end - size:], language)
        if dated is not None:
            time, end = dated, end - size
            break
    rest = " ".join(words[used:end])
    if when.names_a_day(rest) or when.offers_another(rest, language):
        return None
    return _alarm_slots(time, reminder_text(_cut(match, group, used, end)), language)


def _reminder_builder(kind: str) -> Builder:
    """"remind me to call mum in 10 minutes", with the time first or last.

    ``timer`` answers for a duration, ``alarm`` for a time of day.
    """

    def build(match: _MatchView, language: str) -> dict[str, Any] | None:
        from navig_voice import when  # noqa: PLC0415 - it builds on this module

        said = match.folded_group("rest")
        words = said.split()
        if kind == "timer":
            if words[0] in _IN:
                found = when.duration_prefix(" ".join(words[1:]), language)
                if found is not None:
                    if when.offers_another(" ".join(words[found[1] + 1:]), language):
                        return None
                    return {"seconds": found[0], "label": reminder_text(_cut(match, "rest", found[1] + 1))}
            for at in range(len(words) - 1, 0, -1):
                if words[at] in _IN and (seconds := when.duration(" ".join(words[at + 1:]), language, bare=False)):
                    if when.offers_another(" ".join(words[:at]), language):
                        return None
                    return {"seconds": seconds, "label": reminder_text(_cut(match, "rest", 0, at))}
            return None
        first = when.clock_prefix(said, language)
        # A bare number is a time only after "at": "remind me 2 things" is not two o'clock.
        if first is not None and not words[0].isdecimal():
            return _timed_label(match, "rest", first, language)
        for at in range(1, len(words)):
            tail = words[at:]
            if tail[0].isdecimal() or parse_number(tail[0], language) is not None:
                continue
            time = when.clock(" ".join(tail), language)
            if time is None:
                continue
            start = 0
            for size in range(min(at, _DAY_WORDS), 0, -1):  # "tomorrow to call mum at 8"
                dated = when.with_day(time, tail, words[:size], language)
                if dated is not None:
                    time, start = dated, size
                    break
            rest = " ".join(words[start:at])
            if when.names_a_day(rest) or when.offers_another(rest, language):
                return None
            return _alarm_slots(time, reminder_text(_cut(match, "rest", start, at)), language)
        return None

    return build


def _timer_cancel_builder(match: _MatchView, language: str) -> dict[str, Any] | None:
    return {"which": clean_label(match.folded_group("which"))}


def _timer_list_builder(match: _MatchView, language: str) -> dict[str, Any] | None:
    return {}


def _alarm_slots(time: Any, label: str, language: str) -> dict[str, Any]:
    slots = {"hour": time.hour, "minute": time.minute, "repeat": "daily" if time.daily else "once",
             "label": label or _default_alarm_label(language)}
    if time.weekday is not None:
        slots["weekday"] = time.weekday
    return slots if time.days is None else {**slots, "days": time.days}


def _alarm_set_builder(match: _MatchView, language: str) -> dict[str, Any] | None:
    from navig_voice import when  # noqa: PLC0415 - it builds on this module

    said = match.folded_group("time")
    found = when.clock_prefix(said, language)
    if found is None:
        return None
    time, used = found
    label = _optional_label(match)
    rest = said.split()[used:]
    if rest:
        if label or rest[0] not in _LABEL_LEAD or len(rest) < 2:
            return None
        return _timed_label(match, "time", found, language)
    return _alarm_slots(time, label, language)


def _reminders_builder(match: _MatchView, language: str) -> dict[str, Any] | None:
    """A reminder is a timer or an alarm that has a text; the skill looks at both."""
    several = re.search(r"(?:reminders|rappels|напоминания|напоминаний)$|\b(?:all|tous|все)\b", match.folded)
    return {"which": "", "reminders": "all" if several else "one"}


def _alarm_cancel_builder(match: _MatchView, language: str) -> dict[str, Any] | None:
    return {"which": clean_label(match.folded_group("which"))}


def _daily_alarm_builder(match: _MatchView, language: str) -> dict[str, Any] | None:
    """``every day at 6:45`` / ``tous les jours à 6h45`` / ``каждый день в 6:45``."""
    slots = _alarm_set_builder(match, language)
    return None if slots is None else {**slots, "repeat": "daily"}


def _alarm_list_builder(match: _MatchView, language: str) -> dict[str, Any] | None:
    return {}


def _default_alarm_label(language: str) -> str:
    return {"en": "alarm", "fr": "réveil", "ru": "будильник"}.get(language, "alarm")


def _scene_builder(match: _MatchView, language: str) -> dict[str, Any] | None:
    name = clean_label(match.folded_group("scene"))
    return {"scene": name} if name else None


def _time_builder(match: _MatchView, language: str) -> dict[str, Any] | None:
    text = match.folded
    kind = "date" if re.search(r"\b(?:date|jour|day|дата|дату|число|день|дня)\b", text) else "time"
    return {"kind": kind}


def _simple_builder(match: _MatchView, language: str) -> dict[str, Any] | None:
    return {}


# ── rule tables ───────────────────────────────────────────────────────────


def _rules_en() -> list[Rule]:
    return [
        Rule("timers.set", _compile(r"^(?:set|start|create) (?:me )?(?:a |the )?timer$"), _ask_builder("duration")),
        Rule("alarms.set", _compile(r"^(?:(?:set|create) (?:me )?(?:an |the )?alarm|wake me(?: up)?)$"),
             _ask_builder("time")),
        # timers — list and cancel before set: all three start with "timer"
        Rule("timers.list", _compile(r"^(?:list|show|what are|what is) (?:my |the )?timers?$"),
             _timer_list_builder),
        Rule("timers.list",
             _compile(r"^(?:what|which) timers? (?:are|is) (?:running|active|set)$"),
             _timer_list_builder),
        Rule("timers.list", _compile(r"^what timers (?:do i have|have i got)$"),
             _timer_list_builder),
        Rule("timers.list", _compile(r"^(?:my |the )?timers$"), _timer_list_builder),
        Rule("timers.cancel",
             _compile(r"^(?:cancel|stop|delete|clear|remove|turn off) (?:all )?(?:the |my )?timers?"
                      r"(?: (?P<which>.+))?$"),
             _timer_cancel_builder),
        Rule("timers.cancel",
             _compile(r"^(?:cancel|stop|delete|clear|remove|turn off) (?:the |my )?(?P<which>.+?) timer$"),
             _timer_cancel_builder),
        Rule("timers.list",
             _compile(r"^how (?:much time|long) (?:is |s )?(?:left|remaining|do i have left)"
                      r"(?: on (?:the |my )?(?:.+ )?timer)?$"),
             _timer_list_builder),
        Rule("timers.set",
             _compile(r"^(?:set|start|create) (?:me )?(?:a |an |the )?timer (?:for |of |in )?"
                      r"(?P<duration>.+?)(?: (?:called|named) (?P<label>.+))?$"),
             _timer_set_builder),
        Rule("timers.set",
             _compile(r"^(?:(?:set|start|create) )?(?:me )?(?:an? |the )?(?P<duration>.+?) timer"
                      r"(?: (?:called|named|for) (?P<label>.+))?$"),
             _timer_set_builder),
        Rule("timers.set",
             _compile(r"^(?:set|start|create) (?:me )?(?:an? |the |my )?(?P<label>.+?) timer (?:for |of )"
                      r"(?P<duration>.+)$"),
             _timer_set_builder),
        Rule("timers.set",
             _compile(r"^(?:a )?timer (?:for |of |in )?(?P<duration>.+?)"
                      r"(?: (?:called|named) (?P<label>.+))?$"),
             _timer_set_builder),
        Rule("timers.set",
             _compile(r"^(?:remind me|(?:set )?(?:a )?reminder) (?P<rest>.+)$"),
             _reminder_builder("timer")),
        Rule("alarms.set",
             _compile(r"^(?:remind me|(?:set )?(?:a )?reminder) (?P<rest>.+)$"),
             _reminder_builder("alarm")),
        Rule("timers.cancel",
             _compile(r"^(?:cancel|delete|clear|remove) (?:all )?(?:the |my |that )?reminders?$"), _reminders_builder),
        Rule("timers.list",
             _compile(r"^(?:(?:list|show|what are) (?:my |the )?reminders?|(?:my )?reminders|"
                      r"what reminders (?:do i have|are set))$"),
             _reminders_builder),
        # alarms
        Rule("alarms.list", _compile(r"^(?:list|show|what are|what is) (?:my |the )?alarms?$"),
             _alarm_list_builder),
        Rule("alarms.list",
             _compile(r"^(?:what|which) alarms? (?:are|is) (?:set|active)$"),
             _alarm_list_builder),
        Rule("alarms.cancel",
             _compile(r"^(?:cancel|stop|delete|clear|remove|turn off) (?:all )?(?:the |my )?alarms?"
                      r"(?: (?P<which>.+))?$"),
             _alarm_cancel_builder),
        Rule("alarms.cancel",
             _compile(r"^(?:cancel|stop|delete|clear|remove|turn off) (?:the |my )?(?P<which>.+?) alarm$"),
             _alarm_cancel_builder),
        Rule("timers.set",
             _compile(r"^(?:wake me(?: up)?|(?:set )?(?:me )?an alarm) (?P<rest>in .+)$"), _reminder_builder("timer")),
        Rule("alarms.set",
             _compile(r"^(?:set |create |put )?(?:me )?(?:an? |the )?alarm (?:for |at )?"
                      r"(?P<time>.+?)(?: (?:called|named) (?P<label>.+))?$"),
             _alarm_set_builder),
        Rule("alarms.set",
             _compile(r"^wake me(?: up)? (?:at |for )?(?P<time>.+)$"),
             _alarm_set_builder),
        Rule("alarms.set", _compile(r"^(?:every day|daily) at (?P<time>.+)$"),
             _daily_alarm_builder),
        # home: vacuum, scenes, climate
        Rule("home.vacuum",
             _compile(r"^(?P<action>spot clean|start cleaning|stop cleaning|pause cleaning|"
                      r"start|begin|pause|stop|halt|dock|spot|locate)"
                      r" (?:the )?(?:vacuum|vacuuming|cleaning|robot)$"),
             _vacuum_builder),
        Rule("home.vacuum",
             _compile(r"^(?:send|return|take) (?:the )?(?:vacuum|robot) (?:home|back|"
                      r"to its dock)$"),
             _fixed_vacuum("dock")),
        Rule("home.vacuum", _compile(r"^(?:start|begin) cleaning$"), _fixed_vacuum("start")),
        Rule("home.vacuum", _compile(r"^(?:clean|vacuum) (?:the )?(?:house|home|room)$"),
             _fixed_vacuum("start")),
        Rule("home.scene",
             _compile(r"^(?:run|start|activate|launch) (?:the )?scene (?P<scene>.+)$"),
             _scene_builder),
        Rule("home.scene",
             _compile(r"^(?:run|start|activate|launch) (?:the )?(?P<scene>.+?) scene$"),
             _scene_builder),
        Rule("home.scene", _compile(r"^scene (?P<scene>.+)$"), _scene_builder),
        Rule("home.climate",
             _compile(r"^(?:set|change) (?:the )?(?P<device>.+?) (?:mode) (?:to )?"
                      r"(?P<value>[a-z]+)$"),
             _climate_builder("mode")),
        Rule("home.climate",
             _compile(r"^(?:set|change) (?:the )?(?P<device>.+?) fan (?:to )?"
                      r"(?P<value>[a-z]+)$"),
             _climate_builder("fan")),
        Rule("home.climate",
             _compile(r"^(?:set|change) (?:the )?(?P<device>.+?) (?:temperature|temp) "
                      r"(?:to )?(?P<value>\d+(?:[.,:]\d+)?)(?: degrees?)?$"),
             _climate_builder("temp")),
        Rule("home.climate",
             _compile(r"^(?:set|change) (?:the )?(?P<device>thermostat|air conditioner|ac|"
                      r"heater) (?:to |at )(?P<value>\d+(?:[.,:]\d+)?)(?: degrees?)?$"),
             _climate_builder("temp")),
        # home: set attributes
        Rule("home.set",
             _compile(r"^(?:set|change) (?:the )?(?P<device>.+?) (?:colour temperature|"
                      r"color temperature|colour temp|color temp|temperature|temp) (?:to )?"
                      r"(?P<value>\d{4,5})(?: k| kelvin)?$"),
             _colour_temp_builder),
        Rule("home.set",
             _compile(r"^(?:set|change) (?:the )?(?P<device>.+?) (?:to |at )"
                      r"(?P<value>\d{4,5})(?: k| kelvin)$"),
             _colour_temp_builder),
        Rule("home.set",
             _compile(r"^(?:set|change) (?:the )?(?P<device>.+?) (?:colour|color) (?:to )?"
                      r"(?P<value>#?[0-9a-fA-F]{6})$"),
             _color_builder),
        Rule("home.set",
             _compile(r"^(?:set|change) (?:the )?(?P<device>.+?) brightness (?:to )?"
                      r"(?P<value>\d{1,3})(?: %| percent| per cent)?$"),
             _brightness_builder),
        Rule("home.set",
             _compile(r"^(?:set|change) (?:the )?brightness (?:of )?(?P<device>.+?) (?:to )?"
                      r"(?P<value>\d{1,3})(?: %| percent)?$"),
             _brightness_builder),
        Rule("home.set",
             _compile(r"^(?:dim|brighten) (?:the )?(?P<device>.+?) (?:to )?"
                      r"(?P<value>\d{1,3})(?: %| percent)?$"),
             _brightness_builder),
        Rule("home.set",
             _compile(r"^(?:set|change) (?:the )?(?P<device>.+?) (?:to |at )"
                      r"(?P<value>\d{1,5})(?: %| percent)?$"),
             _auto_set_builder),
        # home: power (specific forms, then object-first, then the trailing on/off)
        Rule("home.power",
             _compile(r"^(?:turn|switch|power|put) (?P<action>on|off) (?:the )?(?P<device>.+)$"),
             _power_builder),
        Rule("home.power",
             _compile(r"^(?:turn|switch|power) (?:the )?(?P<device>.+?) (?:to )?"
                      r"(?P<action>on|off)$"),
             _power_builder),
        Rule("home.power",
             _compile(r"^(?P<action>on|off) (?:the )?(?P<device>.+)$"),
             _power_builder),
        Rule("home.power", _compile(r"^(?:toggle|flip) (?:the )?(?P<device>.+)$"),
             _toggle_builder),
        Rule("home.power", _compile(r"^(?:turn|switch|power) on$"),
             _bare_power_builder("on")),
        Rule("home.power", _compile(r"^(?:turn|switch|power) off$"),
             _bare_power_builder("off")),
        Rule("home.power",
             _compile(r"^(?P<device>[a-z0-9 ]+?) (?P<action>on|off)$"), _power_builder, 0.7),
        # status / time / help / persona
        Rule("status",
             _compile(r"^(?:home )?status(?: report)?$"), _simple_builder),
        Rule("status",
             _compile(r"^what (?:s|is) (?:the )?(?:home )?status$"), _simple_builder),
        Rule("status", _compile(r"^how (?:s|is) (?:the )?(?:house|home)$"), _simple_builder),
        Rule("status", _compile(r"^(?:check|how is) (?:the )?(?:house|home)$"), _simple_builder),
        Rule("status", _compile(r"^is everything (?:ok|okay)$"), _simple_builder),
        Rule("time",
             _compile(r"^(?:what (?:s|is) the time|what time is it|time|the time)(?: now| right now)?$"),
             _time_builder),
        Rule("time",
             _compile(r"^(?:what (?:s|is) (?:the date|today s date)|what day is (?:it|today)|date|the date)"
                      r"(?: today)?$"),
             _time_builder),
        Rule("help",
             _compile(r"^(?:help|what can you do|what can i say|what can i ask|commands)$"),
             _simple_builder),
        Rule("persona.identity",
             _compile(r"^(?:who are you|what are you|what (?:s|is) your name|your name)$"),
             _simple_builder),
        Rule("persona.greet",
             _compile(r"^(?:hello|hi|hey|good morning|good afternoon|good evening)$"),
             _simple_builder),
        Rule("persona.thanks", _compile(r"^(?:thank you|thanks|thank you very much)$"),
             _simple_builder),
        Rule("profile.set_name",
             _compile(r"^(?:call me|my name is|i am called) (?P<name>.+)$"), _name_builder),
    ]


def _rules_fr() -> list[Rule]:
    return [
        Rule("timers.set",
             _compile(r"^(?:mets|met|lance|demarre|cree|regle|programme) (?:moi )?(?:un |le )?minuteur$"),
             _ask_builder("duration")),
        Rule("alarms.set",
             _compile(r"^(?:(?:mets|met|regle|programme) (?:moi )?(?:une? |le |l )?(?:reveil|alarme)|reveille moi)$"),
             _ask_builder("time")),
        Rule("timers.list",
             _compile(r"^(?:liste|affiche|quels sont|quelles sont) (?:les |mes )?minuteurs?$"),
             _timer_list_builder),
        Rule("timers.list", _compile(r"^(?:mes |les )?minuteurs?$"), _timer_list_builder),
        Rule("timers.cancel",
             _compile(r"^(?:annule|annuler|supprime|supprimer|arrete|arreter|efface|effacer|eteins|coupe) "
                      r"(?:tous )?(?:le |les |mon |mes )?minuteurs?(?: (?P<which>.+))?$"),
             _timer_cancel_builder),
        Rule("timers.set",
             _compile(r"^(?:mets |met |lance |demarre |cree |creer |regle |programme )?(?:moi )?(?:un |le )?minuteur "
                      r"(?:de |pour |dans )?(?P<duration>.+?)"
                      r"(?: (?:pour|appele|nomme) (?P<label>.+))?$"),
             _timer_set_builder),
        Rule("timers.set",
             _compile(r"^(?:rappelle moi|rappel) (?P<rest>.+)$"), _reminder_builder("timer")),
        Rule("alarms.set",
             _compile(r"^(?:rappelle moi|rappel) (?P<rest>.+)$"), _reminder_builder("alarm")),
        Rule("timers.list",
             _compile(r"^(?:combien de temps (?:reste t il|il reste)|il reste combien de temps)"
                      r"(?: (?:sur|au|pour) .+)?$"),
             _timer_list_builder),
        Rule("timers.cancel",
             _compile(r"^(?:annule|supprime|efface) (?:tous )?(?:le |les |mon |mes |ce )?rappels?$"), _reminders_builder),
        Rule("timers.list",
             _compile(r"^(?:(?:liste|affiche|quels sont) )?(?:les |mes )?rappels$"), _reminders_builder),
        Rule("alarms.list", _compile(r"^(?:liste|affiche) (?:les |mes )?reveils?$"),
             _alarm_list_builder),
        Rule("alarms.cancel",
             _compile(r"^(?:annule|supprime|efface|arrete|eteins|desactive|coupe) (?:tous )?"
                      r"(?:le |la |l |les |mon |mes )?(?:reveil|alarme)s?"
                      r"(?: (?P<which>.+))?$"),
             _alarm_cancel_builder),
        Rule("timers.set",
             _compile(r"^(?:reveille moi|(?:mets |met )?(?:un reveil|une alarme)) (?P<rest>dans .+)$"),
             _reminder_builder("timer")),
        Rule("alarms.set",
             _compile(r"^(?:mets |met |regle |programme )?(?:moi )?(?:une? |le |l )?(?:reveil|alarme) (?:a |pour )?"
                      r"(?P<time>.+?)(?: (?:pour|appele|nomme) (?P<label>.+))?$"),
             _alarm_set_builder),
        Rule("alarms.set", _compile(r"^(?:reveille moi) (?:a )?(?P<time>.+)$"),
             _alarm_set_builder),
        Rule("alarms.set", _compile(r"^(?:tous les jours|chaque jour) (?:a )?(?P<time>.+)$"),
             _daily_alarm_builder),
        Rule("home.vacuum",
             _compile(r"^(?:demarre|demarrer|lance|lancer|commence|commencer) "
                      r"(?:le |la |l )?(?:robot|aspirateur)$"),
             _fixed_vacuum("start")),
        Rule("home.vacuum",
             _compile(r"^(?:arrete|arreter|stop) (?:le |la |l )?(?:robot|aspirateur)$"),
             _fixed_vacuum("stop")),
        Rule("home.vacuum",
             _compile(r"^(?:pause|mets en pause|mettre en pause) "
                      r"(?:le |la |l )?(?:robot|aspirateur)$"),
             _fixed_vacuum("pause")),
        Rule("home.vacuum",
             _compile(r"^(?:renvoie|renvoyer|retourne|retourner) (?:le |la |l )?"
                      r"(?:robot|aspirateur) (?:a sa base|a la base|sur sa base)$"),
             _fixed_vacuum("dock")),
        Rule("home.vacuum", _compile(r"^(?:aspire|aspirer|nettoie|nettoyer)$"),
             _fixed_vacuum("start")),
        Rule("home.scene",
             _compile(r"^(?:lance|lancer|demarre|demarrer|active|activer) (?:la )?scene "
                      r"(?P<scene>.+)$"),
             _scene_builder),
        Rule("home.scene", _compile(r"^scene (?P<scene>.+)$"), _scene_builder),
        Rule("home.climate",
             _compile(r"^(?:mets|met|regle|regler|change|changer) (?:la |le )?"
                      r"(?P<device>clim|climatisation|chauffage|humidificateur) "
                      r"(?:a |sur )(?P<value>\d+(?:[.,:]\d+)?)(?: degres?)?$"),
             _climate_builder("temp")),
        Rule("home.climate",
             _compile(r"^(?:mets|met|regle|regler|change) (?:la )?temperature "
                      r"(?:de |du |de la )?(?P<device>.+?) (?:a |sur )"
                      r"(?P<value>\d+(?:[.,:]\d+)?)(?: degres?)?$"),
             _climate_builder("temp")),
        Rule("home.climate",
             _compile(r"^(?:mets|met|regle|regler) (?:le )?mode (?:de |du |de la )?"
                      r"(?P<device>.+?) (?:sur |a )(?P<value>[a-z]+)$"),
             _climate_builder("mode")),
        Rule("home.climate",
             _compile(r"^(?:mets|met|regle|regler) (?:la )?ventilation (?:de |du |de la )?"
                      r"(?P<device>.+?) (?:sur |a )(?P<value>[a-z]+)$"),
             _climate_builder("fan")),
        Rule("home.set",
             _compile(r"^(?:regle|regler|mets|met|change|changer|ajuste|ajuster) "
                      r"(?:la |le |les |l )?(?P<device>.+?) (?:a |sur )"
                      r"(?P<value>\d{4,5})(?: k| kelvin)$"),
             _colour_temp_builder),
        Rule("home.set",
             _compile(r"^(?:regle|regler|mets|met|change|changer) (?:la )?luminosite "
                      r"(?:de |du |de la )?(?P<device>.+?) (?:a |sur )"
                      r"(?P<value>\d{1,3})(?: %| pour cent)?$"),
             _brightness_builder),
        Rule("home.set",
             _compile(r"^(?:regle|regler|mets|met|change|changer) (?:la )?couleur "
                      r"(?:de |du |de la )?(?P<device>.+?) (?:a |sur )"
                      r"(?P<value>#?[0-9a-fA-F]{6})$"),
             _color_builder),
        Rule("home.set",
             _compile(r"^(?:regle|regler|mets|met|change|changer) (?:la )?temperature "
                      r"(?:de couleur )?(?:de |du |de la )?(?P<device>.+?) (?:a |sur )"
                      r"(?P<value>\d{4,5})(?: k| kelvin)?$"),
             _colour_temp_builder),
        Rule("home.set",
             _compile(r"^(?:regle|regler|mets|met|change|changer|ajuste|ajuster) "
                      r"(?:la |le |les |l )?(?P<device>.+?) (?:a |sur )"
                      r"(?P<value>\d{1,5})(?: %| pour cent)?$"),
             _auto_set_builder),
        Rule("home.power",
             _compile(r"^(?:allume|allumer|active|activer|demarre|demarrer) "
                      r"(?:la |le |les |l )?(?P<device>.+)$"),
             _verb_power_builder("on")),
        Rule("home.power",
             _compile(r"^(?:eteins|eteindre|desactive|desactiver|coupe|couper|arrete|arreter) "
                      r"(?:la |le |les |l )?(?P<device>.+)$"),
             _verb_power_builder("off")),
        Rule("home.power",
             _compile(r"^(?:mets|met) (?:la |le |les |l )?(?P<device>.+?) "
                      r"(?:en marche|allume|allumee)$"),
             _verb_power_builder("on")),
        Rule("home.power",
             _compile(r"^(?:mets|met) (?:la |le |les |l )?(?P<device>.+?) "
                      r"(?:eteint|eteinte|hors service)$"),
             _verb_power_builder("off")),
        Rule("home.power",
             _compile(r"^(?:bascule|basculer|toggle) (?:la |le |les |l )?(?P<device>.+)$"),
             _toggle_builder),
        Rule("home.power", _compile(r"^(?:allume|allumer)$"), _bare_power_builder("on")),
        Rule("home.power", _compile(r"^(?:eteins|eteindre|arrete|arreter)$"),
             _bare_power_builder("off")),
        Rule("status", _compile(r"^(?:statut|etat)(?: de la maison| du domicile)?$"),
             _simple_builder),
        Rule("status", _compile(r"^(?:comment va la maison|la maison va bien|tout va bien)$"),
             _simple_builder),
        Rule("time", _compile(r"^(?:quelle heure est il|il est quelle heure|quelle heure|l heure)$"), _time_builder),
        Rule("time", _compile(r"^(?:quelle date|la date|quelle est la date|quel jour (?:sommes nous|est on)|"
                               r"on est quel jour)(?: aujourd hui)?$"),
             _time_builder),
        Rule("help", _compile(r"^(?:aide|help|que peux tu faire|quoi faire|commandes)$"),
             _simple_builder),
        Rule("persona.identity",
             _compile(r"^(?:qui es tu|comment tu t appelles|ton nom)$"), _simple_builder),
        Rule("persona.greet", _compile(r"^(?:bonjour|salut|bonsoir|coucou)$"), _simple_builder),
        Rule("persona.thanks", _compile(r"^(?:merci|merci beaucoup)$"), _simple_builder),
        Rule("profile.set_name",
             _compile(r"^(?:appelle moi|je m appelle|mon nom est) (?P<name>.+)$"),
             _name_builder),
    ]


def _rules_ru() -> list[Rule]:
    return [
        Rule("timers.set", _compile(r"^(?:поставь|установи|запусти|создай|заведи|включи) (?:мне )?таймер$"),
             _ask_builder("duration")),
        Rule("alarms.set",
             _compile(r"^(?:(?:поставь|установи|создай|заведи|включи) (?:мне )?будильник|разбуди(?: меня)?)$"),
             _ask_builder("time")),
        Rule("timers.list",
             _compile(r"^(?:список|покажи|какие) (?:у меня )?таймер\S*$"), _timer_list_builder),
        Rule("timers.list", _compile(r"^(?:мои |все )?таймер\S*$"), _timer_list_builder),
        Rule("timers.list",
             _compile(r"^сколько (?:времени )?(?:еще )?(?:осталось|остается)(?: (?:на|до) .+)?$"),
             _timer_list_builder),
        Rule("timers.cancel",
             _compile(r"^(?:отмени|отменить|убери|убрать|удали|удалить|сбрось|останови|выключи|отключи|стоп) "
                      r"(?:все |мой |мои )?таймер\S*(?: (?P<which>.+))?$"),
             _timer_cancel_builder),
        Rule("timers.set",
             _compile(r"^(?:поставь |установи |запусти |создай |заведи |включи )?(?:мне )?(?:таймер) "
                      r"(?:на |через )?(?P<duration>.+?)"
                      r"(?: (?:для|под названием) (?P<label>.+))?$"),
             _timer_set_builder),
        Rule("timers.set",
             _compile(r"^(?:напомни|напоминание)(?: мне)? (?P<rest>.+)$"), _reminder_builder("timer")),
        Rule("alarms.set",
             _compile(r"^(?:напомни|напоминание)(?: мне)? (?P<rest>.+)$"), _reminder_builder("alarm")),
        Rule("timers.cancel",
             _compile(r"^(?:отмени|отменить|убери|удали|удалить) (?:все |мои |мое |это )?напоминани[ея]$"),
             _reminders_builder),
        Rule("timers.list",
             _compile(r"^(?:(?:список|покажи|какие) )?(?:у меня )?(?:мои )?напоминани[йя]$"), _reminders_builder),
        Rule("alarms.list", _compile(r"^(?:список|покажи|какие) (?:у меня )?будильник\S*$"),
             _alarm_list_builder),
        Rule("alarms.cancel",
             _compile(r"^(?:отмени|отменить|убери|убрать|удали|удалить|останови|выключи|отключи|стоп) "
                      r"(?:все |мой |мои )?будильник\S*(?: (?P<which>.+))?$"),
             _alarm_cancel_builder),
        Rule("timers.set",
             _compile(r"^(?:разбуди(?: меня)?|(?:поставь |заведи )?(?:мне )?будильник) (?P<rest>через .+)$"),
             _reminder_builder("timer")),
        Rule("alarms.set",
             _compile(r"^(?:поставь |установи |создай |заведи |включи )?(?:мне )?(?:будильник) "
                      r"(?:на |в )?(?P<time>.+?)(?: (?:для|под названием) (?P<label>.+))?$"),
             _alarm_set_builder),
        Rule("alarms.set", _compile(r"^(?:разбуди(?: меня)?) (?P<time>.+)$"),
             _alarm_set_builder),
        Rule("alarms.set", _compile(r"^(?:каждый день) (?:в )?(?P<time>.+)$"),
             _daily_alarm_builder),
        Rule("home.vacuum",
             _compile(r"^(?:запусти|запустить|начни|начать|включи) "
                      r"(?:робот пылесос|робот|пылесос|уборку|уборка)$"),
             _fixed_vacuum("start")),
        Rule("home.vacuum",
             _compile(r"^(?:останови|остановить|стоп) (?:робот пылесос|робот|пылесос|уборку)$"),
             _fixed_vacuum("stop")),
        Rule("home.vacuum",
             _compile(r"^(?:пауза|приостанови|приостановить) "
                      r"(?:робот пылесос|робот|пылесос|уборку)$"),
             _fixed_vacuum("pause")),
        Rule("home.vacuum",
             _compile(r"^(?:отправь|верни|отправить|вернуть) (?:робот пылесос|робот|пылесос) "
                      r"(?:на базу|на док|на зарядку|на станцию)$"),
             _fixed_vacuum("dock")),
        Rule("home.vacuum",
             _compile(r"^(?:уберись|пропылесось)(?: в (?:комнате|доме|квартире))?$"),
             _fixed_vacuum("start")),
        Rule("home.scene",
             _compile(r"^(?:запусти|запустить|включи) сцену (?P<scene>.+)$"), _scene_builder),
        Rule("home.scene", _compile(r"^сцена (?P<scene>.+)$"), _scene_builder),
        Rule("home.climate",
             _compile(r"^(?:установи|поставь|сделай|измени) (?:температуру )?"
                      r"(?P<device>кондиционер\S*|обогревател\S*|увлажнител\S*|термостат\S*) "
                      r"(?:на )?(?P<value>\d+(?:[.,:]\d+)?)(?: градус\S*)?$"),
             _climate_builder("temp")),
        Rule("home.climate",
             _compile(r"^(?:установи|поставь|сделай) (?:режим )?(?:у |для )?"
                      r"(?P<device>.+?) (?:режим |на )(?P<value>[a-zа-я]+)$"),
             _climate_builder("mode")),
        Rule("home.set",
             _compile(r"^(?:установи|поставь|сделай|измени|поменяй) "
                      r"(?:яркость )?(?P<device>.+?) (?:на )?"
                      r"(?P<value>\d{1,3})(?: %| процент(?:ов|а)?)?$"),
             _brightness_builder),
        Rule("home.set",
             _compile(r"^(?:установи|поставь|сделай|измени) яркость (?:у |для )?"
                      r"(?P<device>.+?) (?:на )?(?P<value>\d{1,3})(?: %)?$"),
             _brightness_builder),
        Rule("home.set",
             _compile(r"^(?:установи|поставь|сделай|измени) цвет (?:у |для )?"
                      r"(?P<device>.+?) (?:на )?(?P<value>#?[0-9a-fA-F]{6})$"),
             _color_builder),
        Rule("home.set",
             _compile(r"^(?:установи|поставь|сделай|измени) (?:цветовую температуру|"
                      r"температуру) (?:у |для )?(?P<device>.+?) (?:на )?"
                      r"(?P<value>\d{4,5})(?: k| кельвин\S*)?$"),
             _colour_temp_builder),
        Rule("home.set",
             _compile(r"^(?:установи|поставь|сделай|измени) (?:температуру )?(?:у |для )?"
                      r"(?P<device>.+?) (?:на )?(?P<value>\d{1,5})$"),
             _auto_set_builder),
        Rule("home.power",
             _compile(r"^(?:включи|включить|вруби|запусти) (?:ка )?(?P<device>.+)$"),
             _verb_power_builder("on")),
        Rule("home.power",
             _compile(r"^(?:выключи|выключить|отключи|отключить|погаси|погасить) "
                      r"(?P<device>.+)$"),
             _verb_power_builder("off")),
        Rule("home.power", _compile(r"^(?:переключи|переключить) (?P<device>.+)$"),
             _toggle_builder),
        Rule("home.power", _compile(r"^(?:включи|включить)$"), _bare_power_builder("on")),
        Rule("home.power", _compile(r"^(?:выключи|выключить|отключи|отключить)$"),
             _bare_power_builder("off")),
        Rule("home.power", _compile(r"^(?:переключи|переключить)$"),
             _bare_power_builder("toggle")),
        Rule("status", _compile(r"^(?:статус|состояние)(?: дома)?$"), _simple_builder),
        Rule("status", _compile(r"^(?:что с домом|как дом|как дела дома|все хорошо)$"),
             _simple_builder),
        Rule("time", _compile(r"^(?:который (?:сейчас )?час|сколько (?:сейчас )?времени|время|сколько время)"
                              r"(?: сейчас)?$"), _time_builder),
        Rule("time", _compile(r"^(?:какое (?:сейчас )?время|какая (?:сейчас )?дата|"
                              r"какое сегодня число|какой сегодня день(?: недели)?|"
                              r"какое число(?: сегодня)?|какой день(?: сегодня)?)$"), _time_builder),
        Rule("help", _compile(r"^(?:помощь|помоги|что ты умеешь|команды)$"), _simple_builder),
        Rule("persona.identity", _compile(r"^(?:кто ты|как тебя зовут)$"), _simple_builder),
        Rule("persona.greet",
             _compile(r"^(?:привет|здравствуй|здорово|добрый день|доброе утро)$"),
             _simple_builder),
        Rule("persona.thanks", _compile(r"^(?:спасибо|благодарю)$"), _simple_builder),
        Rule("profile.set_name",
             _compile(r"^(?:зови меня|меня зовут|мое имя) (?P<name>.+)$"), _name_builder),
    ]


RULES: dict[str, list[Rule]] = {
    "en": _rules_en(),
    "fr": _rules_fr(),
    "ru": _rules_ru(),
}


def _strip_leading_politeness(text: str) -> str:
    lowered = text.casefold()
    for prefix in ("please ", "s il te plait ", "s il vous plait ", "пожалуйста ", "hey "):
        if lowered.startswith(prefix):
            return text[len(prefix):].lstrip()
    return text


def _strip_trailing_politeness(text: str) -> str:
    lowered = text.casefold()
    for suffix in (" please", " s il te plait", " s il te plaît", " s il vous plait", " s il vous plaît",
                   " пожалуйста"):
        if lowered.endswith(suffix):
            return text[: -len(suffix)].rstrip()
    return text


def parse(text: str, language: str | None = "auto") -> Parsed:
    """Normalise *text*, detect its language, and match it against the intent rules."""
    raw = str(text or "")
    cleaned = _strip_trailing_politeness(_strip_leading_politeness(normalize(raw)))
    lang = resolve_language(language, cleaned)
    if not cleaned:
        return Parsed(UNKNOWN_INTENT, lang, {}, 0.0, "", raw)
    from navig_voice import phrases  # noqa: PLC0415 - it builds on this module

    assistant = phrases.match(raw, lang)
    if assistant is not None:
        return assistant
    folded, mapping = fold_map(cleaned)
    if not folded.strip():
        return Parsed(UNKNOWN_INTENT, lang, {}, 0.0, cleaned, raw)
    for code in (lang, *[item for item in LANGUAGES if item != lang]):
        for rule in RULES[code]:
            matched = rule.pattern.search(folded)
            if matched is None:
                continue
            view = _MatchView(matched, folded, cleaned, mapping)
            try:
                slots = rule.build(view, code)
            except (TypeError, ValueError):
                slots = None
            if slots is None:
                continue
            return Parsed(rule.intent, lang, slots, rule.confidence, folded, raw)
    return Parsed(UNKNOWN_INTENT, lang, {}, 0.0, folded, raw)
