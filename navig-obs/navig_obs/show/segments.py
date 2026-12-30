"""On-air radio segments: every few minutes a speaker reads a piece from a feed.

A production names its feeds in the show profile (``segments.feeds``): a URL
(``{lang}`` becomes the stage language), the dotted path to the text in the
JSON answer (``data.text``; ``*`` picks one item of a list), and an optional
kicker per language. The bridge takes them in turn, skips a piece it read
recently, trims it to a sentence that fits on air, and hands it to the
segment's speaker (a cast member, or the host). Opt-in:
``obs.show.segments_say`` — every line is a paid voice.

Pure functions here; the loop lives in :mod:`navig_obs.show.bridge`.
"""

from __future__ import annotations

import hashlib
import json
import random
import re
from pathlib import Path
from typing import Any

MAX_CHARS = 420  # about thirty seconds of calm speech
RECENT = 40  # pieces remembered, so a short feed does not repeat itself


def feed_url(url: str, lang: str | None) -> str:
    return url.replace("{lang}", lang or "en")


def extract(doc: Any, path: str, rng: random.Random | None = None) -> str | None:
    """The text at ``path`` (dotted; a number indexes a list; ``*`` picks one
    item at random). A list at the end of the path is picked from too."""
    rng = rng or random.Random()
    cur = doc
    for part in [p for p in path.split(".") if p]:
        if isinstance(cur, list):
            if not cur:
                return None
            if part == "*":
                cur = rng.choice(cur)
                continue
            if part.isdigit():
                i = int(part)
                if i >= len(cur):
                    return None
                cur = cur[i]
                continue
            cur = rng.choice(cur)  # a list mid-path: one of its items
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    if isinstance(cur, list):
        cur = rng.choice(cur) if cur else None
    if not isinstance(cur, str):
        return None
    return cur.strip() or None


_FIELD = re.compile(r"\{([A-Za-z0-9_.]+)\}")


def _at(doc: Any, dotted: str) -> Any:
    cur = doc
    for part in dotted.split("."):
        if isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        elif isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def fill(template: str, doc: Any, needs: list[str] | None = None) -> str | None:
    """A per-language sentence with ``{field}`` (dotted) filled from the answer,
    or None when a field is missing — or when a ``needs`` field is empty or 0,
    so a quiet day is not read aloud as "zero missions"."""
    for field in needs or ():
        if not _at(doc, field):
            return None
    missing: list[str] = []

    def put(m: re.Match[str]) -> str:
        value = _at(doc, m.group(1))
        if value is None or isinstance(value, (dict, list)):
            missing.append(m.group(1))
            return ""
        return str(value)

    out = _FIELD.sub(put, template)
    return None if missing else out.strip() or None


def piece(
    item: dict[str, Any], doc: Any, lang: str, rng: random.Random | None = None
) -> str | None:
    """What a feed item says: its ``say`` template in the stage language (else
    English), filled from the answer; else the text at its ``text`` path."""
    templates = item.get("say") or {}
    if templates:
        template = templates.get(lang) or templates.get("en")
        return fill(template, doc, item.get("needs")) if template else None
    return extract(doc, item.get("text") or "", rng)


def trim(text: str, limit: int = MAX_CHARS) -> str:
    """At most ``limit`` characters, cut at the end of a sentence when one fits."""
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= limit:
        return text
    head = text[:limit]
    stops = [m.end() for m in re.finditer(r"[.!?…](\s|$)", head)]
    if stops and stops[-1] >= limit // 3:
        return head[: stops[-1]].strip()
    return head.rsplit(" ", 1)[0].rstrip(",;:") + "…"


def fingerprint(text: str) -> str:
    return hashlib.sha1(text.lower().encode("utf-8")).hexdigest()[:16]


def load_state(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state), encoding="utf-8")


def next_index(state: dict[str, Any], count: int) -> int:
    return (int(state.get("next", 0)) % count) if count else 0


def fresh(state: dict[str, Any], text: str) -> bool:
    return fingerprint(text) not in (state.get("recent") or [])


def remember(state: dict[str, Any], text: str, count: int) -> dict[str, Any]:
    recent = list(state.get("recent") or []) + [fingerprint(text)]
    return {"next": next_index(state, count) + 1, "recent": recent[-RECENT:]}


def skip(state: dict[str, Any], count: int) -> dict[str, Any]:
    """Move on to the next feed without reading (empty, repeated or unreachable)."""
    return {**state, "next": next_index(state, count) + 1}
