"""The CLI contract: a command that prints a failure must exit non-zero (plugin-spec)."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
from PIL import Image
from typer.testing import CliRunner

from navig_generate.wallpaper.commands import wallpaper_app

WINDOWS = sys.platform == "win32"
runner = CliRunner()


@pytest.fixture(autouse=True)
def isolated_library(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "navigdata"))
    return tmp_path


def _png(path: Path, size: tuple[int, int] = (1200, 800)) -> Path:
    Image.new("RGB", size, (30, 40, 50)).save(path)
    return path


def test_no_subcommand_prints_status_and_exits_zero() -> None:
    result = runner.invoke(wallpaper_app, [])
    assert result.exit_code == 0
    assert "display" in result.stdout or "library" in result.stdout


def test_status_json_is_machine_readable() -> None:
    result = runner.invoke(wallpaper_app, ["status", "--json"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert set(payload) >= {"platform", "style", "monitors", "library", "generate"}


def test_bad_style_exits_two() -> None:
    result = runner.invoke(wallpaper_app, ["style", "squish"])
    assert result.exit_code == 2


def test_set_with_a_missing_file_exits_two() -> None:
    result = runner.invoke(wallpaper_app, ["set", "/definitely/not/here.png"])
    assert result.exit_code == 2


def test_make_composes_without_touching_the_desktop(tmp_path: Path) -> None:
    src = _png(tmp_path / "art.png")
    out = tmp_path / "wall.png"
    result = runner.invoke(
        wallpaper_app,
        ["make", str(src), "--width", "800", "--height", "400", "-o", str(out), "--json"],
    )
    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout)
    with Image.open(payload["out"]) as im:
        assert im.size == (800, 400)


def test_make_with_bad_mode_exits_two(tmp_path: Path) -> None:
    src = _png(tmp_path / "art.png")
    result = runner.invoke(wallpaper_app, ["make", str(src), "--mode", "squish"])
    assert result.exit_code == 2


def test_list_on_an_empty_library_is_not_a_failure() -> None:
    result = runner.invoke(wallpaper_app, ["list"])
    assert result.exit_code == 0


def test_screens_refuses_off_windows() -> None:
    if WINDOWS:
        result = runner.invoke(wallpaper_app, ["screens", "--json"])
        assert result.exit_code == 0
        assert isinstance(json.loads(result.stdout), list)
    else:
        result = runner.invoke(wallpaper_app, ["screens"])
        assert result.exit_code == 2


def test_set_when_windows_applies_the_composed_file(tmp_path: Path) -> None:
    """End-to-end on a real desktop: compose then apply, and the registry agrees."""
    if not WINDOWS:
        pytest.skip("needs a Windows session")
    if os.environ.get("CI") or os.environ.get("GITHUB_ACTIONS"):
        # A runner's service session has no interactive desktop: Windows refuses
        # SystemParametersInfoW there, which says nothing about the code.
        pytest.skip("needs the operator's interactive desktop, not a CI session")
    from navig_generate.wallpaper import winapi

    before = winapi.current_wallpaper()
    src = _png(tmp_path / "art.png")
    result = runner.invoke(wallpaper_app, ["set", str(src), "--json"])
    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout)
    assert Path(payload["wallpaper"]).is_file()
    assert winapi.current_wallpaper() == payload["applied"]
    # Put whatever the operator had back — a test must not leave their desktop changed.
    if before and Path(before).is_file():
        winapi.set_wallpaper(Path(before))


