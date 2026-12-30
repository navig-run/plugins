"""Where composed wallpapers live, and what was active before.

Storage is a flat directory plus one index file — no database, because a wallpaper is a
file a human will find in Explorer:

    ~/.navig/wallpapers/
      index.json                      active / previous / produced items
      grid-wallpaper-20261018-142233.png
      grid-wallpaper-20261018-142233-preview.jpg

``NAVIG_DATA_DIR`` is honoured when navig sets it, so a portable install keeps its
wallpapers beside the rest of its data.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = 1


def data_root() -> Path:
    raw = os.environ.get("NAVIG_DATA_DIR", "").strip()
    base = Path(raw).expanduser() if raw else Path.home() / ".navig"
    return base / "wallpapers"


def index_path() -> Path:
    return data_root() / "index.json"


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def load() -> dict:
    path = index_path()
    if not path.is_file():
        return {"schema": SCHEMA, "active": None, "previous": None, "items": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"schema": SCHEMA, "active": None, "previous": None, "items": []}
    data.setdefault("schema", SCHEMA)
    data.setdefault("active", None)
    data.setdefault("previous", None)
    data.setdefault("items", [])
    return data


def save(data: dict) -> Path:
    path = index_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(path)  # atomic: a crash mid-write must not corrupt the index
    return path


def slug(text: str, limit: int = 48) -> str:
    out = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return (out[:limit].rstrip("-")) or "wallpaper"


def target_for(prompt: str | None, *, prefix: str = "") -> Path:
    """A fresh file path inside the library, named for the prompt and the minute."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    stem = f"{prefix}{slug(prompt or 'wallpaper')}-{stamp}"
    return data_root() / f"{stem}.png"


def record(item: dict) -> dict:
    data = load()
    data["items"].append(item)
    data["items"] = data["items"][-200:]  # keep the index small; files stay on disk
    if data.get("active"):
        data["previous"] = data["active"]
    data["active"] = item
    save(data)
    return item


def set_active(path: Path, *, width: int | None = None, height: int | None = None,
               style: str | None = None, source: str | None = None) -> dict:
    """Record *path* as what the desktop now shows (and demote the old one)."""
    item = {
        "path": str(Path(path).expanduser().resolve()),
        "width": width,
        "height": height,
        "style": style,
        "source": source,
        "set_at": _now(),
    }
    return record(item)


def previous() -> dict | None:
    return load().get("previous")


def active() -> dict | None:
    return load().get("active")


def items(limit: int = 20) -> list[dict]:
    """Newest first, existing files only (a hand-deleted file is not an item)."""
    rows = [r for r in load().get("items", []) if Path(r.get("path", "")).is_file()]
    return list(reversed(rows))[:limit]


def discover(limit: int = 40) -> list[Path]:
    """Every PNG in the library, newest first — what `list` falls back to."""
    root = data_root()
    if not root.is_dir():
        return []
    files = [p for p in root.glob("*.png")]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return files[:limit]


__all__ = [
    "active",
    "data_root",
    "discover",
    "index_path",
    "items",
    "load",
    "previous",
    "record",
    "save",
    "set_active",
    "slug",
    "target_for",
]
