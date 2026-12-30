"""Render a validated :class:`~navig_debrief.presentation.Presentation` to HTML.

One self-contained file: server-rendered slides (the deck reads and prints with
JavaScript disabled), inline CSS/JS from the plugin's assets, real captures
embedded as data URIs so the artifact survives being moved or shared, and CDN
diagram libraries loaded only when the deck actually uses a diagram.

Escaping rule: every string that reaches the page goes through :func:`esc`
exactly once — project content is untrusted.
"""

from __future__ import annotations

import base64
import json
import mimetypes
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from navig_debrief.facts import DebriefError
from navig_debrief.presentation import Presentation, presentation_to_raw
from navig_debrief.render import _read_asset, esc, fmt_time

MAX_INLINE_IMAGE = 8 * 1024 * 1024

_KIND_LABELS = {
    "hero": "Hero",
    "problem": "Problem",
    "before_after": "Before / after",
    "showcase": "Showcase",
    "diagram": "Diagram",
    "metrics": "Metrics",
    "timeline": "Timeline",
    "status": "Status",
    "decision": "Decision",
    "next": "Next",
    "conclusion": "Conclusion",
    "evidence": "Evidence",
}

# Pinned exactly like the report template — versions, never floating tags.
_CDN = {
    "d3": "https://cdn.jsdelivr.net/npm/d3@7.9.0/dist/d3.min.js",
    "markmap-lib": "https://cdn.jsdelivr.net/npm/markmap-lib@0.18.12/dist/browser/index.iife.js",
    "markmap-view": "https://cdn.jsdelivr.net/npm/markmap-view@0.18.12/dist/browser/index.js",
    "mermaid": "https://cdn.jsdelivr.net/npm/mermaid@12/dist/mermaid.min.js",
}


def _diagram_libs(engines: set[str]) -> str:
    tags: list[str] = []
    if "mermaid" in engines:
        tags.append(f'<script src="{_CDN["mermaid"]}"></script>')
    if "markmap" in engines:
        tags.extend(
            f'<script src="{_CDN[name]}"></script>' for name in ("d3", "markmap-lib", "markmap-view")
        )
    # Comment (not empty string) when unused, so the placeholder never leaves a hole.
    return "\n".join(tags) if tags else "<!-- no diagram libraries needed -->"


# --------------------------------------------------------------------------- #
# media — real capture when we have one, honest schematic when we do not
# --------------------------------------------------------------------------- #


def _inline_media(media: dict[str, Any], base_dir: Path | None) -> str:
    src = str(media.get("src") or "")
    label = esc(media.get("label") or "capture")
    caption = esc(media.get("caption") or "")
    badge = ""
    img_html = ""

    resolved: str | None = None
    if src.startswith(("http://", "https://", "data:")):
        resolved = src
    elif src:
        candidates = [Path(src)]
        if not Path(src).is_absolute() and base_dir is not None:
            candidates.insert(0, base_dir / src)
        found = next((p for p in candidates if p.is_file()), None)
        if found is not None:
            if found.stat().st_size <= MAX_INLINE_IMAGE:
                mime = mimetypes.guess_type(str(found))[0] or "application/octet-stream"
                data = base64.b64encode(found.read_bytes()).decode("ascii")
                resolved = f"data:{mime};base64,{data}"
            else:
                badge = '<span class="badge-honest">capture too large to embed</span>'
        else:
            badge = '<span class="badge-honest">capture not found</span>'

    if resolved:
        img_html = (
            f'<img src="{esc(resolved)}" alt="{label}" loading="lazy" '
            f'decoding="async">'
        )
    else:
        schematic_text = media.get("schematic") or media.get("label") or ""
        img_html = (
            '<div class="schematic">'
            + (badge or '<span class="badge-honest">schematic — no capture available</span>')
            + f'<span class="schematic-text">{esc(schematic_text)}</span>'
            + "</div>"
        )

    media_label = f'<span class="media-label">{label}</span>' if resolved else ""
    cap_html = f'<p class="caption">{caption}</p>' if caption else ""
    return f'<div class="media">{img_html}{media_label}</div>{cap_html}'


# --------------------------------------------------------------------------- #
# slide builders
# --------------------------------------------------------------------------- #


