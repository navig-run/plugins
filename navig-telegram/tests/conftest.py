"""Test bootstrap: use THIS tree's core, and never the operator's real data dir."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_TESTS = Path(__file__).resolve().parent
_PLUGIN = _TESTS.parent
_REPO = _PLUGIN.parents[1]

for _candidate in (
    _REPO / "registry" / "sdk" / "python" / "navig_sdk",
    _REPO / "core" / "navig",
    _PLUGIN / "navig_telegram",
):
    if _candidate.exists():
        sys.path.insert(0, str(_candidate.parent))


@pytest.fixture(autouse=True)
def _isolated_data_dir(tmp_path, monkeypatch):
    """State isolation via NAVIG_DATA_DIR (never NAVIG_HOME)."""
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "data"))
    yield
