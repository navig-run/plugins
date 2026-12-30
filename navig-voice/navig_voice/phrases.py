"""What a speaker hears beyond timers and lamps: notes, PC, music, language, translation.

These rules run before the older ones in :mod:`navig_voice.nlu`, for two reasons. A note
must win over everything inside it ("write down: turn off the lights" is a note), and a
note's text is kept exactly as it was heard — the older rules work on text without
punctuation. Matching happens on folded text; slices are taken from the original.
"""

from __future__ import annotations

import re
from typing import Any

from navig_voice import nlu
from navig_voice.nlu import Parsed

NOTE_ADD = "notes.add"
NOTE_UNDO = "notes.undo"
PC_OPEN = "pc.open"
PC_VOLUME = "pc.volume"
PC_STATUS = "pc.status"
MEDIA = ("media.play", "media.pause", "media.resume", "media.next", "media.previous",
         "media.stop", "media.volume", "media.status")
SESSION_LANGUAGE = "session.language"
SESSION_STOP = "session.stop"
TRANSLATE = "chat.translate"
CHAT = "chat.ask"

#: Spoken names of the private inbox, which is not a Space.
INBOX_NAMES = frozenset({"inbox", "инбокс", "входящие", "boite de reception"})

#: Applications a voice may open: spoken names → the id the PC skill launches.
APPS = {"obs": "obs", "obs studio": "obs", "обс": "obs", "обс студио": "obs", "о б с": "obs",
        "o b s": "obs"}

#: How far one "louder" goes, in percent.
VOLUME_STEP = 15

_I = re.IGNORECASE


class _Text:
    """Folded text for matching, original text for slicing."""

    def __init__(self, original: str) -> None:
        self.original = original
        self.folded, self.mapping = nlu.fold_map(original)

    def slice(self, start: int, end: int | None = None) -> str:
        if start >= len(self.folded):
            return ""
        first = self.mapping[start]
        stop = len(self.original) if end is None or end >= len(self.folded) else self.mapping[end]
        return self.original[first:stop]


# ── notes ────────────────────────────────────────────────────────────────

_NAME = r"(?:«[^»]+»|\"[^\"]+\"|“[^”]+”|[\w][\w.\-]*)"
_NOTE_WORD_RU = r"(?:заметк|иде|мысл|запис|решени)\w*"
_NOTE_VERBS = re.compile(
    r"^(?:"
    r"запиши(?:те)?|запомни(?:те)?|"
    r"(?:сделай|добавь|создай|сохрани|оставь)(?=\s+(?:(?:в|во)\s+(?:\S+\s+){1,2})?(?:новую\s+)?"
    + _NOTE_WORD_RU + r")|"
    r"write (?:this |it )?down|note down|jot down|take (?:a )?note|make a note|remember that|"
    r"(?:save|add|create|record)(?=\s+(?:(?:to|in|into)\s+(?:\S+\s+){1,2})?(?:(?:an?|this|the|my|new)\s+)*"
    r"(?:note|idea|thought|memo|decision)\b)|"
    r"prends?(?: en)? note|notez|note|ecris|inscris|"
    r"(?:enregistre|ajoute|cree|sauvegarde)(?=\s+(?:dans\s+(?:\S+\s+){1,2})?(?:(?:une?|la|cette|nouvelle)\s+)*"
    r"(?:note|idee|pensee|memo|decision)\b)"
    r")(?![\w])", _I)
_LEAD = re.compile(r"^(?:[\s,:;.\-–—]+|(?:пожалуйста|мне|please|for me|s'il te plait|moi)(?![\w]))+", _I)
_SPACE = re.compile(
    r"^(?:в|во|to|in|into|dans)\s+(?:(?:the|my|le|la|mon|ma|мой)\s+)?"
    r"(?:(?P<explicit>проект\w*|спейс|пространство|папку|project|space|projet|espace)\s+)?"
    r"(?P<name>" + _NAME + r")(?:\s+(?P<after>project|space)\b)?", _I)
_KIND = re.compile(
    r"^(?:(?:новую|an?|this|the|my|new|une?|la|cette|nouvelle)\s+)*"
    r"(?P<kind>" + _NOTE_WORD_RU + r"|note|idea|thought|memo|decision|idee|pensee)(?![\w])", _I)
_THAT = re.compile(r"^(?:что|that|que|qu')(?![\w])", _I)
_ABOUT = re.compile(r"^(?:про|о|об|насчет|about|on|for|sur|a propos de|pour|de|d')(?![\w])\s*", _I)
_UNDO = re.compile(
    r"^(?:(?:отмени|удали|убери|сотри)\s+(?:(?:мою|последнюю|эту|предыдущую)\s+)*(?:заметку|запись|идею)|"
    r"(?:undo|delete|remove|cancel)\s+(?:(?:my|that|the|this|last)\s+)+(?:note|idea|memo)|"
    r"(?:annule|supprime|efface)\s+(?:(?:ma|la|cette|derniere)\s+)+(?:note|idee))$", _I)


