"""Process and connection inventory, plus JSON snapshots and diffs.

psutil is the clean-room source for everything Sysinternals' Process Explorer and
Procmon show in their process/network panes. Signature verdicts come from
:mod:`navig_proc.signatures` (WinVerifyTrust); nothing proprietary is bundled.
"""
from __future__ import annotations

import json
import os
import socket
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import psutil

from .signatures import verify


@dataclass
class ProcRow:
    pid: int
    ppid: int
    name: str
    exe: str
    user: str
    cpu: float
    rss: int
    threads: int
    status: str

    def as_dict(self) -> dict:
        return {
            "pid": self.pid, "ppid": self.ppid, "name": self.name, "exe": self.exe,
            "user": self.user, "cpu": self.cpu, "rss": self.rss,
            "threads": self.threads, "status": self.status,
        }


def fmt_bytes(n: int) -> str:
    value = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def _mem(info: Any) -> int:
    """Accept either a psutil.Process (has ``memory_info``) or a pmem namedtuple."""
    try:
        if info is None:
            return 0
        if hasattr(info, "rss"):
            return int(info.rss)
        return int(info.memory_info.rss)
    except Exception:
        return 0


def process_rows(sample: float = 0.25) -> list[ProcRow]:
    """Snapshot the process table with a real CPU sample.

    Windows takes the fast native path (toolhelp + per-pid process query, ~0.2 s);
    other platforms fall back to psutil.
    """
    if os.name == "nt":
        try:
            return _native_rows(sample)
        except Exception:
            pass
    return _psutil_rows(sample)


def _native_rows(sample: float) -> list[ProcRow]:
    from .winproc import snapshot

    first = snapshot()
    begin = time.perf_counter()
    if sample > 0:
        time.sleep(sample)
        second = snapshot()
        elapsed = max(time.perf_counter() - begin, 1e-6)
    else:
        second = first
        elapsed = 1.0
    rows: list[ProcRow] = []
    for pid, info in second.items():
        previous = first.get(pid)
        cpu = 0.0
        if previous is not None and sample > 0:
            cpu = 100.0 * max(0.0, info.cpu_time - previous.cpu_time) / elapsed
        rows.append(ProcRow(
            pid=pid,
            ppid=info.ppid,
            name=info.name,
            exe=info.exe,
            user="",
            cpu=round(cpu, 1),
            rss=info.rss,
            threads=info.threads,
            status="",
        ))
    return rows


def _psutil_rows(sample: float) -> list[ProcRow]:
    procs = list(psutil.process_iter(
        ["pid", "ppid", "name", "exe", "username", "memory_info", "num_threads", "status"]
    ))
    for p in procs:
        try:
            p.cpu_percent(None)
        except psutil.Error:
            pass
    if sample > 0:
        time.sleep(sample)
    rows: list[ProcRow] = []
    for p in procs:
        try:
            info = p.info
            pid = int(info.get("pid") or 0)
            try:
                cpu = p.cpu_percent(None) or 0.0
            except psutil.Error:
                cpu = 0.0
            rows.append(ProcRow(
                pid=pid,
                ppid=int(info.get("ppid") or 0),
                name=info.get("name") or "?",
                exe=info.get("exe") or "",
                user=info.get("username") or "",
                cpu=round(float(cpu), 1),
                rss=_mem(info.get("memory_info")),
                threads=int(info.get("num_threads") or 0),
                status=info.get("status") or "",
            ))
        except (psutil.NoSuchProcess, psutil.AccessDenied, TypeError, ValueError):
            continue
    return rows


def attach_usernames(rows: list[ProcRow]) -> None:
    """Fill owners lazily — only for the rows a user is actually looking at."""
    for row in rows:
        if row.user:
            continue
        try:
            row.user = psutil.Process(row.pid).username() or ""
        except (psutil.Error, OSError):
            row.user = ""


def sort_rows(rows: list[ProcRow], by: str = "cpu") -> list[ProcRow]:
    key = {
        "cpu": lambda r: (r.cpu, r.rss),
        "mem": lambda r: (r.rss, r.cpu),
        "name": lambda r: (r.name.lower(), r.pid),
        "pid": lambda r: (r.pid, 0),
    }.get(by, lambda r: (r.cpu, r.rss))
    return sorted(rows, key=key, reverse=by in ("cpu", "mem"))


def tree_order(rows: list[ProcRow]) -> list[tuple[int, ProcRow]]:
    """(depth, row) pairs in parent-before-child order."""
    by_pid = {r.pid: r for r in rows}
    children: dict[int, list[ProcRow]] = {}
    roots: list[ProcRow] = []
    for row in rows:
        if row.ppid in by_pid and row.ppid != row.pid:
            children.setdefault(row.ppid, []).append(row)
        else:
            roots.append(row)
    out: list[tuple[int, ProcRow]] = []

    def walk(row: ProcRow, depth: int) -> None:
        out.append((depth, row))
        for child in sorted(children.get(row.pid, []), key=lambda r: r.name.lower()):
            walk(child, depth + 1)

    for root in sorted(roots, key=lambda r: r.name.lower()):
        walk(root, 0)
    return out


