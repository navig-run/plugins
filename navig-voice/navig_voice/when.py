"""Spoken durations and clock times: understood whole, or not at all.

A timer that is quietly wrong is worse than one that was refused: "wake me at half past
seven" must never become 7:00 because only the "seven" was understood. So both readers walk
the words from left to right and account for every one of them. A word they do not know ends
the reading; :func:`duration` and :func:`clock` then answer ``None``, while
:func:`duration_prefix` hands back what is left, which is how a reminder gets its text.

Input is folded text (lowercase, no accents, ``7.30`` already written ``7:30``).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from navig_voice import nlu

_UNITS = {
    1: "s sec secs second seconds seconde secondes с сек секунда секунды секунд секунду",
    60: "m min mins minute minutes м мин минута минуты минут минуту минутку",
    3600: "h hr hrs hour hours heure heures ч час часа часов часик",
}
UNIT_SECONDS: dict[str, int] = {word: size for size, words in _UNITS.items() for word in words.split()}
#: Russian names one unit without a number: "на час", "через минуту".
_BARE_UNITS = frozenset({"час", "часик", "минуту", "минутку", "секунду"})
_HOURS = frozenset(_UNITS[3600].split())
_MINUTES = frozenset(_UNITS[60].split())
_AND = frozenset({"and", "et", "и"})

#: Whole phrases with a fixed length, longest first.
_FIXED = sorted(
    ((tuple(phrase.split()), seconds) for phrases, seconds in (
        (("half an hour", "a half hour", "half hour", "une demi heure", "demi heure", "полчаса", "пол часа"), 1800),
        (("three quarters of an hour", "trois quarts d heure", "trois quart d heure"), 2700),
        (("a quarter of an hour", "quarter of an hour", "a quarter hour", "quarter hour", "un quart d heure",
          "quart d heure", "четверть часа"), 900),
        (("half a minute", "half minute", "une demi minute", "demi minute", "полминуты", "пол минуты"), 30),
        (("полтора часа",), 5400),
        (("полторы минуты", "полтора минуты"), 90),
    ) for phrase in phrases),
    key=lambda item: -len(item[0]),
)

_HUNDREDS = {"en": {"hundred": 100}, "fr": {"cent": 100, "cents": 100},
             "ru": {"сто": 100, "двести": 200, "триста": 300}}
#: A number inside a longer phrase may agree with a feminine noun.
_FEMININE = {"une": 1, "одна": 1, "одну": 1, "две": 2}


def _tokens(text: str) -> list[str]:
    """Words, with "1h30" and "7pm" taken apart; "7:30" stays one word."""
    text = re.sub(r"(?<=\d)(?=[^\W\d_])|(?<=[^\W\d_])(?=\d)", " ", text)
    return text.split()


def _small(words: list[str], at: int, language: str) -> tuple[int, int] | None:
    """A number up to 99 in words, longest phrase first ("quatre vingt dix sept")."""
    table = nlu.NUMBER_WORDS[language]
    for span in (4, 3, 2, 1):
        part = words[at:at + span]
        if len(part) < span:
            continue
        value = table.get(" ".join(part))
        if value is None and part[-1] in _FEMININE:
            plain = {1: {"fr": "un", "ru": "один"}, 2: {"ru": "два"}}[_FEMININE[part[-1]]].get(language)
            value = table.get(" ".join([*part[:-1], plain])) if plain else None
        if value is not None:
            return value, at + span
    return None


def _number(words: list[str], at: int, language: str) -> tuple[int, int] | None:
    if at >= len(words):
        return None
    if words[at].isdecimal():
        return int(words[at]), at + 1
    hundreds = _HUNDREDS[language]
    total, end = 0, at
    if words[at] in hundreds:
        total, end = hundreds[words[at]], at + 1
    else:
        first = _small(words, at, language)
        if first is None:
            return None
        value, end = first
        if language == "ru" or end >= len(words) or words[end] not in hundreds or not 1 <= value <= 9:
            return first
        total, end = value * 100, end + 1
    rest = end + 1 if language == "en" and end < len(words) and words[end] == "and" else end
    more = _small(words, rest, language)
    return (total + more[0], more[1]) if more is not None else (total, end)


def _starts(words: list[str], at: int, phrase: str) -> int:
    """The position after *phrase*, or 0 when it is not there."""
    part = phrase.split()
    return at + len(part) if words[at:at + len(part)] == part else 0


def _one_part(words: list[str], at: int, language: str) -> tuple[int, int, int] | None:
    """One "number unit" group as ``(seconds, unit, next word)``."""
    for phrase, seconds in _FIXED:
        if tuple(words[at:at + len(phrase)]) == phrase:
            return seconds, 0, at + len(phrase)
    if at < len(words) and words[at] in _BARE_UNITS:
        unit = UNIT_SECONDS[words[at]]
        return unit, unit, at + 1
    half = 0
    decimal = re.fullmatch(r"(\d+):(\d)", words[at]) if at < len(words) else None
    if decimal:  # "1.5 hours": normalisation writes the point as a colon
        value, end = float(f"{decimal[1]}.{decimal[2]}"), at + 1
    else:
        number = _number(words, at, language)
        if number is None:
            return None
        value, end = number
        after = _starts(words, end, "and a half") or _starts(words, end, "с половиной")
        if after:
            half, end = 1, after
    unit = UNIT_SECONDS.get(words[end]) if end < len(words) else None
    if unit is None:
        return None
    end += 1
    if not half:
        for phrase, share in (("and a half", 2), ("et demie", 2), ("et demi", 2), ("с половиной", 2),
                              ("and a quarter", 4), ("et quart", 4)):
            after = _starts(words, end, phrase)
            # "an hour and a half hour…" is not a half: the next word must not be a unit.
            if after and not (after < len(words) and words[after] in UNIT_SECONDS):
                return int(value * unit) + unit // share, 0, after
    return int(value * unit) + half * unit // 2, unit, end


def _duration_at(words: list[str], at: int, language: str) -> tuple[int, int] | None:
    total, last, end = 0, 0, at
    while True:
        begin = end + 1 if total and end < len(words) and words[end] in _AND else end
        part = _one_part(words, begin, language)
        if part is None or (total and (not last or (part[1] or 60) >= last)):
            break
        total, last, end = total + part[0], part[1], part[2]
    if last > 1:  # "une heure trente", "1h30", "two minutes thirty"
        rest = _number(words, end, language)
        if rest is not None and rest[0] < 60 and (rest[1] >= len(words) or words[rest[1]] not in UNIT_SECONDS):
            total, end = total + rest[0] * last // 60, rest[1]
    return (total, end) if total > 0 else None


_DURATION_LEAD = frozenset({"for", "of", "in", "about", "the", "de", "d", "du", "pour", "dans", "environ",
                            "на", "через", "примерно"})


def _lead(words: list[str]) -> int:
    at = 0
    while at < len(words) and words[at] in _DURATION_LEAD:
        at += 1
    if at + 1 < len(words) and words[at] in ("a", "an") and words[at + 1][0].isdigit():
        at += 1  # "a 5 minute timer"
    return at


def duration_prefix(text: str, language: str = "auto") -> tuple[int, int] | None:
    """``(seconds, words used)`` for a duration that *text* begins with.

    The count refers to the words of *text* as given, so the caller can cut the original.
    """
    given = text.split()
    best: tuple[int, int] | None = None
    for count in range(len(given), 0, -1):
        seconds = duration(" ".join(given[:count]), language, bare=False)
        if seconds is not None:
            best = (seconds, count)
            break
    return best


def duration(text: str, language: str = "auto", *, bare: bool = True) -> int | None:
    """Seconds, when every word of *text* belongs to one duration."""
    words = _tokens(text)
    at = _lead(words)
    if at >= len(words):
        return None
    for code in nlu._language_order(None if language == "auto" else language, text):
        found = _duration_at(words, at, code)
        if found is not None and found[1] == len(words):
            return found[0]
        if bare:  # "set a timer for 5" means minutes
            number = _number(words, at, code)
            if number is not None and number[1] == len(words) and number[0] > 0 and words[at] not in ("a", "an"):
                return number[0] * 60
    return None


# ── clock times ──────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Clock:
    """A wall-clock time. ``days`` counts from today, ``weekday`` from Monday; without either it
    is the next time the clock shows it."""

    hour: int
    minute: int
    days: int | None = None
    daily: bool = False
    weekday: int | None = None


_AM, _PM, _NIGHT = "am", "pm", "night"
#: Words around the time: phrase → (part of the day, days from today, every day).
_AROUND: dict[str, tuple[str, int | None, bool]] = {}
for _part, _phrases in {
    _AM: "am|a m|in the morning|morning|du matin|le matin|matin|утра|утром",
    _PM: "pm|p m|in the afternoon|in the evening|afternoon|evening|du soir|"
         "le soir|soir|de l apres midi|l apres midi|apres midi|вечера|вечером|дня|днем|"
         "после обеда",
    _NIGHT: "at night|night|de la nuit|ночи|ночью",
}.items():
    for _phrase in _phrases.split("|"):
        _AROUND[_phrase] = (_part, None, False)
for _phrase, _days in {"today": 0, "aujourd hui": 0, "сегодня": 0, "tomorrow": 1, "demain": 1, "завтра": 1,
                       "the day after tomorrow": 2, "apres demain": 2, "послезавтра": 2}.items():
    _AROUND[_phrase] = ("", _days, False)
for _phrase in ("this morning", "ce matin", "сегодня утром"):
    _AROUND[_phrase] = (_AM, 0, False)
for _phrase in ("this afternoon", "cet apres midi", "сегодня днем"):
    _AROUND[_phrase] = (_PM, 0, False)
#: Tonight runs past midnight: at 12 or 2 it is the coming night, not noon or the afternoon.
_TONIGHT = ("tonight", "this evening", "ce soir", "сегодня вечером", "сегодня ночью")
for _phrase in _TONIGHT:
    _AROUND[_phrase] = ("", 0, False)
for _phrase in ("every day", "everyday", "daily", "tous les jours", "chaque jour", "каждый день", "ежедневно"):
    _AROUND[_phrase] = ("", None, True)
for _phrase in ("every morning", "tous les matins", "chaque matin", "каждое утро"):
    _AROUND[_phrase] = (_AM, None, True)
for _phrase in ("every evening", "every night", "tous les soirs", "chaque soir", "каждый вечер"):
    _AROUND[_phrase] = (_PM, None, True)
#: Monday is 0. "Next Monday" is left out: people disagree on which one that is.
WEEKDAYS: dict[str, int] = {name: day for names in (
    "monday tuesday wednesday thursday friday saturday sunday", "lundi mardi mercredi jeudi vendredi samedi dimanche",
    "понедельник вторник среду четверг пятницу субботу воскресенье",
) for day, name in enumerate(names.split())}
_THIS_WEEKDAY = {(*lead, name): day for name, day in WEEKDAYS.items() for lead in ((), ("this",), ("ce",))}
_AROUND_WORDS = sorted(((tuple(phrase.split()), meaning) for phrase, meaning in _AROUND.items()),
                       key=lambda item: -len(item[0]))
_CLOCK_LEAD = frozenset({"at", "for", "on", "a", "pour", "vers", "в", "во", "на", "к", "during"})
_O_CLOCK = (("o", "clock"), ("oclock",), ("sharp",), ("pile",), ("ровно",))

_NOON = {"noon": 12, "midday": 12, "midi": 12, "полдень": 12, "midnight": 0, "minuit": 0, "полночь": 0}
#: "половина восьмого" is half an hour before eight.
_RU_NEXT = {word: hour for hour, word in enumerate(
    "первого второго третьего четвертого пятого шестого седьмого восьмого девятого десятого "
    "одиннадцатого двенадцатого".split(), start=1)}


def _apply_part(hour: int, part: str) -> int | None:
    if part and hour > 12:
        return hour if part != _AM else None
    if part == _AM:
        return hour % 12
    if part == _PM:
        return hour % 12 + 12
    if part == _NIGHT:
        return hour % 12 if hour % 12 < 6 else hour + 12
    return hour


def _core(words: list[str], language: str) -> tuple[int, int, int] | None:
    """``(named hour, minute, minutes to take off)`` when *words* is a time and nothing else."""
    if not words:
        return None
    digital = re.fullmatch(r"(\d{1,2}):(\d{2})", words[0])
    if digital:
        rest = words[1:]
        return (int(digital[1]), int(digital[2]), 0) if not rest or rest[0] in _HOURS and len(rest) == 1 else None
    if words[0] in _NOON:
        tail = {"": 0, "et demi": 30, "et demie": 30, "et quart": 15}.get(" ".join(words[1:]))
        return None if tail is None else (_NOON[words[0]], tail, 0)

    def hour_only(rest: list[str]) -> int | None:
        found = _core(rest, language)
        return found[0] if found is not None and found[1] == found[2] == 0 else None

    # "half past seven", "quarter to eight", "ten past six"
    for index, word in enumerate(words):
        if word in ("past", "after", "to", "before") and 0 < index < len(words) - 1:
            said = [w for w in words[:index] if w not in ("a", "minutes", "minute")]
            hour = hour_only(words[index + 1:])
            number = _number(said, 0, language) if said else None
            minutes = {"half": 30, "quarter": 15}.get(" ".join(said))
            if minutes is None and number is not None and number[1] == len(said) and number[0] < 60:
                minutes = number[0]
            if hour is None or minutes is None:
                return None
            return (hour, minutes, 0) if word in ("past", "after") else (hour, 0, minutes)
    if words[0] == "half" and len(words) == 2:
        hour = hour_only(words[1:])
        return None if hour is None else (hour, 30, 0)
    # "половина восьмого", "полвосьмого", "четверть восьмого", "без четверти восемь"
    ahead = words
    if len(words) == 1 and words[0].startswith("пол") and words[0][3:].lstrip("ь") in _RU_NEXT:
        ahead = ["пол", words[0][3:]]
    if len(ahead) == 2 and ahead[1] in _RU_NEXT and ahead[0] in ("пол", "половина", "половину", "половине", "четверть", "четверти"):
        return (_RU_NEXT[ahead[1]], 0, 45 if ahead[0].startswith("четверт") else 30)
    if words[0] == "без" and len(words) >= 3:
        if words[1] == "четверти":
            hour = hour_only(words[2:])
            return None if hour is None else (hour, 0, 15)
        genitive = {"пяти": 5, "десяти": 10, "двадцати": 20, "двадцати пяти": 25}
        for span in (2, 1):
            minutes = genitive.get(" ".join(words[1:1 + span]))
            if minutes is None and span == 1 and words[1].isdecimal():
                minutes = int(words[1])
            if minutes is not None:
                rest = words[1 + span:]
                rest = rest[1:] if rest and rest[0] in _MINUTES else rest
                hour = hour_only(rest)
                return None if hour is None or minutes >= 60 else (hour, 0, minutes)
        return None

    if words[0] == "час":  # "в час дня"
        hour, end = 1, 1
    else:
        number = _number(words, 0, language)
        if number is None:
            return None
        hour, end = number
        if end < len(words) and words[end] in _HOURS:
            end += 1
        else:
            for phrase in _O_CLOCK:
                if tuple(words[end:end + len(phrase)]) == phrase:
                    end += len(phrase)
                    break
    rest = words[end:]
    if rest and tuple(rest) in _O_CLOCK:
        rest = []
    if not rest:
        return hour, 0, 0
    fixed = {"et demie": (30, 0), "et demi": (30, 0), "et quart": (15, 0), "с половиной": (30, 0),
             "moins le quart": (0, 15), "moins quart": (0, 15)}.get(" ".join(rest))
    if fixed is not None:
        return hour, *fixed
    less = rest[0] == "moins"
    rest = rest[1:] if rest[0] in ("moins", "and", "et", "и", "oh", "o") else rest
    minutes_said = _number(rest, 0, language)
    if minutes_said is None or minutes_said[0] >= 60:
        return None
    minutes, end = minutes_said
    if minutes == 0 and end < len(rest):  # "seven zero five"
        single = _number(rest, end, language)
        if single is not None and single[0] < 10:
            minutes, end = single
    if end < len(rest) and rest[end] in _MINUTES:
        end += 1
    if end != len(rest):
        return None
    return (hour, 0, minutes) if less else (hour, minutes, 0)


def clock(text: str, language: str = "auto") -> Clock | None:
    """A wall-clock time, when every word of *text* belongs to it."""
    words = _tokens(text)
    part, days, daily, weekday, tonight = "", None, False, None, False
    changed = True
    while changed and words:
        changed = False
        if words[0] in _CLOCK_LEAD:
            words, changed = words[1:], True
            continue
        if words[-1] in ("at", "on", "a", "в", "во", "на"):  # "every day at", left after the time was cut out
            words, changed = words[:-1], True
            continue
        for size in (2, 1):
            named = [(cut, _THIS_WEEKDAY.get(tuple(end))) for cut, end in
                     ((words[:-size], words[-size:]), (words[size:], words[:size]))]
            left, day = next((pair for pair in named if pair[1] is not None), (words, None))
            if day is not None:
                if weekday is not None:
                    return None
                words, weekday, changed = left, day, True
                break
        if changed:
            continue
        for phrase, (its_part, its_days, its_daily) in _AROUND_WORDS:
            size = len(phrase)
            if tuple(words[-size:]) == phrase and not (len(words) == size and not part and its_part):
                words = words[:-size]
            elif tuple(words[:size]) == phrase:
                words = words[size:]
            else:
                continue
            if (its_part and part and its_part != part) or (its_days is not None and days not in (None, its_days)):
                return None
            part, daily, changed = its_part or part, daily or its_daily, True
            days = its_days if its_days is not None else days
            tonight = tonight or " ".join(phrase) in _TONIGHT
            break
    if weekday is not None and (days is not None or daily):
        return None
    if daily and days:  # "every day from tomorrow" would have to start later: not supported
        return None
    for code in nlu._language_order(None if language == "auto" else language, text):
        found = _core(words, code)
        if found is None:
            continue
        hour, minute, less = found
        if not 0 <= hour <= 23 and not (hour == 24 and minute == 0):
            return None
        if tonight and not part:
            part = _NIGHT if hour % 12 < 5 and hour <= 12 or hour == 24 else _PM
        if hour not in (0,) or part:
            named = _apply_part(hour % 24, part)
            if named is None:
                return None
            hour = named
        total = (hour * 60 + minute - less) % (24 * 60)
        if not 0 <= minute <= 59:
            return None
        if tonight and total < 5 * 60:
            days = None  # the next time the clock shows it, on either side of midnight
        return Clock(total // 60, total % 60, days, daily, weekday)
    return None


def clock_prefix(text: str, language: str = "auto") -> tuple[Clock, int] | None:
    """``(time, words used)`` for the longest time that *text* begins with."""
    given = text.split()
    for count in range(min(len(given), 10), 0, -1):
        found = clock(" ".join(given[:count]), language)
        if found is not None:
            return found, count
    return None


_MONTHS = ("january february march april may june july august september october november december janvier fevrier "
           "mars avril mai juin juillet aout septembre octobre novembre decembre января февраля марта апреля мая июня "
           "июля августа сентября октября ноября декабря").replace(" ", "|")
_DAY = (r"(?:(?:on|this|next|every|each|ce|le|les|chaque|tous|в|во|по|кажд\w+|следующ\w+) )*"
        rf"(?:(?:{'|'.join(WEEKDAYS)})s?|понедельникам|вторникам|средам|четвергам|пятницам|субботам|воскресеньям|"
        r"среда|пятница|суббота|(?:the day after )?tomorrow|today|aujourd hui|(?:apres )?demain|сегодня|завтра|послезавтра)"
        r"(?: prochain)?")
_SPAN = (r"(?:every|each|next|in|on|chaque|tous les|toutes les|dans|la|le|кажд\w+|следующ\w+|на следующ\w+|по|через) "
         r"(?:\w+ )?(?:weekdays?|weekends?|weeks?|days?|months?|years?|semaines?|jours?|mois|дн\w+|день|недел\w+|"
         r"месяц\w*|будн\w+|выходн\w+)(?: prochaine?)?")
_DATE = rf"(?:on )?(?:the |le )?\d+(?:st|nd|rd|th|er)?(?: of)? (?:{_MONTHS})|(?:on )?(?:{_MONTHS}) \d+(?:st|nd|rd|th)?|on the \d+(?:st|nd|rd|th)"
_ANY_DAY = rf"(?:{_DAY}|{_SPAN}|{_DATE})"
_DAY_FIRST = re.compile(rf"^{_ANY_DAY}(?= |$)")
#: "every" alone is what is left of "every Monday" once the time took the Monday.
_DAY_LAST = re.compile(rf"(?:^|(?<= ))(?:{_ANY_DAY}|every|each|next|chaque|(?:tous )?les?|кажд\w+|следующ\w+)$")
#: "at 8 to prepare for tomorrow": the day belongs to the thing, not to the reminder.
ABOUT = frozenset({"for", "about", "of", "until", "pour", "de", "jusqu", "на", "для", "про", "о", "до"})
#: Parts of today that may stand away from the hour: "remind me tonight to call mum at 8".
_TODAY_PARTS = frozenset({"tonight", "this evening", "this afternoon", "this morning", "ce soir", "ce matin",
                          "cet apres midi", "сегодня вечером", "сегодня утром", "сегодня днем", "сегодня ночью",
                          "вечером", "утром", "ночью"})


def with_day(time: Clock, clock_words: list[str], day_words: list[str], language: str = "auto") -> Clock | None:
    """*time* on the day that *day_words* name, or ``None`` when they are not a day."""
    if not day_words or day_words[0] in ABOUT:
        return None
    found = clock(" ".join([*day_words, *clock_words]), language)
    if found is None or " ".join(day_words) in _TODAY_PARTS:
        return found
    same_day = (found.days, found.daily, found.weekday) == (time.days, time.daily, time.weekday)
    return None if same_day else found


def names_a_day(text: str) -> bool:
    """Does *text* begin or end with a day that was not understood as part of the time?"""
    if _DAY_FIRST.match(text):
        return True
    last = _DAY_LAST.search(text)
    if last is None:
        return False
    before = text[:last.start()].split()
    return not before or before[-1] not in ABOUT


#: Words that offer a second time: "at seven or eight", "at 8 and at 9", "at 7 to 8".
_OR = frozenset({"or", "and", "ou", "et", "или", "либо", "и"})
_UP_TO = frozenset({"to", "till", "until"})
_AT = frozenset({"at", "a", "vers", "в", "во", "к", "in", "dans", "через"})


def offers_another(text: str, language: str = "auto") -> bool:
    """Does the *text* next to a time name a second one? Then neither may be picked."""
    words = text.split()
    if not words:
        return False
    if words[-1] in _OR:  # "at seven or", with "at eight" already cut off
        return True

    def a_time(at: int) -> bool:
        rest = words[at:]
        spoken = " ".join(rest[1:] if rest and rest[0] in _AT else rest)
        return bool(spoken) and (clock_prefix(spoken, language) or duration_prefix(spoken, language)) is not None

    if words[0] in _OR | _UP_TO and a_time(1):
        return True
    # Further on only "or at nine" counts: "to buy two or three apples" is the thing itself.
    return any(word in _OR and words[at + 1] in _AT and a_time(at + 1)
               for at, word in enumerate(words[:-2]))


__all__ = ["ABOUT", "Clock", "WEEKDAYS", "names_a_day", "offers_another", "with_day", "UNIT_SECONDS", "clock", "clock_prefix", "duration", "duration_prefix"]
