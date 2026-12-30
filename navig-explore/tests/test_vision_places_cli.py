"""`photos places` reports photos located, never its own diagnostics as photos."""
from __future__ import annotations

from typer.testing import CliRunner

from navig_explore.commands.explore import explore_app
from navig_explore.vision import catalog, places as PL


def test_diagnostic_counters_are_not_counted_as_located_photos(tmp_path, monkeypatch):
    """Regression: 530 located + 70 skipped components was reported as 600."""
    root = tmp_path / "lib"
    (root / ".mediaexplorer").mkdir(parents=True)
    catalog.connect(root).close()
    monkeypatch.setattr(PL, "resolve", lambda _r, do_folder=True: {
        "exif": 500, "propagated": 20, "folder": 10,
        "folder_skipped_components": 70, "home_countries": 2})
    res = CliRunner().invoke(explore_app, ["photos", "places", str(root)])
    assert res.exit_code == 0, res.output
    out = " ".join(res.output.split())
    assert "located 530 photos" in out, res.output
    assert "folder_skipped_components: 70" in out, res.output


def test_people_sheet_suggests_only_groups_the_sheet_shows(tmp_path, monkeypatch):
    """Regression: suggestions used top=60/min_photos=10 while the sheet showed 40/5."""
    from navig_explore.vision import people as P

    root = tmp_path / "lib"
    (root / ".mediaexplorer").mkdir(parents=True)
    seen: dict = {}
    monkeypatch.setattr(P, "contact_sheet", lambda *_a, **kw: (
        seen.update(sheet=kw) or {"groups": 1, "faces": 1, "out": "x.jpg"}))
    monkeypatch.setattr(P, "merge_candidates", lambda _r, **kw: (
        seen.update(merge=kw) or []))
    monkeypatch.setattr(P, "degenerate_groups", lambda _r: [])
    res = CliRunner().invoke(explore_app, ["photos", "people", "sheet", str(root),
                                           "--limit", "7", "--min-photos", "3"])
    assert res.exit_code == 0, res.output
    assert seen["merge"] == {"top": 7, "min_photos": 3}
    assert (seen["sheet"]["limit"], seen["sheet"]["min_photos"]) == (7, 3)


def test_photos_events_prints_one_summary_not_two(tmp_path, monkeypatch):
    """Regression: detect()'s own `[events]` lines duplicated the command's summary."""
    from navig_explore.vision import events as EV

    root = tmp_path / "lib"
    (root / ".mediaexplorer").mkdir(parents=True)
    catalog.connect(root).close()

    def fake_detect(_root, *, quiet=False, **_kw):
        if not quiet:
            print("[events] 1 curated + 0 detected = 1 occasions")
        return {"photos": 5, "curated_events": 1, "detected_events": 0, "too_small": 0,
                "undated": 0, "considered": 5, "unprefixed": 0, "unviewable_events": 2}
    monkeypatch.setattr(EV, "detect", fake_detect)
    res = CliRunner().invoke(explore_app, ["photos", "events", str(root)])
    assert res.exit_code == 0, res.output
    assert "[events]" not in res.output
    out = " ".join(res.output.split())
    assert "5 files placed" in out, res.output
    assert "2 curated occasions have no readable file" in out, res.output
