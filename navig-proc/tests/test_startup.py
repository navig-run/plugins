"""Startup inventory tests (Windows-only data, always safe to import)."""
from __future__ import annotations

import os

from navig_proc.startup import StartupEntry, collect, entry_target


def test_entry_target_quoted() -> None:
    entry = StartupEntry("registry", "x", '"C:\\Program Files\\App\\app.exe" --min', "loc")
    assert entry_target(entry).endswith("app.exe")


def test_entry_target_unquoted() -> None:
    entry = StartupEntry("registry", "x", "C:\\Windows\\notepad.exe", "loc")
    assert entry_target(entry) == "C:\\Windows\\notepad.exe"


def test_collect_returns_well_formed_entries() -> None:
    entries = collect(include_tasks=False)
    assert isinstance(entries, list)
    for entry in entries:
        assert entry.source in {"registry", "startup-folder", "service", "task"}
        assert entry.name


def test_entry_targets_are_stat_safe() -> None:
    """A protected service path must never raise out of the inventory (WinError 5)."""
    targets = [entry_target(entry) for entry in collect(include_tasks=False)]
    targets = [target for target in targets if target]
    assert targets, "expected at least one startup target"
    safe = [os.path.isfile(target) for target in targets]  # must not raise
    assert len(safe) == len(targets)
