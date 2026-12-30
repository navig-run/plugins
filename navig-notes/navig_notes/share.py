"""Space-shared notes: ``<root>/.navig/notes/<id>.md`` ⇄ the notes store.

A Space folder is how a team shares things (git, sync folder, whatever carries the Space),
so sharing notes is file materialisation — no server, no watcher in this version:

* ``push``  — every LIVE note becomes a ``.md`` file (frontmatter + verbatim body),
  written atomically, skipped when unchanged. Files for notes deleted afterwards are
  left alone and reported: an orphan is never silently deleted.
* ``pull``  — files come back id-preserving. The STORE's own ``upsert`` decides the merge
  (higher ``rev`` wins, equal/older is refused) — the same rule the Dock's sync uses,
  so there is exactly one last-writer-wins implementation in the plugin.
* ``status``— counts for the CLI's table.

Personal fields do not travel: reminders (``remindAt``/``remindedAt``) stay local, and a
pulled file's ``origin`` becomes ``space`` (the Dock's provenance line shows that).
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

from navig_notes.frontmatter import format_header, parse_header
from navig_notes._space import notes_dir

#: note field → frontmatter key. Everything else in the note dict is either personal
#: (reminders), derived (origin) or for the daemon's own use (share is round-tripped).
FIELDS = (
    ("rev", "rev"),
    ("scope", "scope"),
    ("pageKey", "page"),
    ("siteKey", "site"),
    ("sourceUrl", "url"),
    ("sourceTitle", "sourceTitle"),
    ("title", "title"),
    ("color", "color"),
    ("state", "state"),
    ("tags", "tags"),
    ("geom", "geom"),
    ("z", "z"),
    ("createdAt", "created"),
    ("updatedAt", "updated"),
)
PRIVATE_FIELDS = ("remindAt", "remindedAt")

WIN_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
META_NAME = ".share-meta.json"


def safe_filename(note_id: str) -> str:
    """A note id → a filename safe on every filesystem (the id itself travels in the file)."""
    core = "".join(ch if (ch.isascii() and (ch.isalnum() or ch in "._-")) else "_" for ch in note_id)[:80]
    core = core.strip(" .") or "note"
    if core != note_id or len(note_id) > 80:
        digest = hashlib.sha1(note_id.encode("utf-8")).hexdigest()[:8]
        core = f"{core}-{digest}"
    if core.split(".")[0].lower() in WIN_RESERVED:
        core = f"_{core}"
    return f"{core}.md"


def note_to_file(note: dict[str, Any]) -> str:
    """The exact text ``push`` writes for one note."""
    meta: dict[str, Any] = {"id": note["id"]}
    for field, key in FIELDS:
        if field in note and note[field] is not None:
            meta[key] = note[field]
    if note.get("share"):
        meta["share"] = note["share"]
    return format_header(meta) + "\n" + (note.get("body") or "")


def file_to_note(text: str) -> tuple[dict[str, Any], str] | None:
    """A ``.md`` file → (raw note dict for ``store.upsert``, share level), or None if invalid."""
    try:
        meta, body = parse_header(text)
    except ValueError:
        return None
    if not meta.get("id") or not str(meta["id"]).strip():
        return None
    if meta.get("deleted"):
        return None
    raw = {
        "id": str(meta["id"]),
        "rev": meta.get("rev", 1),
        "scope": meta.get("scope", "page"),
        "pageKey": meta.get("page", ""),
        "siteKey": meta.get("site", ""),
        "sourceUrl": meta.get("url", ""),
        "sourceTitle": meta.get("sourceTitle", ""),
        "title": meta.get("title", ""),
        "color": meta.get("color", "amber"),
        "state": meta.get("state", "open"),
        "tags": meta.get("tags", []) if isinstance(meta.get("tags", []), list) else [],
        "geom": meta.get("geom") if isinstance(meta.get("geom"), dict) else None,
        "z": meta.get("z", 0),
        "createdAt": meta.get("created", 0),
        "updatedAt": meta.get("updated", meta.get("created", 0)),
        "body": body,
    }
    share = meta.get("share") if meta.get("share") in ("local", "agent") else "local"
    return raw, share


def _atomic_write(path: Path, text: str) -> bool:
    """Write ``text`` to ``path`` via a temp file + rename; False when nothing changed."""
    try:
        if path.read_text(encoding="utf-8") == text:
            return False
    except OSError:
        pass
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
    return True


def push(store: Any, root: Path, *, now: int | None = None) -> dict[str, Any]:
    """Write every live note into ``<root>/.navig/notes/``. Ids are preserved."""
    target = notes_dir(root)
    target.mkdir(parents=True, exist_ok=True)
    notes = store.list(limit=1_000_000)
    written = changed = 0
    for note in notes:
        path = target / safe_filename(note["id"])
        try:
            if _atomic_write(path, note_to_file(note)):
                changed += 1
            written += 1
        except OSError:
            continue  # one unwritable file must not stop the rest
    live_ids = {n["id"] for n in notes}
    orphans = []
    for path in sorted(target.glob("*.md")):
        file_id = _file_id(path)
        if file_id is None or file_id not in live_ids:
            orphans.append(path.name)
    stamp = int(now if now is not None else time.time() * 1000)
    try:
        (target / META_NAME).write_text(
            json.dumps({"last_push": stamp, "written": written}), encoding="utf-8"
        )
    except OSError:
        pass
    return {"target": str(target), "written": written, "changed": changed, "orphans": orphans}


def _file_id(path: Path) -> str | None:
    try:
        meta, _ = parse_header(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    value = str(meta.get("id") or "").strip()
    return value or None


def pull(store: Any, root: Path, *, now: int | None = None) -> dict[str, Any]:
    """Read ``<root>/.navig/notes/*.md`` back into the store (ids preserved, rev LWW)."""
    target = notes_dir(root)
    result = {"added": 0, "updated": 0, "unchanged": 0, "stale": 0, "invalid": 0}
    if not target.is_dir():
        return result
    for path in sorted(target.glob("*.md")):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            result["invalid"] += 1
            continue
        parsed = file_to_note(text)
        if parsed is None:
            result["invalid"] += 1
            continue
        raw, share = parsed
        status = store.upsert(raw, origin="space", share=share)
        result[status] = result.get(status, 0) + 1
    return result


def status(store: Any, root: Path) -> dict[str, Any]:
    """Counts for `navig notes share status` — no writes anywhere."""
    target = notes_dir(root)
    notes = store.list(limit=1_000_000)
    by_id = {n["id"]: n for n in notes}
    files = sorted(target.glob("*.md")) if target.is_dir() else []
    orphans = newer_in_file = newer_in_db = invalid = 0
    for path in files:
        parsed = file_to_note(_read(path))
        if parsed is None:
            invalid += 1
            continue
        raw, _share = parsed
        mine = by_id.get(raw["id"])
        if mine is None:
            orphans += 1
        elif int(raw.get("rev") or 1) > int(mine.get("rev") or 1):
            newer_in_file += 1
        elif int(mine.get("rev") or 1) > int(raw.get("rev") or 1):
            newer_in_db += 1
    last_push = None
    try:
        last_push = json.loads((target / META_NAME).read_text(encoding="utf-8")).get("last_push")
    except (OSError, ValueError):
        pass
    return {
        "target": str(target),
        "live": len(notes),
        "files": len(files),
        "orphans": orphans,
        "newer_in_file": newer_in_file,
        "newer_in_db": newer_in_db,
        "invalid": invalid,
        "last_push": last_push,
    }


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


__all__ = ["FIELDS", "file_to_note", "note_to_file", "pull", "push", "safe_filename", "status"]
