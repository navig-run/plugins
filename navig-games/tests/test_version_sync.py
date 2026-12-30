"""``navig_games.__version__`` (what ``games status`` and the deck report) matches the package."""

from __future__ import annotations

import re
from pathlib import Path

import navig_games


def test_runtime_version_matches_pyproject():
    text = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    declared = re.search(r'^version\s*=\s*"([^"]+)"', text, re.MULTILINE)
    assert declared, "pyproject.toml declares no version"
    assert navig_games.__version__ == declared.group(1)
