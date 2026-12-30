"""The story file — the small, structured part an agent writes.

Everything else in a debrief is derived. This is the layer where a model adds
judgement (\"what this session actually did\", \"how the pieces fit\") without
touching layout or inventing numbers: facts stay facts, prose stays prose.

Example ``story.json``::

    {
      "title": "Windows audit — what to switch off",
      "subtitle": "services · startup · tasks · memory",
      "summary": ["321 services scanned", "73 fixes selected"],
      "sections": [
        {"id": "map", "kind": "mermaid", "title": "How the audit fits together",
         "diagram": "flowchart LR\\n  a --> b"},
        {"id": "mind", "kind": "markmap", "title": "System map",
         "markdown": "# Services\\n## Running"},
        {"id": "ui", "kind": "mockups", "title": "What the report looks like",
         "frames": [{"label": "report", "html": "<div>…</div>"}]}
      ]
    }
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from navig_debrief.facts import DebriefError

KINDS = {"mermaid", "markmap", "mockups", "gallery", "callout", "notes", "embed"}
RESERVED = {"overview", "narrative", "timeline", "deliverables", "files", "open", "verdict"}
STATUSES = {"shipped", "partial", "blocked", "experimental"}
PRIORITIES = {"now", "next", "later"}


@dataclass(slots=True)
class Story:
    title: str = ""
    subtitle: str = ""
    narrative: list[str] = field(default_factory=list)
    summary: list[str] = field(default_factory=list)
    rating: dict[str, Any] | None = None
    next: list[dict[str, str]] = field(default_factory=list)
    sections: list[dict[str, Any]] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)
    base_dir: Path | None = None


def _slug(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug or "section"


def load_story(path: Path | None) -> Story:
    """Read + validate a story file. No file means an empty (facts-only) story."""
    if path is None:
        return Story()
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise DebriefError(f"cannot read story file {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise DebriefError(f"story file is not valid JSON ({path}): {exc}") from exc
    if not isinstance(raw, dict):
        raise DebriefError(f"story file must be a JSON object: {path}")

    title = str(raw.get("title") or "")
    subtitle = str(raw.get("subtitle") or "")
    summary_raw = raw.get("summary") or []
    if isinstance(summary_raw, str):
        summary_raw = [summary_raw]
    summary = [str(line).strip() for line in summary_raw if str(line).strip()]

    narrative_raw = raw.get("narrative") or []
    if isinstance(narrative_raw, str):
        narrative_raw = [narrative_raw]
    if not isinstance(narrative_raw, list):
        raise DebriefError("story.narrative must be a string or a list of strings")
    narrative = [str(p).strip() for p in narrative_raw if str(p).strip()]

    rating: dict[str, Any] | None = None
    rating_raw = raw.get("rating")
    if rating_raw is not None:
        if not isinstance(rating_raw, dict):
            raise DebriefError("story.rating must be an object")
        score = rating_raw.get("score")
        if score is not None:
            try:
                score = int(score)
            except (TypeError, ValueError) as exc:
                raise DebriefError("rating.score must be an integer 0–10") from exc
            if not 0 <= score <= 10:
                raise DebriefError("rating.score must be between 0 and 10")
        status = str(rating_raw.get("status") or "shipped").strip().lower()
        if status not in STATUSES:
            raise DebriefError(f"rating.status must be one of: {', '.join(sorted(STATUSES))}")

        def _lines(key: str) -> list[str]:
            value = rating_raw.get(key) or []
            if isinstance(value, str):
                value = [value]
            return [str(x).strip() for x in value if str(x).strip()]

        rating = {
            "score": score,
            "status": status,
            "headline": str(rating_raw.get("headline") or "").strip(),
            "good": _lines("good"),
            "bad": _lines("bad"),
            "verdict": str(rating_raw.get("verdict") or "").strip(),
        }

    next_raw = raw.get("next") or []
    if isinstance(next_raw, str):
        next_raw = [next_raw]
    next_items: list[dict[str, str]] = []
    for item in next_raw:
        if isinstance(item, str):
            next_items.append({"title": item.strip(), "detail": "", "priority": "next"})
            continue
        if not isinstance(item, dict):
            raise DebriefError("story.next items must be strings or objects")
        title_text = str(item.get("title") or "").strip()
        if not title_text:
            raise DebriefError("every next item needs a title")
        priority = str(item.get("priority") or "next").strip().lower()
        if priority not in PRIORITIES:
            raise DebriefError(f"next priority must be one of: {', '.join(sorted(PRIORITIES))}")
        next_items.append(
            {
                "title": title_text,
                "detail": str(item.get("detail") or "").strip(),
                "priority": priority,
            }
        )

    sections: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw.get("sections") or []:
        if not isinstance(item, dict):
            raise DebriefError("story sections must be objects")
        kind = str(item.get("kind") or "").strip().lower()
        if kind not in KINDS:
            raise DebriefError(
                f"story section kind {kind!r} is not one of: {', '.join(sorted(KINDS))}"
            )
        title_text = str(item.get("title") or "").strip()
        if not title_text:
            raise DebriefError("every story section needs a title")
        sid = str(item.get("id") or _slug(title_text))
        if sid in seen:
            raise DebriefError(f"duplicate story section id: {sid!r}")
        if sid in RESERVED:
            raise DebriefError(f"story section id {sid!r} is reserved by the auto sections")
        section: dict[str, Any] = {
            "id": sid,
            "kind": kind,
            "title": title_text,
            "caption": str(item.get("caption") or ""),
            "after": str(item.get("after") or ""),
        }
        if kind == "mermaid":
            diagram = str(item.get("diagram") or "").strip()
            if not diagram:
                raise DebriefError(f"mermaid section {sid!r} needs a diagram")
            section["diagram"] = diagram
        elif kind == "markmap":
            markdown = str(item.get("markdown") or "").strip()
            if not markdown:
                raise DebriefError(f"markmap section {sid!r} needs markdown")
            section["markdown"] = markdown
        elif kind == "mockups":
            frames = item.get("frames") or []
            if not isinstance(frames, list) or not frames:
                raise DebriefError(f"mockups section {sid!r} needs at least one frame")
            section["frames"] = [
                {"label": str(f.get("label") or "screen"), "html": str(f.get("html") or "")}
                for f in frames
                if isinstance(f, dict)
            ]
        elif kind == "gallery":
            images = item.get("images") or []
            section["images"] = [
                {"src": str(i.get("src") or ""), "caption": str(i.get("caption") or "")}
                for i in images
                if isinstance(i, dict)
            ]
        elif kind == "callout":
            section["text"] = str(item.get("text") or "").strip()
            if not section["text"]:
                raise DebriefError(f"callout section {sid!r} needs text")
        elif kind == "embed":
            src = str(item.get("src") or "").strip()
            if not src:
                raise DebriefError(f"embed section {sid!r} needs a src (an HTML file)")
            try:
                height = int(item.get("height") or 640)
            except (TypeError, ValueError) as exc:
                raise DebriefError("embed.height must be an integer (pixels)") from exc
            section["src"] = src
            section["height"] = max(240, min(2000, height))
            section["label"] = str(item.get("label") or Path(src).name)
        elif kind == "notes":
            items = item.get("items") or []
            section["items"] = [
                {"title": str(i.get("title") or ""), "body": str(i.get("body") or "")}
                for i in items
                if isinstance(i, dict)
            ]
        sections.append(section)
        seen.add(sid)

    return Story(
        title=title,
        subtitle=subtitle,
        narrative=narrative,
        summary=summary,
        rating=rating,
        next=next_items,
        sections=sections,
        raw=raw,
        base_dir=Path(path).resolve().parent,
    )


def empty_story() -> Story:
    return load_story(None)
