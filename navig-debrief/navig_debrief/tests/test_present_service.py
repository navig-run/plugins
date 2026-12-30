"""The presentation build path: artifacts, manifests, exports, media staging."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from navig_debrief import service
from navig_debrief.facts import DebriefError, build_facts, find_session
from navig_debrief.presentation import load_presentation, plan_skeleton, presentation_from_raw
from navig_debrief.story import load_story

from navig_debrief.tests.conftest import write_session


def _build_deck_inputs(dsh_root: Path, session_records: list, tmp_path: Path) -> Path:
    transcript = write_session(dsh_root, session_records)
    story = tmp_path / "story.json"
    story.write_text(
        json.dumps(
            {
                "title": "Test session",
                "narrative": ["The services list was unreadable."],
                "rating": {
                    "score": 8,
                    "status": "shipped",
                    "headline": "Done",
                    "good": ["cleaner list"],
                    "bad": [],
                    "verdict": "Ship it.",
                },
                "next": [{"title": "Tell the team", "priority": "now"}],
            }
        ),
        encoding="utf-8",
    )
    assert transcript.is_file()
    return story


def test_build_presentation_writes_artifacts(
    dsh_root: Path, session_records: list, tmp_path: Path
) -> None:
    story = _build_deck_inputs(dsh_root, session_records, tmp_path)
    out = tmp_path / "deck"
    manifest = service.build_presentation(
        out=out, story=story, capture=False, exports=None
    )
    html = Path(str(manifest["presentation"]))
    assert html.is_file() and html.name == "presentation.html"
    assert (out / "presentation.json").is_file()
    assert len(manifest["presentationSlides"]) >= 3
    assert manifest["presentationMode"] == "completed"
    assert manifest["session"]["title"] == "Test session"
    assert manifest["stats"]["toolCalls"] == 3
    # The spec round-trips.
    deck = load_presentation(out / "presentation.json")
    assert deck.title == "Test session"
    assert any(s["kind"] == "status" for s in deck.slides)


def test_build_presentation_keeps_an_existing_report_manifest(
    dsh_root: Path, session_records: list, tmp_path: Path
) -> None:
    write_session(dsh_root, session_records)
    out = tmp_path / "deck"
    out.mkdir()
    (out / "manifest.json").write_text(
        json.dumps({"report": "C:/old/index.html", "sections": ["timeline"]}),
        encoding="utf-8",
    )
    manifest = service.build_presentation(out=out, capture=False)
    assert manifest["report"] == "C:/old/index.html"
    assert manifest["sections"] == ["timeline"]
    assert manifest["presentation"]


def test_build_presentation_rejects_a_plan_deck(
    dsh_root: Path, session_records: list, tmp_path: Path
) -> None:
    write_session(dsh_root, session_records)
    spec = tmp_path / "plan.json"
    plan = plan_skeleton("add a widget")
    from navig_debrief.presentation import presentation_to_raw

    spec.write_text(json.dumps(presentation_to_raw(plan)), encoding="utf-8")
    with pytest.raises(DebriefError, match="proposal"):
        service.build_presentation(out=tmp_path / "o", presentation=spec, capture=False)


def test_build_plan_separate_and_proposed(tmp_path: Path) -> None:
    deck = plan_skeleton("A widget that greets visitors")
    manifest = service.build_plan(deck, out=tmp_path / "plan-a")
    assert manifest["presentationMode"] == "plan"
    assert manifest["session"]["title"].startswith("A widget")
    html = Path(str(manifest["presentation"]))
    assert html.is_file()
    assert 'class="plan-band"' in html.read_text(encoding="utf-8")
    # Separate folder from session decks, stable for the same title.
    assert service.plan_out_dir("A widget that greets visitors").name.startswith("plan-")


def test_build_plan_refuses_completed_decks(tmp_path: Path) -> None:
    deck = presentation_from_raw({"title": "T", "slides": [{"kind": "hero", "headline": "h"}]})
    with pytest.raises(DebriefError, match="proposals"):
        service.build_plan(deck, out=tmp_path / "x")


def test_export_pptx_is_an_honest_failure(
    dsh_root: Path, session_records: list, tmp_path: Path
) -> None:
    write_session(dsh_root, session_records)
    with pytest.raises(DebriefError, match="PPTX export has no pathway"):
        service.build_presentation(
            out=tmp_path / "o", capture=False, exports=["pptx"]
        )


def test_export_unknown_format_rejected(
    dsh_root: Path, session_records: list, tmp_path: Path
) -> None:
    write_session(dsh_root, session_records)
    with pytest.raises(DebriefError, match="unknown export format"):
        service.build_presentation(out=tmp_path / "o", capture=False, exports=["doc"])


def test_export_pdf_without_browser_is_a_clear_error(
    dsh_root: Path, session_records: list, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_session(dsh_root, session_records)
    monkeypatch.setattr("navig_debrief.shots.find_browser", lambda: None)
    with pytest.raises(DebriefError, match="no Edge/Chrome"):
        service.build_presentation(out=tmp_path / "o", capture=False, exports=["pdf"])


def test_stage_media_copies_local_captures_and_skips_remote_when_off(
    dsh_root: Path, session_records: list, tmp_path: Path
) -> None:
    write_session(dsh_root, session_records)
    # Relative media srcs resolve next to presentation.json — put it there.
    (tmp_path / "app.png").write_bytes(b"\x89PNG\r\n\x1a\n not-really")
    spec = tmp_path / "p.json"
    spec.write_text(
        json.dumps(
            {
                "title": "T",
                "slides": [
                    {"kind": "hero", "headline": "h"},
                    {
                        "kind": "showcase",
                        "title": "look",
                        "media": {"src": "app.png", "label": "app"},
                    },
                    {
                        "kind": "before_after",
                        "title": "change",
                        "before": {"label": "before", "src": "https://example.test/old"},
                        "after": {"label": "after", "schematic": "new screen"},
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    out = tmp_path / "deck"
    manifest = service.build_presentation(
        out=out, presentation=spec, capture=False
    )
    assert manifest  # built
    saved = load_presentation(out / "presentation.json")
    showcase = next(s for s in saved.slides if s["kind"] == "showcase")
    assert showcase["media"]["src"].startswith("shots/")
    assert (out / showcase["media"]["src"]).is_file()
    ba = next(s for s in saved.slides if s["kind"] == "before_after")
    # capture=False keeps the remote source; the renderer will show it as given.
    assert ba["before"]["src"].startswith("https://")
    assert ba["after"].get("schematic") == "new screen"


def test_technical_appendix_in_manifest_and_spec(
    dsh_root: Path, session_records: list, tmp_path: Path
) -> None:
    write_session(dsh_root, session_records)
    out = tmp_path / "deck"
    manifest = service.build_presentation(out=out, technical=True, capture=False)
    deck = load_presentation(out / "presentation.json")
    assert any(s["kind"] == "evidence" for s in deck.slides)
    ev = next(s for s in deck.slides if s["kind"] == "evidence")
    assert "session-test-0001" in json.dumps(ev)
    assert manifest["presentationSlides"][-1] == "evidence"


def test_session_resolution_still_shared_with_report(
    dsh_root: Path, session_records: list, tmp_path: Path
) -> None:
    """Presentation and report read the same transcript through one resolver."""
    write_session(dsh_root, session_records)
    ref = find_session("last")
    facts = build_facts(ref.path)
    story = load_story(None)
    from navig_debrief.presentation import presentation_from_story

    deck = presentation_from_story(facts, story)
    assert deck.slides[0]["kind"] == "hero"
    assert deck.slides[0]["title"] == "Test session"


def _local_media_spec(tmp_path: Path) -> Path:
    (tmp_path / "app.png").write_bytes(b"\x89PNG one")
    spec = tmp_path / "p.json"
    spec.write_text(
        json.dumps(
            {
                "title": "T",
                "slides": [
                    {"kind": "hero", "headline": "h"},
                    {"kind": "showcase", "title": "look",
                     "media": {"src": "app.png", "label": "app"}},
                ],
            }
        ),
        encoding="utf-8",
    )
    return spec


def test_report_shot_cleanup_keeps_the_decks_staged_media(
    dsh_root: Path, session_records: list, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`build --shots` into the deck's folder deletes stale section shots, not deck media."""
    write_session(dsh_root, session_records)
    out = tmp_path / "deck"
    service.build_presentation(out=out, presentation=_local_media_spec(tmp_path), capture=False)
    saved = load_presentation(out / "presentation.json")
    staged = out / next(s for s in saved.slides if s["kind"] == "showcase")["media"]["src"]
    assert staged.is_file()
    remote = out / "shots" / "capture-0123456789ab.png"
    remote.write_bytes(b"remote")
    stale = out / "shots" / "commands.png"
    stale.write_bytes(b"old section")

    def fake_capture(report, shots_dir, **_kw):
        (shots_dir / "report.png").write_bytes(b"r")
        return [{"id": "report", "path": str(shots_dir / "report.png")}]

    monkeypatch.setattr(service, "capture", fake_capture)
    service.build_report(out=out, shots=True)

    assert staged.is_file()
    assert remote.is_file()
    assert not stale.exists()


