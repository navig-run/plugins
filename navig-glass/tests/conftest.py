"""Throwaway locations for every test — never the operator's live config.

Same isolation contract as navig-agentctl: config, store and logs all go to a
temp root so no test can read or mutate ~/.navig (the class of bug that once
drained a live spool into a fixture).
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _isolate_navig_locations(monkeypatch, tmp_path_factory):
    root = tmp_path_factory.mktemp("navig-glass-isolated")
    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(root / "config"))
    monkeypatch.setenv("NAVIG_STORE_DIR", str(root / "store"))
    monkeypatch.setenv("NAVIG_LOG_DIR", str(root / "logs"))
    monkeypatch.delenv("NAVIG_GLASS_EXE", raising=False)
    yield root
