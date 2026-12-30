"""Deck-route helpers: the listing and path guard must be testable without a gateway."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from navig_debrief import deck_routes


def _seed(root: Path, deb_id: str, title: str = "Test debrief") -> Path:
    folder = root / deb_id
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "index.html").write_text("<html></html>", encoding="utf-8")
    (folder / "manifest.json").write_text(
        json.dumps(
            {
                "session": {"id": "session-1", "title": title, "cwd": "C:\\Work", "durationMs": 1000},
                "stats": {"turns": 1},
                "sections": ["timeline"],
                "generatedAt": "2026-10-17T20:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )
    return folder


def test_listing_is_newest_first_and_skips_broken(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NAVIG_DEBRIEF_DIR", str(tmp_path))
    _seed(tmp_path, "session-a", "A")
    _seed(tmp_path, "session-b", "B")
    # Newest first is mtime order; pin it so the assertion cannot depend on filesystem timing.
    os.utime(tmp_path / "session-a", (1_700_000_000, 1_700_000_000))
    os.utime(tmp_path / "session-b", (1_700_000_100, 1_700_000_100))
    (tmp_path / "half-written").mkdir()
    (tmp_path / "half-written" / "manifest.json").write_text("{not json", encoding="utf-8")

    rows = deck_routes._entries()
    assert [r["id"] for r in rows] == ["session-b", "session-a"]
    assert rows[0]["title"] == "B"
    assert rows[0]["report"].endswith("index.html")
    assert rows[0]["sections"] == ["timeline"]


def test_missing_root_is_an_empty_list(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NAVIG_DEBRIEF_DIR", str(tmp_path / "nope"))
    assert deck_routes._entries() == []


def test_safe_dir_rejects_traversal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NAVIG_DEBRIEF_DIR", str(tmp_path))
    _seed(tmp_path, "ok")
    assert deck_routes._safe_dir("ok") == (tmp_path / "ok").resolve()
    with pytest.raises(ValueError):
        deck_routes._safe_dir("../etc")
    with pytest.raises(ValueError):
        deck_routes._safe_dir("bad id")
    with pytest.raises(FileNotFoundError):
        deck_routes._safe_dir("missing")


def test_read_report_returns_html(tmp_path: Path) -> None:
    folder = _seed(tmp_path, "session-a")
    html = deck_routes._read_report(folder)
    assert html == "<html></html>"


def test_read_report_guards_missing_and_oversized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _seed(tmp_path, "session-a")
    (folder / "index.html").unlink()
    with pytest.raises(FileNotFoundError):
        deck_routes._read_report(folder)

    _seed(tmp_path, "session-b")
    monkeypatch.setattr(deck_routes, "MAX_REPORT_BYTES", 10)
    with pytest.raises(ValueError, match="too large"):
        deck_routes._read_report(tmp_path / "session-b")


def test_presentation_only_folder_lists_with_null_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bare `navig debrief` writes no report — the listing must not fake one."""
    monkeypatch.setenv("NAVIG_DEBRIEF_DIR", str(tmp_path))
    folder = tmp_path / "plan-widget"
    folder.mkdir()
    (folder / "presentation.html").write_text("<html>deck</html>", encoding="utf-8")
    (folder / "manifest.json").write_text(
        json.dumps(
            {
                "session": {"id": "plan-widget", "title": "Widget"},
                "presentationMode": "plan",
                "generatedAt": "2026-10-20T00:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )
    rows = deck_routes._entries()
    row = next(r for r in rows if r["id"] == "plan-widget")
    assert row["report"] is None
    assert row["presentation"].endswith("presentation.html")
    assert row["presentationMode"] == "plan"


def test_read_presentation_guards_missing_and_oversized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _seed(tmp_path, "session-a")
    (folder / "presentation.html").write_text("<html>deck</html>", encoding="utf-8")
    assert deck_routes._read_presentation(folder) == "<html>deck</html>"

    (folder / "presentation.html").unlink()
    with pytest.raises(FileNotFoundError):
        deck_routes._read_presentation(folder)

    (folder / "presentation.html").write_text("<html>deck</html>", encoding="utf-8")
    monkeypatch.setattr(deck_routes, "MAX_REPORT_BYTES", 4)
    with pytest.raises(ValueError, match="too large"):
        deck_routes._read_presentation(folder)
