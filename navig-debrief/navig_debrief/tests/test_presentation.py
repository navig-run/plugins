"""The presentation model: validation is the contract, the skeleton is honest."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from navig_debrief.facts import DebriefError
from navig_debrief.presentation import (
    Presentation,
    load_presentation,
    plan_skeleton,
    presentation_from_raw,
    presentation_from_story,
    presentation_to_raw,
)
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
            "turns": 2,
            "toolCalls": 3,
            "failedCalls": 1,
            "files": 1,
            "commands": 1,
            "deliverables": 1,
            "images": 0,
            "roles": {"inspect": 2, "change": 1},
        },
        "tools": [{"name": "read", "count": 1, "failed": 0, "role": "inspect"}],
        "turns": [
            {
                "index": 1,
                "start": "2026-10-17T20:00:00+00:00",
                "end": "2026-10-17T20:01:00+00:00",
                "durationMs": 60000,
                "summary": "Did the thing <script>alert(1)</script>",
                "tools": ["read"],
                "calls": [],
            },
            {
                "index": 2,
                "start": "2026-10-17T20:04:00+00:00",
                "end": "2026-10-17T20:05:00+00:00",
                "durationMs": 60000,
                "summary": "Shipped the fix",
                "tools": ["write"],
                "calls": [],
            },
        ],
        "files": [{"path": "out/index.html", "ops": 2, "writes": 1, "edits": 1, "failed": 0}],
        "commands": [
            {"command": "Get-ChildItem", "description": "list", "ok": True, "role": "inspect", "turn": 1}
        ],
        "deliverables": [{"path": "C:\\Work\\out\\index.html", "description": "report", "turn": 1}],
        "todos": [
            {"content": "Scan services", "status": "completed"},
            {"content": "Write report", "status": "pending"},
        ],
    }


def _raw(**over) -> dict:
    base = {
        "mode": "completed",
        "title": "Deck",
        "slides": [
            {"id": "hero", "kind": "hero", "title": "Deck", "headline": "It shipped"},
        ],
    }
    base.update(over)
    return base


# ------------------------------------------------------------------ skeleton


def test_skeleton_is_real_and_bounded() -> None:
    deck = presentation_from_story(_facts())
    kinds = [s["kind"] for s in deck.slides]
    assert kinds[0] == "hero"
    assert "status" in kinds and "next" in kinds
    # 5–8 slides for a normal task — never an arbitrary fixed count.
    assert 3 <= len(deck.slides) <= 8
    assert deck.mode == "completed"


def test_skeleton_numbers_come_from_facts_only() -> None:
    deck = presentation_from_story(_facts())
    metrics = next(s for s in deck.slides if s["kind"] == "metrics")
    values = {item["value"] for item in metrics["items"]}
    assert "3" in values  # toolCalls
    assert all(item["source"] for item in metrics["items"])


def test_skeleton_keeps_raw_text_for_the_renderer_to_escape() -> None:
    deck = presentation_from_story(_facts())
    timeline = next(s for s in deck.slides if s["kind"] == "timeline")
    # The model carries the transcript verbatim; escaping is the renderer's job.
    assert any("<script>" in item["label"] for item in timeline["items"])


def test_skeleton_fallback_next_uses_open_todos() -> None:
    deck = presentation_from_story(_facts())
    nxt = next(s for s in deck.slides if s["kind"] == "next")
    titles = [i["title"] for i in nxt["items"]]
    assert titles == ["Write report"]  # completed todo is not "next"


def test_skeleton_status_without_rating_is_honest() -> None:
    deck = presentation_from_story(_facts())
    status = next(s for s in deck.slides if s["kind"] == "status")
    assert status["pill"] == "completed"
    assert any("1 failed tool call reported" in w for w in status["watch"])
    assert "transcript" in status["summary"]


def test_live_session_never_claims_completed() -> None:
    """The pill is a claim about the session: mid-session decks say in-progress."""
    from datetime import datetime, timezone

    live_facts = _facts()
    live_facts["session"]["endedAt"] = datetime.now(timezone.utc).isoformat()
    deck = presentation_from_story(live_facts)
    hero = deck.slides[0]
    assert hero["pill"] == "in-progress"
    status = next(s for s in deck.slides if s["kind"] == "status")
    assert status["pill"] == "in-progress"
    assert "snapshot" in status["headline"].lower()
    assert any("still being written" in w for w in status["watch"])
    assert "not ended" in status["summary"]

    # A quiet transcript still reads completed…
    done = presentation_from_story(_facts())
    assert done.slides[0]["pill"] == "completed"
    done_status = next(s for s in done.slides if s["kind"] == "status")
    assert done_status["pill"] == "completed"
    assert not any("Snapshot" in w for w in done_status["watch"])

    # …and no timestamp at all never invents liveness either.
    no_end = _facts()
    no_end["session"].pop("endedAt", None)
    assert presentation_from_story(no_end).slides[0]["pill"] == "completed"


def test_plan_deck_rejects_in_progress_pill() -> None:
    with pytest.raises(DebriefError, match="proposed"):
        presentation_from_raw(
            _raw(
                mode="plan",
                slides=[
                    {"kind": "hero", "headline": "later", "pill": "in-progress"},
                ],
            )
        )


def test_skeleton_board_profile_is_short() -> None:
    deck = presentation_from_story(_facts(), profile="board")
    kinds = [s["kind"] for s in deck.slides]
    assert set(kinds) <= {"hero", "metrics", "status", "next"}
    assert 3 <= len(deck.slides) <= 6


def test_board_profile_keeps_the_technical_appendix() -> None:
    deck = presentation_from_story(_facts(), profile="board", technical=True)
    kinds = [s["kind"] for s in deck.slides]
    assert kinds[-1] == "evidence"
    assert set(kinds) <= {"hero", "metrics", "status", "next", "evidence"}


def test_skeleton_technical_appends_evidence() -> None:
    plain = presentation_from_story(_facts())
    tech = presentation_from_story(_facts(), technical=True)
    assert not any(s["kind"] == "evidence" for s in plain.slides)
    ev = next(s for s in tech.slides if s["kind"] == "evidence")
    assert "session-1" in json.dumps(ev)
    assert tech.raw["technical"] is True


def test_skeleton_from_story_maps_sections(tmp_path: Path) -> None:
    story_path = tmp_path / "story.json"
    story_path.write_text(
        json.dumps(
            {
                "title": "T",
                "narrative": ["The old flow lost people at step two."],
                "rating": {
                    "score": 8,
                    "status": "shipped",
                    "headline": "Done",
                    "good": ["faster"],
                    "bad": ["no dark mode yet"],
                    "verdict": "Ship it.",
                },
                "next": [{"title": "Announce", "priority": "now"}],
                "sections": [
                    {"id": "m", "kind": "mermaid", "title": "Flow",
                     "diagram": "flowchart LR\n a --> b"}
                ],
            }
        ),
        encoding="utf-8",
    )
    deck = presentation_from_story(_facts(), load_story(story_path))
    kinds = [s["kind"] for s in deck.slides]
    assert "problem" in kinds
    assert "diagram" in kinds
    status = next(s for s in deck.slides if s["kind"] == "status")
    assert status["pill"] == "shipped"
    assert status["good"] == ["faster"]


# --------------------------------------------------------------- validation


def test_minimal_deck_round_trips(tmp_path: Path) -> None:
    deck = presentation_from_raw(_raw())
    path = tmp_path / "presentation.json"
    path.write_text(json.dumps(presentation_to_raw(deck)), encoding="utf-8")
    again = load_presentation(path)
    assert again.title == "Deck"
    assert again.mode == "completed"
    assert again.slides[0]["kind"] == "hero"


def test_unknown_kind_rejected() -> None:
    with pytest.raises(DebriefError, match="kind 'sparkle'"):
        presentation_from_raw(_raw(slides=[{"kind": "sparkle", "title": "x"}]))


def test_hero_required() -> None:
    with pytest.raises(DebriefError, match="hero"):
        presentation_from_raw(_raw(slides=[{"kind": "next", "title": "n", "items": ["a"]}]))


def test_hero_needs_a_title_or_a_headline() -> None:
    ok = presentation_from_raw(
        _raw(slides=[{"kind": "hero", "title": "Only a title"}])
    )
    assert ok.slides[0]["headline"] == ""
    with pytest.raises(DebriefError, match="title or a headline"):
        presentation_from_raw(_raw(slides=[{"kind": "hero"}]))


def test_slide_titles_stay_sane() -> None:
    with pytest.raises(DebriefError, match="under 90"):
        presentation_from_raw(
            _raw(
                slides=[
                    {
                        "kind": "hero",
                        "title": "A title that keeps going and going and going way past "
                        "any reasonable slide heading, stuffed with the whole ask "
                        "because the model got lazy about it",
                        "headline": "h",
                    }
                ]
            )
        )


def test_plan_deck_cannot_wear_completed_pill() -> None:
    raw = _raw(
        mode="plan",
        slides=[{"id": "hero", "kind": "hero", "headline": "later", "pill": "shipped"}],
    )
    with pytest.raises(DebriefError, match="proposed"):
        presentation_from_raw(raw)


def test_completed_deck_cannot_show_targets() -> None:
    raw = _raw(
        slides=[
            {"id": "hero", "kind": "hero", "headline": "h"},
            {
                "id": "m",
                "kind": "metrics",
                "title": "Impact",
                "items": [{"value": "42%", "label": "growth", "source": "a hope", "tone": "target"}],
            },
        ]
    )
    with pytest.raises(DebriefError, match="not a measurement"):
        presentation_from_raw(raw)


def test_metrics_need_a_source() -> None:
    raw = _raw(
        slides=[
            {"id": "hero", "kind": "hero", "headline": "h"},
            {"id": "m", "kind": "metrics", "title": "x",
             "items": [{"value": "1", "label": "thing"}]},
        ]
    )
    with pytest.raises(DebriefError, match="source"):
        presentation_from_raw(raw)


def test_before_after_needs_a_real_capture_or_schematic() -> None:
    raw = _raw(
        slides=[
            {"id": "hero", "kind": "hero", "headline": "h"},
            {"id": "ba", "kind": "before_after", "title": "x",
             "before": {"label": "before"}, "after": {"label": "after"}},
        ]
    )
    with pytest.raises(DebriefError, match="schematic"):
        presentation_from_raw(raw)


def test_evidence_slide_requires_technical_flag() -> None:
    raw = _raw(
        slides=[
            {"id": "hero", "kind": "hero", "headline": "h"},
            {"id": "ev", "kind": "evidence", "title": "appendix",
             "items": [{"label": "session", "value": "s"}]},
        ]
    )
    with pytest.raises(DebriefError, match="developer detail"):
        presentation_from_raw(raw)


def test_duplicate_slide_ids_rejected() -> None:
    raw = _raw(
        slides=[
            {"id": "hero", "kind": "hero", "headline": "h"},
            {"id": "hero", "kind": "next", "title": "n", "items": ["a"]},
        ]
    )
    with pytest.raises(DebriefError, match="duplicate"):
        presentation_from_raw(raw)


def test_load_presentation_bad_json(tmp_path: Path) -> None:
    path = tmp_path / "p.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(DebriefError, match="not valid JSON"):
        load_presentation(path)


# ------------------------------------------------------------ plan skeleton


def test_plan_skeleton_is_proposed_everywhere() -> None:
    deck = plan_skeleton("Add a widget that greets visitors")
    assert deck.mode == "plan"
    assert deck.is_plan
    for slide in deck.slides:
        if slide["kind"] in {"hero", "status"}:
            assert slide.get("pill") == "proposed"
    assert "greets visitors" in deck.slides[0]["headline"]


def test_plan_skeleton_round_trips() -> None:
    deck = plan_skeleton("build a thing")
    again = presentation_from_raw(presentation_to_raw(deck))
    assert isinstance(again, Presentation)
    assert again.mode == "plan"
