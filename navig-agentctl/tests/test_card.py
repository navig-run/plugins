"""The review card renderer — a PNG magazine page, no model call involved."""

from __future__ import annotations

from pathlib import Path

from navig_agentctl import card


def _summary(**overrides):
    values = {
        "verdict": "safe_to_close",
        "headline": "Login button",
        "about": "Fix the login button that does nothing when clicked",
        "bullets": ["Guarded the login button against double clicks", "Added the refresh on the login screen"],
        "verified": "fast gate green",
        "remaining": "",
        "blocker_codes": [],
    }
    values.update(overrides)
    return values


def test_render_card_png_writes_a_real_image(tmp_path: Path):
    out = card.render_card_png(
        _summary(), tmp_path / "card.png", session_id="33b7a71d-0000-0000-0000-000000000000",
        reviewed_at="2026-10-21T00:00:00Z",
    )
    assert out.is_file()
    assert out.stat().st_size > 5_000
    assert out.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    from PIL import Image

    with Image.open(out) as image:
        assert image.width == card.WIDTH
        assert image.height >= 560


def test_render_card_blocked_variant_and_empty_content_still_renders(tmp_path: Path):
    out = card.render_card_png(
        _summary(
            verdict="blocked",
            bullets=[],
            verified="",
            remaining="one path still needs work",
            blocker_codes=["NO_FINAL_REPORT"],
        ),
        tmp_path / "blocked.png",
    )
    assert out.is_file()
    assert out.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