def _remote_media_spec(tmp_path: Path, url: str) -> Path:
    spec = tmp_path / "remote.json"
    spec.write_text(
        json.dumps(
            {
                "title": "T",
                "slides": [
                    {"kind": "hero", "headline": "h"},
                    {"kind": "showcase", "title": "one", "media": {"src": url, "label": "a"}},
                    {"kind": "showcase", "title": "two", "media": {"src": url, "label": "b"}},
                ],
            }
        ),
        encoding="utf-8",
    )
    return spec


def _fake_remote_capture(monkeypatch: pytest.MonkeyPatch) -> list:
    calls: list = []

    def fake_capture_url(url, png, **_kw):
        calls.append(url)
        png.write_bytes(b"\x89PNG captured")
        return png

    monkeypatch.setattr(service, "find_browser", lambda: "browser.exe")
    monkeypatch.setattr(service, "capture_url", fake_capture_url)
    return calls


def test_a_remote_url_used_twice_is_captured_once_and_rewritten_everywhere(
    dsh_root: Path, session_records: list, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_session(dsh_root, session_records)
    calls = _fake_remote_capture(monkeypatch)
    url = "https://example.test/app"
    out = tmp_path / "deck"
    service.build_presentation(out=out, presentation=_remote_media_spec(tmp_path, url))

    assert calls == [url]
    saved = load_presentation(out / "presentation.json")
    srcs = [s["media"]["src"] for s in saved.slides if s["kind"] == "showcase"]
    assert len(srcs) == 2 and srcs[0] == srcs[1]
    assert srcs[0].startswith("shots/capture-")


def test_a_changed_local_capture_of_the_same_size_is_restaged(
    dsh_root: Path, session_records: list, tmp_path: Path
) -> None:
    write_session(dsh_root, session_records)
    spec = _local_media_spec(tmp_path)
    out = tmp_path / "deck"
    service.build_presentation(out=out, presentation=spec, capture=False)
    saved = load_presentation(out / "presentation.json")
    staged = out / next(s for s in saved.slides if s["kind"] == "showcase")["media"]["src"]
    assert staged.read_bytes() == b"\x89PNG one"

    (tmp_path / "app.png").write_bytes(b"\x89PNG two")   # same length, new bytes
    service.build_presentation(out=out, presentation=spec, capture=False)
    assert staged.read_bytes() == b"\x89PNG two"


def test_presentation_captures_are_saved_in_the_manifest(
    dsh_root: Path, session_records: list, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_session(dsh_root, session_records)
    _fake_remote_capture(monkeypatch)
    out = tmp_path / "deck"
    manifest = service.build_presentation(
        out=out, presentation=_remote_media_spec(tmp_path, "https://example.test/app"))

    saved = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert saved["presentationCaptures"] == manifest["presentationCaptures"]
    assert len(saved["presentationCaptures"]) == 1
