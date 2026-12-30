"""Show-events settings: navig config ``obs.show.*`` (env overrides for tests/ops).

Precedence for every setting: env var > config key > the show profile
(``obs.show.profile``; :mod:`navig_obs.show.profile`) > the generic default.
With no profile configured the built-in compatibility profile answers, so an
install that never set a profile behaves as before.

| key                      | env                          | default                                      |
|--------------------------|------------------------------|----------------------------------------------|
| obs.show.enabled         | NAVIG_OBS_SHOW_ENABLED       | false                                        |
| obs.show.profile         | NAVIG_OBS_SHOW_PROFILE       | — (the built-in compatibility profile)       |
| obs.show.deploy_feed     | NAVIG_OBS_SHOW_DEPLOY_FEED   | profile ``feeds.deploys``                    |
| obs.show.poll_seconds    | NAVIG_OBS_SHOW_POLL_SECONDS  | 60 (floor 15)                                |
| obs.show.cues_file       | NAVIG_OBS_SHOW_CUES_FILE     | ~/.navig/obs-show/cues.json                  |
| obs.show.cue_input       | NAVIG_OBS_SHOW_CUE_INPUT     | profile ``cueInput``                         |
| obs.show.toast_event     | —                            | profile ``events.toast``                     |
| obs.show.events_feed     | NAVIG_OBS_SHOW_EVENTS_FEED   | profile ``feeds.events``                     |
| obs.show.feed_event      | —                            | profile ``events.feed``                      |
| obs.show.character_event | —                            | profile ``events.character``                 |
| obs.show.events_say      | NAVIG_OBS_SHOW_EVENTS_SAY    | false (TTS can bill per line)                |
| obs.show.segments_say    | NAVIG_OBS_SHOW_SEGMENTS_SAY  | false — the profile's radio segments, on air |
| obs.show.deploy_say      | NAVIG_OBS_SHOW_DEPLOY_SAY    | false — a published patch is SPOKEN          |
| obs.show.say_on_air_only | NAVIG_OBS_SHOW_SAY_ON_AIR_ONLY | true — the bridge speaks only while streaming or recording |
| obs.show.say_voices      | NAVIG_OBS_SHOW_SAY_VOICES    | per-language voices (profile ``voices``)     |
| obs.show.say_lang        | NAVIG_OBS_SHOW_SAY_LANG      | en (when the collection names no language)   |
| obs.show.say_provider    | NAVIG_OBS_SHOW_SAY_PROVIDER  | — (one provider for every language; legacy)  |
| obs.show.say_voice       | NAVIG_OBS_SHOW_SAY_VOICE     | — (with say_provider; legacy)                |
| obs.show.frames_watch    | NAVIG_OBS_SHOW_FRAMES_WATCH  | true (dropped frames → the character's lag line)|
| obs.show.health_director | NAVIG_OBS_SHOW_HEALTH_DIRECTOR | false (sustained stream drops → BRB scene) |
| obs.show.brb_scene       | NAVIG_OBS_SHOW_BRB_SCENE     | profile ``scenes.brb``                       |
| obs.show.tally           | NAVIG_OBS_SHOW_TALLY         | true (stream/record state → overlay + desk light)|
| obs.show.opening         | NAVIG_OBS_SHOW_OPENING (JSON)| on — the go-live opening (``opening.py``)    |
| obs.show.outro           | NAVIG_OBS_SHOW_OUTRO (JSON)  | on — cut to the outro scene to end the show (``outro.py``) |
| obs.show.air_hold_first  | NAVIG_OBS_SHOW_AIR_HOLD_FIRST | false (hold OBS ~25 s while the VPS stands down) |
| obs.show.control         | NAVIG_OBS_SHOW_CONTROL       | false — apply the control room's intents (``control.py``) |

The keys and env vars these replaced still answer (``_legacy.CONFIG_KEYS`` /
``_legacy.ENV_VARS``), read after the new name.

``say_voices`` maps a language to ``{provider, voice, style, fx}`` (see
``voices.py``); the stage's language (the loaded collection's ``(en|fr|ru)``)
picks the entry. ``say_provider``/``say_voice``, when set, force one voice for
every language — the old single-voice behaviour.

An empty ``deploy_feed`` turns the deploy watcher off; the sale ring still works.
An empty ``events_feed`` turns the character's event-feed reactions off.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from navig_sdk.host import coerce_bool

from navig_obs.show import _legacy
from navig_obs.show import profile as profile_mod



def _from_profile(read):  # noqa: ANN001, ANN202 — a dataclass default factory
    """A field default read from the active show profile when the settings are built."""
    return field(default_factory=lambda: read(profile_mod.active()))

DEFAULT_SAY_PROVIDER = "edge"  # kept for callers; no longer a forced default
MIN_POLL_SECONDS = 15


def state_dir() -> Path:
    return Path.home() / ".navig" / "obs-show"


@dataclass(frozen=True)
class ShowSettings:
    enabled: bool = False
    deploy_feed: str = ""
    poll_seconds: int = 60
    cues_file: Path = Path()
    cue_input: str = _from_profile(lambda p: p.cue_input)
    toast_event: str = _from_profile(lambda p: p.event("toast"))
    events_feed: str = ""
    feed_event: str = _from_profile(lambda p: p.event("feed"))
    character_event: str = _from_profile(lambda p: p.event("character"))
    events_say: bool = False
    segments_say: bool = False
    deploy_say: bool = False
    say_on_air_only: bool = True
    say_provider: str | None = None
    say_voice: str | None = None
    say_voices: Any = None
    say_lang: str = "en"
    frames_watch: bool = True
    health_director: bool = False
    brb_scene: str = _from_profile(lambda p: p.text("scenes.brb"))
    tally: bool = True
    opening: Any = None  # raw mapping; opening.load_opening() reads it
    # Off: measured live 2026-12-02 (no old takeover script racing it), OBS and
    # the VPS overlap ~8 s on the one ingest with no reconnect, no stall and the
    # same broadcast — and OBS refuses StopStream while still "starting", so a
    # hold could not land anyway. On = the hold-first hand-over, 25 s of dead air.
    air_hold_first: bool = False
    outro: Any = None  # raw mapping; outro.load_outro() reads it
    # Off: on, this machine's OBS takes scene changes from the show's API
    # (profile ``control``) — the one remote writer, opted into per machine.
    control: bool = False


def _cfg_one(key: str) -> str | None:
    try:
        from navig.config import get as cfg_get  # lazy: standalone has no navig

        value = cfg_get(key, None)
        return None if value is None else str(value)
    except Exception:  # noqa: BLE001 — standalone / unreadable config
        return None


def _cfg(key: str) -> str | None:
    """A config value; a renamed key falls back to its old name."""
    value = _cfg_one(key)
    if value is None and key in _legacy.CONFIG_KEYS:
        value = _cfg_one(_legacy.CONFIG_KEYS[key])
    return value


def _cfg_raw(key: str) -> Any:
    """A config value as stored (a mapping stays a mapping)."""
    try:
        from navig.config import get as cfg_get  # lazy: standalone has no navig

        return cfg_get(key, None)
    except Exception:  # noqa: BLE001
        return None


def _env(name: str) -> str | None:
    raw = os.environ.get(name)
    if raw is None and name in _legacy.ENV_VARS:
        raw = os.environ.get(_legacy.ENV_VARS[name])
    return raw


def _pick(env: str | None, key: str) -> str | None:
    if env:
        raw = _env(env)
        if raw is not None:
            return raw
    return _cfg(key)


def load_settings() -> ShowSettings:
    prof = profile_mod.active()
    poll_raw = _pick("NAVIG_OBS_SHOW_POLL_SECONDS", "obs.show.poll_seconds")
    try:
        poll = max(MIN_POLL_SECONDS, int(poll_raw)) if poll_raw else 60
    except ValueError:
        poll = 60
    feed = _pick("NAVIG_OBS_SHOW_DEPLOY_FEED", "obs.show.deploy_feed")
    cues = _pick("NAVIG_OBS_SHOW_CUES_FILE", "obs.show.cues_file")
    events = _pick("NAVIG_OBS_SHOW_EVENTS_FEED", "obs.show.events_feed")
    voice = (_pick("NAVIG_OBS_SHOW_SAY_VOICE", "obs.show.say_voice") or "").strip()
    brb = (_pick("NAVIG_OBS_SHOW_BRB_SCENE", "obs.show.brb_scene") or "").strip()
    return ShowSettings(
        enabled=coerce_bool(_pick("NAVIG_OBS_SHOW_ENABLED", "obs.show.enabled"), False),
        deploy_feed=prof.text("feeds.deploys") if feed is None else feed.strip(),
        poll_seconds=poll,
        cues_file=Path(cues).expanduser() if cues else state_dir() / "cues.json",
        cue_input=_pick("NAVIG_OBS_SHOW_CUE_INPUT", "obs.show.cue_input")
        or prof.cue_input,
        toast_event=_cfg("obs.show.toast_event") or prof.event("toast"),
        events_feed=prof.text("feeds.events") if events is None else events.strip(),
        feed_event=_cfg("obs.show.feed_event") or prof.event("feed"),
        character_event=_cfg("obs.show.character_event") or prof.event("character"),
        segments_say=coerce_bool(
            _pick("NAVIG_OBS_SHOW_SEGMENTS_SAY", "obs.show.segments_say"), False
        ),
        events_say=coerce_bool(
            _pick("NAVIG_OBS_SHOW_EVENTS_SAY", "obs.show.events_say"), False
        ),
        deploy_say=coerce_bool(
            _pick("NAVIG_OBS_SHOW_DEPLOY_SAY", "obs.show.deploy_say"), False
        ),
        say_on_air_only=coerce_bool(
            _pick("NAVIG_OBS_SHOW_SAY_ON_AIR_ONLY", "obs.show.say_on_air_only"), True
        ),
        say_provider=(
            _pick("NAVIG_OBS_SHOW_SAY_PROVIDER", "obs.show.say_provider") or ""
        ).strip()
        or None,
        say_voice=voice or None,
        say_voices=os.environ.get("NAVIG_OBS_SHOW_SAY_VOICES")
        or _cfg_raw("obs.show.say_voices"),
        say_lang=(_pick("NAVIG_OBS_SHOW_SAY_LANG", "obs.show.say_lang") or "en")
        .strip()
        .lower()
        or "en",
        frames_watch=coerce_bool(
            _pick("NAVIG_OBS_SHOW_FRAMES_WATCH", "obs.show.frames_watch"), True
        ),
        # Opt-in: it changes the scene ON AIR by itself.
        health_director=coerce_bool(
            _pick("NAVIG_OBS_SHOW_HEALTH_DIRECTOR", "obs.show.health_director"), False
        ),
        brb_scene=brb or prof.text("scenes.brb"),
        tally=coerce_bool(_pick("NAVIG_OBS_SHOW_TALLY", "obs.show.tally"), True),
        opening=os.environ.get("NAVIG_OBS_SHOW_OPENING") or _cfg_raw("obs.show.opening"),
        outro=os.environ.get("NAVIG_OBS_SHOW_OUTRO") or _cfg_raw("obs.show.outro"),
        air_hold_first=coerce_bool(
            _pick("NAVIG_OBS_SHOW_AIR_HOLD_FIRST", "obs.show.air_hold_first"), False
        ),
        control=coerce_bool(_pick("NAVIG_OBS_SHOW_CONTROL", "obs.show.control"), False),
    )