def _hint(kind: str) -> str:
    kind = kind.casefold()
    if kind.startswith(("иде", "мысл")) or kind in ("idea", "thought", "idee", "pensee"):
        return "idea"
    return "decision" if kind.startswith(("решени", "decision")) else "note"


def _note(spoken: str) -> dict[str, Any] | None:
    text = _Text(spoken)
    verb = _NOTE_VERBS.match(text.folded)
    if verb is None:
        return None
    pos = verb.end()

    def skip(at: int) -> int:
        lead = _LEAD.match(text.folded[at:])
        return at + lead.end() if lead else at

    def take_space(at: int) -> tuple[int, re.Match[str] | None]:
        match = _SPACE.match(text.folded[at:])
        return (skip(at + match.end()), match) if match else (at, None)

    pos = body_start = skip(pos)
    that = _THAT.match(text.folded[pos:])
    if that:
        pos = body_start = skip(pos + that.end())
    space_match, space_at = None, pos
    if not that:
        pos, space_match = take_space(pos)
    kind_at = pos
    kind = _KIND.match(text.folded[pos:])
    after_kind = pos
    if kind:
        after_kind = skip(pos + kind.end())
        if space_match is None:
            space_at = after_kind
            after_kind, space_match = take_space(after_kind)
    rest = text.slice(after_kind).strip()
    title = rest
    if kind is None:
        body = text.slice(pos).strip()
        title = body
    else:
        about = _ABOUT.match(text.folded[after_kind:])
        if about:  # "an idea about the night stream" reads badly without its noun
            body = f"{text.slice(kind_at + kind.start('kind'), kind_at + kind.end())} {rest}"
            title = text.slice(after_kind + about.end()).strip()
        else:
            body = rest
    slots: dict[str, Any] = {"text": body, "title": title.strip(" .,:;«»\"“”")[:120],
                             "hint": _hint(kind.group("kind")) if kind else "note"}
    if space_match is not None:
        offset = space_at + space_match.start("name")
        name = text.slice(offset, space_at + space_match.end("name")).strip(" «»\"“”.")
        slots["space"] = "" if nlu.fold(name) in INBOX_NAMES else name
        slots["explicit"] = bool(space_match.group("explicit") or space_match.group("after"))
        # When no such Space exists the words were part of the note ("в понедельник …").
        slots["full_text"] = text.slice(body_start).strip()
    return slots


# ── everything else, on normalised text ──────────────────────────────────

_HOST = r"(?:\s+(?:on|sur|на)\s+(?:(?:the|my|le|la|mon|ma|l|моем|моём)\s+)?(?P<host>[\w][\w ]*?))?"
_POLITE = r"(?:\s+(?:please|пожалуйста|s il te plait))?$"
_PERCENT = r"(?P<level>\d{1,3}|[^\W\d]+(?: [^\W\d]+){0,3}?)\s*(?:%|percent|процент\w*|pour ?cent)?"
_PC_WORD = r"(?:pc|computer|компьютера|пк|du pc|de l ordinateur)"
_TYPE = (r"(?P<type>playlist|плейлист|album|альбом|song|track|песню|трек|chanson|morceau|"
         r"radio|радио|music|музыку|musique|station|станцию)")


#: Said alone after "turn on", these are music, never a lamp of that name.
_GENRE = (r"(?:jazz|rock|pop|blues|techno|house music|ambient|lofi|lo fi|hip hop|rap|reggae|classical|classique|"
          r"джаз|рок|блюз|техно|эмбиент|лоуфай|лофай|хип хоп|рэп|регги|классику)")


def _rule(intent: str, pattern: str) -> tuple[str, re.Pattern[str]]:
    return intent, re.compile(pattern + _POLITE)


