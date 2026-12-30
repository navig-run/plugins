"""The presentation — the slide-deck model behind ``navig debrief``.

Two ways in, one validated shape:

* **Authored** — an agent (or the plan-mode LLM pass) writes ``presentation.json``;
  :func:`load_presentation` validates every slide before it can render.
* **Skeleton** — :func:`presentation_from_story` derives a deck from the
  deterministic transcript facts plus the optional ``story.json``, with no model
  call at all. Only numbers that exist in the transcript can appear, so a
  skeleton deck cannot invent a result.

The renderer (:mod:`navig_debrief.present`) never sees facts directly — it
operates on this model only, so the deck is reproducible from the saved
``presentation.json`` alone.

Slide kinds and their payloads::

    hero          headline, points[], meta[{label,value}], pill?
    problem       statement, points[]
    before_after  before{label,src?|schematic?,caption?}, after{…}
    showcase      points[], media?{src?|schematic?,caption?,label?}, caption?
    diagram       engine=flow→steps[{title,detail?}]
                        engine=mermaid→diagram
                        engine=markmap→markdown
    metrics       items[{value,label,source,tone=measured|target}]
    timeline      items[{label,time?,detail?}]
    status        pill, headline, good[], watch[], summary
    decision      question, options[{title,detail?,chosen?}], recommendation?
    next          items[{title,detail?,priority=now|next|later}]
    conclusion    statement, support[]
    evidence      items[{label,value}], lines[]   (developer detail, --technical only)

Modes: ``completed`` | ``plan``. Profiles: ``standard`` | ``board``.
A ``plan`` deck must say so on every pill — it may never wear a completed status.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from navig_debrief.facts import DebriefError
from navig_debrief.story import PRIORITIES, STATUSES, Story

SLIDE_KINDS = {
    "hero",
    "problem",
    "before_after",
    "showcase",
    "diagram",
    "metrics",
    "timeline",
    "status",
    "decision",
    "next",
    "conclusion",
    "evidence",
}
MODES = {"completed", "plan"}
PROFILES = {"standard", "board"}
DIAGRAM_ENGINES = {"flow", "mermaid", "markmap"}
STATUS_PILLS = {*STATUSES, "proposed", "completed", "in-progress"}
TIERS = {"measured", "target"}
SCHEMA = "navig.debrief.presentation/1"


def _slug(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug or "slide"


def _lines(value: Any, what: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        raise DebriefError(f"{what} must be a string or a list of strings")
    return [str(x).strip() for x in value if str(x).strip()]


def _text(value: Any, what: str, required: bool = False) -> str:
    out = str(value or "").strip()
    if required and not out:
        raise DebriefError(f"{what} is required")
    return out


def _media(value: Any, what: str) -> dict[str, Any] | None:
    """A visual: a real capture (``src``) or an honest labeled schematic."""
    if value is None:
        return None
    if isinstance(value, str):
        value = {"src": value}
    if not isinstance(value, dict):
        raise DebriefError(f"{what} must be an object")
    item = {
        "src": _text(value.get("src"), f"{what}.src"),
        "schematic": _text(value.get("schematic"), f"{what}.schematic"),
        "label": _text(value.get("label"), f"{what}.label"),
        "caption": _text(value.get("caption"), f"{what}.caption"),
    }
    if not item["src"] and not item["schematic"]:
        raise DebriefError(
            f"{what} needs a real capture (src) or an honest placeholder (schematic) — "
            "never present a mockup as an implemented interface"
        )
    return item


@dataclass(slots=True)
class Presentation:
    title: str
    mode: str = "completed"
    profile: str = "standard"
    subtitle: str = ""
    slides: list[dict[str, Any]] = field(default_factory=list)
    evidence: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)
    generated_at: str = ""

    @property
    def is_plan(self) -> bool:
        return self.mode == "plan"


def _validate_slide(slide: dict[str, Any], index: int, mode: str) -> dict[str, Any]:
    where = f"slide {index + 1}"
    if not isinstance(slide, dict):
        raise DebriefError(f"{where} must be an object")
    kind = _text(slide.get("kind"), f"{where}.kind", required=True).lower()
    if kind not in SLIDE_KINDS:
        raise DebriefError(
            f"{where} kind {kind!r} is not one of: {', '.join(sorted(SLIDE_KINDS))}"
        )
    sid = _text(slide.get("id") or _slug(f"{kind}-{index}-{slide.get('title') or ''}"), f"{where}.id")
    title = _text(slide.get("title"), f"{where}.title", required=kind != "hero")
    if len(title) > 90:
        raise DebriefError(
            f"{where}.title is {len(title)} characters — a slide title stays under 90 "
            "(put the full sentence in headline, statement or points)"
        )
    out: dict[str, Any] = {
        "id": sid,
        "kind": kind,
        # plan decks announce themselves on every slide; the renderer repeats it.
        "title": title,
        "eyebrow": _text(slide.get("eyebrow"), f"{where}.eyebrow"),
        "notes": _text(slide.get("notes"), f"{where}.notes"),
    }

    if kind == "hero":
        headline = _text(slide.get("headline"), f"{where}.headline")
        if not out["title"] and not headline:
            raise DebriefError(f"{where} hero needs a title or a headline")
        out["headline"] = headline
        out["points"] = _lines(slide.get("points"), f"{where}.points")
        pill = _text(slide.get("pill") or slide.get("status"), f"{where}.pill").lower()
        if pill:
            if pill not in STATUS_PILLS:
                raise DebriefError(
                    f"{where}.pill must be one of: {', '.join(sorted(STATUS_PILLS))}"
                )
            if mode == "plan" and pill != "proposed":
                raise DebriefError(
                    f"{where}.pill {pill!r} claims a completed status on a proposed "
                    "deck — a plan wears 'proposed'"
                )
            out["pill"] = pill
        meta: list[dict[str, str]] = []
        for row in slide.get("meta") or []:
            if not isinstance(row, dict) or not _text(row.get("label"), f"{where}.meta.label"):
                raise DebriefError(f"{where}.meta rows need a label")
            meta.append(
                {"label": _text(row.get("label"), f"{where}.meta.label"),
                 "value": _text(row.get("value"), f"{where}.meta.value")}
            )
        out["meta"] = meta

    elif kind == "problem":
        out["statement"] = _text(slide.get("statement"), f"{where}.statement", required=True)
        out["points"] = _lines(slide.get("points"), f"{where}.points")

    elif kind == "before_after":
        for side in ("before", "after"):
            media = _media(slide.get(side), f"{where}.{side}")
            if media is None:
                raise DebriefError(f"{where}.{side} is required")
            label = media.get("label") or side.capitalize()
            media["label"] = label
            out[side] = media
        out["caption"] = _text(slide.get("caption"), f"{where}.caption")

    elif kind == "showcase":
        out["points"] = _lines(slide.get("points"), f"{where}.points")
        out["media"] = _media(slide.get("media"), f"{where}.media")
        out["caption"] = _text(slide.get("caption"), f"{where}.caption")
        if not out["points"] and not out["media"] and not out["caption"]:
            raise DebriefError(f"{where} showcase needs points, media or a caption")

    elif kind == "diagram":
        engine = _text(slide.get("engine"), f"{where}.engine", required=True).lower()
        if engine not in DIAGRAM_ENGINES:
            raise DebriefError(
                f"{where}.engine must be one of: {', '.join(sorted(DIAGRAM_ENGINES))}"
            )
        out["engine"] = engine
        if engine == "flow":
            steps = slide.get("steps") or []
            if not isinstance(steps, list) or len(steps) < 2:
                raise DebriefError(f"{where} flow diagram needs at least two steps")
            out["steps"] = [
                {
                    "title": _text(s.get("title") if isinstance(s, dict) else s,
                                   f"{where}.steps.title", required=True),
                    "detail": _text((s or {}).get("detail"), f"{where}.steps.detail")
                    if isinstance(s, dict) else "",
                }
                for s in steps
            ]
        elif engine == "mermaid":
            out["diagram"] = _text(slide.get("diagram"), f"{where}.diagram", required=True)
        else:
            out["markdown"] = _text(slide.get("markdown"), f"{where}.markdown", required=True)
        out["caption"] = _text(slide.get("caption"), f"{where}.caption")

    elif kind == "metrics":
        items = slide.get("items") or []
        if not isinstance(items, list) or not items:
            raise DebriefError(f"{where} metrics needs at least one item")
        metric_rows: list[dict[str, str]] = []
        for i, item in enumerate(items):
            if not isinstance(item, dict):
                raise DebriefError(f"{where}.items[{i}] must be an object")
            value = item.get("value")
            if value is None or str(value).strip() == "":
                raise DebriefError(f"{where}.items[{i}].value is required — never render an empty metric")
            row = {
                "value": str(value).strip(),
                "label": _text(item.get("label"), f"{where}.items[{i}].label", required=True),
                "source": _text(item.get("source"), f"{where}.items[{i}].source", required=True),
            }
            tone = _text(item.get("tone"), f"{where}.items[{i}].tone").lower() or (
                "target" if mode == "plan" else "measured"
            )
            if tone not in TIERS:
                raise DebriefError(f"{where}.items[{i}].tone must be one of: {', '.join(sorted(TIERS))}")
            if mode == "completed" and tone == "target":
                raise DebriefError(
                    f"{where}.items[{i}] is a target, not a measurement — a completed "
                    "deck only shows what was measured"
                )
            row["tone"] = tone
            metric_rows.append(row)
        out["items"] = metric_rows

    elif kind == "timeline":
        items = slide.get("items") or []
        if not isinstance(items, list) or not items:
            raise DebriefError(f"{where} timeline needs at least one item")
        out["items"] = [
            {
                "label": _text((it or {}).get("label"), f"{where}.items.label", required=True),
                "time": _text((it or {}).get("time"), f"{where}.items.time"),
                "detail": _text((it or {}).get("detail"), f"{where}.items.detail"),
            }
            if isinstance(it, dict)
            else {"label": str(it).strip(), "time": "", "detail": ""}
            for it in items
        ]

    elif kind == "status":
        pill = _text(slide.get("pill") or slide.get("status"), f"{where}.pill", required=True).lower()
        if pill not in STATUS_PILLS:
            raise DebriefError(f"{where}.pill must be one of: {', '.join(sorted(STATUS_PILLS))}")
        if mode == "plan" and pill != "proposed":
            raise DebriefError(f"{where}.pill {pill!r} is a completed status on a proposed deck")
        out["pill"] = pill
        out["headline"] = _text(slide.get("headline"), f"{where}.headline")
        out["good"] = _lines(slide.get("good"), f"{where}.good")
        out["watch"] = _lines(slide.get("watch"), f"{where}.watch")
        out["summary"] = _text(slide.get("summary"), f"{where}.summary", required=True)

    elif kind == "decision":
        out["question"] = _text(slide.get("question"), f"{where}.question", required=True)
        options = slide.get("options") or []
        if not isinstance(options, list) or len(options) < 2:
            raise DebriefError(f"{where} decision needs at least two options")
        out["options"] = [
            {
                "title": _text(o.get("title"), f"{where}.options.title", required=True),
                "detail": _text(o.get("detail"), f"{where}.options.detail"),
                "chosen": bool(o.get("chosen")) if isinstance(o, dict) else False,
            }
            for o in options
            if isinstance(o, dict)
        ]
        if len(out["options"]) < 2:
            raise DebriefError(f"{where} decision needs at least two object options")
        out["recommendation"] = _text(slide.get("recommendation"), f"{where}.recommendation")

    elif kind == "next":
        items = slide.get("items") or []
        if not isinstance(items, list) or not items:
            raise DebriefError(f"{where} next needs at least one item")
        next_rows: list[dict[str, str]] = []
        for i, item in enumerate(items):
            if isinstance(item, str):
                item = {"title": item}
            if not isinstance(item, dict):
                raise DebriefError(f"{where}.items[{i}] must be a string or object")
            priority = _text(item.get("priority"), f"{where}.items[{i}].priority").lower() or "next"
            if priority not in PRIORITIES:
                raise DebriefError(
                    f"{where}.items[{i}].priority must be one of: {', '.join(sorted(PRIORITIES))}"
                )
            next_rows.append(
                {
                    "title": _text(item.get("title"), f"{where}.items[{i}].title", required=True),
                    "detail": _text(item.get("detail"), f"{where}.items[{i}].detail"),
                    "priority": priority,
                }
            )
        out["items"] = next_rows

    elif kind == "conclusion":
        out["statement"] = _text(slide.get("statement"), f"{where}.statement", required=True)
        out["support"] = _lines(slide.get("support"), f"{where}.support")

    else:  # evidence — developer detail, only ever added by --technical
        items = slide.get("items") or []
        out["items"] = [
            {
                "label": _text(it.get("label"), f"{where}.items.label", required=True),
                "value": _text(it.get("value"), f"{where}.items.value", required=True),
            }
            for it in items
            if isinstance(it, dict)
        ]
        out["lines"] = _lines(slide.get("lines"), f"{where}.lines")
        if not out["items"] and not out["lines"]:
            raise DebriefError(f"{where} evidence slide is empty")

    return out


def presentation_from_raw(raw: dict[str, Any]) -> Presentation:
    """Validate an authored presentation object (the only door into a deck)."""
    if not isinstance(raw, dict):
        raise DebriefError("presentation must be a JSON object")
    mode = _text(raw.get("mode"), "presentation.mode").lower() or "completed"
    if mode not in MODES:
        raise DebriefError(f"presentation.mode must be one of: {', '.join(sorted(MODES))}")
    profile = _text(raw.get("profile"), "presentation.profile").lower() or "standard"
    if profile not in PROFILES:
        raise DebriefError(f"presentation.profile must be one of: {', '.join(sorted(PROFILES))}")
    title = _text(raw.get("title"), "presentation.title", required=True)
    slides_raw = raw.get("slides")
    if not isinstance(slides_raw, list) or not slides_raw:
        raise DebriefError("presentation.slides must be a non-empty list")
    seen: set[str] = set()
    slides: list[dict[str, Any]] = []
    for index, slide in enumerate(slides_raw):
        validated = _validate_slide(slide, index, mode)
        if validated["id"] in seen:
            raise DebriefError(f"duplicate slide id: {validated['id']!r}")
        seen.add(validated["id"])
        slides.append(validated)
    if not any(s["kind"] == "hero" for s in slides):
        raise DebriefError("presentation needs a hero slide — the deck opens on it")
    if any(s["kind"] == "evidence" for s in slides) and not raw.get("technical"):
        raise DebriefError(
            "evidence slides are developer detail — set \"technical\": true or build "
            "them with --technical"
        )
    evidence = raw.get("evidence")
    return Presentation(
        title=title,
        mode=mode,
        profile=profile,
        subtitle=_text(raw.get("subtitle"), "presentation.subtitle"),
        slides=slides,
        evidence=evidence if isinstance(evidence, dict) else {},
        raw=raw,
        generated_at=_text(raw.get("generatedAt"), "presentation.generatedAt"),
    )


def load_presentation(path: Path | str) -> Presentation:
    """Read and validate ``presentation.json``."""
    target = Path(path)
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except OSError as exc:
        raise DebriefError(f"cannot read presentation file {target}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise DebriefError(f"presentation file is not valid JSON ({target}): {exc}") from exc
    return presentation_from_raw(raw)


# --------------------------------------------------------------------------- #
# skeleton — a real deck from facts + story, zero model calls
# --------------------------------------------------------------------------- #


def _fmt_duration(ms: Any) -> str:
    try:
        total = max(0, int(ms or 0))
    except (TypeError, ValueError):
        return "—"
    minutes = total // 60000
    if minutes < 1:
        return f"{total // 1000}s"
    if minutes < 60:
        return f"{minutes} min"
    hours, rem = divmod(minutes, 60)
    return f"{hours}h {rem:02d}m"


def _facts_digest(facts: dict[str, Any]) -> str:
    blob = json.dumps(facts, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _slide(kind: str, sid: str, **payload: Any) -> dict[str, Any]:
    return {"id": sid, "kind": kind, **payload}


def _session_is_live(session: dict[str, Any], now: datetime | None = None) -> bool:
    """True while the transcript is still being written — the session has not ended.

    Active DSH sessions append every few minutes, so15 quiet minutes means
    finished. A debrief built mid-session must say "in-progress", never
    "completed": the pill is a claim about the session, not about the deck.
    """
    ended = str(session.get("endedAt") or "")
    if not ended:
        return False
    try:
        last = datetime.fromisoformat(ended.replace("Z", "+00:00"))
    except ValueError:
        return False
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    current = now or datetime.now(timezone.utc)
    return (current - last).total_seconds() <= 15 * 60


def presentation_from_story(
    facts: dict[str, Any],
    story: Story | None = None,
    profile: str = "standard",
    technical: bool = False,
    generated_at: datetime | None = None,
) -> Presentation:
    """Derive a completed-work deck from the transcript and the optional story.

    Every number comes from ``facts``; every judgement line comes from ``story``.
    With neither, the deck still opens on the recorded session and says what it
    honestly can — nothing is padded to hit a slide count.
    """
    story = story or Story()
    stats = facts.get("stats") or {}
    session = facts.get("session") or {}
    rating = story.rating or None
    live = _session_is_live(session)
    slides: list[dict[str, Any]] = []

    title = story.title or str(session.get("title") or "Session debrief")
    summary = story.summary[:3]
    if not summary:
        parts = [
            f"{stats.get('toolCalls', 0)} tool calls",
            f"{stats.get('files', 0)} files changed",
            f"{_fmt_duration(session.get('durationMs'))} of work",
        ]
        summary = [", ".join(parts)]
    hero: dict[str, Any] = _slide(
        "hero",
        "hero",
        title=title,
        eyebrow="Debrief",
        # No story narrative → the title already says it; don't repeat it.
        headline=story.narrative[0] if story.narrative else "",
        points=summary,
        pill=(rating or {}).get("status") or ("in-progress" if live else "completed"),
        meta=[
            {"label": "window", "value": _fmt_duration(session.get("durationMs"))},
            *(
                [{"label": "model", "value": str(session.get("model"))}]
                if session.get("model")
                else []
            ),
        ],
    )
    slides.append(hero)

    if story.narrative:
        slides.append(
            _slide(
                "problem",
                "problem",
                title="What needed to change",
                eyebrow="The problem",
                statement=story.narrative[0],
                points=story.narrative[1:4],
            )
        )

    # The impact slide: only numbers the transcript actually recorded.
    metric_items = [
        {"value": str(stats.get("toolCalls", 0)), "label": "tool calls", "source": "session transcript"},
        {"value": str(stats.get("turns", 0)), "label": "turns of work", "source": "session transcript"},
        {"value": str(stats.get("files", 0)), "label": "files touched", "source": "session transcript"},
        {"value": str(stats.get("commands", 0)), "label": "commands run", "source": "session transcript"},
    ]
    if stats.get("deliverables"):
        metric_items.append(
            {"value": str(stats["deliverables"]), "label": "deliverables presented",
             "source": "session transcript"}
        )
    metric_items = [m for m in metric_items if m["value"] != "0"]
    if metric_items:
        slides.append(
            _slide(
                "metrics",
                "metrics",
                title="The impact, as recorded",
                eyebrow="Impact",
                items=metric_items,
            )
        )

    # How it works / how it unfolded: a real diagram if the story drew one,
    # otherwise the transcript's own chronology (sampled, never invented).
    mermaid = next((s for s in story.sections if s.get("kind") == "mermaid"), None)
    markmap = next((s for s in story.sections if s.get("kind") == "markmap"), None)
    if mermaid:
        slides.append(
            _slide(
                "diagram",
                "diagram",
                title=mermaid.get("title") or "How it works",
                eyebrow="How it works",
                engine="mermaid",
                diagram=mermaid.get("diagram") or "",
                caption=mermaid.get("caption") or "",
            )
        )
    elif markmap:
        slides.append(
            _slide(
                "diagram",
                "diagram",
                title=markmap.get("title") or "How it fits together",
                eyebrow="How it works",
                engine="markmap",
                markdown=markmap.get("markdown") or "",
                caption=markmap.get("caption") or "",
            )
        )
    else:
        turns = facts.get("turns") or []
        if len(turns) >= 2:
            picks = [turns[0], *turns[1:len(turns) - 1][:4:2], turns[-1]]
            seen_labels: set[str] = set()
            items = []
            for turn in picks:
                label = str(turn.get("summary") or "").strip()
                if not label or label in seen_labels:
                    continue
                seen_labels.add(label)
                items.append(
                    {
                        "label": label,
                        "time": str(turn.get("start") or "")[11:16],
                        "detail": ", ".join(turn.get("tools") or [])[:80],
                    }
                )
            if items:
                slides.append(
                    _slide(
                        "timeline",
                        "timeline",
                        title="How it unfolded",
                        eyebrow="Timeline",
                        items=items[:5],
                    )
                )

    # The experience: a real gallery image or an embedded real page, when the
    # story pointed at one. Mockups never auto-promote to screenshots.
    gallery = next((s for s in story.sections if s.get("kind") == "gallery"), None)
    embed = next((s for s in story.sections if s.get("kind") == "embed"), None)
    if gallery and gallery.get("images"):
        first = gallery["images"][0]
        slides.append(
            _slide(
                "showcase",
                "experience",
                title=gallery.get("title") or "What it looks like",
                eyebrow="The experience",
                media={
                    "src": str(first.get("src") or ""),
                    "label": str(first.get("caption") or "screenshot"),
                    "caption": str(first.get("caption") or ""),
                }
                if first.get("src")
                else {
                    "schematic": str(first.get("caption") or gallery.get("title") or ""),
                    "label": str(first.get("caption") or "capture"),
                    "caption": "",
                },
                points=[],
                caption=gallery.get("caption") or "",
            )
        )
    elif embed:
        slides.append(
            _slide(
                "showcase",
                "experience",
                title=embed.get("title") or "The product itself",
                eyebrow="The experience",
                media={
                    "src": str(embed.get("src") or ""),
                    "label": str(embed.get("label") or "page"),
                    "caption": str(embed.get("caption") or ""),
                },
                points=[],
                caption=embed.get("caption") or "",
            )
        )

    # Completion & limitations — judgement from the story, or the transcript's
    # own honest bookkeeping when nobody wrote one.
    if rating:
        slides.append(
            _slide(
                "status",
                "status",
                title="Completion & limitations",
                eyebrow="Status",
                pill=rating.get("status") or "shipped",
                headline=str(rating.get("headline") or ""),
                good=rating.get("good") or [],
                watch=rating.get("bad") or [],
                summary=str(rating.get("verdict") or ""),
            )
        )
    else:
        failed = int(stats.get("failedCalls") or 0)
        good = [
            line
            for line, keep in (
                (f"{stats.get('deliverables', 0)} deliverables presented", stats.get("deliverables", 0)),
                (f"{stats.get('files', 0)} files changed", stats.get("files", 0)),
                (f"{stats.get('commands', 0)} commands completed", stats.get("commands", 0)),
            )
            if keep
        ]
        watch = (
            [f"{failed} failed tool call{'s' if failed != 1 else ''} reported by the transcript"]
            if failed
            else ["No independent verification — every figure here comes from the session transcript"]
        )
        if live:
            watch = [
                "Snapshot taken mid-session — the session is still being written, "
                "these figures will grow",
                *watch,
            ]
        slides.append(
            _slide(
                "status",
                "status",
                title="Completion & limitations",
                eyebrow="Status",
                pill="in-progress" if live else "completed",
                headline=(
                    "Session still running — this deck is a snapshot"
                    if live
                    else "Session ran to completion"
                ),
                good=good
                or (
                    ["Everything shown here is what the transcript holds right now"]
                    if live
                    else ["The session reached a recorded end"]
                ),
                watch=watch,
                summary=(
                    "This deck reflects the recorded transcript only: what the tools "
                    "reported while the work happened, not a re-run of the result."
                    + (
                        " The session has not ended — treat every number as a "
                        "progress reading, not a final count."
                        if live
                        else ""
                    )
                ),
            )
        )

    # What's next — the agent's plan, else the transcript's open todos.
    if story.next:
        next_items = story.next
    else:
        open_todos = [
            t
            for t in (facts.get("todos") or [])
            if str((t or {}).get("status") or "pending").lower() not in {"done", "completed"}
        ]
        next_items = [
            {
                "title": str(t.get("content") or t.get("text") or t.get("title") or "").strip(),
                "detail": "",
                "priority": "next",
            }
            for t in open_todos
            if isinstance(t, dict)
            and str(t.get("content") or t.get("text") or t.get("title") or "").strip()
        ]
    if next_items:
        slides.append(
            _slide(
                "next",
                "next",
                title="The next meaningful action",
                eyebrow="Next action",
                items=next_items[:5],
            )
        )

    evidence = {
        "sessionId": str(session.get("id") or ""),
        "source": str(facts.get("source") or ""),
        "digest": _facts_digest(facts),
        "stats": stats,
        "files": [
            {"path": str(f.get("path") or ""), "ops": f.get("ops", 0)}
            for f in (facts.get("files") or [])[:8]
        ],
        "commands": [str(c.get("command") or c.get("cmd") or c) for c in (facts.get("commands") or [])[-8:]],
    }

    if technical:
        role_counts = stats.get("roles") or {}
        slides.append(
            _slide(
                "evidence",
                "evidence",
                title="Evidence appendix",
                eyebrow="Developer detail",
                items=[
                    {"label": "session", "value": str(session.get("id") or "—")},
                    {"label": "transcript", "value": str(facts.get("source") or "—")},
                    {"label": "facts digest", "value": str(evidence["digest"])},
                    {"label": "tool mix",
                     "value": ", ".join(f"{k}:{v}" for k, v in sorted(role_counts.items())) or "—"},
                ],
                lines=[f"{f['ops']}× {f['path']}" for f in evidence["files"]],
            )
        )

    if profile == "board":
        # Board brief: executive result, measured outcomes, risks, priorities.
        # No decisions slide — a board deck invents nothing to decide.
        keep = {"hero", "metrics", "status", "next"}
        if technical:
            keep.add("evidence")   # the appendix --technical asked for
        slides = [s for s in slides if s["kind"] in keep]
        metrics = next((s for s in slides if s["kind"] == "metrics"), None)
        if metrics:
            metrics["items"] = metrics["items"][:4]
            metrics["eyebrow"] = "Results"
        nxt = next((s for s in slides if s["kind"] == "next"), None)
        if nxt:
            nxt["items"] = nxt["items"][:4]

    raw = {
        "schema": SCHEMA,
        "mode": "completed",
        "profile": profile,
        "technical": technical,
        "title": title,
        "subtitle": story.subtitle or f"session · {str(session.get('id') or '')[:12]}",
        "slides": slides,
        "evidence": evidence,
        "generatedAt": (generated_at or datetime.now(timezone.utc)).isoformat(),
    }
    deck = presentation_from_raw(raw)
    deck.raw = raw
    return deck


def plan_skeleton(prompt: str, title: str | None = None) -> Presentation:
    """The honest shell for ``--plan`` before/without a narrative pass.

    It frames the request as a proposal and refuses to describe any outcome as
    achieved — the substance comes from the authored ``presentation.json`` or
    the LLM authoring pass in :func:`author_plan`.
    """
    ask = " ".join(str(prompt).split())
    deck_title = (title or ask[:70] + ("…" if len(ask) > 70 else "")).strip() or "Proposed work"
    raw = {
        "schema": SCHEMA,
        "mode": "plan",
        "profile": "standard",
        "title": deck_title,
        "subtitle": "proposed · not implemented",
        "slides": [
            _slide(
                "hero",
                "hero",
                title=deck_title,
                eyebrow="Proposal",
                headline=ask,
                points=[],
                pill="proposed",
                meta=[{"label": "state", "value": "proposed — nothing here exists yet"}],
            ),
            _slide(
                "status",
                "status",
                title="What exists today",
                eyebrow="Honest state",
                pill="proposed",
                headline="Nothing on this deck has been built",
                good=[],
                watch=["Every slide is a proposal until it is implemented and verified"],
                summary="This presentation explains intended work. It is not a record of results.",
            ),
        ],
        "generatedAt": datetime.now(timezone.utc).isoformat(),
    }
    return presentation_from_raw(raw)


def presentation_to_raw(deck: Presentation) -> dict[str, Any]:
    """The canonical on-disk form (what ``presentation.json`` holds)."""
    raw = dict(deck.raw or {})
    raw.update(
        {
            "schema": SCHEMA,
            "mode": deck.mode,
            "profile": deck.profile,
            "title": deck.title,
            "subtitle": deck.subtitle,
            "slides": deck.slides,
        }
    )
    if deck.evidence:
        raw["evidence"] = deck.evidence
    if deck.generated_at:
        raw["generatedAt"] = deck.generated_at
    return raw