def _pid_name(pid: Optional[int], cache: dict[int, str]) -> str:
    if not pid:
        return ""
    if pid not in cache:
        try:
            cache[pid] = psutil.Process(pid).name()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            cache[pid] = "?"
    return cache[pid]


def _addr(addr: Any) -> str:
    if not addr:
        return "-"
    if isinstance(addr, tuple):
        host = addr[0]
        port = addr[1] if len(addr) > 1 else ""
        return f"{host}:{port}"
    return str(addr)


def connection_rows() -> list[dict]:
    """TCP/UDP connections with the owning process (needs admin for some PIDs)."""
    try:
        conns = psutil.net_connections(kind="inet")
    except (psutil.AccessDenied, OSError):
        return []
    names: dict[int, str] = {}
    rows: list[dict] = []
    for conn in conns:
        rows.append({
            "proto": "TCP" if conn.type == socket.SOCK_STREAM else "UDP",
            "local": _addr(conn.laddr),
            "remote": _addr(conn.raddr),
            "state": conn.status or "",
            "pid": conn.pid or 0,
            "process": _pid_name(conn.pid, names),
        })
    return rows


def resolve(target: str) -> Optional[psutil.Process]:
    """Resolve a PID or a name (exact first, then case-insensitive substring)."""
    try:
        return psutil.Process(int(target))
    except (ValueError, psutil.NoSuchProcess, psutil.AccessDenied):
        pass
    try:
        matches = [
            p for p in psutil.process_iter(["pid", "name"])
            if target.lower() in (p.info.get("name") or "").lower()
        ]
    except psutil.Error:
        return None
    return matches[0] if matches else None


def process_info(target: str) -> Optional[dict]:
    proc = resolve(target)
    if proc is None:
        return None
    data: dict[str, Any] = {"pid": proc.pid}
    try:
        with proc.oneshot():
            data.update({
                "name": proc.name(),
                "exe": _safe(proc.exe),
                "cmdline": _safe(proc.cmdline) or [],
                "cwd": _safe(proc.cwd),
                "user": _safe(proc.username),
                "status": _safe(proc.status),
                "created": _safe(proc.create_time),
                "threads": _safe(proc.num_threads),
                "rss": _mem(proc),
                "ppid": _safe(proc.ppid),
            })
    except psutil.Error:
        pass

    chain: list[dict] = []
    parent = _safe(proc.ppid)
    while parent and len(chain) < 8:
        try:
            p = psutil.Process(parent)
            chain.append({"pid": p.pid, "name": _safe(p.name)})
            parent = _safe(p.ppid)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            break
    data["parents"] = chain

    exe = data.get("exe") or ""
    sig = verify(exe)
    data["signature"] = {"status": sig.status, "detail": sig.detail}
    data["connections"] = [c for c in connection_rows() if c["pid"] == proc.pid]
    return data


def _safe(fn):
    try:
        return fn()
    except (psutil.Error, OSError):
        return None


def snapshot(startup_entries: Optional[list] = None) -> dict:
    """A diffable JSON snapshot: processes, connections and startup entries."""
    processes = [
        {
            "pid": r.pid, "ppid": r.ppid, "name": r.name, "exe": r.exe,
            "user": r.user, "rss": r.rss, "threads": r.threads,
        }
        for r in process_rows(sample=0.0)
    ]
    from . import startup as startup_mod

    entries = startup_entries if startup_entries is not None else startup_mod.collect(include_tasks=False)
    return {
        "schema": "navig-proc-snapshot/v1",
        "ts": time.time(),
        "processes": processes,
        "connections": connection_rows(),
        "startup": [
            {"source": e.source, "name": e.name, "command": e.command,
             "location": e.location, "enabled": e.enabled}
            for e in entries
        ],
    }


def save_snapshot(path: Path, startup_entries: Optional[list] = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(snapshot(startup_entries), indent=2), encoding="utf-8")
    return path


def load_snapshot(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def diff_snapshots(before: dict, after: dict) -> dict:
    def by(items: list[dict], key) -> dict:
        return {key(item): item for item in items}

    def delta(b: dict, a: dict, fields: list[str]) -> dict:
        added = [v for k, v in a.items() if k not in b]
        removed = [v for k, v in b.items() if k not in a]
        changed = []
        for k in set(b) & set(a):
            if any(b[k].get(f) != a[k].get(f) for f in fields):
                changed.append({"before": b[k], "after": a[k]})
        return {"added": added, "removed": removed, "changed": changed}

    return {
        "before_ts": before.get("ts"),
        "after_ts": after.get("ts"),
        "processes": delta(
            by(before.get("processes", []), lambda p: p.get("pid")),
            by(after.get("processes", []), lambda p: p.get("pid")),
            ["name", "exe"],
        ),
        "connections": delta(
            by(before.get("connections", []), lambda c: (c.get("proto"), c.get("local"), c.get("remote"), c.get("pid"))),
            by(after.get("connections", []), lambda c: (c.get("proto"), c.get("local"), c.get("remote"), c.get("pid"))),
            ["state"],
        ),
        "startup": delta(
            by(before.get("startup", []), lambda s: (s.get("source"), s.get("name"))),
            by(after.get("startup", []), lambda s: (s.get("source"), s.get("name"))),
            ["command", "enabled"],
        ),
    }
