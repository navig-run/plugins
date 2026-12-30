"""Cutting picture to narration.

`plan_shots` is where a reel is either in sync or not, and it is pure, so it is tested
without ffmpeg or a browser. The property that matters is in
:func:`test_shots_always_add_up_to_the_narration`: whatever the author wrote, the shots
must total exactly the time the line took to speak. Anything else leaves the picture
cutting mid-sentence, which is the one artefact a viewer notices immediately.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest

from navig_pipeline.reel import (
    MIN_SHOT_S,
    ReelError,
    PlannedShot,
    plan_shots,
    scenario_for,
)


@dataclass(frozen=True)
class FakeShot:
    """Stands in for navig_audio.podcast.scenario.Shot — same duck type, no dependency."""

    url: str | None = "http://h/"
    image: str | None = None
    secs: float | None = None
    motion: str = "none"


# ── the invariant ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("written", [[1.0, 1.0], [3.4, 4.0, 3.0], [10.0], [0.1, 9.9]])
@pytest.mark.parametrize("spoken", [2.5, 7.0, 31.25])
def test_shots_always_add_up_to_the_narration(written: list[float], spoken: float) -> None:
    shots = [FakeShot(secs=s) for s in written]
    planned, _ = plan_shots(shots, spoken)
    assert sum(p.seconds for p in planned) == pytest.approx(spoken, abs=1e-6)


def test_relative_pacing_is_preserved_when_scaling() -> None:
    # Written 1:2:1 over 8s of speech must come out 2:4:2, not 3.4:4:3.
    planned, _ = plan_shots([FakeShot(secs=1), FakeShot(secs=2), FakeShot(secs=1)], 8.0)
    assert [round(p.seconds, 3) for p in planned] == [2.0, 4.0, 2.0]


def test_shots_with_no_secs_split_the_track_evenly() -> None:
    planned, _ = plan_shots([FakeShot(), FakeShot(), FakeShot()], 9.0)
    assert [round(p.seconds, 3) for p in planned] == [3.0, 3.0, 3.0]


def test_a_mix_of_written_and_unwritten_still_fits() -> None:
    planned, _ = plan_shots([FakeShot(secs=4), FakeShot(), FakeShot(secs=2)], 10.0)
    assert sum(p.seconds for p in planned) == pytest.approx(10.0, abs=1e-6)
    # The written 4 is still twice the written 2.
    assert planned[0].seconds == pytest.approx(planned[2].seconds * 2, rel=1e-3)


def test_a_very_short_track_does_not_produce_unreadable_flashes() -> None:
    # Six shots over 0.9s would be 0.15s each; the floor lifts them, and the total is
    # renormalised so sync still holds.
    planned, _ = plan_shots([FakeShot() for _ in range(6)], 0.9)
    assert sum(p.seconds for p in planned) == pytest.approx(0.9, abs=1e-6)
    assert len(planned) == 6


def test_the_floor_applies_when_there_is_room_for_it() -> None:
    planned, _ = plan_shots([FakeShot(secs=100), FakeShot(secs=0.01)], 20.0)
    assert min(p.seconds for p in planned) >= MIN_SHOT_S - 1e-6


# ── telling the author when their pacing was overridden ───────────────────────


def test_a_large_override_is_reported() -> None:
    # 4s written, 12s spoken — the author should hear about it rather than wonder.
    _, note = plan_shots([FakeShot(secs=2), FakeShot(secs=2)], 12.0, track="03")
    assert note and "03" in note and "stretched" in note


def test_a_faithful_pacing_is_not_nagged_about() -> None:
    _, note = plan_shots([FakeShot(secs=2), FakeShot(secs=2)], 4.1)
    assert note is None


def test_no_note_when_the_author_wrote_no_durations() -> None:
    # Nothing was overridden, so there is nothing to report.
    _, note = plan_shots([FakeShot(), FakeShot()], 30.0)
    assert note is None


# ── refusals ──────────────────────────────────────────────────────────────────


def test_a_track_with_no_shots_is_refused() -> None:
    with pytest.raises(ReelError, match="no \\[shot"):
        plan_shots([], 5.0, track="02")


def test_a_track_with_no_narration_is_refused() -> None:
    with pytest.raises(ReelError, match="no narration"):
        plan_shots([FakeShot()], 0.0)


# ── sibling scenario resolution ───────────────────────────────────────────────


def test_a_language_infix_is_swapped_not_appended() -> None:
    assert scenario_for(Path("ep000.fr.md"), "en") == Path("ep000.en.md")


def test_a_bare_name_gains_the_language() -> None:
    assert scenario_for(Path("grid.md"), "fr") == Path("grid.fr.md")


def test_a_dotted_name_that_is_not_a_language_is_left_alone() -> None:
    # "ep000.draft.md" — "draft" is not a language tag, so it must not be replaced.
    assert scenario_for(Path("ep000.draft.md"), "en") == Path("ep000.draft.en.md")


def test_the_directory_is_preserved() -> None:
    assert scenario_for(Path("a/b/grid.fr.md"), "en").parent == Path("a/b")


def test_a_planned_shot_serialises() -> None:
    assert PlannedShot(0, 1.23456, url="http://h/").to_dict()["seconds"] == 1.235


# -- the capability gate asks for a browser only when a shot films one ----------------

_REEL_FRONT = """---
episode: 1
title: "Reel"
lang: en
default_speaker: NOBI
---

