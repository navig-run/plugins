"""What is growing on this machine, and which program is doing it.

``navig proc top`` shows now. A slow machine is usually about hours: a program that never
gives memory back, a service that leaks handles, a driver that grows the kernel pool. So one
small sample is appended to a daily JSONL file on a schedule, and the report compares samples.
Read-only: nothing here stops or changes a process.

The field names are those of the ``lag-doctor`` script this replaces, so its history files
are still readable with ``--history``.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

GB = 1024**3
MB = 1024**2
KEEP_DAYS = 30


def history_dir() -> Path:
    return Path.home() / ".navig" / "proc" / "trend"


# ── one sample ───────────────────────────────────────────────────────────────


def _processes() -> list[dict[str, Any]]:
    """name, pid, private and working-set bytes, handles, threads, CPU seconds, start time."""
    if os.name == "nt":
        from .winproc import snapshot  # noqa: PLC0415

        return [
            {
                "name": p.name[:-4] if p.name.lower().endswith(".exe") else p.name,
                "pid": p.pid, "private": p.private, "ws": p.rss, "handles": p.handles,
                "threads": p.threads, "cpu": p.cpu_time, "started": p.created,
            }
            for p in snapshot().values()
        ]
    import psutil  # noqa: PLC0415

    rows = []
    for proc in psutil.process_iter(["name", "memory_info", "num_threads", "cpu_times", "create_time"]):
        info = proc.info
        mem, cpu = info.get("memory_info"), info.get("cpu_times")
        rows.append({
            "name": info.get("name") or "?", "pid": proc.pid,
            # `data` is private + stack on Linux; elsewhere the resident size is the best there is.
            "private": getattr(mem, "data", None) or getattr(mem, "rss", 0), "ws": getattr(mem, "rss", 0),
            "handles": 0, "threads": info.get("num_threads") or 0,
            "cpu": (cpu.user + cpu.system) if cpu else 0.0, "started": info.get("create_time") or 0.0,
        })
    return rows


def _families(rows: Iterable[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Totals per program name: "chrome, 41 processes" explains memory, 41 rows do not."""
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        fam = out.setdefault(row["name"], {
            "count": 0, "private_mb": 0.0, "ws_mb": 0.0, "handles": 0, "threads": 0, "started": 0.0,
        })
        fam["count"] += 1
        fam["private_mb"] += row["private"] / MB
        fam["ws_mb"] += row["ws"] / MB
        fam["handles"] += row["handles"]
        fam["threads"] += row["threads"]
        if row["started"] and (not fam["started"] or row["started"] < fam["started"]):
            fam["started"] = row["started"]
    for fam in out.values():
        fam["private_mb"], fam["ws_mb"] = round(fam["private_mb"], 1), round(fam["ws_mb"], 1)
        fam["started"] = round(fam["started"], 1)
    return out


def _system(rows: list[dict[str, Any]]) -> dict[str, Any]:
    import psutil  # noqa: PLC0415

    before = psutil.cpu_times()
    time.sleep(0.5)
    after = psutil.cpu_times()
    spent = {k: getattr(after, k) - getattr(before, k) for k in after._fields}
    # On Windows `system` already contains interrupt and dpc time.
    inside = ("interrupt", "dpc") if os.name == "nt" else ()
    total = sum(v for k, v in spent.items() if k not in inside) or 1.0
    idle = spent.get("idle", 0.0) + spent.get("iowait", 0.0)

    def pct(*names: str) -> float:
        return round(100 * sum(spent.get(n, 0.0) for n in names) / total, 2)

    out: dict[str, Any] = {
        "cpu_pct": round(100 * (total - idle) / total, 1),
        "dpc_pct": pct("dpc", "softirq"),
        "intr_pct": pct("interrupt", "irq"),
        "avail_gb": round(psutil.virtual_memory().available / GB, 2),
        "handles": sum(r["handles"] for r in rows),
        "threads": sum(r["threads"] for r in rows),
        "procs": len(rows),
    }
    if os.name == "nt":
        from .winproc import performance  # noqa: PLC0415

        perf = performance()
        if perf:
            limit = perf["commit_limit"]
            out.update(
                commit_gb=round(perf["commit"] / GB, 3), commit_limit_gb=round(limit / GB, 3),
                commit_pct=round(100 * perf["commit"] / limit, 1) if limit else 0.0,
                pool_paged_gb=round(perf["pool_paged"] / GB, 3),
                pool_nonpaged_gb=round(perf["pool_nonpaged"] / GB, 3),
                # Not `cache_gb`: the old script stored a different counter under that name.
                file_cache_gb=round(perf["cache"] / GB, 3),
                handles=perf["handles"], threads=perf["threads"], procs=perf["processes"],
            )
    return out