_RULES = [
    _rule(PC_OPEN, r"^(?:open|launch|start|run|открой|запусти|включи|ouvres?|lances?|demarres?)\s+"
                   r"(?P<app>obs(?: studio)?|обс(?: студио)?|о б с|o b s)" + _HOST),
    # Anything else "on NEURON" is a PC request too, so it gets a clear refusal.
    _rule(PC_OPEN, r"^(?:open|launch|открой|запусти|ouvres?|lances?)\s+(?P<app>.+?)\s+(?:on|sur|на)\s+"
                   r"(?:(?:the|my|le|mon|моем)\s+)?(?P<host>neuron|нейрон\w*|pc|computer|компьютер\w*|пк|ordinateur)"),
    _rule(PC_VOLUME, r"^(?:(?:set|change)\s+)?(?:the\s+)?" + _PC_WORD + r"\s+volume(?:\s+(?:to|at))?\s+" + _PERCENT),
    _rule(PC_VOLUME, r"^(?:(?:сделай|поставь)\s+)?громкость\s+" + _PC_WORD + r"(?:\s+на)?\s+" + _PERCENT),
    _rule(PC_VOLUME, r"^(?:(?:mets|regle)\s+)?(?:le\s+)?volume\s+" + _PC_WORD + r"(?:\s+a)?\s+" + _PERCENT),
    _rule(PC_STATUS, r"^(?:is obs (?:running|open)|obs status|статус обс|obs запущен|обс запущен|"
                     r"est ce qu obs est ouvert|statut d ?obs)" + _HOST),
    _rule("media.volume", r"^(?:(?:set|change|turn)\s+)?(?:the\s+)?(?:music\s+)?volume(?:\s+(?:to|at))?\s+" + _PERCENT),
    _rule("media.volume", r"^(?:(?:сделай|поставь)\s+)?громкость(?:\s+музыки)?(?:\s+на)?\s+" + _PERCENT),
    _rule("media.volume", r"^(?:(?:mets|regle)\s+)?(?:le\s+)?volume(?:\s+de la musique)?(?:\s+a)?\s+" + _PERCENT),
    _rule("media.volume", r"^(?:(?:make it |a bit |a little |much )*(?P<up>louder)|"
                          r"turn (?:(?:it|(?:the )?(?:music|volume|radio|sound)) )?(?P<up2>up)(?: the (?:music|volume|radio|sound))?(?: a (?:bit|little))?|"
                          r"volume (?P<up3>up)|(?:сделай )?(?:чуть |немного |чуть чуть )?(?P<up4>(?:по)?громче)|"
                          r"(?P<up5>прибавь)(?: громкость| звук)?|(?:mets )?(?:un peu )?(?P<up6>plus fort)|"
                          r"(?P<up7>monte|augmente) le (?:son|volume))"),
    _rule("media.volume", r"^(?:(?:make it |a bit |a little |much )*(?P<down>quieter|softer)|"
                          r"turn (?:(?:it|(?:the )?(?:music|volume|radio|sound)) )?(?P<down2>down)(?: the (?:music|volume|radio|sound))?(?: a (?:bit|little))?|"
                          r"volume (?P<down3>down)|(?:сделай )?(?:чуть |немного |чуть чуть )?(?P<down4>(?:по)?тише)|"
                          r"(?P<down5>убавь)(?: громкость| звук)?|(?:mets )?(?:un peu )?(?P<down6>moins fort)|"
                          r"(?P<down7>baisse|diminue) le (?:son|volume))"),
    _rule(SESSION_STOP, r"^(?P<stop>stop|stop it|be quiet|quiet|silence|shut up|enough|стоп|хватит|тихо|замолчи|"
                        r"arrete|arrete toi|tais toi|ca suffit)"),
    _rule(SESSION_STOP, r"^(?:cancel|cancel that|never mind|nevermind|отмена|отмени|не надо|annule|laisse tomber)"),
    _rule("media.pause", r"^(?:pause(?: (?:the )?(?:music|song|media|playback|radio))?|"
                         r"(?:поставь (?:музыку )?на паузу|пауза|приостанови(?: музыку)?)|"
                         r"(?:mets (?:la musique )?en pause|pause la musique))" + _HOST),
    _rule("media.resume", r"^(?:resume(?: (?:the )?(?:music|song|playback))?|continue (?:the music|playing)|"
                          r"продолжи(?: (?:музыку|воспроизведение))?|продолжай|reprends(?: la (?:musique|lecture))?)"),
    _rule("media.next", r"^(?:(?:play )?(?:the )?next(?: (?:song|track|one))?|skip(?: (?:this )?(?:song|track))?|"
                        r"следующ(?:ая|ий|ую)(?: (?:песн\w+|трек))?|"
                        r"(?:chanson|morceau|piste) suivante?|suivante?|дальше|далее)"),
    _rule("media.previous", r"^(?:(?:play )?(?:the )?previous(?: (?:song|track|one))?|предыдущ(?:ая|ий|ую)(?: (?:песн\w+|трек))?|"
                            r"(?:chanson|morceau|piste) precedente?|precedente?)"),
    _rule("media.stop", r"^(?:(?:stop|turn off) (?:the )?(?:music|radio|playback)|"
                        r"(?:останови|выключи|стоп) (?:музыку|радио)|"
                        r"(?:arrete|coupe|eteins) la (?:musique|radio))"),
    _rule("media.status", r"^(?:what(?: s| is) playing|что (?:сейчас )?играет|qu est ce qui joue)"),
    _rule("media.play", r"^(?:play|put on)\s+(?:(?:some|my|the|a)\s+)*" + _TYPE + r"(?:\s+(?P<query>.+?))?"),
    _rule("media.play", r"^(?:play|put on)\s+(?:(?:some|my|the|a)\s+)*(?P<query>.+?)(?:\s+" + _TYPE + r")?"),
    _rule("media.play", r"^(?:включи|поставь|сыграй|запусти)\s+(?:(?:мне|мой|мою)\s+)*(?P<query>.+?\s+)??"
                        + _TYPE + r"(?:\s+(?P<query2>.+?))?"),
    _rule("media.play", r"^(?:включи|поставь|запусти|turn on|put on|mets|lance)\s+(?:(?:some|de|du|de la|мне)\s+)*"
                        r"(?P<query>(?:[^\W\d]+ )?" + _GENRE + r")"),
    _rule("media.play", r"^mets\s+(?:du|de la|des)\s+(?P<query>.+?)"),
    _rule("media.play", r"^сыграй\s+(?P<query>.+?)"),
    _rule("media.play", r"^(?:joue|mets|lance)\s+(?:moi\s+)?(?:(?:la|le|les|une?|mon|ma|de)\s+)*" + _TYPE
                        + r"(?:\s+(?P<query>.+?))?"),
    _rule("media.play", r"^joue\s+(?:moi\s+)?(?P<query>.+?)"),
    _rule(SESSION_LANGUAGE,
          r"^(?:(?:please )?(?:answer|reply|respond|speak|talk|switch)(?: (?:to )?me)?(?: back)?(?: (?:in|to))?|"
          r"(?:reponds|repondez|parle|parlez|passe|continue)(?: moi)?(?: (?:en|a l|au))?|"
          r"(?:отвечай|ответь|говори|переключись|перейди|давай)(?: мне)?(?: (?:на|по))?)\s+"
          r"(?P<lang>english|french|russian|anglais|francais|russe|английск\w+|французск\w+|русск\w+)"
          r"(?: язык)?(?: from now on| maintenant| теперь)?"),
    _rule(TRANSLATE, r"^(?:translate|переведи|traduis|traduisez)\s+(?P<query>.+?)\s+(?:into|to|in|на|en)\s+"
                     r"(?P<lang>english|french|russian|anglais|francais|russe|английский|французский|русский)"),
]

