"""Where the plugin keeps its own state (never the app's).

* ``state.json`` — small remembered values (pre-mute volume, last attach metadata).
* ``events/``    — opt-in bounded JSONL event capture (see :mod:`navig_youtube_music.events`).
* ``exports/``   — default export destination.

All data lives under NAVIG's data dir (``navig_sdk.host.data_dir()`` when available, else
``NAVIG_DATA_DIR`` / ``~/.navig/data``) and is documented in the README: users must be able to
find — and delete — what NAVIG observed.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

APP_DIR = "youtube-music"


def data_root() -> Path:
    try:
        from navig_sdk.host import data_dir as _navig_data_dir  # noqa: PLC0415

        base = Path(_navig_data_dir())
    except Exception:  # noqa: BLE001 - standalone fallback, never a crash
        override = os.environ.get("NAVIG_DATA_DIR", "").strip()
        base = Path(override) if override else Path.home() / ".navig" / "data"
    return base / APP_DIR


def state_path() -> Path:
    return data_root() / "state.json"


def events_dir() -> Path:
    return data_root() / "events"


def exports_dir() -> Path:
    return data_root() / "exports"


def vibe_path() -> Path:
    """Where the local vibe/feedback store lives (inspectable, erasable)."""
    return data_root() / "vibe.json"


def screenshots_dir() -> Path:
    try:
        from navig_sdk.host import media_dir  # noqa: PLC0415

        return Path(media_dir("youtube-music"))
    except Exception:  # noqa: BLE001
        return data_root() / "screenshots"


def read_state() -> dict[str, Any]:
    try:
        data = json.loads(state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_state(values: dict[str, Any]) -> Path:
    """Atomically update ``state.json`` (never leaves a truncated file behind)."""
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    merged = {**read_state(), **values}
    text = json.dumps(merged, indent=2, sort_keys=True, ensure_ascii=False)
    temp = path.with_suffix(".tmp")
    temp.write_text(text, encoding="utf-8")
    os.replace(temp, path)
    return path


def read_flag(name: str, default: bool = False) -> bool:
    """Boolean env flag; ``navig config set … false`` stores the *string* "false"."""
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw not in {"0", "false", "no", "off", "disabled"}


def resolve_out(path: str | Path) -> Path:
    """Resolve a user-typed path the way the rest of NAVIG does (never ``Path.cwd()``)."""
    raw = str(path)
    try:
        from navig.platform.paths import resolve_user_path  # noqa: PLC0415 - inside navig only

        return Path(resolve_user_path(raw))
    except Exception:  # noqa: BLE001 - standalone: expand relative to the invocation cwd
        return Path(raw).expanduser().resolve()
