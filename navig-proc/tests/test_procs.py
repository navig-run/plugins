"""Process/connection inventory and diff tests."""
from __future__ import annotations

import os
import sys

from navig_proc import procs
from navig_proc.signatures import verify


def test_process_rows_contains_self() -> None:
    rows = procs.process_rows(sample=0)
    assert os.getpid() in {row.pid for row in rows}


def test_fmt_bytes() -> None:
    assert procs.fmt_bytes(0).endswith("B")
    assert procs.fmt_bytes(1024) == "1.0 KB"
    assert procs.fmt_bytes(1024**2) == "1.0 MB"


def test_sort_and_tree() -> None:
    rows = [
        procs.ProcRow(1, 0, "root", "", "", 0.0, 0, 0, ""),
        procs.ProcRow(2, 1, "childB", "", "", 5.0, 10, 1, ""),
        procs.ProcRow(3, 1, "childA", "", "", 1.0, 20, 1, ""),
    ]
    assert [row.name for row in procs.sort_rows(rows, "cpu")] == ["childB", "childA", "root"]
    pairs = procs.tree_order(rows)
    assert [row.name for _, row in pairs] == ["root", "childA", "childB"]
    assert [depth for depth, _ in pairs] == [0, 1, 1]


def test_snapshot_diff() -> None:
    before = {"ts": 1, "processes": [{"pid": 1, "name": "a", "exe": "x"}], "connections": [], "startup": []}
    after = {
        "ts": 2,
        "processes": [{"pid": 1, "name": "a", "exe": "x"}, {"pid": 2, "name": "b", "exe": "y"}],
        "connections": [],
        "startup": [],
    }
    delta = procs.diff_snapshots(before, after)
    assert [row["pid"] for row in delta["processes"]["added"]] == [2]
    assert delta["processes"]["removed"] == []


def test_process_info_resolves_self() -> None:
    info = procs.process_info(str(os.getpid()))
    assert info is not None and info["pid"] == os.getpid()
    assert "signature" in info


def test_signature_on_current_interpreter() -> None:
    assert verify(sys.executable).status in {
        "valid", "unsigned", "untrusted", "invalid", "unsupported", "missing"
    }