_LANGUAGE_WORDS = (("en", ("english", "anglais", "английск")), ("fr", ("french", "francais", "французск")),
                   ("ru", ("russian", "russe", "русск")))
_TYPES = {"плейлист": "playlist", "альбом": "album", "песню": "song", "track": "song", "трек": "song",
          "chanson": "song", "morceau": "song", "радио": "radio", "station": "radio", "станцию": "radio",
          "музыку": "", "music": "", "musique": ""}


def _language_code(word: str) -> str:
    return next(code for code, stems in _LANGUAGE_WORDS if word.startswith(stems))


def match(spoken: str, language: str) -> Parsed | None:
    """A :class:`Parsed` for one of this module's intents, or ``None``."""
    collapsed = " ".join(str(spoken or "").split())
    note = _note(collapsed)
    if note is not None:
        return Parsed(NOTE_ADD, language, note, 0.95, nlu.fold(collapsed), spoken)
    text = _Text(nlu.normalize(collapsed))
    if _UNDO.match(text.folded):
        return Parsed(NOTE_UNDO, language, {}, 0.95, text.folded, spoken)
    for intent, pattern in _RULES:
        found = pattern.match(text.folded)
        if found is None:
            continue
        slots = _slots(intent, found, text)
        if slots is not None:
            return Parsed(intent, language, slots, 0.9, text.folded, spoken)
    return None


def _slots(intent: str, found: re.Match[str], text: _Text) -> dict[str, Any] | None:
    groups = found.groupdict()
    slots: dict[str, Any] = {}
    if groups.get("level"):
        level = nlu.parse_number(groups["level"], "auto")
        slots["level"] = level
        if level is None or level > 100:
            return None
    if any(value for name, value in groups.items() if name.startswith("up")):
        slots["delta"] = VOLUME_STEP
    elif any(value for name, value in groups.items() if name.startswith("down")):
        slots["delta"] = -VOLUME_STEP
    if intent == SESSION_STOP:
        slots["music"] = bool(groups.get("stop"))
    if groups.get("host"):
        slots["host"] = text.slice(*found.span("host")).strip()
    if groups.get("app"):
        slots["app"] = APPS.get(groups["app"], "")
        slots["app_name"] = text.slice(*found.span("app")).strip()
    if groups.get("lang"):
        slots["language"] = _language_code(groups["lang"])
    for name in ("query", "query2"):
        if groups.get(name):
            slots["query"] = text.slice(*found.span(name)).strip()
    if intent == "media.play":
        kind = groups.get("type") or ""
        slots["type"] = _TYPES.get(kind, kind)
        slots.setdefault("query", "")
    return slots
