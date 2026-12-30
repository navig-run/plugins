"""Everything the skill says, in Russian, English and French.

The handler never builds a sentence: it renders a structured
:class:`navig_alice.backend.Outcome` through :func:`render`. That keeps the three
languages in one place, keeps device names out of format-string code, and guarantees
every failure line carries an actionable next step.

Language follows ``meta.locale`` from the Dialogs request: ``ru`` is Alice's native
language and the default, ``en`` and ``fr`` are supported because the owner uses all
three. On Russian failures an English clause is appended, so a bilingual household
still hears what to fix. Nothing here is Yandex-internal wording: it is plain language
around public CLI commands.
"""

from __future__ import annotations

from typing import Any, Callable

from navig_alice.config import INSTALL_HINT

LANGUAGES = ("ru", "en", "fr")


def language_for_locale(locale: object) -> str:
    """``ru-RU`` → ``ru``; unknown locales fall back to Russian (Alice's language)."""
    text = str(locale or "").strip().lower()
    code = text.split("-", 1)[0].split("_", 1)[0]
    return code if code in LANGUAGES else "ru"


def ru_plural(number: int, one: str, few: str, many: str) -> str:
    """Russian plural form for *number*: 1 устройство, 2 устройства, 5 устройств."""
    n = abs(int(number))
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def _plural(number: int, lang: str, word: dict[str, tuple[str, str]]) -> str:
    one, many = word.get(lang, word["en"])
    return one if int(number) == 1 else many


def _with_en(ru: str, en: str, lang: str) -> str:
    """Russian failure lines carry an English clause so a bilingual home understands."""
    return f"{ru} ({en})" if lang == "ru" else ru


_ACTION_VERB = {
    "ru": {"on": "включить", "off": "выключить", "toggle": "переключить"},
    "en": {"on": "turn on", "off": "turn off", "toggle": "toggle"},
    "fr": {"on": "allumer", "off": "éteindre", "toggle": "basculer"},
}
_DEVICE_DONE = {
    "ru": {"on": "Включил {device}.", "off": "Выключил {device}.",
           "toggle": "Переключил {device}."},
    "en": {"on": "Turned on {device}.", "off": "Turned off {device}.",
           "toggle": "Toggled {device}."},
    "fr": {"on": "J'ai allumé {device}.", "off": "J'ai éteint {device}.",
           "toggle": "J'ai basculé {device}."},
}
_ALREADY = {
    "ru": {"on": "{device} уже включён.", "off": "{device} уже выключен."},
    "en": {"on": "{device} is already on.", "off": "{device} is already off."},
    "fr": {"on": "{device} est déjà allumé.", "off": "{device} est déjà éteint."},
}
_VACUUM_DONE = {
    "ru": {
        "start": "Запускаю уборку.",
        "pause": "Пауза.",
        "stop": "Остановил пылесос.",
        "dock": "Отправил пылесос на базу.",
        "spot": "Точечная уборка.",
        "locate": "Подаю сигнал с пылесоса.",
    },
    "en": {
        "start": "Started cleaning.",
        "pause": "Paused.",
        "stop": "Stopped the vacuum.",
        "dock": "Sent the vacuum to its dock.",
        "spot": "Spot cleaning.",
        "locate": "The vacuum is pinging.",
    },
    "fr": {
        "start": "Je lance le nettoyage.",
        "pause": "Pause.",
        "stop": "J'ai arrêté l'aspirateur.",
        "dock": "J'ai renvoyé l'aspirateur à sa base.",
        "spot": "Nettoyage localisé.",
        "locate": "Je fais sonner l'aspirateur.",
    },
}

