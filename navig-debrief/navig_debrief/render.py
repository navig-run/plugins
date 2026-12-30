"""Render facts (+ an optional hand-authored story) into one HTML file.

The report is a *reading page*, not a log dump: narrative first, then how it
works, then the evidence folded away (files, session todos), then a verdict with
what went well / what to watch / what is next.

The split is deliberate: the AI writes content (``story.json`` — narrative,
diagram, mind map, mockups, rating, next steps) and this module owns layout.
Facts never come from prose: every count is read from the transcript.
"""

from __future__ import annotations

import html
import json
import re
from datetime import datetime, timezone
from importlib import resources
from pathlib import Path
from typing import Any

from navig_debrief.facts import DebriefError
from navig_debrief.story import Story, load_story


# --------------------------------------------------------------------------- #
# small formatters
# --------------------------------------------------------------------------- #


def esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


_BOLD = re.compile(r"\*\*(.+?)\*\*")
_CODE = re.compile(r"`([^`]+)`")


def inline(value: Any) -> str:
    """Escape, then honour the only markdown that survives in prose: **bold** and `code`."""
    text = esc(value)
    text = _BOLD.sub(r"<strong>\1</strong>", text)
    return _CODE.sub(r"<code>\1</code>", text)


def fmt_duration(ms: int | float | None) -> str:
    total = int((ms or 0) / 1000)
    if total <= 0:
        return "—"
    if total < 60:
        return f"{total}s"
    minutes, seconds = divmod(total, 60)
    if minutes < 60:
        if seconds and minutes < 10:
            return f"{minutes}m {seconds:02d}s"
        return f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


def fmt_time(iso: str) -> str:
    if not iso:
        return "—"
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone()
    except ValueError:
        return iso
    return dt.strftime("%d %b %Y · %H:%M")


def _short_path(path: str, limit: int = 62) -> str:
    text = path.replace("\\", "/")
    if len(text) <= limit:
        return text
    return "…/" + text[-(limit - 2):]