def _slide_html(slide: dict[str, Any], index: int, total: int, base_dir: Path | None) -> str:
    kind = slide["kind"]
    body = _kind_body(slide, base_dir)
    eyebrow_text = slide.get("eyebrow") or _KIND_LABELS.get(kind, kind)
    attrs = [
        f'data-kind="{esc(kind)}"',
        f'data-id="{esc(slide["id"])}"',
        f'data-title="{esc(slide.get("title") or kind)}"',
        f'data-eyebrow="{esc(eyebrow_text)}"',
    ]
    if slide.get("notes"):
        attrs.append(f'data-notes="{esc(slide["notes"])}"')
    label = f"Slide {index + 1} of {total}: {slide.get('title') or _KIND_LABELS.get(kind, kind)}"
    # The stylesheet scopes some blocks as `.hero .x` / `.diagram .x` — those
    # kinds carry a bare context class alongside `slide-<kind>`. Layout kinds
    # (showcase/before-after) style an INNER wrapper instead and must not add it.
    context = {"hero", "problem", "diagram", "decision", "conclusion", "evidence"}
    extra = f" {kind}" if kind in context else ""
    return (
        f'<section class="slide slide-{esc(kind)}{extra}" role="group" '
        f'aria-roledescription="slide" aria-label="{esc(label)}" '
        + " ".join(attrs)
        + f'>'
        f'<span class="slide-no" aria-hidden="true">{index + 1:02d}&#8202;/&#8202;{total:02d}</span>'
        f'<div class="wrap">{body}</div>'
        f"</section>"
    )


def _eyebrow(slide: dict[str, Any]) -> str:
    text = slide.get("eyebrow") or _KIND_LABELS.get(slide["kind"], slide["kind"])
    return f'<p class="eyebrow">{esc(text)}</p>'


