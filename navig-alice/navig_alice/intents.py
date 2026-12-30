"""Understanding what the user said — deterministic, local, three languages.

Yandex Dialogs does **not** require (or use) an interaction model for a dialog skill:
the platform forwards the utterance and the skill parses it. So this module is the
skill's whole NLU. It is intentionally a small, ordered set of regular expressions —
no model, no network, no hidden state — with Russian first (Alice's language), then
English and French, because the owner talks to Alice in all three.

Every match produces an :class:`Intent` whose ``name`` is one of :data:`INTENT_NAMES`;
:mod:`navig_alice.handler` has a fixed dispatch table keyed by those names, so an
utterance can never select an action that was not compiled in. Device text is cleaned
and passed as a single argument; it is never interpreted as a command.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# ── intent vocabulary (the handler's dispatch table must cover exactly this) ──

DEVICE_ON = "device_on"
DEVICE_OFF = "device_off"
DEVICE_TOGGLE = "device_toggle"
SET_VALUE = "set_value"
VACUUM = "vacuum"
STATUS = "status"
BRIEF = "brief"
ASK = "ask"
LIGHTS = "lights"
TV = "tv"
DEVICES = "devices"
PROVIDERS = "providers"
SCAN = "scan"
HELP = "help"
STOP = "stop"
CANCEL = "cancel"

INTENT_NAMES: tuple[str, ...] = (
    DEVICE_ON,
    DEVICE_OFF,
    DEVICE_TOGGLE,
    SET_VALUE,
    VACUUM,
    STATUS,
    BRIEF,
    ASK,
    LIGHTS,
    TV,
    DEVICES,
    PROVIDERS,
    SCAN,
    HELP,
    STOP,
    CANCEL,
)

#: Canonical vacuum action → the words that may carry it (stems, all languages).
#: Order matters: a specific action (spot/locate/dock) is checked before the generic start.
VACUUM_ACTION_WORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("spot", ("точеч", "местн", "spot", "zone")),
    ("locate", ("найд", "где ты", "подай", "locate", "localis", "trouve")),
    ("dock", ("док", "баз", "зарядк", "домой", "верн", "dock", "rentre", "retourne", "base")),
    ("pause", ("пауз", "приостанов", "pause", "hold", "mets en pause")),
    ("stop", ("останов", "стоп", "прекрат", "halt", "stop", "arrêt", "arrete")),
    ("start", ("запус", "начн", "старт", "убир", "убор", "почис", "помо", "включ", "clean",
               "start", "begin", "nettoi", "lance", "démar", "demarr")),
)

VACUUM_ACTIONS: frozenset[str] = frozenset(action for action, _ in VACUUM_ACTION_WORDS)

VACUUM_WORDS: tuple[str, ...] = ("пылесос", "пылесоса", "пылесосом", "vacuum", "aspirateur",
                                 "aspirateurs", "робот-пылесос", "робот пылесос")

#: Words that mean "the lights in general", not one named lamp.
LIGHT_WORDS: tuple[str, ...] = ("свет", "света", "свету", "лампы", "ламп", "лампа",
                                "освещение", "lights", "light", "lamp", "lamps", "lampes",
                                "lumières", "lumieres", "éclairage", "eclairage")

#: Collective phrases that mean "the lights", not one lamp with a name. A singular lamp
#: name stays concrete: ``включи лампу`` must resolve through the inventory.
GENERIC_LIGHT_WORDS: tuple[str, ...] = (
    "свет", "света", "свету", "освещение", "lights", "lumières", "lumieres", "éclairage",
    "eclairage",
)

TV_WORDS: tuple[str, ...] = ("телевизор", "телевизора", "телевизором", "телевик", "тв", "tv",
                             "теле", "télé", "tele", "télévision", "television", "firetv",
                             "fire tv")

STATUS_FRAMES: tuple[str, ...] = (
    "статус", "состояние", "покажи", "проверь", "что", "как", "какие", "какой", "какая",
    "включен", "выключен", "работает", "онлайн", "status", "state", "show", "check", "is",
    "what", "how", "which", "statut", "état", "etat", "allumé", "éteint", "eteint", "marche",
    "fonctionne",
)

#: Read-only queries accepted by :data:`ASK`: phrase → handler action.
ASK_WHITELIST: dict[str, str] = {
    "статус": STATUS,
    "status": STATUS,
    "statut": STATUS,
    "свет": LIGHTS,
    "лампы": LIGHTS,
    "лампа": LIGHTS,
    "lights": LIGHTS,
    "lampes": LIGHTS,
    "телевизор": TV,
    "телевик": TV,
    "tv": TV,
    "télé": TV,
    "теле": TV,
    "устройства": DEVICES,
    "устройство": DEVICES,
    "устройств": DEVICES,
    "девайсы": DEVICES,
    "devices": DEVICES,
    "appareils": DEVICES,
    "провайдеры": PROVIDERS,
    "провайдер": PROVIDERS,
    "провайдеров": PROVIDERS,
    "providers": PROVIDERS,
    "intégrations": PROVIDERS,
    "интеграции": PROVIDERS,
    "сеть": SCAN,
    "сети": SCAN,
    "network": SCAN,
    "réseau": SCAN,
    "reseau": SCAN,
    "дом": STATUS,
    "дома": STATUS,
    "home": STATUS,
    "maison": STATUS,
}

ASK_REFUSAL = (
    "Я умею только читать: статус, свет, телевизор, устройства, провайдеры, сеть. "
    "Произвольные команды голосом я не выполняю. "
    "I only run these read-only checks — arbitrary commands are refused by design."
)


@dataclass(frozen=True)
class Intent:
    """One understood utterance: the intent name plus its slots."""

    name: str
    slots: dict[str, str] = field(default_factory=dict)
    matched: str = ""


@dataclass(frozen=True)
class IntentSpec:
    """Documentation for one intent — feeds ``navig alice model`` and the README."""

    name: str
    description: str
    slots: tuple[str, ...] = ()
    examples_ru: tuple[str, ...] = ()
    examples_en: tuple[str, ...] = ()
    examples_fr: tuple[str, ...] = ()


INTENT_SPECS: tuple[IntentSpec, ...] = (
    IntentSpec(
        name=DEVICE_ON,
        description="Turn one device on (home inventory, then lights, then the TV).",
        slots=("device",),
        examples_ru=("включи лампу", "зажги свет в спальне", "включи телевизор"),
        examples_en=("turn on the desk lamp", "switch the tv on"),
        examples_fr=("allume la lampe", "allume la télé"),
    ),
    IntentSpec(
        name=DEVICE_OFF,
        description="Turn one device off (home inventory, then lights, then the TV).",
        slots=("device",),
        examples_ru=("выключи лампу", "погаси свет", "выключи телевизор"),
        examples_en=("turn off the desk lamp", "switch the tv off"),
        examples_fr=("éteins la lampe", "coupe la télé"),
    ),
    IntentSpec(
        name=DEVICE_TOGGLE,
        description="Flip one device whose state can be read first.",
        slots=("device",),
        examples_ru=("переключи лампу",),
        examples_en=("toggle the desk lamp",),
        examples_fr=("bascule la lampe",),
    ),
    IntentSpec(
        name=SET_VALUE,
        description="Set brightness (0–100) or colour temperature (2000–9000 K).",
        slots=("device", "value"),
        examples_ru=("яркость 40", "поставь лампу на 30 процентов", "температура 4000"),
        examples_en=("set the desk lamp to 40", "brightness 40", "temperature 4000"),
        examples_fr=("règle la lampe à 40", "luminosité 40"),
    ),
    IntentSpec(
        name=VACUUM,
        description="Drive the robot vacuum: start, pause, stop, dock, spot, locate.",
        slots=("action", "device"),
        examples_ru=("запусти пылесос", "останови пылесос", "верни пылесос на базу",
                     "найди пылесос"),
        examples_en=("start the vacuum", "dock the vacuum"),
        examples_fr=("démarre l'aspirateur", "retourne l'aspirateur à sa base"),
    ),
    IntentSpec(
        name=STATUS,
        description="One-line home status: devices, vacuum, providers.",
        examples_ru=("статус", "что дома", "как дела дома"),
        examples_en=("status", "how is the house"),
        examples_fr=("statut", "comment va la maison"),
    ),
    IntentSpec(
        name=BRIEF,
        description="Read the NAVIG brief, when the command exists.",
        examples_ru=("брифинг", "сводка", "что нового"),
        examples_en=("brief", "brief me"),
        examples_fr=("résumé", "point du jour"),
    ),
    IntentSpec(
        name=LIGHTS,
        description="Status of the lights providers.",
        examples_ru=("статус света", "какие лампы"),
        examples_en=("lights status", "show the lamps"),
        examples_fr=("statut des lampes", "montre les lampes"),
    ),
    IntentSpec(
        name=TV,
        description="Status of the Fire TV / Android TV.",
        examples_ru=("статус телевизора", "телевизор включен"),
        examples_en=("tv status", "is the tv on"),
        examples_fr=("statut de la télé", "la télé est allumée"),
    ),
    IntentSpec(
        name=DEVICES,
        description="List the home inventory.",
        examples_ru=("устройства", "какие устройства", "список устройств"),
        examples_en=("devices", "list devices"),
        examples_fr=("appareils", "mes appareils"),
    ),
    IntentSpec(
        name=PROVIDERS,
        description="Which device providers are configured.",
        examples_ru=("провайдеры", "что настроено"),
        examples_en=("providers", "what is configured"),
        examples_fr=("intégrations", "qu'est-ce qui est configuré"),
    ),
    IntentSpec(
        name=SCAN,
        description="Read-only LAN scan for smart-home candidates.",
        examples_ru=("просканируй сеть", "найди устройства в сети"),
        examples_en=("scan the network",),
        examples_fr=("scanne le réseau",),
    ),
    IntentSpec(
        name=ASK,
        description="A read-only whitelisted query; anything else is refused.",
        slots=("query",),
        examples_ru=("проверь статус", "покажи устройства"),
        examples_en=("check status", "show devices"),
        examples_fr=("vérifie le statut", "montre les appareils"),
    ),
    IntentSpec(
        name=HELP,
        description="What the skill can do.",
        examples_ru=("помощь", "что ты умеешь"),
        examples_en=("help", "what can you do"),
        examples_fr=("aide", "que sais-tu faire"),
    ),
    IntentSpec(
        name=STOP,
        description="End the conversation.",
        examples_ru=("стоп", "хватит"),
        examples_en=("stop", "never mind"),
        examples_fr=("stop", "annule"),
    ),
    IntentSpec(
        name=CANCEL,
        description="Cancel the current request.",
        examples_ru=("отмена",),
        examples_en=("cancel",),
        examples_fr=("annule",),
    ),
)

SPEC_BY_NAME: dict[str, IntentSpec] = {spec.name: spec for spec in INTENT_SPECS}
SLOT_NAMES: dict[str, tuple[str, ...]] = {spec.name: spec.slots for spec in INTENT_SPECS}

# ── normalisation ────────────────────────────────────────────────────────────

_INVOCATION = re.compile(
    r"^(?:алиса|алис|alice|яндекс|yandex|навык|skill|navig|навиг|нэвиг|навигатор)[,\s]+"
)
_PUNCTUATION = re.compile(r"[!?.,;:\"'«»()\[\]{}]+")
_FILLERS = ("пожалуйста ", "please ", "s'il te plait ", "s il te plait ", "svp ")
_TRAILING_FILLERS = re.compile(
    r"(?:\s+(?:пожалуйста|please|now|maintenant|s'il te plait|s il te plait))+$"
)
_ARTICLES = ("the ", "a ", "an ", "la ", "le ", "les ", "l'", "l’", "l ", "d'", "d ", "des ",
             "du ", "mon ", "ma ", "mes ", "мой ", "мою ", "моя ", "мое", "наш ", "нашу ",
             "этот ", "эту ", "это ", "ce ", "cette ", "ces ")
_RU_CASE_ENDINGS = ("ой", "ей", "ом", "ем", "ую", "юю", "у", "ю", "е", "и", "ы", "а", "я", "é")


def normalise(text: object) -> str:
    """Lowercase, strip punctuation/invocation words, collapse whitespace."""
    body = str(text or "").strip().lower().replace("ё", "е")
    body = body.replace("—", " ").replace("–", " ")
    body = _PUNCTUATION.sub(" ", body)
    body = " ".join(body.split())
    for _ in range(2):
        body = _INVOCATION.sub("", body)
    for filler in _FILLERS:
        while body.startswith(filler):
            body = body[len(filler):]
    body = _TRAILING_FILLERS.sub("", body)
    return body.strip()


def _has_word(text: str, word: str) -> bool:
    """True when *word* appears as a whole token (so ``свет`` does not match ``светлый``)."""
    return re.search(rf"\b{re.escape(word)}\b", text) is not None


def _has_any(text: str, words: tuple[str, ...]) -> bool:
    return any(_has_word(text, word) for word in words)


def _has_stem(text: str, stems: tuple[str, ...]) -> bool:
    tokens = text.split()
    return any(token.startswith(stem) for token in tokens for stem in stems)


def clean_device(text: object) -> str:
    """The device phrase as the user said it, minus articles and politeness."""
    body = normalise(text)
    changed = True
    while changed:
        changed = False
        for article in _ARTICLES:
            if body.startswith(article) and len(body) > len(article):
                body = body[len(article):].strip()
                changed = True
    return " ".join(body.split())[:120]


def device_lookup(text: object) -> str:
    """A form of the device phrase that survives Russian declension.

    ``navig home`` resolves a device by exact id, exact name, or a unique substring.
    A single-word phrase loses its case ending (``лампу`` → ``ламп``), which is a
    substring of the nominative name (``Лампа``). Multi-word phrases are left alone:
    guessing at a room noun would make resolution worse, not better.
    """
    phrase = clean_device(text)
    if not phrase or " " in phrase:
        return phrase
    if len(phrase) < 4:
        return phrase
    for ending in _RU_CASE_ENDINGS:
        if phrase.endswith(ending) and len(phrase) - len(ending) >= 3:
            return phrase[: -len(ending)]
    return phrase


# ── matchers ─────────────────────────────────────────────────────────────────


def _match(patterns: tuple[re.Pattern[str], ...], text: str) -> re.Match[str] | None:
    for pattern in patterns:
        found = pattern.match(text)
        if found is not None:
            return found
    return None


def _device_or_empty(value: str | None) -> str:
    return clean_device(value or "")


_ON_PATTERNS = (
    re.compile(r"^(?:включить|включи|включай|зажги|зажечь|вруби|подними)\s*(.*)$"),
    re.compile(r"^(?:turn on|switch on|power on|enable)\s+(?:the\s+)?(.+)$"),
    re.compile(r"^turn\s+(?:the\s+)?(.+?)\s+on$"),
    re.compile(r"^switch\s+(?:the\s+)?(.+?)\s+on$"),
    re.compile(r"^(?:allume|allumer|allumez|active|activer)\s+(?:(?:la|le|les|l['’])\s*)?(.+)$"),
    re.compile(r"^mets\s+(?:(?:la|le|les)\s+)?(.+?)\s+en marche$"),
    re.compile(r"^(?:turn on|switch on|power on)$"),
    re.compile(r"^(?:allume|allumer|allumez)$"),
)

_OFF_PATTERNS = (
    re.compile(
        r"^(?:выключить|выключи|выключай|отключить|отключи|погаси|потуши|закрой|выруби)\s*(.*)$"
    ),
    re.compile(r"^(?:turn off|switch off|power off|disable|shut off)\s+(?:the\s+)?(.+)$"),
    re.compile(r"^turn\s+(?:the\s+)?(.+?)\s+off$"),
    re.compile(r"^switch\s+(?:the\s+)?(.+?)\s+off$"),
    re.compile(
        r"^(?:eteins|éteins|eteindre|éteindre|eteignez|éteignez|coupe|couper|désactive|desactive)"
        r"\s+(?:(?:la|le|les|l['’])\s*)?(.+)$"
    ),
    re.compile(r"^mets\s+(?:(?:la|le|les)\s+)?(.+?)\s+(?:hors tension|en veille)$"),
    re.compile(r"^(?:turn off|switch off|power off|disable|shut off)$"),
    re.compile(
        r"^(?:eteins|éteins|eteindre|éteindre|eteignez|éteignez|coupe|couper|désactive|desactive)$"
    ),
)

_TOGGLE_PATTERNS = (
    re.compile(r"^(?:переключить|переключи|переключай|инвертируй)\s*(.*)$"),
    re.compile(r"^(?:toggle|flip)\s+(?:the\s+)?(.+)$"),
    re.compile(r"^(?:bascule|permute|inverse)\s+(?:(?:la|le|les|l['’])\s*)?(.+)$"),
    re.compile(r"^(?:toggle|flip|bascule|permute|inverse)$"),
)

_BRIGHTNESS_PATTERNS = (
    re.compile(r"^(?:яркость|яркость света|brightness|яркостью)\s*(?:на|до|to)?\s*(\d{1,3})$"),
    re.compile(r"^(?:поставь|установи|сделай|измени|приглуши|убавь)\s+"
               r"(?:яркость|яркость света|brightness)\s*(?:на|до|to)?\s*(\d{1,3})$"),
    re.compile(r"^(?:установи|поставь|сделай|измени)\s+(.+?)\s*(?:на|до|to)\s*"
               r"(\d{1,3})\s*(?:%|процент\w*|percent|pour cent)?$"),
    re.compile(r"^(?:приглуши|убавь|добавь)\s+(.+?)\s*(?:на|до)\s*(\d{1,3})$"),
    re.compile(r"^(?:set|change|dim|brighten)\s+(?:the\s+)?(.+?)\s+to\s+"
               r"(\d{1,3})\s*(?:%|percent)?$"),
    re.compile(r"^(?:règle|regle|mets|met|change)\s+(.+?)\s+(?:à|a)\s*"
               r"(\d{1,3})\s*(?:%|pour cent)?$"),
    re.compile(r"^(?:luminosité|luminosite|brightness)\s*(?:à|a|to)?\s*(\d{1,3})$"),
)

_TEMPERATURE_PATTERNS = (
    re.compile(r"^(?:цветовая\s+)?температура\s*(?:на|до|в)?\s*(\d{3,4})\s*(?:к|k|кельвин\w*)?$"),
    re.compile(r"^(?:поставь|установи|сделай|измени)\s+(?:цветовую\s+)?температуру\s*"
               r"(?:на|до|в)?\s*(\d{3,4})\s*(?:к|k)?$"),
    re.compile(r"^(?:temperature|température|temperatura)\s*(?:to|à|a)?\s*(\d{3,4})\s*"
               r"(?:k|kelvin)?$"),
    re.compile(r"^(?:set|change)\s+(?:the\s+)?(?:color\s+)?temperature\s+to\s+(\d{3,4})"),
)

_HELP_WORDS = ("помощь", "помоги", "что ты умеешь", "что умеешь", "как пользоваться",
               "help", "what can you do", "aide", "que sais-tu faire", "comment ca marche",
               "comment ça marche")
_STOP_WORDS = ("стоп", "хватит", "достаточно", "замолчи", "stop", "enough")
_STOP_PHRASES = ("не надо", "never mind", "that's all", "thats all", "c'est tout", "cest tout")
_CANCEL_WORDS = ("отмена", "отмени", "cancel", "annule", "annuler")
_BRIEF_WORDS = ("брифинг", "сводк", "дайджест", "brief", "briefing", "résumé", "resume",
                "point du jour", "что нового", "новости дня")
_DEVICES_WORDS = ("устройства", "устройство", "устройств", "девайсы", "девайс", "devices",
                  "appareils", "appareil", "список устройств", "какие устройства")
_PROVIDERS_WORDS = ("провайдер", "провайдеры", "провайдеров", "интеграции", "интеграция",
                    "providers", "integrations", "intégrations", "что настроено",
                    "qu'est-ce qui est configure")
_SCAN_WORDS = ("сканир", "просканир", "scan", "найди устройства", "найди в сети",
               "scan le reseau", "scan le réseau", "search the network")

_GLOBAL_STATUS_PATTERNS = (
    re.compile(r"^(?:статус|состояние)(?:\s+(?:дома|house|home|maison))?$"),
    re.compile(r"^(?:что|как)\s+(?:дома|происходит дома|дела дома|в доме)$"),
    re.compile(r"^(?:проверь|посмотри)\s+(?:дом|дома| house|home|maison)$"),
    re.compile(r"^(?:home\s+)?status(?:\s+(?:of\s+the\s+house|report))?$"),
    re.compile(r"^how\s+is\s+(?:the\s+)?(?:house|home)$"),
    re.compile(r"^(?:statut|état|etat)(?:\s+(?:de la maison|maison))?$"),
    re.compile(r"^comment\s+va\s+(?:la\s+maison|la\s+tele|la\s+télé)$"),
)

_ASK_PATTERNS = (
    re.compile(r"^(?:проверь|посмотри|покажи|сколько|что с)\s+(.+)$"),
    re.compile(r"^(?:check|show|list|look up|what about)\s+(.+)$"),
    re.compile(r"^(?:vérifie|verifie|montre|liste|combien)\s+(.+)$"),
)


def _match_vacuum(text: str) -> Intent | None:
    has_vacuum = _has_any(text, VACUUM_WORDS)
    bare_clean = _has_stem(
        text, ("убери", "убрать", "почисти", "помой", "пропылесось", "пропылесосить",
               "убор", "clean", "aspire", "nettoie")
    ) or any(phrase in text for phrase in ("clean the", "aspire ", "nettoie "))
    if not has_vacuum and not bare_clean:
        return None
    action = ""
    for candidate, stems in VACUUM_ACTION_WORDS:
        if _has_stem(text, stems) or any(_has_word(text, stem) for stem in stems if " " in stem):
            action = candidate
            break
    if not action and bare_clean:
        action = "start"
    if not action:
        return Intent(VACUUM, {"action": "", "device": ""}, matched="vacuum")
    return Intent(VACUUM, {"action": action, "device": ""}, matched="vacuum")


def _match_set_value(text: str) -> Intent | None:
    found = _match(_BRIGHTNESS_PATTERNS, text)
    if found is not None:
        groups = found.groups()
        if len(groups) == 1:
            return Intent(SET_VALUE, {"device": "", "value": groups[0], "kind": "brightness"},
                          matched="brightness")
        return Intent(
            SET_VALUE,
            {"device": clean_device(groups[0]), "value": groups[1], "kind": "brightness"},
            matched="brightness",
        )
    found = _match(_TEMPERATURE_PATTERNS, text)
    if found is not None:
        return Intent(
            SET_VALUE,
            {"device": "", "value": found.group(1), "kind": "temperature"},
            matched="temperature",
        )
    return None


def _match_named_status(text: str, words: tuple[str, ...], intent: str) -> Intent | None:
    if not _has_any(text, words):
        return None
    if not _has_any(text, STATUS_FRAMES):
        return None
    return Intent(intent, matched="named_status")


def _match_global_status(text: str) -> Intent | None:
    if _match(_GLOBAL_STATUS_PATTERNS, text) is not None:
        return Intent(STATUS, matched="status")
    return None


def _match_help(text: str) -> Intent | None:
    if any(_has_word(text, word) for word in ("помощь", "помоги", "help", "aide")):
        return Intent(HELP, matched="help")
    if any(phrase in text for phrase in _HELP_WORDS if " " in phrase):
        return Intent(HELP, matched="help")
    return None


def _match_stop(text: str) -> Intent | None:
    if text in _STOP_PHRASES or (text.split() and text.split()[0] in _STOP_WORDS):
        return Intent(STOP, matched="stop")
    if _has_any(text, _CANCEL_WORDS) and len(text.split()) <= 3:
        return Intent(CANCEL, matched="cancel")
    return None


def _match_named_status_intents(text: str) -> Intent | None:
    for words, intent in ((TV_WORDS, TV), (LIGHT_WORDS, LIGHTS)):
        named = _match_named_status(text, words, intent)
        if named is not None:
            return named
    return None


def _match_device_action(text: str) -> Intent | None:
    for intent, patterns in (
        (DEVICE_ON, _ON_PATTERNS),
        (DEVICE_OFF, _OFF_PATTERNS),
        (DEVICE_TOGGLE, _TOGGLE_PATTERNS),
    ):
        found = _match(patterns, text)
        if found is None:
            continue
        groups = found.groups()
        device = _device_or_empty(groups[0] if groups else "")
        return Intent(intent, {"device": device}, matched="device")
    return None


def _classify_value(raw: str, kind: str) -> str:
    """brightness | temperature, or "" when the number is outside both ranges."""
    try:
        number = int(float(raw))
    except (TypeError, ValueError):
        return ""
    if kind == "brightness":
        return "brightness" if 0 <= number <= 100 else ""
    if kind == "temperature":
        return "temperature" if 2000 <= number <= 9000 else ""
    if 2000 <= number <= 9000:
        return "temperature"
    if 0 <= number <= 100:
        return "brightness"
    return ""


def _finish_set_value(intent: Intent) -> Intent:
    """Normalise the number into the ``brightness=`` / ``temp=`` assignment."""
    slots = dict(intent.slots)
    value = slots.get("value", "")
    kind = _classify_value(value, str(slots.get("kind") or ""))
    if not kind:
        return Intent(SET_VALUE, {"device": slots.get("device", ""), "value": value,
                                  "invalid": "range"}, matched="set_value")
    number = int(float(value))
    slots["kind"] = kind
    slots["number"] = str(number)
    slots["assignment"] = (
        f"brightness={number}" if kind == "brightness" else f"temp={number}"
    )
    return Intent(SET_VALUE, slots, matched="set_value")


def parse(text: object) -> Intent | None:
    """Understand one utterance (already the right-hand side of ``Алиса, попроси NAVIG …``)."""
    utterance = normalise(text)
    if not utterance:
        return None

    stop = _match_stop(utterance)
    vacuum = _match_vacuum(utterance)
    if vacuum is not None:
        return vacuum
    if stop is not None:
        return stop
    help_intent = _match_help(utterance)
    if help_intent is not None:
        return help_intent

    set_value = _match_set_value(utterance)
    if set_value is not None:
        return _finish_set_value(set_value)

    named = _match_named_status_intents(utterance)
    if named is not None:
        return named

    global_status = _match_global_status(utterance)
    if global_status is not None:
        return global_status

    for words, intent, matched in (
        (_BRIEF_WORDS, BRIEF, "brief"),
        (_DEVICES_WORDS, DEVICES, "devices"),
        (_PROVIDERS_WORDS, PROVIDERS, "providers"),
        (_SCAN_WORDS, SCAN, "scan"),
    ):
        if any(_has_word(utterance, word) or word in utterance for word in words):
            return Intent(intent, matched=matched)

    # A bare "телевизор"/"свет"/"лампы" is a status question, not a command.
    if utterance in TV_WORDS:
        return Intent(TV, matched="bare_tv")
    if utterance in LIGHT_WORDS:
        return Intent(LIGHTS, matched="bare_lights")

    device_action = _match_device_action(utterance)
    if device_action is not None:
        return device_action

    ask = _match(_ASK_PATTERNS, utterance)
    if ask is not None:
        query = clean_device(ask.group(1))
        return Intent(ASK, {"query": query}, matched="ask")

    return None


parse_utterance = parse


def parse_button_payload(payload: object) -> Intent | None:
    """A ``ButtonPressed`` payload → intent. Only declared intents and slots survive."""
    if not isinstance(payload, dict):
        return None
    name = payload.get("intent")
    if not isinstance(name, str):
        return None
    name = name.strip().lower().replace("-", "_")
    aliases = {
        "on": DEVICE_ON,
        "off": DEVICE_OFF,
        "toggle": DEVICE_TOGGLE,
        "set": SET_VALUE,
        "vacuum": VACUUM,
        "status": STATUS,
        "brief": BRIEF,
        "lights": LIGHTS,
        "tv": TV,
        "devices": DEVICES,
        "providers": PROVIDERS,
        "scan": SCAN,
        "help": HELP,
        "stop": STOP,
        "cancel": CANCEL,
        "ask": ASK,
    }
    name = aliases.get(name, name)
    if name not in INTENT_NAMES:
        return None
    slots: dict[str, str] = {}
    for slot in SLOT_NAMES.get(name, ()):
        value = payload.get(slot)
        if isinstance(value, (str, int, float)):
            slots[slot] = clean_device(value)
    if name == VACUUM and not slots.get("action"):
        action = str(payload.get("action") or "").strip().lower()
        if action in VACUUM_ACTIONS:
            slots["action"] = action
    return Intent(name, slots, matched="button")


def whitelisted_action(query: object) -> str:
    """Map a read-only query to its handler action, or ``""`` when it is not allowed."""
    phrase = clean_device(query)
    if not phrase:
        return ""
    if phrase in ASK_WHITELIST:
        return ASK_WHITELIST[phrase]
    single = phrase.split()[-1]
    return ASK_WHITELIST.get(single, "")
