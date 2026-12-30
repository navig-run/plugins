"""The style-template catalogue: load it, compare it with a channel's copy, turn a template into a prompt.

The catalogue is authored in a channel workspace (``<workspace>/styles.json``, written by the
channel's own extraction scripts) and shipped here as ``styles.json``. Both copies get edited, so
they drift: a fix made on one side is silently reverted by the next copy the other way.
``diff`` names every field that differs, by template id, so neither side overwrites the other blind.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

BUNDLED = Path(__file__).resolve().parent / "styles.json"

#: Appended to every image prompt. Generated pixels never carry words — the channel sets its own
#: type afterwards. No hex codes or other literal strings here: a model renders them as captions.
NO_TEXT_LAW = (
    "No readable text, no letters, no numbers, no logos, no watermark anywhere in the image."
)

#: Kinds whose type is set by the channel, never by a model.
NOT_RENDERABLE = {"layout": "its type is set by the channel, never by a model",
                  "archive": "it is a reference note, not a template"}


def load(path: Path | None = None) -> dict[str, Any]:
    """The catalogue at *path* (default: the bundled copy)."""
    return json.loads((path or BUNDLED).read_text(encoding="utf-8"))


def find(data: dict[str, Any], style_id: str) -> dict[str, Any] | None:
    """One template by id, case-insensitive."""
    want = style_id.strip().lower()
    return next((s for s in data.get("styles", []) if s["id"].lower() == want), None)


def diff(ours: dict[str, Any], theirs: dict[str, Any]) -> dict[str, Any]:
    """What differs between two catalogues, by template id and field.

    Formatting never counts — only parsed values. ``fields`` rows are
    ``(id, field, ours_value, theirs_value)``; a field missing on one side is ``None`` there.
    """
    a = {s["id"]: s for s in ours.get("styles", [])}
    b = {s["id"]: s for s in theirs.get("styles", [])}
    fields: list[tuple[str, str, Any, Any]] = []
    for sid in a:
        if sid in b and a[sid] != b[sid]:
            for key in sorted(set(a[sid]) | set(b[sid])):
                if a[sid].get(key) != b[sid].get(key):
                    fields.append((sid, key, a[sid].get(key), b[sid].get(key)))
    return {
        "only_ours": sorted(set(a) - set(b)),
        "only_theirs": sorted(set(b) - set(a)),
        "fields": fields,
        "meta": sorted(k for k in set(ours) | set(theirs)
                       if k != "styles" and ours.get(k) != theirs.get(k)),
    }


def in_sync(report: dict[str, Any]) -> bool:
    return not (report["only_ours"] or report["only_theirs"]
                or report["fields"] or report["meta"])


def compose_prompt(style: dict[str, Any], subject: str | None = None) -> str:
    """The generation prompt for an image template: optional subject, the look, the no-text law.

    Raises ``ValueError`` for a kind a model must never render (layout, archive) or an empty prompt.
    """
    kind = style.get("kind", "image")
    if kind in NOT_RENDERABLE:
        raise ValueError(f"{style['id']} is a {kind} template — {NOT_RENDERABLE[kind]}")
    look = (style.get("prompt") or "").strip()
    if not look:
        raise ValueError(f"{style['id']} has no prompt to render")
    parts = []
    if subject and subject.strip():
        parts.append(f"Subject: {subject.strip().rstrip('.')}.")
    parts.append(look)
    parts.append(NO_TEXT_LAW)
    return " ".join(parts)