def _kind_body(slide: dict[str, Any], base_dir: Path | None) -> str:
    kind = slide["kind"]

    if kind == "hero":
        pill = (
            f'<span class="pill {esc(slide["pill"])}">{esc(slide["pill"])}</span>'
            if slide.get("pill")
            else ""
        )
        points = "".join(f"<li>{esc(p)}</li>" for p in slide.get("points") or [])
        meta = "".join(
            f'<div><span class="k">{esc(m["label"])}</span><span class="v">{esc(m["value"])}</span></div>'
            for m in slide.get("meta") or []
        )
        title = str(slide.get("title") or "")
        headline = str(slide.get("headline") or "")
        # An empty title means the headline IS the hero heading — never say it twice.
        return (
            f'{_eyebrow(slide)}'
            f'<h1>{esc(title or headline)}</h1>'
            + (
                f'<p class="headline">{esc(headline)}</p>'
                if title and headline and headline != title
                else ""
            )
            + (f'<ul class="points">{points}</ul>' if points else "")
            + pill
            + (f'<div class="meta">{meta}</div>' if meta else "")
        )

    if kind == "problem":
        points = "".join(f"<li>{esc(p)}</li>" for p in slide.get("points") or [])
        return (
            f'{_eyebrow(slide)}'
            f'<p class="statement">{esc(slide.get("statement") or "")}</p>'
            + (f'<ul class="points">{points}</ul>' if points else "")
        )

    if kind == "before_after":
        panels = []
        for side in ("before", "after"):
            media = slide[side]
            panels.append(
                f'<div class="panel {side}">'
                f'<span class="panel-label">{esc(media.get("label") or side)}</span>'
                f'<div class="panel-body">{_inline_media_inner(media, base_dir)}</div>'
                f'<span class="panel-caption">{esc(media.get("caption") or "")}</span>'
                f"</div>"
            )
        caption = f'<p class="caption">{esc(slide.get("caption") or "")}</p>' if slide.get("caption") else ""
        return (
            f'{_eyebrow(slide)}<h2>{esc(slide.get("title") or "")}</h2>'
            f'<div class="ba">{panels[0]}<div class="arrow" aria-hidden="true">→</div>'
            f'{panels[1]}{caption}</div>'
        )

    if kind == "showcase":
        points = "".join(f"<li>{esc(p)}</li>" for p in slide.get("points") or [])
        media_html = _inline_media(slide["media"], base_dir) if slide.get("media") else ""
        caption = f'<p class="caption">{esc(slide.get("caption") or "")}</p>' if slide.get("caption") else ""
        cls = "showcase" + ("" if media_html else " no-media")
        text = (
            f'{_eyebrow(slide)}<h2>{esc(slide.get("title") or "")}</h2>'
            + (f'<ul class="points">{points}</ul>' if points else "")
            + caption
        )
        if media_html:
            return f'<div class="{cls}"><div>{text}</div><div>{media_html}</div></div>'
        return f'<div class="{cls}"><div>{text}</div></div>'

    if kind == "diagram":
        engine = slide.get("engine")
        if engine == "flow":
            steps = "".join(
                f'<div class="step"><span class="n">{i + 1:02d}</span>'
                f'<div class="t">{esc(s["title"])}</div>'
                f'<div class="d">{esc(s.get("detail") or "")}</div></div>'
                for i, s in enumerate(slide.get("steps") or [])
            )
            frame = f'<div class="frame"><div class="flow">{steps}</div></div>'
        elif engine == "mermaid":
            frame = (
                '<div class="frame">'
                f'<div class="mermaid-src" data-mermaid="{esc(slide.get("diagram") or "")}"></div>'
                "</div>"
            )
        else:
            frame = (
                '<div class="frame">'
                f'<div class="markmap-host" data-markmap="{esc(slide.get("markdown") or "")}"></div>'
                "</div>"
            )
        caption = f'<p class="caption">{esc(slide.get("caption") or "")}</p>' if slide.get("caption") else ""
        return f'{_eyebrow(slide)}<h2>{esc(slide.get("title") or "")}</h2>{frame}{caption}'

    if kind == "metrics":
        tiles = "".join(
            '<div class="metric">'
            + (
                '<span class="tone-target">target</span>'
                if m.get("tone") == "target"
                else ""
            )
            + f'<div class="v">{esc(m["value"])}</div>'
            f'<div class="l">{esc(m["label"])}</div>'
            f'<div class="src">{esc(m["source"])}</div>'
            f"</div>"
            for m in slide.get("items") or []
        )
        return f'{_eyebrow(slide)}<h2>{esc(slide.get("title") or "")}</h2><div class="metrics-grid">{tiles}</div>'

    if kind == "timeline":
        items = "".join(
            (
                f'<li><span class="time">{esc(it.get("time") or "")}</span>'
                f'<span class="mark" aria-hidden="true"></span>'
                f'<div><div class="label">{esc(it["label"])}</div>'
                + (f'<div class="detail">{esc(it["detail"])}</div>' if it.get("detail") else "")
                + "</div></li>"
            )
            for it in slide.get("items") or []
        )
        return f'{_eyebrow(slide)}<h2>{esc(slide.get("title") or "")}</h2><ol class="timeline">{items}</ol>'

    if kind == "status":
        good = "".join(f"<li>{esc(x)}</li>" for x in slide.get("good") or [])
        watch = "".join(f"<li>{esc(x)}</li>" for x in slide.get("watch") or [])
        headline = f"<h2>{esc(slide['headline'])}</h2>" if slide.get("headline") else ""
        return (
            f'{_eyebrow(slide)}'
            f'<div class="status-head"><span class="pill {esc(slide["pill"])}">{esc(slide["pill"])}</span>'
            f"</div>"
            f"{headline}"
            f'<div class="status-cols">'
            f'<div class="status-col good"><h3>What works</h3><ul>{good or "<li>—</li>"}</ul></div>'
            f'<div class="status-col watch"><h3>What to watch</h3><ul>{watch or "<li>—</li>"}</ul></div>'
            f"</div>"
            f'<p class="status-summary">{esc(slide.get("summary") or "")}</p>'
        )

    if kind == "decision":
        options = "".join(
            f'<div class="option{" chosen" if o.get("chosen") else ""}">'
            f'<div class="t">{esc(o["title"])}</div>'
            + (f'<div class="d">{esc(o["detail"])}</div>' if o.get("detail") else "")
            + "</div>"
            for o in slide.get("options") or []
        )
        rec = (
            f'<p class="recommendation">{esc(slide["recommendation"])}</p>'
            if slide.get("recommendation")
            else ""
        )
        return (
            f'{_eyebrow(slide)}'
            f'<p class="question">{esc(slide.get("question") or "")}</p>'
            f'<div class="options">{options}</div>{rec}'
        )

    if kind == "next":
        rows = "".join(
            f'<li><span class="priority {esc(it["priority"])}">{esc(it["priority"])}</span>'
            f'<div><div class="t">{esc(it["title"])}</div>'
            + (f'<div class="d">{esc(it["detail"])}</div>' if it.get("detail") else "")
            + "</div></li>"
            for it in slide.get("items") or []
        )
        return f'{_eyebrow(slide)}<h2>{esc(slide.get("title") or "")}</h2><ul class="next-items">{rows}</ul>'

    if kind == "conclusion":
        support = "".join(f"<li>{esc(x)}</li>" for x in slide.get("support") or [])
        return (
            f'{_eyebrow(slide)}'
            f'<p class="statement">{esc(slide.get("statement") or "")}</p>'
            + (f'<ul class="support">{support}</ul>' if support else "")
        )

    # evidence — developer detail
    rows = "".join(
        f"<dt>{esc(i['label'])}</dt><dd>{esc(i['value'])}</dd>"
        for i in slide.get("items") or []
    )
    lines = esc("\n".join(slide.get("lines") or []))
    return (
        f'{_eyebrow(slide)}<h2>{esc(slide.get("title") or "")}</h2>'
        f'<div class="frame"><dl>{rows}</dl>'
        + (f"<pre>{lines}</pre>" if lines else "")
        + '<p class="warn">Developer detail — figures reflect the recorded transcript only.</p>'
        + "</div>"
    )


