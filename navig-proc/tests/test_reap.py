"""``navig proc reap``: only idle, childless, matching processes; nothing without --apply."""
from __future__ import annotations

import pytest

from navig_proc import reap


class Fake:
    def __init__(self, pid, ppid, line, age=10.0, burns=0.0):
        import time

        self.pid = pid
        self.info = {"pid": pid, "ppid": ppid, "name": "x", "cmdline": line.split(),
                     "create_time": time.time() - age * 60}
        self._cpu, self._burns = 0.0, burns

    def cpu_times(self):
        self._cpu += self._burns
        return type("T", (), {"user": self._cpu, "system": 0.0})()

    def memory_info(self):
        return type("M", (), {"rss": 1})()

    def children(self):
        return []


def test_only_idle_old_childless_matches(monkeypatch):
    procs = [
        Fake(11, 1, "node runner.js"),
        Fake(12, 1, "node runner.js"),        # has a child (13)
        Fake(13, 12, "npm run dev"),
        Fake(14, 1, "node runner.js", age=1),  # too young
        Fake(15, 1, "node runner.js", burns=1.0),
        Fake(16, 1, "other.js"),
    ]
    monkeypatch.setattr(reap.psutil, "process_iter", lambda *_a, **_k: iter(procs))
    monkeypatch.setattr(reap, "_ours", set)
    assert [p["pid"] for p in reap.find_stale(r"runner\.js", sample=0)] == [11]


def test_refuses_a_too_small_age():
    with pytest.raises(ValueError):
        reap.find_stale("x", min_age=0.5)