_GREETING = {
    "ru": "NAVIG на связи. Скажи: включи лампу, статус дома или запусти пылесос.",
    "en": "NAVIG here. Say: turn on the lamp, home status, or start the vacuum.",
    "fr": "NAVIG est là. Dis : allume la lampe, statut de la maison, ou lance l'aspirateur.",
}
_HELP = {
    "ru": (
        "Я включаю и выключаю устройства, ставлю яркость и температуру, запускаю пылесос, "
        "показываю статус дома, устройства и провайдеров. Скажи: включи лампу, статус дома, "
        "запусти пылесос."
    ),
    "en": (
        "I turn devices on and off, set brightness and colour temperature, run the vacuum, "
        "and read the home status, devices and providers. Say: turn on the lamp, home status, "
        "start the vacuum."
    ),
    "fr": (
        "J'allume et j'éteins les appareils, je règle la luminosité et la température, je "
        "lance l'aspirateur et je lis le statut de la maison. Dis : allume la lampe, statut "
        "de la maison, lance l'aspirateur."
    ),
}
_FALLBACK = {
    "ru": "Не понял. Скажи, например: включи лампу, статус дома или запусти пылесос.",
    "en": "I didn't catch that. Say: turn on the lamp, home status, or start the vacuum.",
    "fr": "Je n'ai pas compris. Dis par exemple : allume la lampe ou statut de la maison.",
}
_WHICH_DEVICE = {
    "ru": "Какое устройство? Скажи название, например: включи лампу.",
    "en": "Which device? Name it, for example: turn on the desk lamp.",
    "fr": "Quel appareil ? Nomme-le, par exemple : allume la lampe.",
}
_ASK_WHICH_DEVICE = {
    "ru": "У какого устройства и какое значение? Скажи, например: яркость лампы 40.",
    "en": "Which device and what value? For example: set the desk lamp brightness to 40.",
    "fr": "Quel appareil et quelle valeur ? Par exemple : règle la lampe à 40.",
}
_VACUUM_QUESTION = {
    "ru": "Что сделать с пылесосом: запустить, приостановить, остановить, вернуть на базу "
          "или найти?",
    "en": "What should the vacuum do: start, pause, stop, dock or locate?",
    "fr": "Que doit faire l'aspirateur : démarrer, pause, arrêter, retour base ou le localiser ?",
}
_ASK_REFUSAL = {
    "ru": "Я умею только читать: статус, свет, телевизор, устройства, провайдеры, сеть. "
          "Произвольные команды голосом я не выполняю.",
    "en": "I only run read-only checks: status, lights, TV, devices, providers, network. "
          "Arbitrary commands are refused by design.",
    "fr": "Je ne fais que des lectures : statut, lampes, télé, appareils, intégrations, "
          "réseau. Les commandes arbitraires sont refusées par conception.",
}
_STOP = {"ru": "Хорошо.", "en": "Okay.", "fr": "D'accord."}
_CANCEL = {"ru": "Отменил.", "en": "Cancelled.", "fr": "Annulé."}
_APOLOGY = {
    "ru": "Что-то пошло не так на стороне NAVIG. Попробуй ещё раз.",
    "en": "Something went wrong on the NAVIG side. Try again in a moment.",
    "fr": "Quelque chose a échoué côté NAVIG. Réessaie dans un instant.",
}
_DEVICE_WORD = {"ru": ("устройство", "устройства", "устройств"),
                "en": ("device", "devices"), "fr": ("appareil", "appareils")}
_HOST_WORD = {"ru": ("хост", "хоста", "хостов"), "en": ("host", "hosts"),
              "fr": ("hôte", "hôtes")}

def _hint(params: dict[str, Any], lang: str) -> str:
    """The actionable tail of a failure line — always names the command to install/run."""
    reason = str(params.get("reason") or "") or "error"
    command = str(params.get("command") or "").strip()
    if reason == "missing":
        return {
            "ru": f"Установи плагин: {INSTALL_HINT}",
            "en": f"Install it: {INSTALL_HINT}",
            "fr": f"Installe-le : {INSTALL_HINT}",
        }[lang]
    if reason == "timeout":
        return {
            "ru": f"Команда не успела выполниться. Проверь вручную: {command}",
            "en": f"The command timed out. Check it directly: {command}",
            "fr": f"La commande a expiré. Vérifie-la directement : {command}",
        }[lang]
    if reason == "no_inventory":
        return {
            "ru": "Инвентарь пуст — добавь устройство: navig home add \"Лампа\" "
                  f"--provider govee --address <ip>, затем повтори ({INSTALL_HINT}).",
            "en": "The inventory is empty — add a device: navig home add \"Lamp\" "
                  "--provider govee --address <ip>, then try again.",
            "fr": "L'inventaire est vide — ajoute un appareil : navig home add \"Lampe\" "
                  "--provider govee --address <ip>, puis réessaie.",
        }[lang]
    detail = " ".join(str(params.get("detail") or "").split())[:200]
    tail = f" {detail}" if detail else ""
    return {
        "ru": f"Проверь вручную: {command}{(' — ' + detail) if detail else ''}",
        "en": f"Check it directly: {command}{tail}",
        "fr": f"Vérifie directement : {command}{tail}",
    }[lang]


