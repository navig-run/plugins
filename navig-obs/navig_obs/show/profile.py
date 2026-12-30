"""The show profile: everything a production brings to the stage, as data.

navig-obs knows the moves (a toast, a character beat, a cue, a spoken line, a
feed watched, an API action called, an air lease taken); it does not know any
one show. A production describes itself in ONE JSON file — its feeds, the
event names its overlays listen for, its on-stage character and the lines it
says in each language, its voices, its scenes and studio sources, its air
lease, its doors, the pages a voice remote may open and the named API actions
an operator may call.

The file lives with the production (its own repository). ``navig obs show
profile use FILE`` validates it, copies it under ``~/.navig/obs-show/profiles/``
and points ``obs.show.profile`` at the copy, so a branch switch in that
repository never changes what is on air. ``NAVIG_OBS_SHOW_PROFILE`` overrides
the config key (an empty value means "no profile").

**No profile configured** → the built-in compatibility profile
(:mod:`navig_obs.show._legacy`) — what releases before 0.7 shipped — so an
existing install keeps behaving exactly as it did. **A profile configured** →
that file over the generic :data:`DEFAULTS` below; nothing of the compatibility
profile leaks into it.

Shape (``profileVersion`` 1; every key optional unless noted)::

    {
      "profileVersion": 1,                       # required
      "name": "My Show",
      "cueInput": "Show · Cue",                  # the ONE media input cues play through
      "events": {                                # browser-source page-event names
        "toast": "show-toast",                   # cards
        "character": "host",                     # the character's beats; also the
                                                 # prefix of its recording markers
        "feed": "hostFeed",                      # one event-feed row, as-is
        "captions": "show-captions",             # live captions
        "tally": "show-tally",                   # on-air state
        "qr": "show-qr",                         # the QR door card
        "fx": "show-fx"                          # an fx flash (the opening's noise)
      },
      "feeds": {
        "deploys": "https://…/patches",          # deploy feed (feed.py contract)
        "events": "https://…/events",            # event feed (events.py contract)
        "eventFields": {"place": ["venue.name"], "person": ["payload.name"]},
        "placeUpper": true
      },
      "character": {
        "modes": ["calm", "chaos"],
        "kicker": {"en": "THE NEWS"},            # the card's kicker per language
        "style": {"en": "A warm late-night host."},  # TTS delivery note per language
        "momentKinds": ["celebrate", "lag"],     # headline moments the page may report
        "clipSeconds": {"celebrate": 6},         # how long a clip rolls after each kind
        "clipCaptions": {"celebrate": {"en": "He did it."}}  # a published clip's text when
                                                 # nothing is said in it, per kind and language
      },
      "voices": {"en": {"provider": "edge", "voice": "en-US-GuyNeural"}},
      "cast": {                                  # more speakers (say --character NAME)
        "anchor": {
          "event": "anchor",                     # its own page event: {act:"speak", ms, text}
          "card": false,                         # also show the toast card?
          "voices": {"en": {"provider": "edge", "voice": "en-US-AriaNeural"}},
          "style": {"en": "A calm news anchor."},
          "reads": ["events", "deploys", "segments"]  # spoken streams it takes from the host
        }
      },
      "segments": {                              # on-air radio segments (obs.show.segments_say)
        "speaker": "anchor",                     # a cast member, or "" for the host
        "everyMinutes": 6,
        "feeds": [{"url": "https://…/story?lang={lang}", "text": "data.text",
                   "kicker": {"en": "THE STORY"}},
                  {"url": "https://…/today", "needs": ["missions"],   # skipped while 0
                   "say": {"en": "Today: {missions} missions done."}}]
      },
      "lines": {
        "templates": {"deploy": {"en": "We deployed."}},
        "templateTones": {"deploy": "deploy"},
        "events": {"opened": {"en": "{place} opened."}},
        "eventsNamed": {"arrived": {"en": "{person} arrived in {place}."}},
        "voiceSample": {"en": "Testing, one, two."}
      },
      "deploy": {                                # a published patch, spoken
        "kicker": "MY SHOW {version}",
        "headline": {"en": "We updated. {headline}."},
        "layers": {"en": "We updated {layers}{more}."},
        "and": {"en": " and "},
        "more": {"en": ", and {n} more"},
        "layerNames": {"rooms": {"en": "the rooms"}},
        "maxLayers": 3
      },
      "tones": {"opened": "live"},
      "scenes": {                                # this show's scene names
        "brb": "Be Right Back", "signalLost": "Signal Lost",
        "openingTitle": "Opening Title", "openingFallback": "Main",
        "outro": "Sign-off", "neverLeave": ["Emergency"],
        "emergency": "Emergency"                 # where a remote emergency cut lands
      },
      "studio": {
        "mapSource": "Show · Map", "fxInput": "Show · FX",
        "fxDir": "my-show/fx",                   # relative = under OBS's config dir
        "layers": {"hud": {"names": ["Show · Music"]}, "bg": {"prefix": "Show · Texture"}}
      },
      "camera": {"gradeFilter": "Show grade", "sharpenFilter": "Show sharpen"},
      "air": {                                   # the air lease (navig obs air)
        "api": "https://api.example.com",
        "switchPath": "/api/broadcast", "leasePath": "/api/lease",
        "stagePath": "/api/stage",
        "vault": {"token": "my-show/token", "ingest": "my-show/ingest"}
      },
      "control": {                               # the control channel (show/control.py):
        "pendingPath": "/api/intents/pending",   # GET ?since=<revision> with air.api +
        "ackPath": "/api/intents/{id}/ack",      # the air.vault.token bearer; {id} required
        "pollSeconds": 2                         # 0.5-30; obs.show.control turns it on
      },
      "doors": {"home": {"url": "https://example.com", "label": "SCAN", "code": "EXAMPLE.COM"}},
      "captions": {"title": "MY SHOW", "fixes": [{"pattern": "\\\\bshoe\\\\b", "replace": "Show", "ignoreCase": true}]},
      "remote": {"pages": {"home": "https://example.com"}, "replies": {"said": {"en": "Said."}}},
      "actions": {
        "deal": {
          "help": "Deal one thing on air.",
          "arg": "slug",                         # the CLI argument's name
          "method": "POST",
          "base": "https://api.example.com",
          "path": "/api/deal",
          "body": {"slug": "{arg}"},
          "auth": {"vault": "example_session", "env": "EXAMPLE_SESSION"},
          "refusals": {"field": "refused", "messages": {"busy": "already running"}}
        }
      }
    }

Unknown keys are reported by ``profile check`` as warnings, never refused: a
production may carry keys a newer navig-obs reads.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_log = logging.getLogger(__name__)

PROFILE_VERSION = 1
ENV = "NAVIG_OBS_SHOW_PROFILE"
CONFIG_KEY = "obs.show.profile"
LANG_RE = re.compile(r"^[a-z]{2}$")
NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")
TONE_RE = re.compile(r"^[a-z][a-z0-9-]{0,23}$")
_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")

# Headline moments any character page may report (a production adds its own
# with character.momentKinds).
GENERIC_MOMENTS = (
    "hacker", "celebrate", "windfall", "cuckoo", "warning", "dance", "moonwalk",
    "malfunction", "screenpeck", "anger", "uptime", "lag", "live",
)
GENERIC_CLIP_SECONDS = {
    "hacker": 13.0, "celebrate": 6.0, "windfall": 9.0, "cuckoo": 10.0,
    "warning": 6.0, "dance": 5.0, "moonwalk": 6.0, "malfunction": 5.0,
    "screenpeck": 5.0, "anger": 8.0, "uptime": 9.0, "lag": 9.0, "live": 9.0,
}

# The generic stage a configured profile starts from. Every value here is a
# neutral name; a production overrides what its pack calls things.
DEFAULTS: dict[str, Any] = {
    "profileVersion": PROFILE_VERSION,
    "name": "",
    "cueInput": "Show · Cue",
    "events": {
        "toast": "show-toast",
        "character": "show-character",
        "feed": "show-feed",
        "captions": "show-captions",
        "tally": "show-tally",
        "qr": "show-qr",
        "fx": "show-fx",
    },
    "feeds": {
        "deploys": "",
        "events": "",
        "eventFields": {"place": [], "person": []},
        "placeUpper": False,
    },
    "character": {
        "modes": [],
        "kicker": {},
        "style": {},
        "momentKinds": list(GENERIC_MOMENTS),
        "clipSeconds": dict(GENERIC_CLIP_SECONDS),
        "clipCaptions": {},
    },
    "voices": {},
    # More speakers than the host: name -> {event, card, voices, style}. A cast
    # member speaks through its OWN page event (`say --character NAME`), with
    # its own voices; `card` says whether the toast card shows its line too.
    "cast": {},
    # On-air radio segments (segments.py): a speaker reads the next feed's piece
    # every `everyMinutes`, in the stage language. Opt-in: obs.show.segments_say.
    "segments": {"speaker": "", "everyMinutes": 8, "feeds": []},
    "lines": {
        "templates": {},
        "templateTones": {},
        "events": {},
        "eventsNamed": {},
        "voiceSample": {},
    },
    "deploy": {
        "kicker": "{version}",
        "headline": {},
        "layers": {},
        "and": {"en": " and ", "fr": " et ", "ru": ", "},
        "more": {"en": ", and {n} more", "fr": ", et {n} autre{s}", "ru": " и ещё {n}"},
        "layerNames": {},
        "maxLayers": 3,
    },
    "tones": {},
    "scenes": {
        "brb": "",
        "signalLost": "",
        "openingTitle": "",
        "openingFallback": "",
        "outro": "",
        "neverLeave": [],
        "emergency": "",
    },
    "studio": {
        "mapSource": "",
        "fxInput": "Show · FX",
        "fxDir": "navig-show/fx",
        "layers": {},
        "windowSlots": {"left": "Window · Left", "right": "Window · Right", "main": "Window · Main"},
    },
    "camera": {"gradeFilter": "Studio grade", "sharpenFilter": "Studio sharpen"},
    "air": {
        "api": "",
        "switchPath": "",
        "leasePath": "",
        "stagePath": "",
        "vault": {"token": "", "ingest": ""},
    },
    "control": {"pendingPath": "", "ackPath": "", "pollSeconds": 2.0},
    "doors": {},
    "captions": {"title": "LIVE", "fixes": []},
    "remote": {"pages": {}, "replies": {}},
    "actions": {},
}

KNOWN = frozenset(DEFAULTS)
# The spoken streams a cast member may take over from the host (`cast.X.reads`).
CAST_READS = ("events", "deploys", "segments")
LAYER_KEYS = ("map", "bg", "cam", "hud", "cast", "audio")


class ProfileError(ValueError):
    """The profile is missing, unreadable, or breaks its contract."""


@dataclass(frozen=True)
class Action:
    name: str
    method: str
    base: str
    path: str
    help: str = ""
    arg: str = ""
    body: dict[str, Any] | None = None
    auth_vault: str = ""
    auth_env: str = ""
    refusal_field: str = ""
    refusal_messages: dict[str, str] = field(default_factory=dict)


# ── validation helpers ──────────────────────────────────────────────────────
def _obj(raw: Any, where: str) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ProfileError(f"{where} must be an object")
    return raw


def _str(raw: Any, where: str) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ProfileError(f"{where} must be a string")
    return raw.strip()


def _url(raw: Any, where: str) -> str:
    u = _str(raw, where)
    if u and not (u.startswith("https://") or u.startswith("http://127.0.0.1")
                  or u.startswith("http://localhost")):
        raise ProfileError(f"{where} must be https:// (or a loopback http:// URL)")
    return u


def _name(raw: Any, where: str) -> str:
    s = _str(raw, where)
    if s and not NAME_RE.match(s):
        raise ProfileError(f"{where}: {s!r} is not a valid event/mode name")
    return s


def _path(raw: Any, where: str) -> str:
    s = _str(raw, where)
    if s and not s.startswith("/"):
        raise ProfileError(f"{where} must start with /")
    return s


def _per_lang(raw: Any, where: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for lang, text in _obj(raw, where).items():
        if not LANG_RE.match(str(lang)):
            raise ProfileError(f"{where}: {lang!r} is not a two-letter language code")
        out[str(lang)] = _str(text, f"{where}.{lang}")
    return out


def _lines(raw: Any, where: str) -> dict[str, dict[str, str]]:
    return {str(k): _per_lang(v, f"{where}.{k}") for k, v in _obj(raw, where).items()}


def _strings(raw: Any, where: str) -> list[str]:
    if raw is None:
        return []
    items = [raw] if isinstance(raw, str) else raw
    if not isinstance(items, list) or not all(isinstance(x, str) and x.strip() for x in items):
        raise ProfileError(f"{where} must be a string or a list of strings")
    return [x.strip() for x in items]


def _tones(raw: Any, where: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in _obj(raw, where).items():
        t = _str(v, f"{where}.{k}")
        if not TONE_RE.match(t):
            raise ProfileError(f"{where}.{k}: {t!r} is not a valid tone")
        out[str(k)] = t
    return out


def _seconds(raw: Any, where: str) -> dict[str, float]:
    out: dict[str, float] = {}
    for k, v in _obj(raw, where).items():
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < v <= 60:
            raise ProfileError(f"{where}.{k} must be a number of seconds (0–60]")
        out[str(k)] = float(v)
    return out


def _action(name: str, raw: Any) -> Action:
    where = f"actions.{name}"
    if not NAME_RE.match(name):
        raise ProfileError(f"{where}: invalid action name")
    a = _obj(raw, where)
    method = _str(a.get("method") or "POST", f"{where}.method").upper()
    if method not in _METHODS:
        raise ProfileError(f"{where}.method must be one of {', '.join(_METHODS)}")
    base = _url(a.get("base"), f"{where}.base")
    path = _str(a.get("path"), f"{where}.path")
    if not base or not path.startswith("/"):
        raise ProfileError(f"{where} needs a base URL and a path starting with /")
    body = a.get("body")
    if body is not None and not isinstance(body, dict):
        raise ProfileError(f"{where}.body must be an object")
    auth = _obj(a.get("auth"), f"{where}.auth")
    refusals = _obj(a.get("refusals"), f"{where}.refusals")
    return Action(
        name=name,
        method=method,
        base=base.rstrip("/"),
        path=path,
        help=_str(a.get("help"), f"{where}.help"),
        arg=_str(a.get("arg"), f"{where}.arg"),
        body=body,
        auth_vault=_str(auth.get("vault"), f"{where}.auth.vault"),
        auth_env=_str(auth.get("env"), f"{where}.auth.env"),
        refusal_field=_str(refusals.get("field"), f"{where}.refusals.field"),
        refusal_messages={
            str(k): _str(v, f"{where}.refusals.messages.{k}")
            for k, v in _obj(refusals.get("messages"), f"{where}.refusals.messages").items()
        },
    )


def _layer(name: str, raw: Any) -> dict[str, Any]:
    where = f"studio.layers.{name}"
    if name not in LAYER_KEYS:
        raise ProfileError(f"{where}: layers are {', '.join(LAYER_KEYS)}")
    spec = _obj(raw, where)
    return {
        "names": _strings(spec.get("names"), f"{where}.names"),
        "prefix": _str(spec.get("prefix"), f"{where}.prefix"),
        "suffix": _str(spec.get("suffix"), f"{where}.suffix"),
    }


def _fixes(raw: Any, where: str) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ProfileError(f"{where} must be a list")
    out = []
    for i, item in enumerate(raw):
        f = _obj(item, f"{where}[{i}]")
        pattern = _str(f.get("pattern"), f"{where}[{i}].pattern")
        if not pattern:
            raise ProfileError(f"{where}[{i}].pattern is required")
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ProfileError(f"{where}[{i}].pattern does not compile ({exc})") from exc
        repl = f.get("replace")
        if not isinstance(repl, str):
            raise ProfileError(f"{where}[{i}].replace must be a string")
        out.append({"pattern": pattern, "replace": repl, "ignoreCase": bool(f.get("ignoreCase", False))})
    return out


def _doors(raw: Any) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for k, v in _obj(raw, "doors").items():
        d = _obj(v, f"doors.{k}")
        url = _str(d.get("url"), f"doors.{k}.url")
        if not url.startswith(("https://", "http://")):
            raise ProfileError(f"doors.{k}.url must be an http(s) URL")
        out[str(k).lower()] = {
            "url": url,
            "label": _str(d.get("label"), f"doors.{k}.label") or "SCAN",
            "code": _str(d.get("code"), f"doors.{k}.code"),
        }
    return out


def _check_voices(voices: dict[str, Any], where: str) -> None:
    for lang, v in voices.items():
        if not LANG_RE.match(str(lang)):
            raise ProfileError(f"{where}: {lang!r} is not a two-letter language code")
        _obj(v, f"{where}.{lang}")


def validate(doc: Any) -> tuple[dict[str, Any], list[str]]:
    """``(normalized document, warnings)`` — raises :class:`ProfileError`.

    The normalized document holds only the keys the file set (the generic
    :data:`DEFAULTS` are merged in by :func:`parse`)."""
    d = _obj(doc, "profile")
    if d.get("profileVersion") != PROFILE_VERSION:
        raise ProfileError(f"profileVersion must be {PROFILE_VERSION}")
    warnings = [f"unknown key '{k}' (ignored)" for k in d if k not in KNOWN]
    out: dict[str, Any] = {"profileVersion": PROFILE_VERSION}
    if "name" in d:
        out["name"] = _str(d["name"], "name")
    if "cueInput" in d:
        out["cueInput"] = _str(d["cueInput"], "cueInput")

    events = _obj(d.get("events"), "events")
    if events:
        out["events"] = {}
        for k, v in events.items():
            if k not in DEFAULTS["events"]:
                warnings.append(f"unknown key 'events.{k}' (ignored)")
                continue
            if _name(v, f"events.{k}"):
                out["events"][k] = _name(v, f"events.{k}")

    feeds = _obj(d.get("feeds"), "feeds")
    if feeds:
        f: dict[str, Any] = {}
        for k in ("deploys", "events"):
            if k in feeds:
                f[k] = _url(feeds[k], f"feeds.{k}")
        fields = _obj(feeds.get("eventFields"), "feeds.eventFields")
        if fields:
            f["eventFields"] = {
                k: _strings(fields.get(k), f"feeds.eventFields.{k}") for k in ("place", "person")
                if k in fields
            }
        if "placeUpper" in feeds:
            f["placeUpper"] = bool(feeds["placeUpper"])
        out["feeds"] = f

    character = _obj(d.get("character"), "character")
    if character:
        c: dict[str, Any] = {}
        if "modes" in character:
            modes = character["modes"]
            if not isinstance(modes, list):
                raise ProfileError("character.modes must be a list")
            c["modes"] = [_name(m, "character.modes[]") for m in modes]
        for k in ("kicker", "style"):
            if k in character:
                c[k] = _per_lang(character[k], f"character.{k}")
        if "momentKinds" in character:
            c["momentKinds"] = [_name(m, "character.momentKinds[]")
                                for m in _strings(character["momentKinds"], "character.momentKinds")]
        if "clipSeconds" in character:
            c["clipSeconds"] = _seconds(character["clipSeconds"], "character.clipSeconds")
        if "clipCaptions" in character:
            c["clipCaptions"] = _lines(character["clipCaptions"], "character.clipCaptions")
        out["character"] = c

    voices = _obj(d.get("voices"), "voices")
    _check_voices(voices, "voices")
    if voices:
        out["voices"] = copy.deepcopy(voices)

    cast = _obj(d.get("cast"), "cast")
    if cast:
        out["cast"] = {}
        for name, raw in cast.items():
            where = f"cast.{name}"
            key = _name(str(name), where)
            if not key:
                raise ProfileError(f"{where}: a cast member needs a name")
            member = _obj(raw, where)
            event = _name(member.get("event"), f"{where}.event")
            if not event:
                raise ProfileError(f"{where}.event is required (the page event it listens to)")
            m: dict[str, Any] = {"event": event, "card": bool(member.get("card", False))}
            mv = _obj(member.get("voices"), f"{where}.voices")
            _check_voices(mv, f"{where}.voices")
            if mv:
                m["voices"] = copy.deepcopy(mv)
            if "style" in member:
                m["style"] = _per_lang(member["style"], f"{where}.style")
            if "reads" in member:
                reads = _strings(member["reads"], f"{where}.reads")
                bad = sorted(set(reads) - set(CAST_READS))
                if bad:
                    raise ProfileError(f"{where}.reads: {bad} - a member reads {', '.join(CAST_READS)}")
                m["reads"] = reads
            for k in member:
                if k not in ("event", "card", "voices", "style", "reads"):
                    warnings.append(f"unknown key '{where}.{k}' (ignored)")
            out["cast"][key] = m

    segments = _obj(d.get("segments"), "segments")
    if segments:
        sg: dict[str, Any] = {}
        speaker = _str(segments.get("speaker"), "segments.speaker")
        if speaker and speaker not in (out.get("cast") or {}):
            raise ProfileError(f"segments.speaker {speaker!r} is not a cast member")
        sg["speaker"] = speaker
        every = segments.get("everyMinutes", 8)
        if not isinstance(every, (int, float)) or not 2 <= every <= 120:
            raise ProfileError("segments.everyMinutes must be a number from 2 to 120")
        sg["everyMinutes"] = every
        feeds = segments.get("feeds") or []
        if not isinstance(feeds, list):
            raise ProfileError("segments.feeds must be a list")
        sg["feeds"] = []
        for i, raw in enumerate(feeds):
            where = f"segments.feeds[{i}]"
            f = _obj(raw, where)
            url = _url(f.get("url"), f"{where}.url")
            text = _str(f.get("text"), f"{where}.text")
            say = _per_lang(f["say"], f"{where}.say") if "say" in f else {}
            if not url or not (text or say):
                raise ProfileError(f"{where} needs a url and either the text's path ('text') "
                                   "or a sentence per language ('say')")
            item: dict[str, Any] = {"url": url}
            if text:
                item["text"] = text
            if say:
                item["say"] = say
                if "needs" in f:
                    item["needs"] = _strings(f["needs"], f"{where}.needs")
            if "kicker" in f:
                item["kicker"] = _per_lang(f["kicker"], f"{where}.kicker")
            sg["feeds"].append(item)
        out["segments"] = sg

    lines = _obj(d.get("lines"), "lines")
    if lines:
        ln: dict[str, Any] = {}
        for k in ("templates", "events", "eventsNamed"):
            if k in lines:
                ln[k] = _lines(lines[k], f"lines.{k}")
        if "templateTones" in lines:
            ln["templateTones"] = _tones(lines["templateTones"], "lines.templateTones")
        if "voiceSample" in lines:
            ln["voiceSample"] = _per_lang(lines["voiceSample"], "lines.voiceSample")
        out["lines"] = ln

    deploy = _obj(d.get("deploy"), "deploy")
    if deploy:
        dp: dict[str, Any] = {}
        if "kicker" in deploy:
            dp["kicker"] = _str(deploy["kicker"], "deploy.kicker")
        for k in ("headline", "layers", "and", "more"):
            if k in deploy:
                # Joiners keep their spaces; templates are trimmed.
                raw = _obj(deploy[k], f"deploy.{k}")
                for lang, text in raw.items():
                    if not LANG_RE.match(str(lang)):
                        raise ProfileError(f"deploy.{k}: {lang!r} is not a two-letter language code")
                    if not isinstance(text, str):
                        raise ProfileError(f"deploy.{k}.{lang} must be a string")
                dp[k] = {str(lang): (t if k in ("and", "more") else t.strip()) for lang, t in raw.items()}
        if "layerNames" in deploy:
            dp["layerNames"] = _lines(deploy["layerNames"], "deploy.layerNames")
        if "maxLayers" in deploy:
            n = deploy["maxLayers"]
            if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= 10:
                raise ProfileError("deploy.maxLayers must be an integer 1–10")
            dp["maxLayers"] = n
        out["deploy"] = dp

    if "tones" in d:
        out["tones"] = _tones(d["tones"], "tones")

    scenes = _obj(d.get("scenes"), "scenes")
    if scenes:
        sc: dict[str, Any] = {}
        for k, v in scenes.items():
            if k == "neverLeave":
                sc[k] = _strings(v, "scenes.neverLeave")
            elif k in DEFAULTS["scenes"]:
                sc[k] = _str(v, f"scenes.{k}")
            else:
                warnings.append(f"unknown key 'scenes.{k}' (ignored)")
        out["scenes"] = sc

    studio = _obj(d.get("studio"), "studio")
    if studio:
        st: dict[str, Any] = {}
        for k in ("mapSource", "fxInput", "fxDir"):
            if k in studio:
                st[k] = _str(studio[k], f"studio.{k}")
        if "layers" in studio:
            st["layers"] = {str(k): _layer(str(k), v) for k, v in _obj(studio["layers"], "studio.layers").items()}
        if "windowSlots" in studio:
            slots = _obj(studio["windowSlots"], "studio.windowSlots")
            st["windowSlots"] = {str(k): _str(v, f"studio.windowSlots.{k}") for k, v in slots.items()}
        out["studio"] = st

    camera = _obj(d.get("camera"), "camera")
    if camera:
        out["camera"] = {k: _str(camera[k], f"camera.{k}") for k in ("gradeFilter", "sharpenFilter")
                         if k in camera}

    air = _obj(d.get("air"), "air")
    if air:
        a: dict[str, Any] = {}
        if "api" in air:
            a["api"] = _url(air["api"], "air.api").rstrip("/")
        for k in ("switchPath", "leasePath", "stagePath"):
            if k in air:
                a[k] = _path(air[k], f"air.{k}")
        vault = _obj(air.get("vault"), "air.vault")
        if vault:
            a["vault"] = {k: _str(vault[k], f"air.vault.{k}") for k in ("token", "ingest") if k in vault}
        out["air"] = a

    control = _obj(d.get("control"), "control")
    if control:
        ct: dict[str, Any] = {}
        for k, v in control.items():
            if k == "pendingPath":
                ct[k] = _path(v, "control.pendingPath")
            elif k == "ackPath":
                ct[k] = _path(v, "control.ackPath")
                if ct[k] and "{id}" not in ct[k]:
                    raise ProfileError("control.ackPath must carry {id} (the intent id)")
            elif k == "pollSeconds":
                if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0.5 <= v <= 30:
                    raise ProfileError("control.pollSeconds must be a number of seconds [0.5-30]")
                ct[k] = float(v)
            else:
                warnings.append(f"unknown key 'control.{k}' (ignored)")
        out["control"] = ct

    if "doors" in d:
        out["doors"] = _doors(d["doors"])

    captions = _obj(d.get("captions"), "captions")
    if captions:
        cp: dict[str, Any] = {}
        if "title" in captions:
            cp["title"] = _str(captions["title"], "captions.title")
        if "fixes" in captions:
            cp["fixes"] = _fixes(captions["fixes"], "captions.fixes")
        out["captions"] = cp

    remote = _obj(d.get("remote"), "remote")
    if remote:
        r: dict[str, Any] = {}
        if "pages" in remote:
            r["pages"] = {
                str(k).lower(): _url(v, f"remote.pages.{k}")
                for k, v in _obj(remote["pages"], "remote.pages").items()
            }
        if "replies" in remote:
            r["replies"] = _lines(remote["replies"], "remote.replies")
        out["remote"] = r

    if "actions" in d:
        actions = _obj(d["actions"], "actions")
        for k, v in actions.items():
            _action(str(k), v)  # validate now; Profile.actions builds them
        out["actions"] = copy.deepcopy(actions)
    return out, warnings


def merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    """``over`` on ``base``: objects merge key by key, anything else replaces."""
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


class Profile:
    """A validated profile over the generic :data:`DEFAULTS`."""

    def __init__(self, doc: dict[str, Any], *, source: str = "", legacy: bool = False,
                 warnings: list[str] | None = None) -> None:
        self.raw = merge(DEFAULTS, doc)
        self.source = source
        self.legacy = legacy
        self.warnings = list(warnings or [])

    # ── access ──────────────────────────────────────────────────────────────
    def get(self, dotted: str, default: Any = None) -> Any:
        cur: Any = self.raw
        for part in dotted.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return default
            cur = cur[part]
        return cur

    def text(self, dotted: str) -> str:
        v = self.get(dotted, "")
        return v if isinstance(v, str) else ""

    def lang_text(self, dotted: str, lang: str | None) -> str:
        """``dotted`` is a per-language object: ``lang``, else English, else ""."""
        table = self.get(dotted) or {}
        if not isinstance(table, dict):
            return ""
        return str(table.get(lang or "en") or table.get("en") or "")

    def event(self, kind: str) -> str:
        return self.text(f"events.{kind}") or DEFAULTS["events"][kind]

    @property
    def cast(self) -> dict[str, dict[str, Any]]:
        """The extra speakers: name -> {event, card, voices?, style?, reads?}."""
        raw = self.get("cast") or {}
        return {str(k): v for k, v in raw.items() if isinstance(v, dict) and v.get("event")}

    def reader(self, stream: str) -> dict[str, Any] | None:
        """The cast member that reads ``stream`` (events | deploys | segments)
        on air, or None — then the host does, as before."""
        for member in self.cast.values():
            if stream in (member.get("reads") or ()):
                return member
        return None

    @property
    def name(self) -> str:
        return self.text("name")

    @property
    def cue_input(self) -> str:
        return self.text("cueInput") or DEFAULTS["cueInput"]

    @property
    def modes(self) -> tuple[str, ...]:
        return tuple(self.get("character.modes") or ())

    @property
    def tones(self) -> dict[str, str]:
        return dict(self.get("tones") or {})

    @property
    def actions(self) -> dict[str, Action]:
        return {str(k): _action(str(k), v) for k, v in (self.get("actions") or {}).items()}

    def summary(self) -> dict[str, Any]:
        return {
            "name": self.name or None,
            "source": self.source or None,
            "legacy": self.legacy,
            "cueInput": self.cue_input,
            "events": dict(self.get("events") or {}),
            "feeds": {
                "deploys": self.text("feeds.deploys") or None,
                "events": self.text("feeds.events") or None,
            },
            "languages": sorted(
                set(self.get("character.kicker") or {}) | set(self.get("voices") or {})
                | set(self.get("character.style") or {})
            ),
            "templates": sorted(self.get("lines.templates") or {}),
            "eventLines": sorted(set(self.get("lines.events") or {}) | set(self.get("lines.eventsNamed") or {})),
            "scenes": {k: v for k, v in (self.get("scenes") or {}).items() if v},
            "air": bool(self.text("air.api") and self.text("air.leasePath")),
            "control": bool(self.text("air.api") and self.text("control.pendingPath")
                            and self.text("control.ackPath")),
            "doors": sorted(self.get("doors") or {}),
            "pages": sorted(self.get("remote.pages") or {}),
            "actions": sorted(self.get("actions") or {}),
            "warnings": list(self.warnings),
        }


def parse(doc: Any, source: str = "", *, legacy: bool = False) -> Profile:
    """A validated :class:`Profile` from a decoded JSON document."""
    normalized, warnings = validate(doc)
    return Profile(normalized, source=source or "<inline>", legacy=legacy, warnings=warnings)


def load(path: Path) -> Profile:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ProfileError(f"no profile at {path}") from exc
    except (OSError, ValueError) as exc:
        raise ProfileError(f"cannot read profile {path} ({exc})") from exc
    return parse(doc, str(path))


# ── the active profile ──────────────────────────────────────────────────────
def configured_path() -> Path | None:
    """The profile the operator configured, or None (an empty env value = none)."""
    raw = os.environ.get(ENV)
    if raw is None:
        try:
            from navig.config import get as cfg_get  # lazy: standalone has no navig

            value = cfg_get(CONFIG_KEY, None)
            raw = None if value is None else str(value)
        except Exception:  # noqa: BLE001 — standalone / unreadable config
            raw = None
    raw = (raw or "").strip()
    return Path(raw).expanduser() if raw else None


_CACHE: dict[Any, Profile] = {}


def legacy() -> Profile:
    """The built-in compatibility profile (what releases before 0.7 shipped)."""
    hit = _CACHE.get("legacy")
    if hit is None:
        from navig_obs.show import _legacy

        hit = parse(_legacy.PROFILE, _legacy.SOURCE, legacy=True)
        _CACHE["legacy"] = hit
    return hit


def active() -> Profile:
    """The configured profile, else the compatibility profile.

    A configured profile that cannot be read logs why and runs on the generic
    defaults — never on another production's."""
    path = configured_path()
    if path is None:
        return legacy()
    try:
        key = (str(path), path.stat().st_mtime_ns)
    except OSError:
        key = (str(path), None)
    hit = _CACHE.get(key)
    if hit is not None:
        return hit
    try:
        hit = load(path)
    except ProfileError as exc:
        _log.warning("navig-obs: show profile unusable (%s) — running on generic defaults", exc)
        hit = Profile({}, source=str(path), warnings=[str(exc)])
    _CACHE[key] = hit
    return hit


def reset_cache() -> None:
    _CACHE.clear()


def profiles_dir() -> Path:
    from navig_obs.show.settings import state_dir

    return state_dir() / "profiles"


def install(src: Path) -> tuple[Path, Profile]:
    """Validate ``src`` and copy it under :func:`profiles_dir` (the stored copy
    is what goes on air, so a branch switch in the production's repo never does)."""
    prof = load(src)
    stem = re.sub(r"[^A-Za-z0-9_-]+", "-", (prof.name or src.stem)).strip("-").lower() or "show"
    dest = profiles_dir() / f"{stem}.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".tmp")
    tmp.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    tmp.replace(dest)
    return dest, prof


# ── reading feed rows ───────────────────────────────────────────────────────
def dig(row: dict[str, Any], dotted: str) -> Any:
    """``dig({"a": {"b": 1}}, "a.b") == 1``; anything missing is None."""
    cur: Any = row
    for part in dotted.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def first_text(row: dict[str, Any], paths: Any, limit: int = 60) -> str | None:
    for p in paths or ():
        v = dig(row, p)
        if isinstance(v, str) and v.strip():
            return v.strip()[:limit]
    return None
