"""Compose geometry + finishing — the parts that can be tested without a desktop."""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image

from navig_generate.wallpaper.compose import ComposeOptions, compose


def _source(path: Path, size: tuple[int, int] = (1536, 1024)) -> Path:
    """A source with four distinct quadrants, so crops and offsets are observable."""
    im = Image.new("RGB", size, (20, 24, 32))
    half_w, half_h = size[0] // 2, size[1] // 2
    im.paste((200, 40, 40), (0, 0, half_w, half_h))  # top-left red
    im.paste((40, 200, 40), (half_w, 0, size[0], half_h))  # top-right green
    im.paste((40, 40, 200), (0, half_h, half_w, size[1]))  # bottom-left blue
    im.paste((220, 220, 40), (half_w, half_h, size[0], size[1]))  # bottom-right yellow
    im.save(path)
    return path


@pytest.mark.parametrize("mode", ["cover", "blur", "contain", "stretch"])
def test_every_mode_hits_the_exact_target_size(tmp_path: Path, mode: str) -> None:
    src = _source(tmp_path / "src.png")
    out = tmp_path / f"{mode}.png"
    compose(src, out, ComposeOptions(width=2752, height=1152, mode=mode, grade=True))
    with Image.open(out) as im:
        assert im.size == (2752, 1152)


def test_cover_scales_to_cover_not_contain(tmp_path: Path) -> None:
    """A 3:2 source on a 2.389:1 target must be scaled by WIDTH, then cropped."""
    src = _source(tmp_path / "src.png")
    opts = ComposeOptions(width=2752, height=1152, mode="cover", grade=False)
    compose(src, tmp_path / "out.png", opts)
    assert opts.report["scale"] == pytest.approx(2752 / 1536, rel=1e-3)


def test_anchor_top_keeps_the_top_of_the_frame(tmp_path: Path) -> None:
    """After a bottom-heavy crop the top-left quadrant must still be the red one."""
    src = _source(tmp_path / "src.png")
    top = tmp_path / "top.png"
    compose(src, top, ComposeOptions(width=1536, height=600, mode="cover", anchor="top", grade=False))
    with Image.open(top) as im:
        r, g, _ = im.convert("RGB").getpixel((40, 40))
    assert r > g, "anchor=top lost the top edge"


def test_mark_lands_in_the_requested_corner(tmp_path: Path) -> None:
    src = _source(tmp_path / "src.png")
    mark = Image.new("RGBA", (100, 100), (255, 255, 255, 255))
    mark_path = tmp_path / "mark.png"
    mark.save(mark_path)

    plain = tmp_path / "plain.png"
    compose(src, plain, ComposeOptions(width=800, height=400, mode="stretch", grade=False))
    marked = tmp_path / "marked.png"
    compose(
        src,
        marked,
        ComposeOptions(
            width=800, height=400, mode="stretch", grade=False,
            mark=mark_path, mark_corner="br", mark_height=40, mark_opacity=1.0, mark_margin=10,
        ),
    )
    with Image.open(plain) as a, Image.open(marked) as b:
        assert a.convert("RGB").getpixel((10, 10)) == b.convert("RGB").getpixel((10, 10))
        assert a.convert("RGB").getpixel((780, 380)) != b.convert("RGB").getpixel((780, 380))


def test_mark_tint_and_fully_transparent_mark(tmp_path: Path) -> None:
    src = _source(tmp_path / "src.png")
    blank = tmp_path / "blank.png"
    Image.new("RGBA", (50, 50), (0, 0, 0, 0)).save(blank)
    with pytest.raises(ValueError):
        compose(src, tmp_path / "o.png", ComposeOptions(width=200, height=100, mark=blank))


def test_unknown_mode_is_refused(tmp_path: Path) -> None:
    src = _source(tmp_path / "src.png")
    with pytest.raises(ValueError):
        compose(src, tmp_path / "o.png", ComposeOptions(width=200, height=100, mode="squish"))


def test_report_records_what_happened(tmp_path: Path) -> None:
    src = _source(tmp_path / "src.png")
    opts = ComposeOptions(width=1000, height=500, mode="cover", grade=True, sky_falloff=0.4)
    compose(src, tmp_path / "o.png", opts)
    assert opts.report["size"] == [1000, 500]
    assert opts.report["source_size"] == [1536, 1024]
    assert opts.report["sky_falloff"] == 0.4
    assert opts.report["grade"] is True

