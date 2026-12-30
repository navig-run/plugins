"""Time-boxed, capacity-guarded dev servers: one systemd user unit per app."""

from __future__ import annotations

import time
from typing import Any, Callable

from navig_sdk.files import atomic_write_json, load_json_for_update, load_json_safe

from navig_devhost.engine import paths, units
from navig_devhost.engine.apps import App, Apps

Log = Callable[[str], None]


def _state_path():
    return paths.devhost_dir() / "servers.json"


def _update(name: str, entry: dict | None) -> None:
    state = load_json_for_update(_state_path(), default={})
    if entry is None:
        state.pop(name, None)
    else:
        state[name] = entry
    atomic_write_json(state, _state_path())


def _entry(ttl: int) -> dict:
    return {"since": time.time(), "ttl_min": ttl}


def ttl_left(entry: dict | None) -> int | None:
    if not entry:
        return None
    return max(0, round((entry.get("since", 0) + entry.get("ttl_min", 0) * 60 - time.time()) / 60))


def running(apps: Apps, exclude: str = "") -> list[str]:
    return [n for n, a in apps.apps.items() if n != exclude and units.active(a.unit)]


def refusal(apps: Apps, app: App) -> str | None:
    """Why a start must not happen now, or None."""
    others = running(apps, exclude=app.name)
    if len(others) >= apps.max_running:
        return (f"{', '.join(others)} already running (max_running={apps.max_running}); "
                f"stop it first or pass --only")
    free = units.mem_available_mb()
    if free is not None and free < apps.min_free_mb:
        return f"only {free} MiB RAM available, need {apps.min_free_mb} MiB (min_free_mb); or pass --force"
    return None


def up(apps: Apps, name: str, *, ttl: int | None = None, force: bool = False,
       only: bool = False, log: Log = print) -> int:
    """Start an app's dev server. Exit code: 0 serving, 1 failed, 3 refused by capacity."""
    app = apps.get(name)
    if not units.exists(app.unit):
        log(f"{name}: unit {app.unit} does not exist on this machine")
        return 1
    if only:  # checked above that there is something to start before stopping the others
        for other in running(apps, exclude=name):
            if down(apps, other, log=log):
                return 1
    already = units.active(app.unit)
    if not already:
        why = None if force else refusal(apps, app)
        if why:
            log(f"refused: {why}")
            return 3
        res = units.systemctl("start", app.unit)
        if res.returncode != 0:
            log(f"failed to start {app.unit}: {res.stderr.strip()}")
            return 1
    minutes = ttl if ttl is not None else apps.ttl_minutes
    # Recorded before waiting for the port: a server that never listens is still time-boxed.
    _update(name, _entry(minutes))
    deadline = time.monotonic() + apps.wait_seconds
    while not units.port_open(app.port):
        if not units.active(app.unit):
            log(f"{app.unit} exited while starting; see: journalctl --user -u {app.unit} -n 40")
            return 1
        if time.monotonic() >= deadline:
            log(f"{app.unit} is running but nothing listens on {app.port}; "
                f"see: journalctl --user -u {app.unit} -n 40")
            return 1
        time.sleep(1)
    log(f"{name}: development on {app.port}, ttl {minutes}m -> {app.url}")
    return 0


def down(apps: Apps, name: str, *, keep_preview: bool = False, log: Log = print) -> int:
    app = apps.get(name)
    targets = [app.unit] + ([app.preview.unit] if app.preview and not keep_preview else [])
    stopped, stuck = [], []
    for unit in targets:
        if not units.active(unit):
            continue
        units.systemctl("stop", unit)
        (stuck if units.active(unit) else stopped).append(unit)
    if stuck:
        log(f"{name}: could not stop {', '.join(stuck)}")
        return 1
    _update(name, None)
    log(f"{name}: " + (f"stopped {', '.join(stopped)}" if stopped else "nothing was running"))
    return 0


def reap(apps: Apps, log: Log = print) -> int:
    """Stop dev servers past their time box; give one started by hand a time box."""
    state = load_json_for_update(_state_path(), default={})
    failed = 0
    for name, app in apps.apps.items():
        entry = state.get(name)
        if not units.active(app.unit):
            if entry:
                _update(name, None)
            continue
        if not entry:
            _update(name, _entry(apps.ttl_minutes))
            log(f"{name}: running without a time box, gave it {apps.ttl_minutes}m")
        elif ttl_left(entry) == 0:
            units.systemctl("stop", app.unit)
            if units.active(app.unit):
                log(f"{name}: time box expired but {app.unit} would not stop")
                failed = 1
                continue
            _update(name, None)
            log(f"{name}: time box expired, stopped {app.unit}")
    return failed


def status(apps: Apps) -> list[dict[str, Any]]:
    """Read-only: what runs, where, using how much, for how much longer."""
    state = load_json_safe(_state_path(), default={})
    rows = []
    for name, app in apps.apps.items():
        dev = units.active(app.unit)
        preview = bool(app.preview) and units.active(app.preview.unit)
        mode = "development" if dev else "preview" if preview else "sleeping"
        port = app.preview.port if mode == "preview" else app.port
        unit = app.preview.unit if mode == "preview" else app.unit
        rows.append({
            "app": name, "mode": mode, "unit": unit, "port": port,
            "listening": units.port_open(port, timeout=0.3),
            "url": f"http://127.0.0.1:{port}" if mode == "preview" else app.url,
            "mem_mb": units.memory_mb(unit) if mode != "sleeping" else None,
            "ttl_left_min": ttl_left(state.get(name)) if dev else None,
        })
    return rows


def doctor(apps: Apps) -> list[tuple[str, str, str]]:
    """(ok|warn|fail, what, detail)."""
    if not units.available():
        return [("fail", "systemd user session", "not reachable: dev servers need systemd user units")]
    checks = [("ok", "systemd user session", "reachable")]
    missing = [a.unit for a in apps.apps.values() if not units.exists(a.unit)]
    checks.append(("warn" if missing else "ok", "units installed",
                   "missing: " + ", ".join(missing) if missing else f"{len(apps.apps)} app(s)"))
    rows = status(apps)
    for row in rows:
        if row["mode"] != "sleeping" and not row["listening"]:
            checks.append(("fail", row["app"], f"{row['unit']} runs but nothing listens on {row['port']}"))
        if row["mode"] == "development" and row["ttl_left_min"] is None:
            checks.append(("warn", row["app"], "no time box; `server reap` will give it one"))
        if row["ttl_left_min"] == 0:
            checks.append(("warn", row["app"], "past its time box; run `server reap`"))
    heavy = [r["app"] for r in rows if r["mode"] == "development"]
    checks.append(("fail" if len(heavy) > apps.max_running else "ok", "capacity",
                   f"{len(heavy)} dev server(s), max {apps.max_running}"))
    free = units.mem_available_mb()
    if free is None:
        checks.append(("warn", "memory", "cannot read available memory; the RAM guard is off"))
    else:
        checks.append(("fail" if free < apps.min_free_mb and heavy else "ok", "memory",
                       f"{free} MiB available (guard {apps.min_free_mb})"))
    return checks
