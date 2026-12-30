"""The brightness saved for ``restore`` — one small JSON file in NAVIG's config dir.

Only levels this plugin changed are remembered, and only the ORIGINAL one: dimming
twice must not overwrite 50% with 30%.  A read failure returns an empty state rather
than raising — a broken state file must never stop a monitor from being dimmed — but
the write is atomic so the file itself cannot be left half-written.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_log = logging.getLogger(__name__)

_FILENAME = "display-state.json"
_VERSION = 1


def state_path() -> Path:
    from navig.platform.paths import config_dir

    return config_dir() / _FILENAME


def load() -> dict[str, Any]:
    """``{"saved": {monitor key: {"percent": int, "at": iso}}}``; empty on any problem."""
    path = state_path()
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"saved": {}}
    except OSError as exc:
        _log.debug("display state unreadable: %s", exc)
        return {"saved": {}}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        _log.warning("display state %s is not JSON — ignoring it", path)
        return {"saved": {}}
    saved = data.get("saved") if isinstance(data, dict) else None
    return {"saved": saved if isinstance(saved, dict) else {}}


def save(state: dict[str, Any]) -> None:
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": _VERSION,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "saved": state.get("saved") or {},
    }
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def remember(levels: dict[str, int]) -> None:
    """Record ``{monitor key: current percent}`` for keys not already remembered."""
    if not levels:
        return
    state = load()
    saved = state.setdefault("saved", {})
    changed = False
    stamp = datetime.now(timezone.utc).isoformat()
    for key, percent in levels.items():
        if key in saved:
            continue
        saved[key] = {"percent": int(percent), "at": stamp}
        changed = True
    if changed:
        try:
            save(state)
        except OSError as exc:  # a full/read-only disk must not fail the dim itself
            _log.warning("display state not saved (%s) — restore will not know this level", exc)


def take(keys: list[str]) -> dict[str, int]:
    """Return remembered percents for *keys* and forget exactly those entries."""
    state = load()
    saved = state.get("saved") or {}
    taken: dict[str, int] = {}
    for key in keys:
        entry = saved.pop(key, None)
        if isinstance(entry, dict) and isinstance(entry.get("percent"), int):
            taken[key] = int(entry["percent"])
    if taken:
        try:
            save(state)
        except OSError as exc:
            _log.warning("display state not saved (%s)", exc)
    return taken