## 01 — Intro

{shot}
NOBI: Hello there.
"""


def _reel_without_a_browser(tmp_path, monkeypatch, shot, extra_args=()):
    import navig_pipeline.reel as reel_mod
    from navig_media_core.media import video_edit
    from typer.testing import CliRunner

    from navig_pipeline.commands.pipeline import pipeline_app

    scenario = tmp_path / "reel.en.md"
    scenario.write_text(_REEL_FRONT.format(shot=shot), encoding="utf-8")
    (tmp_path / "hero.png").write_bytes(b"png")

    real_installed = reel_mod._installed
    monkeypatch.setattr(
        reel_mod, "_installed",
        lambda m: False if m.startswith("navig_browser") else real_installed(m),
    )
    monkeypatch.setattr(video_edit, "ffmpeg_available", lambda: True)
    built = []

    async def fake_build_lang(path, out_dir, *, lang, **_kw):
        built.append(lang)
        return reel_mod.ReelResult(lang=lang, path=out_dir / "r.mp4", duration_s=2.0, shots=1)

    monkeypatch.setattr(reel_mod, "build_lang", fake_build_lang)
    res = CliRunner().invoke(pipeline_app, ["reel", str(scenario), "--json", *extra_args])
    return res, built


def test_a_reel_of_stills_builds_without_a_browser(tmp_path, monkeypatch):
    res, built = _reel_without_a_browser(tmp_path, monkeypatch, '[shot: image="hero.png" secs=2]')
    assert res.exit_code == 0, res.output
    assert built == ["en"]


def test_a_reel_that_films_a_url_still_needs_a_browser(tmp_path, monkeypatch):
    res, built = _reel_without_a_browser(tmp_path, monkeypatch, '[shot: url="http://h/" secs=2]')
    assert res.exit_code == 2, res.output
    assert "capture" in res.output
    assert built == []


def test_a_missing_later_language_stops_before_the_first_is_built(tmp_path, monkeypatch):
    # en exists, fr does not: nothing may be narrated (paid) before the usage error.
    res, built = _reel_without_a_browser(
        tmp_path, monkeypatch, '[shot: image="hero.png" secs=2]', ("--lang", "en,fr"),
    )
    assert res.exit_code == 2, res.output
    assert "no scenario for 'fr'" in res.output
    assert built == []


# -- the look sees every cut, not only the seams between tracks ----------------------

_TWO_TRACKS = """---
episode: 1
title: "Reel"
lang: en
default_speaker: NOBI
---

## 01 — Intro

[shot: image="a.png" secs=1]
[shot: image="b.png" secs=1]
[shot: image="c.png" secs=1]
NOBI: Hello there.

## 02 — Outro

[shot: image="d.png" secs=2]
NOBI: Bye.
"""


def test_the_look_is_given_the_cuts_inside_a_track(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    import navig_pipeline.looks as looks_mod
    import navig_pipeline.reel as reel_mod
    from navig_audio.podcast import render as podcast_render
    from navig_media_core.media import video_edit

    scenario = tmp_path / "reel.en.md"
    scenario.write_text(_TWO_TRACKS, encoding="utf-8")

    async def fake_render(episode, out_dir, progress=None):
        return SimpleNamespace(
            tracks=[SimpleNamespace(duration_s=3.0), SimpleNamespace(duration_s=2.0)],
            credits_spent=0, master_subtitles=None, master=None,
        )

    async def fake_capture(shot, dst, **_kw):
        return dst

    seen = {}

    class FakeLook:
        name = "fake"

        def picture_filter(self, **kw):
            seen.update(kw)
            return ""

    monkeypatch.setattr(podcast_render, "render_episode", fake_render)
    monkeypatch.setattr(podcast_render, "TRACK_GAP_S", 0.5, raising=False)
    monkeypatch.setattr(reel_mod, "_capture", fake_capture)
    monkeypatch.setattr(video_edit, "join", lambda clips, dst, **_k: dst)
    monkeypatch.setattr(video_edit, "mix", lambda silent, final, **_k: SimpleNamespace(
        path=final, duration_s=5.5))
    monkeypatch.setattr(looks_mod, "resolve", lambda *_a: FakeLook())

    asyncio.run(reel_mod.build_lang(scenario, tmp_path / "out", lang="en", port=0))
    # Track 1 (3.0s spoken + 0.5s gap) splits evenly into thirds; the seam lands at 3.5s.
    assert seen["cuts"] == pytest.approx([3.5 / 3, 3.5 * 2 / 3, 3.5])
