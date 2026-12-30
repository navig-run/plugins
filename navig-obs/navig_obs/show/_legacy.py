"""Compatibility for what navig-obs shipped before show profiles (0.5–0.6).

Those releases carried ONE production's show in their code: its feeds, event
names, character, lines, voices, scenes, studio sources, air lease, doors,
pages and API action — and named their config keys, env vars, state files,
CLI verbs and gateway route after it. All of that now comes from a show
profile (:mod:`navig_obs.show.profile`). What lives here keeps every existing
install working with no profile configured:

* :data:`PROFILE` — the compatibility profile, used ONLY when no profile is
  configured (``obs.show.profile`` / ``NAVIG_OBS_SHOW_PROFILE`` unset). It is
  exactly what those releases did, so a running ``navig obs air watch`` or
  ``navig obs show run`` behaves the same after an upgrade.
* the old config keys, env vars, verbs, ``say --json`` key, status keys,
  gateway route, camera preset name and cursor file — read as fallbacks,
  never written, whatever profile is active.

This is the ONLY module allowed to spell those names
(``tests/test_no_product_coupling.py`` exempts it by path, with this reason).
Remove an entry only at a major version.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

SOURCE = "<built-in: pre-0.7 defaults>"

# ── the compatibility profile ────────────────────────────────────────────────
_BASE = "https://api.schema.cx"
_SITE = "https://schema.cx"

PROFILE: dict[str, Any] = {
    "profileVersion": 1,
    "name": "Schema TV",
    "cueInput": "SCHEMA · Cue",
    "events": {
        "toast": "schema-toast",
        "character": "pigeon",
        "feed": "pigeonCivic",
        "captions": "schema-captions",
        "tally": "schema-tally",
        "qr": "schema-qr",
        "fx": "schema-fx",
    },
    "feeds": {
        "deploys": f"{_BASE}/api/source/patches",
        "events": f"{_BASE}/api/civic/events",
        "eventFields": {"place": ["zone.name", "zone.slug"], "person": ["payload.personaName"]},
        "placeUpper": True,
    },
    "character": {
        "modes": ["observer", "chaos", "courier"],
        "kicker": {"en": "THE GRID", "fr": "LA GRILLE", "ru": "СЕТКА"},
        "style": {
            "en": "You are the Grid Pigeon, a small, sly, warm city pigeon reading the "
            "news on a late-night broadcast. Natural, a little wry, never shouting.",
            "fr": "Tu es le Pigeon de la Grille, un petit pigeon des villes, malin et "
            "chaleureux, qui lit les nouvelles d'une émission de nuit. Naturel, un peu "
            "ironique, jamais crié.",
            "ru": "Ты — Голубь Сетки, маленький хитрый и тёплый городской голубь, "
            "читающий новости в ночном эфире. Естественно, чуть иронично, без крика.",
        },
        "momentKinds": [
            "hacker", "celebrate", "windfall", "cuckoo", "mission", "passport", "join",
            "warning", "dance", "moonwalk", "malfunction", "screenpeck",
            "anger", "uptime", "lag", "live",
        ],
        "clipSeconds": {
            "hacker": 13.0, "celebrate": 6.0, "windfall": 9.0, "cuckoo": 10.0,
            "mission": 7.0, "passport": 7.0, "join": 6.0, "warning": 6.0, "dance": 5.0,
            "moonwalk": 6.0, "malfunction": 5.0, "screenpeck": 5.0, "anger": 8.0,
            "uptime": 9.0, "lag": 9.0, "live": 9.0,
        },
    },
    "voices": {"en": {"provider": "mimo", "voice": "Dean"}},
    "lines": {
        "templates": {
            "deploy": {"en": "SCHEMA deployed.", "fr": "SCHEMA est déployé.", "ru": "SCHEMA обновлена."},
        },
        "templateTones": {"deploy": "deploy"},
        "events": {
            "ignition": {"en": "{place} has ignited.", "fr": "La Zone {place} s'est allumée.",
                         "ru": "Зона {place} зажглась."},
            "mayor_elected": {"en": "{place} has a new mayor.", "fr": "La Zone {place} a un nouveau maire.",
                              "ru": "У Зоны {place} новый мэр."},
            "zone_founded": {"en": "{place} has been founded.", "fr": "La Zone {place} est fondée.",
                             "ru": "Зона {place} основана."},
            "crossing_opened": {"en": "A crossing opened in {place}.",
                                "fr": "Un passage s'est ouvert dans la Zone {place}.",
                                "ru": "В Зоне {place} открылся переход."},
            "wave_closed": {"en": "The Wave has closed.", "fr": "La Vague s'est refermée.",
                            "ru": "Волна закрылась."},
            "broadcast_live": {"en": "The broadcast is live.", "fr": "L'émission est en direct.",
                               "ru": "Эфир начался."},
            "broadcast_ended": {"en": "The broadcast has ended.", "fr": "L'émission est terminée.",
                                "ru": "Эфир окончен."},
            "grounds_met": {"en": "{place} has met its grounds.", "fr": "La Zone {place} a réuni ses fondations.",
                            "ru": "Зона {place} заложила свои основания."},
            "framework_work": {"en": "Work on the framework moves in {place}.",
                               "fr": "La Charpente avance dans la Zone {place}.",
                               "ru": "В Зоне {place} растёт Каркас."},
            "flash_live": {"en": "A flash mission opened in {place}.",
                           "fr": "Une mission éclair s'ouvre dans la Zone {place}.",
                           "ru": "В Зоне {place} появилась миссия-вспышка."},
            "passport_forged": {"en": "A Passport was forged in {place}.",
                                "fr": "Un Passeport a été forgé dans la Zone {place}.",
                                "ru": "В Зоне {place} выкован Паспорт."},
        },
        "eventsNamed": {
            "passport_forged": {"en": "{person} arrived in {place}.", "fr": "{person} a rejoint la Zone {place}.",
                                "ru": "{person} — теперь в Зоне {place}."},
        },
        "voiceSample": {
            "en": "SCHEMA deployed. The Grid is awake, and so am I.",
            "fr": "SCHEMA est déployé. La Grille est réveillée, et moi aussi.",
            "ru": "SCHEMA обновлена. Сетка проснулась, и я тоже.",
        },
    },
    "deploy": {
        "kicker": "SCHEMA {version}",
        "headline": {"en": "SCHEMA updated. {headline}."},
        "layers": {
            "en": "SCHEMA updated. The Architect touched {layers}{more}.",
            "fr": "SCHEMA est mis à jour. L’Architecte a touché {layers}{more}.",
            "ru": "SCHEMA обновлена. Архитектор изменил: {layers}{more}.",
        },
        "and": {"en": " and ", "fr": " et ", "ru": ", "},
        "more": {"en": ", and {n} more", "fr": ", et {n} autre{s}", "ru": " и ещё {n}"},
        "layerNames": {
            "rooms": {"en": "the Rooms", "fr": "les Salles", "ru": "Комнаты"},
            "zone": {"en": "the Zone layer", "fr": "la couche Zone", "ru": "Слой Зоны"},
            "grid": {"en": "the Grid", "fr": "la Grille", "ru": "Сетка"},
            "passport": {"en": "the Passport office", "fr": "le bureau des Passeports", "ru": "Паспортный стол"},
            "soul": {"en": "the Soul ledger", "fr": "le registre de l’Âme", "ru": "Реестр Души"},
            "missions": {"en": "the Mission board", "fr": "le tableau des Missions", "ru": "Доска Миссий"},
            "pulse": {"en": "the Pulse ledger", "fr": "le registre du Pulse", "ru": "Реестр Пульса"},
            "wire": {"en": "the Wire", "fr": "le Fil", "ru": "Эфир"},
            "broadcast": {"en": "Schema TV", "fr": "Schema TV", "ru": "Schema TV"},
            "tongues": {"en": "the Network's tongues", "fr": "les langues du Réseau", "ru": "Языки Сети"},
            "ensina": {"en": "Ensina's desk", "fr": "le bureau d’Ensina", "ru": "Стол Энсины"},
            "citizen": {"en": "the citizen card", "fr": "la carte citoyen", "ru": "Карточка гражданина"},
            "gate": {"en": "the Gate", "fr": "la Porte", "ru": "Врата"},
            "courier": {"en": "the Courier", "fr": "le Courrier", "ru": "Курьер"},
            "relay": {"en": "the Relay", "fr": "le Relais", "ru": "Ретранслятор"},
            "darkgrid": {"en": "the Dark Grid", "fr": "la Grille sombre", "ru": "Тёмная Сетка"},
            "mask": {"en": "the Mask", "fr": "le Masque", "ru": "Маска"},
            "interface": {"en": "the Interface", "fr": "l’Interface", "ru": "Интерфейс"},
            "kernel": {"en": "the Kernel", "fr": "le Noyau", "ru": "Ядро"},
        },
        "maxLayers": 3,
    },
    "tones": {"ignition": "live", "broadcast_live": "live", "flash_live": "game", "passport_forged": "passport"},
    "scenes": {
        "brb": "10 Signal Lost",
        "signalLost": "10 Signal Lost",
        "openingTitle": "15 Opening Title",
        "openingFallback": "02 The Architect",
        "outro": "11 Debrief",
        "neverLeave": ["14 Emergency Cut", "12 Offline"],
        "emergency": "14 Emergency Cut",
    },
    "studio": {
        "mapSource": "SCHEMA · Map",
        "fxInput": "SCHEMA · FX",
        "fxDir": "schema-broadcast/fx",
        "layers": {
            "bg": {"prefix": "SCHEMA · Texture"},
            "hud": {"names": ["SCHEMA · Music"], "suffix": " · Overlay"},
            "cast": {"names": ["Grid Pigeon"]},
            "audio": {"names": ["SCHEMA · Bed"]},
        },
    },
    "camera": {"gradeFilter": "Schema grade", "sharpenFilter": "Schema sharpen"},
    "air": {
        "api": _BASE,
        "switchPath": "/api/broadcast",
        "leasePath": "/api/broadcaster/pc-lease",
        "stagePath": "/api/broadcaster/stage",
        "vault": {"token": "schema-broadcast/token", "ingest": "schema-broadcast/ingest"},
    },
    "control": {
        "pendingPath": "/api/broadcast/intents/pending",
        "ackPath": "/api/broadcast/intents/{id}/ack",
        "pollSeconds": 2,
    },
    "doors": {
        "grid": {"url": _SITE, "label": "SCAN // ENTER THE GRID", "code": "SCHEMA.CX"},
        "missions": {"url": f"{_SITE}/missions", "label": "SCAN // TAKE A MISSION", "code": "SCHEMA.CX/MISSIONS"},
        "wave": {"url": f"{_SITE}/wave/1", "label": "SCAN // THE FIRST WAVE", "code": "SCHEMA.CX/WAVE/1"},
        "invite": {"url": f"{_SITE}/invite", "label": "SCAN // BRING A CITIZEN", "code": "SCHEMA.CX/INVITE"},
        "live": {"url": f"{_SITE}/live", "label": "SCAN // WATCH LIVE", "code": "SCHEMA.CX/LIVE"},
    },
    "captions": {
        "title": "SCHEMA",
        "fixes": [
            {"pattern": r"\b(?:the\s+)?(?:schema|shima|shime|scheme|skema|schemer)\b(?=[\s,.!?]|$)",
             "replace": "SCHEMA", "ignoreCase": True},
            {"pattern": r"\bthe (?:grid|grille)\b", "replace": "the Grid", "ignoreCase": True},
            {"pattern": r"\bGolub\b", "replace": "the pigeon"},
            {"pattern": r"\bmission lightning\b", "replace": "lightning mission", "ignoreCase": True},
            # "welcome to SCHEMA", never "welcome to the SCHEMA".
            {"pattern": r"\bthe SCHEMA\b", "replace": "SCHEMA"},
        ],
    },
    "remote": {
        "pages": {
            "schema": _SITE,
            "grid": _SITE,
            "outpost": f"{_SITE}/outpost",
            "broadcast": f"{_SITE}/broadcast",
        },
        "replies": {
            "said": {"en": "The pigeon said it.", "fr": "Le pigeon l'a dit."},
            "say_what": {"en": "What should the pigeon say?", "fr": "Que doit dire le pigeon ?"},
        },
    },
    "actions": {
        "flash": {
            "help": "Call a flash mission on air for one Zone (deals a REAL mission; an operator's act).",
            "arg": "zone slug",
            "method": "POST",
            "base": _BASE,
            "path": "/api/admin/flash/deal",
            "body": {"slug": "{arg}"},
            "auth": {"vault": "schema_operator_session", "env": "NAVIG_SCHEMA_SESSION"},
            "refusals": {
                "field": "refused",
                "messages": {
                    "module-off": "flash missions are switched off on the switchboard",
                    "missions-closed": "this Zone's missions are not released yet",
                    "too-quiet": "too few active citizens in this Zone for a flash",
                    "already-live": "a flash is already running in this Zone",
                    "already-today": "this Zone already had its on-air flash today",
                },
            },
        },
    },
}

# ── renamed settings (read as fallbacks, never written) ──────────────────────
# new config key -> the key the same setting had before
CONFIG_KEYS: dict[str, str] = {
    "obs.show.deploy_feed": "obs.show.patch_feed",
    "obs.show.events_feed": "obs.show.civic_feed",
    "obs.show.feed_event": "obs.show.civic_event",
    "obs.show.character_event": "obs.show.pigeon_event",
    "obs.show.events_say": "obs.show.civic_say",
}

# new env var -> the env var the same setting had before
ENV_VARS: dict[str, str] = {
    "NAVIG_OBS_SHOW_DEPLOY_FEED": "NAVIG_OBS_SHOW_PATCH_FEED",
    "NAVIG_OBS_SHOW_EVENTS_FEED": "NAVIG_OBS_SHOW_CIVIC_FEED",
    "NAVIG_OBS_SHOW_EVENTS_SAY": "NAVIG_OBS_SHOW_CIVIC_SAY",
}

# old `navig obs show` verb -> the verb that replaced it (hidden aliases)
VERBS: dict[str, str] = {
    "pigeon": "character",
    "civic": "events",
}
# `navig obs show flash ZONE` = `navig obs show action flash ZONE`
ACTION_VERBS: tuple[str, ...] = ("flash",)

# `navig obs camera preset schema` = the `studio` preset
CAMERA_PRESETS: dict[str, str] = {"schema": "studio"}

# `show say --json`: the character's beat also under its old key
SAY_JSON_CHARACTER_KEY = "pigeon"

# status JSON (`show status --json`, `/api/deck/obs/show`): old key -> new key
STATUS_KEYS: dict[str, str] = {
    "civicFeed": "eventsFeed",
    "civicEvent": "feedEvent",
    "civicState": "eventsState",
    "civicSay": "eventsSay",
    "civicRunning": "eventsRunning",
}

# The character page's moment beacon, as installed pages still post it.
MOMENT_ROUTES: tuple[str, ...] = ("/obs/pigeon/moment",)

EVENTS_STATE = "events-state.json"
_OLD_EVENTS_STATE = "civic-state.json"


def events_state_path(state_dir: Path) -> Path:
    """The event-feed cursor file; adopts the old file name once, by rename."""
    new = state_dir / EVENTS_STATE
    old = state_dir / _OLD_EVENTS_STATE
    if not new.exists() and old.exists():
        try:
            old.replace(new)
        except OSError:
            return old  # cannot rename (locked): keep reading the old one
    return new


def events_state_read_path(state_dir: Path) -> Path:
    """The cursor file to READ, renaming nothing (status and dry runs)."""
    new = state_dir / EVENTS_STATE
    old = state_dir / _OLD_EVENTS_STATE
    return old if not new.exists() and old.exists() else new


def with_old_status_keys(data: dict[str, Any]) -> dict[str, Any]:
    """``data`` plus each renamed status key under its old name too."""
    out = dict(data)
    for old, new in STATUS_KEYS.items():
        if new in data:
            out[old] = data[new]
    return out