def _render_device_done(params: dict[str, Any], lang: str) -> str:
    action = str(params.get("action") or "on")
    template = _DEVICE_DONE[lang].get(action, _DEVICE_DONE[lang]["on"])
    return template.format(device=params.get("device") or _DEVICE_WORD[lang][0])


def _render_already(params: dict[str, Any], lang: str) -> str:
    action = str(params.get("action") or "on")
    if action not in ("on", "off"):
        action = "on"
    return _ALREADY[lang][action].format(device=params.get("device") or _DEVICE_WORD[lang][0])


def _render_device_failed(params: dict[str, Any], lang: str) -> str:
    action = str(params.get("action") or "on")
    device = params.get("device") or _DEVICE_WORD[lang][0]
    hint = _hint(params, lang)
    if lang == "ru":
        ru = f"Не получилось {_ACTION_VERB['ru'].get(action, action)} «{device}». {hint}"
        en_hint = _hint({**params, "detail": ""}, "en")
        en = f"I couldn't {_ACTION_VERB['en'].get(action, action)} {device}. {en_hint}"
        return _with_en(ru, en, lang)
    return {
        "en": f"I couldn't {_ACTION_VERB['en'].get(action, action)} {device}. {hint}",
        "fr": f"Je n'ai pas pu {_ACTION_VERB['fr'].get(action, action)} {device}. {hint}",
    }[lang]


def _render_value_set(params: dict[str, Any], lang: str) -> str:
    device = params.get("device") or _DEVICE_WORD[lang][0]
    number = params.get("number") or params.get("value") or ""
    kind = str(params.get("kind") or "brightness")
    if kind == "temperature":
        return {
            "ru": f"Поставил {device}: {number} кельвинов.",
            "en": f"Set {device} to {number} kelvin.",
            "fr": f"J'ai réglé {device} à {number} kelvins.",
        }[lang]
    return {
        "ru": f"Поставил {device}: {number} процентов яркости.",
        "en": f"Set {device} brightness to {number} percent.",
        "fr": f"J'ai réglé la luminosité de {device} à {number} pour cent.",
    }[lang]


def _render_value_failed(params: dict[str, Any], lang: str) -> str:
    device = params.get("device") or _DEVICE_WORD[lang][0]
    hint = _hint(params, lang)
    if lang == "ru":
        ru = f"Не получилось поставить значение для «{device}». {hint}"
        en_hint = _hint({**params, "detail": ""}, "en")
        return _with_en(ru, f"I couldn't set the value for {device}. {en_hint}", lang)
    return {
        "en": f"I couldn't set the value for {device}. {hint}",
        "fr": f"Je n'ai pas pu régler {device}. {hint}",
    }[lang]


def _render_vacuum(params: dict[str, Any], lang: str) -> str:
    action = str(params.get("action") or "start")
    return _VACUUM_DONE[lang].get(action, _VACUUM_DONE[lang]["start"])


def _render_vacuum_failed(params: dict[str, Any], lang: str) -> str:
    action = str(params.get("action") or "start")
    hint = _hint(params, lang)
    if lang == "ru":
        ru = f"Не получилось выполнить команду пылесоса ({action}). {hint}"
        en_hint = _hint({**params, "detail": ""}, "en")
        return _with_en(ru, f"I couldn't drive the vacuum. {en_hint}", lang)
    return {
        "en": f"I couldn't complete the vacuum action ({action}). {hint}",
        "fr": f"Je n'ai pas pu piloter l'aspirateur. {hint}",
    }[lang]