def take_sample() -> dict[str, Any]:
    rows = _processes()
    families = _families(rows)
    cpu: dict[str, float] = {}
    for row in rows:
        cpu[row["name"]] = cpu.get(row["name"], 0.0) + row["cpu"]
    return {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        **_system(rows),
        "families": families,
        "cpu_families": {name: round(sec) for name, sec in cpu.items()},
    }


def record(folder: Optional[Path] = None, *, sample: Optional[dict[str, Any]] = None) -> tuple[dict[str, Any], Path]:
    """Append one sample to today's file, and drop day files past the retention."""
    folder = folder or history_dir()
    folder.mkdir(parents=True, exist_ok=True)
    sample = sample or take_sample()
    path = folder / f"history-{datetime.now():%Y%m%d}.jsonl"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(sample, separators=(",", ":")) + "\n")
    oldest = f"history-{datetime.now() - timedelta(days=KEEP_DAYS):%Y%m%d}.jsonl"
    for old in folder.glob("history-????????.jsonl"):
        if old.name < oldest:
            old.unlink(missing_ok=True)
    return sample, path


# ── reading ──────────────────────────────────────────────────────────────────


def _when(sample: dict[str, Any]) -> datetime:
    text = str(sample["ts"]).replace("Z", "+00:00")
    # .NET writes seven fractional digits; Python before 3.11 takes three or six.
    head, dot, tail = text.partition(".")
    if dot:
        digits = len(tail) - len(tail.lstrip("0123456789"))
        text = f"{head}.{tail[:digits][:6].ljust(6, '0')}{tail[digits:]}"
    moment = datetime.fromisoformat(text)
    return moment if moment.tzinfo else moment.astimezone()


def read_history(hours: float, folder: Optional[Path] = None) -> list[dict[str, Any]]:
    """Samples from the last ``hours``, oldest first. A half-written line is skipped."""
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    first_day = f"history-{since.astimezone() - timedelta(days=1):%Y%m%d}.jsonl"
    found: list[tuple[datetime, dict[str, Any]]] = []
    for path in sorted((folder or history_dir()).glob("history-????????.jsonl")):
        if path.name < first_day:
            continue
        with path.open(encoding="utf-8-sig", errors="replace") as fh:
            for line in fh:
                try:
                    sample = json.loads(line)
                    moment = _when(sample)
                except (ValueError, KeyError, TypeError):
                    continue
                if moment >= since:
                    found.append((moment, sample))
    return [sample for _, sample in sorted(found, key=lambda pair: pair[0])]


# ── report ───────────────────────────────────────────────────────────────────


def _span(samples: list[dict[str, Any]]) -> float:
    return max((_when(samples[-1]) - _when(samples[0])).total_seconds() / 3600, 0.001)


