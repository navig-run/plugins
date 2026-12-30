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
    _PLUGIN / "navig_distribution",
):
    if _candidate.exists():
        sys.path.insert(0, str(_candidate.parent))


@pytest.fixture(autouse=True)
def _isolated_data_dir(tmp_path, monkeypatch):
    """State isolation via NAVIG_DATA_DIR (never NAVIG_HOME), plus a fresh singleton."""
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "data"))
    import navig_distribution.store as store_mod

    monkeypatch.setattr(store_mod, "_store", None)
    yield


@pytest.fixture(autouse=True)
def _english_cards(monkeypatch):
    """Card labels in English, whatever ``user.language`` this machine has.

    The card framework's Close/Back follow the operator's language; read from the
    real global config, a Russian install drew "Закрыть" where these tests pin "Close".
    """
    from navig.core import i18n

    monkeypatch.setattr(i18n, "current_language", lambda: "en")
