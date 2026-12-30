"""Where navig-home keeps its state, and how it describes it.

One home directory holds everything an operator edits by hand:

* ``devices.yaml`` — the inventory (the single source of truth for what this machine
  is allowed to control),
* ``scenes.yaml`` — named multi-device scenes,
* ``persona.yaml`` — the lines the ``watch --announce`` layer speaks,
* ``wake.yaml`` — the morning wake-up orchestration.

Credentials live one level up in ``livebox/password``: the router admin password is a
secret, so it is never stored beside an inventory that people paste into issues.

The directory follows the same rule as the rest of NAVIG: ``$NAVIG_CONFIG_DIR`` when it
is set (tests, parallel profiles), otherwise ``~/.navig``.
"""

from __future__ import annotations

import os
from pathlib import Path

HOME_SUBDIR = "home"
LIVEBOX_SUBDIR = "livebox"
LG_SUBDIR = "lg"
DEVICES_FILE = "devices.yaml"
SCENES_FILE = "scenes.yaml"
PERSONA_FILE = "persona.yaml"
WAKE_FILE = "wake.yaml"
LIVEBOX_PASSWORD_FILE = "password"
LG_SESSION_FILE = "session.json"
WIFI_VM_FILE = "wifi-vm.yaml"
CAPTURES_SUBDIR = "captures"


def config_root() -> Path:
    """The NAVIG config root — ``$NAVIG_CONFIG_DIR`` or ``~/.navig``."""
    override = os.environ.get("NAVIG_CONFIG_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".navig"


def home_dir() -> Path:
    """The navig-home state directory. Never created implicitly by a read."""
    return config_root() / HOME_SUBDIR


def devices_path() -> Path:
    return home_dir() / DEVICES_FILE


def scenes_path() -> Path:
    return home_dir() / SCENES_FILE


def persona_path() -> Path:
    return home_dir() / PERSONA_FILE


def wake_path() -> Path:
    return home_dir() / WAKE_FILE


def livebox_dir() -> Path:
    """The Livebox credential directory (owner-only; never logged)."""
    return config_root() / LIVEBOX_SUBDIR


def livebox_password_path() -> Path:
    return livebox_dir() / LIVEBOX_PASSWORD_FILE


def lg_dir() -> Path:
    """The LG sign-in directory (owner-only; holds a refresh token, never logged)."""
    return config_root() / LG_SUBDIR


def lg_session_path() -> Path:
    return lg_dir() / LG_SESSION_FILE


def wifi_vm_path() -> Path:
    """The Wi-Fi survey VM config (no secret; the password stays in the environment)."""
    return home_dir() / WIFI_VM_FILE


def captures_dir() -> Path:
    """Forensic captures (pcap/csv/netxml), one timestamped directory per run."""
    return home_dir() / CAPTURES_SUBDIR


def ensure_dir() -> Path:
    """Create the home directory (writes only) and return it."""
    path = home_dir()
    path.mkdir(parents=True, exist_ok=True)
    return path


def describe() -> dict[str, str]:
    return {
        "config_root": str(config_root()),
        "home_dir": str(home_dir()),
        "devices": str(devices_path()),
        "scenes": str(scenes_path()),
        "persona": str(persona_path()),
        "wake": str(wake_path()),
        "livebox_password": str(livebox_password_path()),
        "lg_session": str(lg_session_path()),
        "wifi_vm": str(wifi_vm_path()),
        "captures": str(captures_dir()),
    }