def _render_vacuum_missing(params: dict[str, Any], lang: str) -> str:
    return {
        "ru": "В инвентаре нет пылесоса. Добавь его: navig home add \"Пылесос\" "
              "--provider ha --entity-id vacuum.roborock "
              f"или {INSTALL_HINT}.",
        "en": "There is no vacuum in the inventory. Add one: navig home add \"Vacuum\" "
              "--provider ha --entity-id vacuum.roborock.",
        "fr": "Aucun aspirateur dans l'inventaire. Ajoute-le : navig home add \"Aspirateur\" "
              "--provider ha --entity-id vacuum.roborock.",
    }[lang]


def _render_no_home(params: dict[str, Any], lang: str) -> str:
    hint = _hint({**params, "reason": "missing"}, lang)
    if lang == "ru":
        ru = f"Управление домом не установлено. {hint}"
        en_hint = _hint({**params, "reason": "missing"}, "en")
        return _with_en(ru, f"Home control isn't installed. {en_hint}", lang)
    return {
        "en": f"Home control isn't installed. {hint}",
        "fr": f"Le contrôle de la maison n'est pas installé. {hint}",
    }[lang]


def _render_no_navig(params: dict[str, Any], lang: str) -> str:
    return {
        "ru": "Я не вижу команду navig. Установи NAVIG: pip install navig, затем плагины.",
        "en": "I can't find the navig command. Install NAVIG: pip install navig.",
        "fr": "Je ne trouve pas la commande navig. Installe NAVIG : pip install navig.",
    }[lang]


def _render_missing_command(params: dict[str, Any], lang: str) -> str:
    command = params.get("command") or "navig"
    return {
        "ru": f"Команда «{command}» не установлена. {_hint({**params, 'reason': 'missing'}, lang)}",
        "en": f"The {command} command isn't installed. {_hint({**params, 'reason': 'missing'}, lang)}",
        "fr": f"La commande {command} n'est pas installée. {_hint({**params, 'reason': 'missing'}, lang)}",
    }[lang]


def _render_tv_power(params: dict[str, Any], lang: str) -> str:
    on = params.get("action") == "on" or params.get("on") is True
    if lang == "ru":
        return "Включил телевизор." if on else "Выключил телевизор."
    if lang == "fr":
        return "J'ai allumé la télé." if on else "J'ai éteint la télé."
    return "Turned on the TV." if on else "Turned off the TV."


def _render_command_failed(params: dict[str, Any], lang: str) -> str:
    command = str(params.get("command") or "navig").strip()
    hint = _hint(params, lang)
    if lang == "ru":
        ru = f"Команда «{command}» не сработала. {hint}"
        en_hint = _hint({**params, "detail": ""}, "en")
        return _with_en(ru, f"That command failed. {en_hint}", lang)
    return {
        "en": f"That command failed. {hint}",
        "fr": f"Cette commande a échoué. {hint}",
    }[lang]


def _render_status_home(params: dict[str, Any], lang: str) -> str:
    devices = int(params.get("devices") or 0)
    responding = params.get("responding")
    vacuum = str(params.get("vacuum") or "")
    climate = str(params.get("climate") or "")
    if lang == "ru":
        word = ru_plural(devices, "устройство", "устройства", "устройств")
        line = f"Дома {devices} {word}"
        if isinstance(responding, int):
            line += f", на связи {responding}"
        if vacuum:
            line += f"; пылесос: {vacuum}"
        if climate:
            line += f"; климат: {climate}"
        return line + "."
    if lang == "fr":
        line = f"Maison : {devices} appareils"
        if isinstance(responding, int):
            line += f", {responding} en ligne"
        if vacuum:
            line += f" ; aspirateur : {vacuum}"
        if climate:
            line += f" ; climat : {climate}"
        return line + "."
    line = f"Home: {devices} {_plural(devices, 'en', _DEVICE_WORD)}"
    if isinstance(responding, int):
        line += f", {responding} responding"
    if vacuum:
        line += f"; vacuum: {vacuum}"
    if climate:
        line += f"; climate: {climate}"
    return line + "."