def _cpu(samples: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """CPU seconds each program used in the window.

    Added up between neighbouring samples, so a restart (the counter falls) costs one step and
    not the program's whole record. A program new in a sample has no baseline there: its
    counter is its lifetime, not this window.
    """
    used: dict[str, float] = {}
    carrying = [s for s in samples if s.get("cpu_families")]
    for before, after in zip(carrying, carrying[1:]):
        old = before["cpu_families"]
        for name, seconds in after["cpu_families"].items():
            if name in old and seconds > old[name]:
                used[name] = used.get(name, 0.0) + seconds - old[name]
    if len(carrying) < 2:
        return []
    hours = _span(carrying)
    top = sorted(used.items(), key=lambda kv: -kv[1])[:6]
    return [{"name": n, "seconds": round(s), "one_core_pct": round(100 * s / (hours * 3600), 1)} for n, s in top]


def _memory(first: dict[str, Any], last: dict[str, Any]) -> list[dict[str, Any]]:
    old = first.get("families") or {}
    rows = [
        {
            "name": name, "count": fam["count"], "private_mb": fam["private_mb"],
            # Started inside the window: everything it holds is growth.
            "growth_mb": round(fam["private_mb"] - (old.get(name) or {}).get("private_mb", 0.0), 1),
        }
        for name, fam in (last.get("families") or {}).items()
    ]
    return sorted(rows, key=lambda r: -r["private_mb"])


def _findings(samples: list[dict[str, Any]], hours: float, memory: list[dict[str, Any]]) -> list[str]:
    first, last = samples[0], samples[-1]

    def grew(key: str) -> float:
        return float(last.get(key) or 0) - float(first.get(key) or 0) if key in first and key in last else 0.0

    def peak(key: str) -> float:
        return max((float(s.get(key) or 0) for s in samples), default=0.0)

    out: list[str] = []
    pool_mb = grew("pool_paged_gb") * 1024
    cache = next((k for k in ("file_cache_gb", "cache_gb") if k in first and k in last), "")
    # The paged pool grows together with the file cache during heavy disk work. Only a pool that
    # grows while the cache does not points at a driver, so with no cache figure nothing is said.
    if pool_mb >= 512 and cache and grew(cache) * 1024 < 256:
        out.append(f"The kernel paged pool grew {pool_mb:,.0f} MB while the file cache did not: "
                   "a driver is leaking, not a program. A restart of Windows frees it.")
    if grew("pool_nonpaged_gb") * 1024 >= 256:
        out.append(f"The kernel non-paged pool grew {grew('pool_nonpaged_gb') * 1024:,.0f} MB: "
                   "usually a network or storage driver.")
    if (last.get("commit_pct") or 0) >= 85:
        out.append(f"Committed memory is at {last['commit_pct']}% of the limit. "
                   "Near 100% Windows refuses memory and programs crash.")
    for row in sorted(memory, key=lambda r: -r["growth_mb"])[:3]:
        if row["growth_mb"] >= 512:
            out.append(f"{row['name']} grew {row['growth_mb']:,.0f} MB in {hours:.1f} h "
                       f"(now {row['private_mb']:,.0f} MB in {row['count']} process(es)).")
    # More processes hold more handles; only what that does not explain is a leak.
    each = float(first.get("handles") or 0) / max(float(first.get("procs") or 0), 1)
    if grew("handles") - max(grew("procs"), 0) * each >= 10_000:
        out.append(f"Handles rose by {grew('handles'):,.0f}, more than the {grew('procs'):+,.0f} processes explain: "
                   "something is not closing them.")
    if peak("dpc_pct") >= 5 or peak("intr_pct") >= 5:
        out.append(f"Drivers took the processor for a moment (DPC {peak('dpc_pct')}%, "
                   f"interrupts {peak('intr_pct')}%): that is felt as a stutter.")
    if peak("cpu_pct") >= 90:
        busy = sum(1 for s in samples if (s.get("cpu_pct") or 0) >= 90)
        out.append(f"The processor was at 90% or more in {busy} of {len(samples)} samples.")
    return out


def report(samples: list[dict[str, Any]]) -> dict[str, Any]:
    """The comparison, as data. ``samples`` must hold at least two."""
    hours = _span(samples)
    memory = _memory(samples[0], samples[-1])
    keys = ("commit_gb", "pool_paged_gb", "pool_nonpaged_gb", "file_cache_gb", "avail_gb", "handles", "procs")
    return {
        "hours": round(hours, 2),
        "samples": len(samples),
        "system": {
            k: {"from": samples[0][k], "to": samples[-1][k]}
            for k in keys if k in samples[0] and k in samples[-1]
        },
        "memory": memory[:10],
        "cpu": _cpu(samples),
        "findings": _findings(samples, hours, memory),
    }


def program_report(samples: list[dict[str, Any]], program: str) -> Optional[dict[str, Any]]:
    """Is one program leaking? Growth per hour since it last started, or None if never seen.

    A restart resets memory, so the window begins again at it: growth measured across a restart
    says nothing about a leak.
    """
    wanted = program.lower().removesuffix(".exe")
    series = []
    for sample in samples:
        for name, fam in (sample.get("families") or {}).items():
            if name.lower().removesuffix(".exe") == wanted:
                series.append((_when(sample), name, fam))
    if not series:
        return None
    start, restarts = 0, 0
    for i in range(1, len(series)):
        old, new = series[i - 1][2].get("started"), series[i][2].get("started")
        # Start times are read back with sub-second noise; samples of the old script have none.
        if old and new and new - old > 2:
            start, restarts = i, restarts + 1
    run = series[start:]
    hours = (run[-1][0] - run[0][0]).total_seconds() / 3600
    now = run[-1][2]
    growth = now["private_mb"] - run[0][2]["private_mb"]
    rate = growth / hours if hours > 0 else 0.0
    if hours < 1:
        verdict = "too-early"
    elif rate >= 100:
        verdict = "leak"
    elif rate >= 50:
        verdict = "likely-leak"
    elif rate >= 10:
        verdict = "growing"
    else:
        verdict = "flat"
    return {
        "program": run[-1][1], "processes": now["count"], "private_mb": now["private_mb"],
        "ws_mb": now["ws_mb"], "handles": now.get("handles"), "threads": now.get("threads"),
        "hours": round(hours, 2), "samples": len(run), "restarts": restarts,
        "growth_mb": round(growth, 1), "mb_per_hour": round(rate, 1), "verdict": verdict,
        "running": run[-1][0] == _when(samples[-1]),
    }
