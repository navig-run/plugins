"""Live event capture — the Procmon-class core, driver-free.

Four streams, one event shape:

* **PROC** — process started/exited, from sampling the process table.
* **NET** — connection opened/closed, from sampling ``psutil.net_connections``.
* **FILE** — create/modify/delete/rename, from ``ReadDirectoryChangesW`` on the
  paths you pass (real kernel notifications, no driver, no admin).
* **REG** — Run/RunOnce value set/changed/deleted, from diffing the registry keys
  Autoruns would show.

What is *not* here: kernel stack traces and every file handle in the system. Those
need ETW/`pywintrace` or a filter driver; the honest boundary is documented in the
README. Everything above works with a plain user-mode process.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Optional


@dataclass(frozen=True)
class Event:
    ts: float
    source: str        # PROC | NET | FILE | REG
    operation: str
    target: str
    pid: int = 0
    process: str = ""
    detail: str = ""

    def as_dict(self) -> dict:
        return {
            "ts": self.ts, "source": self.source, "operation": self.operation,
            "target": self.target, "pid": self.pid, "process": self.process,
            "detail": self.detail,
        }


def _proc_map() -> dict[int, str]:
    import psutil

    out: dict[int, str] = {}
    try:
        for proc in psutil.process_iter(["pid", "name"]):
            try:
                out[int(proc.info["pid"])] = proc.info.get("name") or "?"
            except (KeyError, TypeError):
                continue
    except psutil.Error:
        return out
    return out


def _conn_keys(rows: list[dict]) -> set[tuple]:
    return {(c["proto"], c["local"], c["remote"], c["pid"]) for c in rows}


def capture(
    paths: Iterable[Path | str] = (),
    *,
    registry: bool = False,
    duration: float = 15.0,
    poll: float = 0.5,
    include_procs: bool = True,
    include_net: bool = True,
    on_event: Optional[Callable[[Event], None]] = None,
) -> list[Event]:
    """Collect events for *duration* seconds (<=0 runs until interrupted)."""
    from . import procs, startup
    from .native_watch import FileWatcher

    events: list[Event] = []

    def emit(event: Event) -> None:
        events.append(event)
        if on_event is not None:
            try:
                on_event(event)
            except Exception:
                pass

    watchers = [FileWatcher(Path(p), lambda ev: emit(Event(ev.ts, "FILE", ev.action, ev.path)))
                for p in paths]
    for watcher in watchers:
        watcher.start()
    try:
        seen_procs = _proc_map() if include_procs else {}
        seen_conns = _conn_keys(procs.connection_rows()) if include_net else set()
        seen_reg = startup.registry_values() if registry else {}
        begin = time.monotonic()
        while duration <= 0 or time.monotonic() - begin < duration:
            remaining = duration - (time.monotonic() - begin) if duration > 0 else poll
            time.sleep(max(0.1, min(poll, remaining)))
            now = time.time()

            if include_procs:
                current = _proc_map()
                for pid, name in current.items():
                    if pid not in seen_procs:
                        emit(Event(now, "PROC", "started", name, pid, name))
                for pid, name in seen_procs.items():
                    if pid not in current:
                        emit(Event(now, "PROC", "exited", name, pid, name))
                seen_procs = current

            if include_net:
                rows = procs.connection_rows()
                current_keys = _conn_keys(rows)
                for conn in rows:
                    key = (conn["proto"], conn["local"], conn["remote"], conn["pid"])
                    if key not in seen_conns:
                        emit(Event(
                            now, "NET", "connect",
                            f'{conn["proto"]} {conn["local"]} -> {conn["remote"]} [{conn["state"]}]',
                            conn["pid"], conn["process"],
                        ))
                for key in seen_conns - current_keys:
                    emit(Event(now, "NET", "closed", f"{key[0]} {key[1]} -> {key[2]}", key[3], ""))
                seen_conns = current_keys

            if registry:
                current = startup.registry_values()
                for key, value in current.items():
                    if key not in seen_reg:
                        emit(Event(now, "REG", "set", key, 0, "", value))
                    elif seen_reg[key] != value:
                        emit(Event(now, "REG", "changed", key, 0, "", value))
                for key in set(seen_reg) - set(current):
                    emit(Event(now, "REG", "deleted", key))
                seen_reg = current
    finally:
        for watcher in watchers:
            watcher.stop()
    return events