def _render_lights(params: dict[str, Any], lang: str) -> str:
    ready = [str(item) for item in params.get("ready") or []]
    missing = [str(item) for item in params.get("missing") or []]
    if not ready and missing:
        return {
            "ru": "Свет: ни один провайдер не настроен. Включи Govee LAN Control или "
                  "настрой Home Assistant.",
            "en": "Lights: no provider is configured. Enable Govee LAN Control or set up "
                  "Home Assistant.",
            "fr": "Lampes : aucun fournisseur configuré. Active Govee LAN Control ou "
                  "configure Home Assistant.",
        }[lang]
    ready_text = ", ".join(sorted(ready)) or "—"
    missing_text = ", ".join(sorted(missing))
    if lang == "ru":
        line = f"Свет: готовы {ready_text}."
        if missing_text:
            line += f" Не настроены: {missing_text}."
        return line
    if lang == "fr":
        line = f"Lampes : prêts {ready_text}."
        if missing_text:
            line += f" Non configurés : {missing_text}."
        return line
    line = f"Lights ready: {ready_text}."
    if missing_text:
        line += f" Not configured: {missing_text}."
    return line


def _render_tv(params: dict[str, Any], lang: str) -> str:
    name = str(params.get("model") or "TV")
    if params.get("on") is True:
        app = str(params.get("app") or "")
        if lang == "ru":
            return "Телевизор включён" + (f", приложение {app}." if app else ".")
        if lang == "fr":
            return "La télé est allumée" + (f", application {app}." if app else ".")
        return f"The {name} is on" + (f", showing {app}." if app else ".")
    if lang == "ru":
        return f"Телевизор выключен ({name})."
    if lang == "fr":
        return f"La télé est éteinte ({name})."
    return f"The {name} is off."


def _render_status(params: dict[str, Any], lang: str) -> str:
    if "devices" in params:
        return _render_status_home(params, lang)
    return _FALLBACK[lang]


def _render_brief(params: dict[str, Any], lang: str) -> str:
    text = " ".join(str(params.get("text") or "").split())[:500]
    if not text:
        return _render_brief_missing(params, lang)
    return {
        "ru": f"Сводка: {text}",
        "en": f"Brief: {text}",
        "fr": f"Résumé : {text}",
    }[lang]


def _render_brief_missing(params: dict[str, Any], lang: str) -> str:
    return {
        "ru": "Команда navig brief не установлена, поэтому сводки нет. Установи брифинг "
              "или спроси статус дома.",
        "en": "The navig brief command isn't installed, so there is no brief. Ask for the "
              "home status instead.",
        "fr": "La commande navig brief n'est pas installée : pas de résumé. Demande plutôt "
              "le statut de la maison.",
    }[lang]


def _render_devices(params: dict[str, Any], lang: str) -> str:
    count = int(params.get("count") or 0)
    names = [str(name) for name in params.get("names") or [] if str(name).strip()]
    more = int(params.get("more") or 0)
    listing = ", ".join(names)
    if lang == "ru":
        word = ru_plural(count, "устройство", "устройства", "устройств")
        line = f"В инвентаре {count} {word}"
        line += f": {listing}." if listing else "."
        if more:
            line += f" И ещё {more}."
        return line
    if lang == "fr":
        line = f"Inventaire : {count} appareils"
        line += f" : {listing}." if listing else "."
        if more:
            line += f" Et {more} de plus."
        return line
    word = _plural(count, "en", _DEVICE_WORD)
    line = f"{count} {word}"
    line += f": {listing}." if listing else "."
    if more:
        line += f" And {more} more."
    return line


def _render_devices_empty(params: dict[str, Any], lang: str) -> str:
    return {
        "ru": "Инвентарь пуст. Добавь устройство: navig home add \"Лампа\" --provider govee "
              "--address <ip>.",
        "en": "The inventory is empty. Add a device: navig home add \"Lamp\" --provider govee "
              "--address <ip>.",
        "fr": "L'inventaire est vide. Ajoute un appareil : navig home add \"Lampe\" "
              "--provider govee --address <ip>.",
    }[lang]


def _render_scan(params: dict[str, Any], lang: str) -> str:
    hosts = int(params.get("hosts") or 0)
    candidates = int(params.get("candidates") or 0)
    if lang == "ru":
        hosts_word = ru_plural(hosts, "хост", "хоста", "хостов")
        return f"Сеть: {hosts} {hosts_word}, умных кандидатов: {candidates}."
    if lang == "fr":
        return f"Réseau : {hosts} hôtes, {candidates} candidats domotiques."
    return f"Network: {hosts} hosts, {candidates} smart-home candidates."


