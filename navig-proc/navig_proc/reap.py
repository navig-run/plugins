"""Find finished wrapper processes that never exited: no child, no CPU, old enough."""
from __future__ import annotations

import os
import re
import time
from typing import Optional

import psutil

MIN_AGE_MINUTES = 2.0  # a call that just finished must not be mistaken for a leak
_BUSY_SECONDS = 0.05


def _cpu(proc: psutil.Process) -> float:
    times = proc.cpu_times()
    return times.user + times.system


def _ours() -> set[int]:
    """This process and everything above it is never a candidate."""
    me = psutil.Process()
    return {me.pid, os.getppid(), *(p.pid for p in me.parents())}


def find_stale(pattern: str, *, min_age: float = 5.0, sample: float = 2.0) -> list[dict]:
    """Processes whose command line matches *pattern* and that are doing nothing."""
    if min_age < MIN_AGE_MINUTES:
        raise ValueError(f"the minimum age is {MIN_AGE_MINUTES:g} minutes")
    regex = re.compile(pattern, re.IGNORECASE)
    skip = _ours()
    parents = {
        p.info["ppid"] for p in psutil.process_iter(["ppid"]) if p.info["ppid"] is not None
    }
    idle = []
    for proc in psutil.process_iter(["pid", "name", "cmdline", "create_time"]):
        line = " ".join(proc.info["cmdline"] or [])
        if proc.pid in skip or proc.pid in parents or not line or not regex.search(line):
            continue
        age = (time.time() - (proc.info["create_time"] or time.time())) / 60
        if age < min_age:
            continue
        try:
            idle.append((proc, age, _cpu(proc), proc.memory_info().rss, line))
        except psutil.Error:
            continue
    if idle:
        time.sleep(sample)
    found = []
    for proc, age, before, memory, line in idle:
        try:
            if _cpu(proc) - before > _BUSY_SECONDS or proc.children():
                continue
        except psutil.Error:
            continue
        found.append({"pid": proc.pid, "name": proc.info["name"], "age_minutes": round(age, 1),
                      "memory": memory, "created": proc.info["create_time"], "command": line})
    return found


def stop(entry: dict) -> Optional[str]:
    """Terminate one candidate; returns why not, or ``None`` when it is gone."""
    try:
        proc = psutil.Process(entry["pid"])
        if proc.create_time() != entry["created"]:
            return "the pid now belongs to another process"
        if proc.children():
            return "it started a child in the meantime"
        proc.terminate()
        proc.wait(timeout=10)
    except psutil.NoSuchProcess:
        return None
    except psutil.TimeoutExpired:
        return "still running 10 s after terminate"
    except psutil.Error as exc:
        return str(exc)
    return None
