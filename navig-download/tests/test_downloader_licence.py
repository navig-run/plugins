"""The vendored engine is MIT: its notice must stay beside it, in the wheel, and in the metadata."""

from __future__ import annotations

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_the_vendored_engine_ships_its_mit_notice():
    notice = (ROOT / "navig_download" / "downloader" / "LICENSE").read_text(encoding="utf-8")
    assert "MIT License" in notice and "xsrazy" in notice and "permission notice shall be included" in notice

    meta = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert meta["project"]["license"] == "Apache-2.0 AND MIT"
    assert "navig_download/downloader/LICENSE" in meta["project"]["license-files"]
    assert "downloader/LICENSE" in meta["tool"]["setuptools"]["package-data"]["navig_download"]
