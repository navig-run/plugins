"""The renderer owns layout; a story may only add content."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from navig_debrief.facts import DebriefError
from navig_debrief.render import esc, fmt_duration, render_report
from navig_debrief.story import load_story


def _facts() -> dict:
    return {
        "schema": 1,
        "source": "C:/x/session.jsonl.zstd",
        "session": {
            "id": "session-1",
            "title": "A & B <session>",
            "cwd": "C:\\Work",
            "model": "deepseek-flash",
            "startedAt": "2026-10-17T20:00:00+00:00",
            "endedAt": "2026-10-17T20:05:00+00:00",
            "durationMs": 300000,
        },
        "stats": {
            "turns": 1,
            "toolCalls": 2,
            "failedCalls": 0,
            "files": 1,
            "commands": 1,
            "deliverables": 1,
            "images": 0,
            "roles": {"inspect": 1, "change": 1},
        },
        "tools": [{"name": "read", "count": 1, "failed": 0, "role": "inspect"}],
        "turns": [
            {
                "index": 1,
                "start": "2026-10-17T20:00:00+00:00",
                "end": "2026-10-17T20:05:00+00:00",
                "durationMs": 300000,
                "summary": "Did the thing <script>alert(1)</script>",
                "tools": ["read"],
                "calls": [],
            }
        ],
        "files": [{"path": "out/index.html", "ops": 2, "writes": 1, "edits": 1, "failed": 0}],
        "commands": [
            {"command": "Get-ChildItem", "description": "list", "ok": True, "role": "inspect", "turn": 1}
        ],
        "deliverables": [{"path": "C:\\Work\\out\\index.html", "description": "report", "turn": 1}],
        "todos": [{"content": "ship", "status": "pending"}],
    }


def test_escapes_dynamic_text() -> None:
    html_text = render_report(_facts())
    assert "<script>alert(1)</script>" not in html_text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_text
    assert not html_text.count("{{")


def test_auto_sections_and_anchors() -> None:
    html_text = render_report(_facts())
    for sid in ("timeline", "files", "deliverables", "open"):
        assert f'data-section="{sid}"' in html_text
    assert "A &amp; B &lt;session&gt;" in html_text
    # The command dump is gone; evidence is folded, not printed.
    assert 'data-section="commands"' not in html_text
    assert '<details class="fold">' in html_text


def test_narrative_verdict_and_next(tmp_path: Path) -> None:
    story_path = tmp_path / "story.json"
    story_path.write_text(
        json.dumps(
            {
                "narrative": ["First paragraph.", "Second paragraph."],
                "rating": {
                    "score": 9,
                    "status": "shipped",
                    "headline": "Done and verified",
                    "good": ["Clear output"],
                    "bad": ["Took long"],
                    "verdict": "Ship it.",
                },
                "next": [
                    {"title": "Run the script", "detail": "Elevated.", "priority": "now"},
                    "Reboot and re-check",
                ],
            }
        ),
        encoding="utf-8",
    )
    html_text = render_report(_facts(), load_story(story_path))

    assert "What we did" in html_text
    assert "First paragraph." in html_text and "Second paragraph." in html_text
    assert "How it went" in html_text
    assert "Done and verified" in html_text
    assert "What went well" in html_text and "What to watch" in html_text
    assert "What to do next" in html_text
    assert 'class="prio now"' in html_text
    assert "Ship it." in html_text


def test_page_is_short_by_default(tmp_path: Path) -> None:
    story_path = tmp_path / "story.json"
    story_path.write_text(
        json.dumps({"rating": {"score": 8, "headline": "Short version first"}}), encoding="utf-8"
    )
    html_text = render_report(_facts(), load_story(story_path))

    assert 'class="tldr"' in html_text
    assert "min read" in html_text
    assert "Short version first" in html_text
    # A story page is not a log: no timeline, no file table, no artifact cards.
    assert 'data-section="timeline"' not in html_text
    assert 'data-section="files"' not in html_text
    assert 'data-section="deliverables"' not in html_text


def test_embed_inlines_the_real_product_html(tmp_path: Path) -> None:
    (tmp_path / "product.html").write_text("<h1>Real product</h1>", encoding="utf-8")
    story_path = tmp_path / "story.json"
    story_path.write_text(
        json.dumps(
            {
                "narrative": ["Story."],
                "sections": [
                    {"id": "ui", "kind": "embed", "title": "UI", "src": "product.html", "height": 300}
                ],
            }
        ),
        encoding="utf-8",
    )
    html_text = render_report(_facts(), load_story(story_path))
    assert "srcdoc=" in html_text
    assert "&lt;h1&gt;Real product&lt;/h1&gt;" in html_text
    assert "Live page, not a mockup" in html_text
    assert "height:300px" in html_text


def test_embed_missing_file_is_a_clear_error(tmp_path: Path) -> None:
    story_path = tmp_path / "story.json"
    story_path.write_text(
        json.dumps({"sections": [{"id": "ui", "kind": "embed", "title": "UI", "src": "nope.html"}]}),
        encoding="utf-8",
    )
    with pytest.raises(DebriefError, match="embed source not found"):
        render_report(_facts(), load_story(story_path))


def test_invalid_rating_and_next_are_rejected(tmp_path: Path) -> None:
    def load(payload: dict) -> None:
        path = tmp_path / "bad.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        load_story(path)

    with pytest.raises(DebriefError, match="between 0 and 10"):
        load({"rating": {"score": 11}})
    with pytest.raises(DebriefError, match="rating.status"):
        load({"rating": {"status": "great"}})
    with pytest.raises(DebriefError, match="needs a title"):
        load({"next": [{"detail": "no title"}]})


def test_story_sections_are_inserted_and_kept_raw(tmp_path: Path) -> None:
    story_path = tmp_path / "story.json"
    story_path.write_text(
        json.dumps(
            {
                "title": "Curated",
                "summary": ["one", "two"],
                "sections": [
                    {"id": "map", "kind": "mermaid", "title": "Map", "diagram": "flowchart LR\n a --> b"},
                    {
                        "id": "mind",
                        "kind": "markmap",
                        "title": "Mind",
                        "markdown": "# Root\n> quote & stuff",
                    },
                    {
                        "id": "ui",
                        "kind": "mockups",
                        "title": "UI",
                        "frames": [{"label": "screen", "html": "<div class='x'>mock</div>"}],
                        "after": "files",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    html_text = render_report(_facts(), load_story(story_path))

    assert "Curated" in html_text
    # markmap lives in a raw-text <script>: ">" must survive as ">"
    assert "> quote & stuff" in html_text
    assert 'class="markmap"' in html_text
    # mermaid text is escaped inside <pre>
    assert "flowchart LR" in html_text
    # `after: files` puts the UI section between files and the open items
    assert html_text.index('data-section="ui"') < html_text.index('data-section="open"')


def test_unanchored_story_sections_keep_their_authored_order(tmp_path: Path) -> None:
    """Every section without `after` shares the narrative anchor; none may jump the queue."""
    story_path = tmp_path / "story.json"
    story_path.write_text(
        json.dumps(
            {
                "narrative": ["What happened."],
                "sections": [
                    {"id": f"s{n}", "kind": "mermaid", "title": f"S{n}",
                     "diagram": "flowchart LR; a --> b"}
                    for n in (1, 2, 3)
                ],
            }
        ),
        encoding="utf-8",
    )
    html_text = render_report(_facts(), load_story(story_path))

    positions = [html_text.index(f'data-section="s{n}"') for n in (1, 2, 3)]
    assert positions == sorted(positions)
    assert html_text.index('data-section="narrative"') < positions[0]


def test_reserved_and_duplicate_ids_are_rejected(tmp_path: Path) -> None:
    def story(sections: list[dict], name: str) -> Path:
        path = tmp_path / name
        path.write_text(json.dumps({"sections": sections}), encoding="utf-8")
        return path

    dup = story(
        [
            {"id": "a", "kind": "notes", "title": "A", "items": []},
            {"id": "a", "kind": "notes", "title": "B", "items": []},
        ],
        "dup.json",
    )
    with pytest.raises(DebriefError, match="duplicate"):
        load_story(dup)

    reserved = story([{"id": "files", "kind": "notes", "title": "x"}], "reserved.json")
    with pytest.raises(DebriefError, match="reserved"):
        load_story(reserved)

    bad_kind = story([{"id": "z", "kind": "hologram", "title": "z"}], "bad.json")
    with pytest.raises(DebriefError, match="not one of"):
        load_story(bad_kind)


def test_missing_story_file_is_a_user_error(tmp_path: Path) -> None:
    with pytest.raises(DebriefError, match="cannot read story"):
        load_story(tmp_path / "nope.json")


def test_format_helpers() -> None:
    assert fmt_duration(0) == "—"
    assert fmt_duration(45_000) == "45s"
    assert fmt_duration(6 * 60_000) == "6m"
    assert fmt_duration(90 * 60_000) == "1h 30m"
    assert esc("<x>") == "&lt;x&gt;"
