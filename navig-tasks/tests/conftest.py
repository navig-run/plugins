"""Test bootstrap: this worktree's core, this worktree's plugin, isolated data dirs."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

_TESTS = Path(__file__).resolve().parent
_PLUGIN = _TESTS.parent
_REPO = _PLUGIN.parents[1]

for _candidate in (_REPO / "core", _PLUGIN):
    if _candidate.exists():
        sys.path.insert(0, str(_candidate))


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    """State isolation via NAVIG_DATA_DIR / NAVIG_CONFIG_DIR (never NAVIG_HOME)."""
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(tmp_path / "config"))
    import navig_tasks.store as store_mod

    store_mod.reset_store()
    yield
    store_mod.reset_store()


@pytest.fixture()
def store(tmp_path):
    from navig_tasks.store import TasksStore

    return TasksStore(tmp_path / "tasks.db")


@pytest.fixture()
def bound_store(store, monkeypatch):
    """The card/deck handlers read the process singleton; point it at the fixture."""
    import navig_tasks.store as store_mod

    monkeypatch.setattr(store_mod, "_store", store)
    return store


@pytest.fixture()
def automations() -> dict[str, Any]:
    return {
        "automations": {
            "default_project": "NAVIG",
            "projects": {
                "NAVIG": {"title": "NAVIG"},
                "SCHEMA": {"title": "Schema"},
            },
            "review": {"enabled": True, "time": "08:30", "limit": 12},
            "shell": {"dry_run": True, "allowlist": ["echo hello"]},
            "digest": {"router_alias": "navig/smart"},
            "agent": {"default": "orchestrator"},
        }
    }
