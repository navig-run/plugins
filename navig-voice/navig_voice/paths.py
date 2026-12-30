"""Where navig-voice keeps its state, resolved the way the rest of NAVIG resolves it.

One directory holds everything an operator may inspect or edit by hand:

* ``timers.json`` — running timers (survive a restart),
* ``alarms.json`` — one-shot and daily alarms,
* ``persona.yaml`` — optional overrides for the lines the persona skill speaks.

``$NAVIG_CONFIG_DIR`` wins when it is set (tests, parallel profiles); otherwise
the NAVIG config dir is ``~/.navig``. The SDK's own resolver is used when it is
importable so a plugin under NAVIG and a standalone ``navig-voice`` agree on the
path, and the fallback below mirrors it exactly.
"""

from __future__ import annotations

import os
from pathlib import Path

VOICE_SUBDIR = "voice"
TIMERS_FILE = "timers.json"
ALARMS_FILE = "alarms.json"
PERSONA_FILE = "persona.yaml"
PROFILE_FILE = "profile.json"
PLANS_FILE = "plans.json"


def config_root() -> Path:
    """The NAVIG config root — ``$NAVIG_CONFIG_DIR`` or ``~/.navig``."""
    try:
        from navig_sdk.host import config_dir  # noqa: PLC0415 - optional at import time
    except ImportError:
        override = os.environ.get("NAVIG_CONFIG_DIR", "").strip()
        if override:
            return Path(override).expanduser()
        return Path.home() / ".navig"
    try:
        return Path(config_dir())
    except Exception:  # noqa: BLE001 - a broken SDK must not make the plugin unusable
        override = os.environ.get("NAVIG_CONFIG_DIR", "").strip()
        return Path(override).expanduser() if override else Path.home() / ".navig"


def voice_dir() -> Path:
    """The navig-voice state directory. Never created implicitly by a read."""
    return config_root() / VOICE_SUBDIR


def timers_path() -> Path:
    return voice_dir() / TIMERS_FILE


def alarms_path() -> Path:
    return voice_dir() / ALARMS_FILE


def persona_path() -> Path:
    return voice_dir() / PERSONA_FILE


def profile_path() -> Path:
    return voice_dir() / PROFILE_FILE


def plans_path() -> Path:
    return voice_dir() / PLANS_FILE


def ensure_dir() -> Path:
    """Create the voice directory (writes only) and return it."""
    path = voice_dir()
    path.mkdir(parents=True, exist_ok=True)
    return path


def describe() -> dict[str, str]:
    """The paths as text — the shape ``--json`` commands report."""
    return {
        "config_root": str(config_root()),
        "voice_dir": str(voice_dir()),
        "timers": str(timers_path()),
        "alarms": str(alarms_path()),
        "persona": str(persona_path()),
        "profile": str(profile_path()),
        "plans": str(plans_path()),
    }