def _inline_media_inner(media: dict[str, Any], base_dir: Path | None) -> str:
    """Panel body: image or schematic, without the showcase wrapper/caption."""
    wrapped = _inline_media({**media, "caption": ""}, base_dir)
    return wrapped.split('<p class="caption">', 1)[0].removesuffix("</p>")


# --------------------------------------------------------------------------- #
# assembly
# --------------------------------------------------------------------------- #


def render_presentation(
    deck: Presentation,
    generated_at: datetime | None = None,
    base_dir: Path | None = None,
) -> str:
    total = len(deck.slides)
    engines = {s.get("engine") for s in deck.slides if s["kind"] == "diagram"}
    slides_html = "\n".join(
        _slide_html(slide, i, total, base_dir) for i, slide in enumerate(deck.slides)
    )
    plan_band = (
        '<div class="plan-band" role="note">Proposed — not implemented</div>'
        if deck.is_plan
        else ""
    )
    stamp = generated_at or datetime.now(timezone.utc)
    foot_meta = " · ".join(
        part
        for part in (
            deck.mode,
            deck.profile,
            f"generated {fmt_time(stamp.isoformat())}",
            "←/→ · N notes · O overview · F fullscreen",
        )
        if part
    )
    data = {
        "schema": "navig.debrief.presentation/1",
        "mode": deck.mode,
        "profile": deck.profile,
        "title": deck.title,
        "slides": [
            {"id": s["id"], "kind": s["kind"], "title": s.get("title") or "", "notes": s.get("notes") or ""}
            for s in deck.slides
        ],
        "evidence": deck.evidence,
        "generatedAt": stamp.isoformat(),
    }
    data_json = json.dumps(data, ensure_ascii=False, default=str).replace("</", "<\\/")
    return (
        _read_asset("presentation.html")
        .replace("{{TITLE}}", esc(deck.title))
        .replace("{{MODE}}", esc(deck.mode))
        .replace("{{PROFILE}}", esc(deck.profile))
        .replace("{{PLAN_BAND}}", plan_band)
        .replace("{{SLIDES}}", slides_html)
        .replace("{{TOTAL}}", str(total))
        .replace("{{FOOT_META}}", esc(foot_meta))
        .replace("{{DIAGRAM_LIBS}}", _diagram_libs(engines))
        .replace("{{DATA}}", data_json)
        .replace("{{CSS}}", _read_asset("presentation.css"))
        .replace("{{JS}}", _read_asset("presentation.js"))
    )


def write_presentation(
    deck: Presentation,
    out_dir: Path,
    generated_at: datetime | None = None,
    base_dir: Path | None = None,
) -> Path:
    """Write ``presentation.html`` + ``presentation.json``; return the HTML path."""
    if not deck.slides:
        raise DebriefError("refusing to write an empty presentation")
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = generated_at or datetime.now(timezone.utc)
    if not deck.generated_at:
        deck.generated_at = stamp.isoformat()
    html_text = render_presentation(deck, generated_at=stamp, base_dir=base_dir)
    target = out_dir / "presentation.html"
    target.write_text(html_text, encoding="utf-8")
    spec = presentation_to_raw(deck)
    spec.setdefault("generatedAt", stamp.isoformat())
    (out_dir / "presentation.json").write_text(
        json.dumps(spec, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return target