def _parse_iso(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None


# --------------------------------------------------------------------------- #
# generated cover strip (a real image, drawn from the facts)
# --------------------------------------------------------------------------- #


def _ribbon(facts: dict[str, Any]) -> str:
    """An activity strip: one bar per turn, positioned in real session time.

    Cheap, honest, and it reads at a glance — the gaps are the pauses, not a
    rendering artifact, because everything is placed on the session's own span.
    """
    turns = facts.get("turns") or []
    if not turns:
        return ""
    starts = [t for t in (_parse_iso(t.get("start") or "") for t in turns) if t]
    ends = [t for t in (_parse_iso(t.get("end") or "") for t in turns) if t]
    session = facts.get("session") or {}
    first = _parse_iso(session.get("startedAt") or "") or (min(starts) if starts else None)
    last = _parse_iso(session.get("endedAt") or "") or (max(ends) if ends else None)
    if not first or not last or last <= first:
        return ""
    span = (last - first).total_seconds()
    rects = []
    for index, turn in enumerate(turns):
        start = _parse_iso(turn.get("start") or "")
        end = _parse_iso(turn.get("end") or "") or start
        if not start:
            continue
        x = max(0.0, min(100.0, (start - first).total_seconds() / span * 100))
        width = max(0.7, min(100.0 - x, ((end - start).total_seconds() / span * 100) if end else 1.0))
        opacity = 0.92 if index % 2 == 0 else 0.62
        rects.append(
            f'<rect x="{x:.2f}" y="0" width="{width:.2f}" height="100" '
            f'rx="0.9" fill="var(--accent)" opacity="{opacity}"></rect>'
        )
    if not rects:
        return ""
    caption = f"{len(turns)} turns · {fmt_duration(session.get('durationMs'))}"
    return (
        '<figure class="ribbon">'
        '<svg viewBox="0 0 100 100" preserveAspectRatio="none" role="img" '
        'aria-label="Activity across the session">'
        + "".join(rects)
        + "</svg>"
        f'<figcaption>{esc(caption)} · each bar is one turn, gaps are pauses</figcaption>'
        "</figure>"
    )


# --------------------------------------------------------------------------- #
# sections
# --------------------------------------------------------------------------- #


def _read_minutes(story: Story) -> int:
    text = " ".join(story.narrative) + " ".join(story.summary)
    if story.rating:
        text += " ".join(story.rating.get("good") or [])
        text += " " + str(story.rating.get("verdict") or "")
    text += " ".join(i.get("title", "") + " " + i.get("detail", "") for i in story.next)
    return max(1, min(15, round(len(text.split()) / 220)))


def _hero(facts: dict[str, Any], story: Story) -> str:
    session = facts.get("session") or {}
    stats = facts.get("stats") or {}
    title = story.title or session.get("title") or "Session debrief"
    subtitle = story.subtitle or session.get("cwd") or ""
    rating = story.rating or {}
    rating_pill = ""
    if rating.get("score") is not None or rating.get("status"):
        score = f'{rating["score"]}<span>/10</span>' if rating.get("score") is not None else ""
        rating_pill = (
            f'<div class="rating-pill {esc(rating.get("status") or "shipped")}">'
            f'<b>{score}</b><em>{esc(rating.get("status") or "shipped")}</em></div>'
        )
    tldr = str(rating.get("headline") or "").strip()
    if not tldr and story.narrative:
        first = story.narrative[0]
        tldr = first.split(". ")[0].rstrip(".") + "."
    tldr_html = f'<p class="tldr">{inline(tldr)}</p>' if tldr else ""
    read = _read_minutes(story)
    meta = " · ".join(
        part
        for part in (
            fmt_duration(session.get("durationMs")),
            f"{stats.get('turns', 0)} turns",
            f"{stats.get('deliverables', 0)} artifacts",
        )
        if part
    )
    return f"""
<header class="hero" data-section="overview" id="overview">
  <div class="wrap">
    <div class="eyebrow">session debrief <span class="read-time">≈ {read} min read</span></div>
    <div class="hero-head">
      <h1>{esc(title)}</h1>
      {rating_pill}
    </div>
    <p class="sub">{esc(subtitle)}</p>
    {tldr_html}
    <p class="meta-line">{esc(meta)}</p>
  </div>
</header>"""


def _narrative(story: Story) -> str:
    if not story.narrative and not story.summary:
        return ""
    paragraphs = "".join(f"<p>{inline(p)}</p>" for p in story.narrative)
    keypoints = ""
    if story.summary:
        items = "".join(f"<li>{inline(line)}</li>" for line in story.summary)
        keypoints = f'<ul class="keypoints">{items}</ul>'
    elif paragraphs:
        keypoints = ""
    return f"""
<section class="sec" id="narrative" data-section="narrative" data-title="What we did">
  <div class="wrap">
    <h2><span class="num">__NUM__</span> What we did</h2>
    <div class="prose">{paragraphs or ""}</div>
    {keypoints}
  </div>
</section>"""


def _turn_markup(turn: dict[str, Any]) -> str:
    return f"""
    <article class="turn">
      <div class="turn-dot"><span>{esc(turn.get("index"))}</span></div>
      <div class="turn-body">
        <div class="turn-head">
          <time>{esc(fmt_time(turn.get("start") or ""))}</time>
          <span class="dur">{esc(fmt_duration(turn.get("durationMs")))}</span>
        </div>
        <p class="turn-sum">{inline(turn.get("summary"))}</p>
      </div>
    </article>"""


def _turning_points(turns: list[dict[str, Any]], limit: int = 6) -> list[dict[str, Any]]:
    """Turns where the work actually moved: writes/edits, deliveries, failures.

    Everything else is a reading tax. If fewer than five turns score, fall back to
    evenly spaced ones so the page still shows a shape rather than two cards.
    """
    scored: list[tuple[int, dict[str, Any]]] = []
    for turn in turns:
        calls = turn.get("calls") or []
        score = 0
        if any(c.get("role") in {"change", "deliver"} for c in calls):
            score += 3
        if any(not c.get("ok", True) for c in calls):
            score += 2
        if any(c.get("name") == "present" for c in calls):
            score += 1
        scored.append((score, turn))

    chosen = [t for s, t in scored if s > 0][:limit]
    if len(chosen) < 5 and turns:
        step = max(1, len(turns) // 5)
        for turn in turns[::step]:
            if turn not in chosen:
                chosen.append(turn)
            if len(chosen) >= 5:
                break
    chosen.sort(key=lambda t: int(t.get("index") or 0))
    return chosen[:limit]


def _timeline(facts: dict[str, Any]) -> str:
    turns = facts.get("turns") or []
    if not turns:
        return ""
    readable = [t for t in turns if str(t.get("summary") or "").strip() != f"Turn {t.get('index')}"]
    if not readable:
        readable = turns
    highlights = _turning_points(readable)
    highlight_html = "".join(_turn_markup(t) for t in highlights)
    rest_html = "".join(_turn_markup(t) for t in readable)
    folded = (
        f'<details class="fold"><summary><span>All {len(readable)} turns</span>'
        f'<span class="fold-count">{len(readable)}</span></summary>'
        f'<div class="timeline">{rest_html}</div></details>'
    )
    return f"""
<section class="sec" id="timeline" data-section="timeline" data-title="How it unfolded">
  <div class="wrap">
    <h2><span class="num">__NUM__</span> How it unfolded</h2>
    <p class="lede">The turns where the work actually moved — writes, deliveries, reversals. The full transcript is one click away.</p>
    <div class="timeline">{highlight_html}</div>
    {folded}
  </div>
</section>"""


def _deliverables(facts: dict[str, Any]) -> str:
    items = facts.get("deliverables") or []
    if not items:
        return ""

    def weight(item: dict[str, Any]) -> int:
        name = str(item.get("path") or "").lower()
        if name.endswith((".html", ".htm")):
            return 9
        if any(k in name for k in ("apply", "final", "speed", "cleanup", "fix")):
            return 6
        if name.endswith(".ps1"):
            return 4
        if name.endswith(".md"):
            return 2
        return 1

    ranked = sorted(range(len(items)), key=lambda i: (-weight(items[i]), i))
    primary_idx = sorted(ranked[:4])
    primary = [items[i] for i in primary_idx]
    rest = [item for i, item in enumerate(items) if i not in set(primary_idx)]

    cards = ""
    for item in primary:
        p = Path(str(item.get("path") or ""))
        cards += (
            f'<div class="card"><div class="card-k">delivered</div>'
            f'<div class="card-v">{esc(p.name or item.get("path"))}</div>'
            f'<div class="card-k card-dir">{esc(_short_path(str(p.parent), 46))}</div>'
            f'<p>{inline(item.get("description") or "")}</p></div>'
        )

    rest_html = ""
    if rest:
        rows = "".join(
            f'<div class="artifact"><span class="artifact-name">{esc(Path(str(i.get("path") or "")).name)}</span>'
            f'<span class="artifact-desc">{inline(i.get("description") or "")}</span></div>'
            for i in rest
        )
        rest_html = (
            f'<details class="fold"><summary><span>More artifacts</span>'
            f'<span class="fold-count">{len(rest)}</span></summary>'
            f'<div class="artifact-list">{rows}</div></details>'
        )

    return f"""
<section class="sec" id="deliverables" data-section="deliverables" data-title="What was delivered">
  <div class="wrap">
    <h2><span class="num">__NUM__</span> What was delivered</h2>
    <p class="lede">The artifacts that carry the work; the rest is folded.</p>
    <div class="cards">{cards}</div>
    {rest_html}
  </div>
</section>"""


def _files(facts: dict[str, Any]) -> str:
    files = facts.get("files") or []
    if not files:
        return ""
    max_ops = max(int(f.get("ops") or 1) for f in files)
    rows = []
    for f in files:
        ops = int(f.get("ops") or 0)
        pct = max(3.0, 100.0 * ops / max_ops)
        bits = []
        if f.get("writes"):
            bits.append(f'<span class="op w">+{esc(f.get("writes"))} write</span>')
        if f.get("edits"):
            bits.append(f'<span class="op e">~{esc(f.get("edits"))} edit</span>')
        if f.get("failed"):
            bits.append(f'<span class="op f">{esc(f.get("failed"))} failed</span>')
        rows.append(
            f'<tr><td><span class="path">{esc(_short_path(str(f.get("path"))))}</span>'
            f'<span class="track"><span style="width:{pct:.1f}%"></span></span></td>'
            f'<td class="ops">{"".join(bits)}</td></tr>'
        )
    return f"""
<section class="sec" id="files" data-section="files" data-title="What changed">
  <div class="wrap">
    <h2><span class="num">__NUM__</span> What changed</h2>
    <details class="fold">
      <summary><span>Files touched</span><span class="fold-count">{len(files)}</span></summary>
      <table class="table files"><tbody>{"".join(rows)}</tbody></table>
    </details>
  </div>
</section>"""


def _open(facts: dict[str, Any], story: Story) -> str:
    next_items = story.next or []
    if next_items:
        rows = "".join(
            f'<li class="next-item"><span class="prio {esc(i.get("priority") or "next")}">{esc(i.get("priority") or "next")}</span>'
            f'<div><b>{inline(i.get("title"))}</b>'
            + (f'<p>{inline(i.get("detail"))}</p>' if i.get("detail") else "")
            + "</div></li>"
            for i in next_items
        )
        return f"""
<section class="sec" id="open" data-section="open" data-title="What to do next">
  <div class="wrap">
    <h2><span class="num">__NUM__</span> What to do next</h2>
    <ul class="next-list">{rows}</ul>
  </div>
</section>"""
    todos = facts.get("todos") or []
    if not todos:
        return ""
    rows = "".join(
        f'<li class="todo {esc(t.get("status"))}"><span class="tick"></span>'
        f'<span>{esc(t.get("content"))}</span></li>'
        for t in todos
    )
    return f"""
<section class="sec" id="open" data-section="open" data-title="Plan state">
  <div class="wrap">
    <h2><span class="num">__NUM__</span> Plan state</h2>
    <ul class="todos">{rows}</ul>
  </div>
</section>"""


def _verdict(story: Story) -> str:
    rating = story.rating or {}
    if not rating:
        return ""
    score = rating.get("score")
    good = "".join(f"<li>{inline(x)}</li>" for x in rating.get("good") or [])
    bad = "".join(f"<li>{inline(x)}</li>" for x in rating.get("bad") or [])
    good_col = f'<div class="gb good"><h3>What went well</h3><ul>{good}</ul></div>' if good else ""
    bad_col = f'<div class="gb bad"><h3>What to watch</h3><ul>{bad}</ul></div>' if bad else ""
    verdict = f'<p class="verdict-text">{inline(rating.get("verdict"))}</p>' if rating.get("verdict") else ""
    headline = inline(rating.get("headline") or "")
    return f"""
<section class="sec" id="verdict" data-section="verdict" data-title="How it went">
  <div class="wrap">
    <h2><span class="num">__NUM__</span> How it went</h2>
    <div class="verdict">
      <div class="score-box">
        <div class="score">{esc(score) if score is not None else "—"}<span>/10</span></div>
        <em class="status {esc(rating.get("status") or "shipped")}">{esc(rating.get("status") or "shipped")}</em>
        <p class="headline">{headline}</p>
      </div>
      <div class="goodbad">{good_col}{bad_col}</div>
    </div>
    {verdict}
  </div>
</section>"""


# --------------------------------------------------------------------------- #
# story sections (the AI-authored part)
# --------------------------------------------------------------------------- #


def _story_section(section: dict[str, Any], folded: bool = False, story: Story | None = None) -> str:
    kind = section["kind"]
    title = section["title"]
    caption = section.get("caption") or ""
    body = ""
    if kind == "mermaid":
        body = f'<figure class="diagram"><pre class="mermaid">{esc(section.get("diagram") or "")}</pre></figure>'
    elif kind == "markmap":
        markdown = str(section.get("markdown") or "").replace("</script", "<\\/script")
        body = (
            '<div class="markmap-wrap"><div class="markmap">'
            f'<script type="text/template">{markdown}</script></div></div>'
        )
    elif kind == "mockups":
        frames = "".join(
            f'<figure class="mock"><div class="mock-bar"><i></i><i></i><i></i>'
            f'<span>{esc(f.get("label") or "")}</span></div>'
            f'<div class="mock-body">{f.get("html") or ""}</div></figure>'
            for f in section.get("frames") or []
        )
        body = f'<div class="mock-stage">{frames}</div>'
    elif kind == "gallery":
        imgs = "".join(
            f'<figure class="shot"><img src="{esc(i.get("src"))}" alt="{esc(i.get("caption") or "")}" loading="lazy"/>'
            f'<figcaption>{esc(i.get("caption") or "")}</figcaption></figure>'
            for i in section.get("images") or []
        )
        body = f'<div class="gallery">{imgs}</div>'
    elif kind == "callout":
        body = f'<div class="callout">{inline(section.get("text") or "")}</div>'
    elif kind == "embed":
        src = Path(str(section.get("src") or ""))
        if not src.is_absolute() and story is not None and story.base_dir is not None:
            src = story.base_dir / src
        src = src.resolve()
        if not src.is_file():
            raise DebriefError(f"embed source not found: {src}")
        if src.stat().st_size > 2 * 1024 * 1024:
            raise DebriefError(f"embed source is too large to inline (max 2 MB): {src}")
        raw = src.read_text(encoding="utf-8", errors="replace")
        body = (
            '<figure class="embed">'
            f'<div class="mock-bar"><i></i><i></i><i></i>'
            f'<span>{esc(section.get("label") or src.name)}</span></div>'
            f'<iframe title="{esc(title)}" srcdoc="{html.escape(raw, quote=True)}" '
            f'sandbox="allow-scripts allow-popups" '
            f'style="height:{int(section.get("height") or 640)}px"></iframe>'
            f'<figcaption>Live page, not a mockup — scroll inside. '
            f'<a href="{esc(src.as_uri())}">Open full size</a></figcaption>'
            "</figure>"
        )
    elif kind == "notes":
        cards = "".join(
            f'<div class="card"><div class="card-v">{esc(i.get("title") or "")}</div>'
            f'<p>{esc(i.get("body") or "")}</p></div>'
            for i in section.get("items") or []
        )
        body = f'<div class="cards">{cards}</div>'
    else:  # pragma: no cover — validated in story.load_story
        raise DebriefError(f"unknown story section kind: {kind!r}")
    if folded and kind in {"markmap", "gallery"}:
        label = {
            "markmap": "Show the mind map",
            "gallery": "Show the images",
        }[kind]
        body = f'<details class="fold"><summary><span>{label}</span></summary>{body}</details>'
    cap = "" if folded else (f'<p class="lede">{esc(caption)}</p>' if caption else "")
    section_class = "sec compact" if folded else "sec"
    return f"""
<section class="{section_class} story" id="{esc(section["id"])}" data-section="{esc(section["id"])}" data-title="{esc(title)}">
  <div class="wrap">
    <h2><span class="num">__NUM__</span> {esc(title)}</h2>
    {cap}
    {body}
  </div>
</section>"""


# --------------------------------------------------------------------------- #
# assembly
# --------------------------------------------------------------------------- #


def _read_asset(name: str) -> str:
    return (
        resources.files("navig_debrief")
        .joinpath("assets", name)
        .read_text(encoding="utf-8")
    )


def render_report(
    facts: dict[str, Any],
    story: Story | None = None,
    generated_at: datetime | None = None,
) -> str:
    story = story or load_story(None)

    story_mode = bool(story.narrative or story.rating or story.next or story.sections)
    if story_mode:
        sections: list[tuple[str, str]] = [
            ("overview", _hero(facts, story)),
            ("narrative", _narrative(story)),
            ("verdict", _verdict(story)),
            ("open", _open(facts, story)),
        ]
    else:
        # No story file: keep the evidence page useful instead of an empty shell.
        sections = [
            ("overview", _hero(facts, story)),
            ("timeline", _timeline(facts)),
            ("deliverables", _deliverables(facts)),
            ("files", _files(facts)),
            ("open", _open(facts, story)),
        ]
    anchors = {sid for sid, html_section in sections if html_section}

    # Story sections land after `after` when given; otherwise straight after the
    # narrative, so the authored explanation leads and the evidence follows.
    default_anchor = "narrative" if any(sid == "narrative" for sid, _ in sections) else "overview"
    visual_kinds = {"mermaid", "markmap", "mockups", "gallery"}
    foldable = {"markmap", "gallery"}
    primary_visual = next(
        (s["id"] for s in story.sections if s["kind"] == "mermaid"), ""
    ) or next((s["id"] for s in story.sections if s["kind"] in visual_kinds), "")
    # Sections sharing an anchor follow each other in authored order: each goes
    # after the last one already placed there, not straight after the anchor.
    last_after: dict[str, str] = {}
    for section in story.sections:
        folded = section["kind"] in foldable and section["id"] != primary_visual
        html_section = _story_section(section, folded=folded, story=story)
        anchor = section.get("after") or default_anchor
        if anchor not in anchors:
            # An anchor that this layout no longer renders (files, timeline, …)
            # degrades to the narrative slot instead of falling off the page.
            anchor = default_anchor if default_anchor in anchors else ""
        if anchor:
            target = last_after.get(anchor, anchor)
            pos = next(j for j, (sid, _) in enumerate(sections) if sid == target)
            sections.insert(pos + 1, (section["id"], html_section))
            last_after[anchor] = section["id"]
        else:
            sections.append((section["id"], html_section))
        anchors.add(section["id"])

    numbered: list[tuple[str, str]] = []
    ordinal = 0
    for sid, html_section in sections:
        if not html_section:
            continue
        if sid != "overview":
            ordinal += 1
            html_section = html_section.replace("__NUM__", f"{ordinal:02d}", 1)
        numbered.append((sid, html_section))
    sections = numbered

    body = "\n".join(html_section for _, html_section in sections)
    nav = "".join(
        f'<a href="#{esc(sid)}" data-nav="{esc(sid)}"><span class="dot"></span>{esc(_nav_label(sid, story))}</a>'
        for sid, html_section in sections
        if html_section and sid != "overview"
    )

    data = {
        "facts": facts,
        "story": story.raw,
        "generatedAt": (generated_at or datetime.now(timezone.utc)).isoformat(),
    }
    data_json = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")

    template = _read_asset("template.html")
    session = facts.get("session") or {}
    foot_meta = " · ".join(
        part
        for part in (
            str(session.get("model") or ""),
            f"started {fmt_time(session.get('startedAt') or '')}",
            "file://",
        )
        if part
    )
    return (
        template.replace("{{TITLE}}", esc(story.title or (facts.get("session") or {}).get("title") or "Session debrief"))
        .replace("{{CSS}}", _read_asset("debrief.css"))
        .replace("{{NAV}}", nav)
        .replace("{{BODY}}", body)
        .replace("{{DATA}}", data_json)
        .replace("{{JS}}", _read_asset("debrief.js"))
        .replace("{{FOOT_META}}", esc(foot_meta))
        .replace("{{GENERATED}}", esc(fmt_time((generated_at or datetime.now(timezone.utc)).isoformat())))
    )


def _nav_label(sid: str, story: Story) -> str:
    for section in story.sections:
        if section["id"] == sid:
            return str(section["title"])
    return {
        "narrative": "What we did",
        "timeline": "How it unfolded",
        "deliverables": "What was delivered",
        "files": "What changed",
        "open": "What's left",
        "verdict": "How it went",
    }.get(sid, sid)


def write_report(
    facts: dict[str, Any],
    out_dir: Path,
    story_path: Path | None = None,
    generated_at: datetime | None = None,
) -> Path:
    story = load_story(story_path)
    html_text = render_report(facts, story, generated_at=generated_at)
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / "index.html"
    target.write_text(html_text, encoding="utf-8")
    manifest = {
        "schema": facts.get("schema"),
        "session": facts.get("session"),
        "stats": facts.get("stats"),
        "storySections": [s["id"] for s in story.sections],
        "rating": story.rating,
        "report": str(target),
        "generatedAt": (generated_at or datetime.now(timezone.utc)).isoformat(),
    }
    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return target
