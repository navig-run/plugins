"""The OS seam. On Windows these touch the real registry; elsewhere they must refuse."""

from __future__ import annotations

import sys

import pytest

from navig_generate.wallpaper import winapi

WINDOWS = sys.platform == "win32"


def test_styles_cover_every_windows_fit_mode() -> None:
    for name in ("center", "tile", "stretch", "fit", "fill", "span"):
        style, tile = winapi.STYLES[name]
        assert style.isdigit() and tile in ("0", "1")


def test_set_wallpaper_refuses_a_missing_file(tmp_path) -> None:
    if not WINDOWS:
        pytest.skip("registry/SPI path is Windows-only")
    with pytest.raises(FileNotFoundError):
        winapi.set_wallpaper(tmp_path / "nope.png")


@pytest.mark.skipif(WINDOWS, reason="the unsupported-platform path only runs off Windows")
def test_non_windows_operations_raise_instead_of_silently_doing_nothing() -> None:
    with pytest.raises(winapi.UnsupportedPlatform):
        winapi.monitors()
    with pytest.raises(winapi.UnsupportedPlatform):
        winapi.set_wallpaper("x.png")


@pytest.mark.skipif(not WINDOWS, reason="needs a Windows session")
def test_monitors_report_real_geometry() -> None:
    monitors = winapi.monitors()
    assert monitors
    assert any(m.primary for m in monitors)
    for m in monitors:
        assert m.width > 0 and m.height > 0
        assert m.aspect > 0


@pytest.mark.skipif(not WINDOWS, reason="needs a Windows session")
def test_pick_monitor_defaults_to_primary() -> None:
    assert winapi.pick_monitor(None).primary
    with pytest.raises(ValueError):
        winapi.pick_monitor("99")
    with pytest.raises(ValueError):
        winapi.pick_monitor("not-a-number")