def _render_providers(params: dict[str, Any], lang: str) -> str:
    ready = [str(item) for item in params.get("ready") or []]
    missing = [str(item) for item in params.get("missing") or []]
    if lang == "ru":
        if not ready:
            return "Провайдеры: ни один не настроен. Проверь navig home providers."
        line = f"Провайдеры готовы: {', '.join(sorted(ready))}."
        if missing:
            line += f" Не настроены: {', '.join(sorted(missing))}."
        return line
    if lang == "fr":
        if not ready:
            return "Intégrations : aucune configurée. Vérifie navig home providers."
        line = f"Intégrations prêtes : {', '.join(sorted(ready))}."
        if missing:
            line += f" Non configurées : {', '.join(sorted(missing))}."
        return line
    if not ready:
        return "Providers: none configured. Check navig home providers."
    line = f"Providers ready: {', '.join(sorted(ready))}."
    if missing:
        line += f" Not configured: {', '.join(sorted(missing))}."
    return line


_RENDERERS: dict[str, Callable[[dict[str, Any], str], str]] = {
    "greeting": lambda params, lang: _GREETING[lang],
    "help": lambda params, lang: _HELP[lang],
    "fallback": lambda params, lang: _FALLBACK[lang],
    "which_device": lambda params, lang: _WHICH_DEVICE[lang],
    "ask_which_device": lambda params, lang: _ASK_WHICH_DEVICE[lang],
    "vacuum_question": lambda params, lang: _VACUUM_QUESTION[lang],
    "ask_refused": lambda params, lang: _ASK_REFUSAL[lang],
    "stop": lambda params, lang: _STOP[lang],
    "cancel": lambda params, lang: _CANCEL[lang],
    "apology": lambda params, lang: _APOLOGY[lang],
    "ping": lambda params, lang: "Ок." if lang == "ru" else "Okay.",
    "device_on": _render_device_done,
    "device_off": _render_device_done,
    "device_toggle": _render_device_done,
    "tv_on": _render_tv_power,
    "tv_off": _render_tv_power,
    "command_failed": _render_command_failed,
    "already_on": _render_already,
    "already_off": _render_already,
    "device_failed": _render_device_failed,
    "value_set": _render_value_set,
    "value_failed": _render_value_failed,
    "vacuum": _render_vacuum,
    "vacuum_failed": _render_vacuum_failed,
    "vacuum_missing": _render_vacuum_missing,
    "no_navig": _render_no_navig,
    "no_home": _render_no_home,
    "missing_command": _render_missing_command,
    "status_home": _render_status_home,
    "status": _render_status,
    "status_none": lambda params, lang: {
        "ru": "Не получилось прочитать статус. Установи navig-home или настрой свет и "
              "телевизор, затем повтори.",
        "en": "I couldn't read any status. Install navig-home or configure lights and the "
              "TV, then try again.",
        "fr": "Je n'ai pas pu lire de statut. Installe navig-home ou configure les lampes "
              "et la télé, puis réessaie.",
    }[lang],
    "lights": _render_lights,
    "tv": _render_tv,
    "no_lights": lambda params, lang: _render_missing_command(
        {**params, "command": "navig lights"}, lang
    ),
    "no_tv": lambda params, lang: _render_missing_command(
        {**params, "command": "navig tv"}, lang
    ),
    "brief": _render_brief,
    "brief_missing": _render_brief_missing,
    "devices": _render_devices,
    "devices_empty": _render_devices_empty,
    "scan": _render_scan,
    "providers": _render_providers,
}


def render(code: str, params: dict[str, Any] | None = None, lang: str = "ru") -> str:
    """Render one outcome code in *lang*; an unknown code falls back to the fallback line."""
    language = lang if lang in LANGUAGES else "ru"
    renderer = _RENDERERS.get(str(code or ""))
    if renderer is None:
        return _FALLBACK[language]
    try:
        line = renderer(dict(params or {}), language)
    except (KeyError, TypeError, ValueError):
        return _FALLBACK[language]
    return " ".join(str(line).split())
