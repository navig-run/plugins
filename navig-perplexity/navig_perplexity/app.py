"""Find the Perplexity desktop app, and make it attachable.

The app is a single-instance Electron shell: relaunching it while it is already running
just focuses the existing window, so *it only exposes a debug port if it was started with
`--remote-debugging-port`*. Three states matter, and they need different answers:

    port answers /json/version with a Perplexity UA  → attach (do nothing)
    process running, no port                         → the operator must quit it once
    not running                                      → launch it ourselves, with the port

We never kill the app. It may hold the operator's own conversation mid-answer, and "quit
the thing I was reading" is not a side effect a research call gets to have. When the app is
running without a port we say exactly what to do instead.
"""

from __future__ import annotations

import json
import os
import platform
import socket
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from . import app_launch

#: Ports worth probing. 9224 is what a hand-launched app in the wild used; 9222 is the
#: browser default NAVIG's `cdp` verbs also expect.
DEFAULT_PORTS: tuple[int, ...] = (9224, 9222, 9223, 9225, 9226, 9227, 9228, 9229)
DEFAULT_PORT = 9224

#: The UA fragment that proves a debug endpoint is this app and not Chrome.
UA_MARKER = "Perplexity/"

#: Where the app installs, per platform. First existing path wins.
_WINDOWS_GLOBS = (
    r"C:\Program Files\Perplexity\Perplexity.exe",
    r"C:\Program Files (x86)\Perplexity\Perplexity.exe",
    r"C:\Program Files\WindowsApps\PerplexityAI.PerplexityApp_*\app\Perplexity.exe",
)
_MAC_PATHS = ("/Applications/Perplexity.app/Contents/MacOS/Perplexity",)
_LINUX_PATHS = (
    "/opt/Perplexity/perplexity-desktop",
    "/usr/bin/perplexity-desktop",
    "/usr/lib/perplexity/perplexity-desktop",
)


def _http_json(url: str, timeout: float) -> dict[str, Any] | None:
    """GET a small JSON document, or None. Never raises."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:  # noqa: S310 - loopback only
            raw = resp.read()
    except (urllib.error.URLError, OSError, ValueError):
        return None
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def port_is_app(port: int, timeout: float = 1.0) -> bool:
    """Is *port* a debug endpoint belonging to the Perplexity app?

    Chrome, Edge and every other Electron app also answer ``/json/version``; only the UA
    names the app, so this is the difference between typing into Perplexity and typing
    into whatever else happens to be listening.
    """
    info = _http_json(f"http://127.0.0.1:{port}/json/version", timeout=timeout)
    if not info:
        return False
    return UA_MARKER.lower() in str(info.get("User-Agent", "")).lower()


def find_port(ports: tuple[int, ...] = DEFAULT_PORTS) -> int | None:
    """The first port that answers as the Perplexity app, or None."""
    for port in ports:
        if port_is_app(port, timeout=0.6):
            return port
    return None


def port_free(port: int) -> bool:
    """True when nothing is listening on *port* (so we may launch onto it)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.4)
        return sock.connect_ex(("127.0.0.1", port)) != 0


def app_paths() -> list[Path]:
    """Install locations that actually exist on this machine.

    ``NAVIG_PERPLEXITY_EXE`` overrides everything — the escape hatch for a custom install,
    and the only thing tests need to point at a fake. A wrong override is reported as "not
    found" rather than trusted: launching a path that is not there fails at the OS with a
    message far less useful than "the app is not installed where I look".
    """
    override = os.environ.get("NAVIG_PERPLEXITY_EXE", "").strip()
    if override:
        path = Path(override)
        return [path] if path.exists() else []

    packaged = app_launch.store_exe()
    system = platform.system()
    if system == "Windows":
        roots = [Path(p) for p in _WINDOWS_GLOBS]
    elif system == "Darwin":
        roots = [Path(p) for p in _MAC_PATHS]
    else:
        roots = [Path(p) for p in _LINUX_PATHS]

    found: list[Path] = []
    for root in roots:
        if "*" in str(root):
            base = Path(root.parts[0])
            pattern = str(root)[len(base.parts[0]) :].lstrip("\\/")
            try:
                found.extend(sorted(base.glob(pattern)))
            except OSError:
                continue
        else:
            found.append(root)
    if packaged is not None and packaged not in found:
        found.append(packaged)
    return [p for p in found if p.exists()]


def _running_pids() -> list[int]:
    """PIDs of a running Perplexity process, best effort (``psutil`` if importable)."""
    try:
        import psutil  # noqa: PLC0415 - optional; the port probe is the primary signal
    except ImportError:
        return []
    pids: list[int] = []
    for proc in psutil.process_iter(["pid", "name"]):
        name = (proc.info.get("name") or "").lower()
        if name.startswith("perplexity"):
            pids.append(int(proc.info["pid"]))
    return pids


def _exe_from_process() -> Path | None:
    """The executable of the RUNNING app.

    On Windows the desktop build installs under ``C:\\Program Files\\WindowsApps``, whose
    directory ACL forbids enumeration — so the glob above finds nothing even though the app
    is open. The process itself knows its own path, which is the reliable answer.
    """
    try:
        import psutil  # noqa: PLC0415 - optional; see _running_pids
    except ImportError:
        return None
    for proc in psutil.process_iter(["name", "exe"]):
        name = (proc.info.get("name") or "").lower()
        exe = proc.info.get("exe") or ""
        if name.startswith("perplexity") and exe.lower().endswith(("perplexity.exe", "perplexity")):
            return Path(exe)
    return None


def find_exe() -> Path | None:
    """The app's executable, or None when it cannot be found.

    Order: an explicit override, a known install path, the exe cached from the last running
    process, then the running process itself. The cache is what makes a restart survive: a
    WindowsApps install cannot be enumerated when it is closed, but the process path seen while
    it ran is exact.
    """
    paths = app_paths()
    if paths:
        app_launch.remember_exe(paths[0])
        return paths[0]
    remembered = app_launch.cached_exe()
    if remembered is not None:
        return remembered
    running = _exe_from_process()
    if running is not None:
        app_launch.remember_exe(running)
    return running


def is_running() -> bool:
    """Is the app running at all (attachable or not)?"""
    return bool(_running_pids())


def status(ports: tuple[int, ...] = DEFAULT_PORTS) -> dict[str, Any]:
    """One read-only answer to "can I talk to it right now, and if not, why not?"."""
    port = find_port(ports)
    exe = find_exe()
    running = is_running()
    if port:
        state, hint = "attached", ""
    elif running:
        state = "running_no_port"
        hint = (
            "The app is running, but without a debug port. Quit Perplexity, then run "
            "`navig perplexity attach` — it reopens logged in, with the port on."
        )
    else:
        state = "not_running"
        hint = "The next question starts it, or `navig perplexity attach` does it now."
    return {
        "ok": bool(port),
        "state": state,
        "port": port,
        "running": running,
        "exe": str(exe) if exe else None,
        "installed": bool(exe),
        "store_build": app_launch.is_store_build(exe) if exe else False,
        "launcher": str((app_launch.launcher_candidates() or [None])[0] or ""),
        "ports_probed": list(ports),
        "hint": hint,
    }


#: Launching Electron with ELECTRON_RUN_AS_NODE=1 makes it run as a Node process instead of the
#: app: the window never opens and no debug port is created. Some agent shells export it, so it is
#: stripped for the spawn rather than trusted to be absent.
_STRIP_ENV = ("ELECTRON_RUN_AS_NODE",)


#: The app's own setting for the same port; it also binds the port to loopback.
_PORT_ENV = "PERPLEXITY_XPLAT_ELECTRON_REMOTE_DEBUGGING_PORT"


def spawn_env(port: int | None = None) -> dict[str, str]:
    """The environment the app must be launched with: no Electron-as-Node switch."""
    env = {key: value for key, value in os.environ.items() if key not in _STRIP_ENV}
    if port:
        env[_PORT_ENV] = str(port)
    return env


def autostart_enabled() -> bool:
    """May NAVIG open the app when a question needs it? ``NAVIG_PERPLEXITY_AUTOSTART=0`` says no."""
    raw = os.environ.get("NAVIG_PERPLEXITY_AUTOSTART", "").strip().lower()
    return raw not in ("0", "false", "no", "off")


def free_port(ports: tuple[int, ...] = DEFAULT_PORTS) -> int | None:
    """The first port nothing is listening on (another CDP browser may hold the default)."""
    for candidate in ports:
        if port_free(candidate):
            return candidate
    return None


def _wait_for_port(port: int, wait_s: float) -> bool:
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        if port_is_app(port, timeout=0.5):
            return True
        time.sleep(0.4)
    return False


def wait_for_window(port: int, wait_s: float = 25.0) -> bool:
    """After a cold start the port answers before the chat page exists: wait for the page."""
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(  # noqa: S310 - loopback only
                f"http://127.0.0.1:{port}/json/list", timeout=1.0
            ) as resp:
                targets = json.loads(resp.read().decode("utf-8", "replace"))
        except (OSError, ValueError):
            targets = []
        if any(t.get("type") == "page" and "perplexity" in str(t.get("url")) for t in targets):
            return True
        time.sleep(0.5)
    return False


def _launch_with_any(launchers: list[Path], port: int, wait_s: float,
                     *, exe: Path | None = None) -> dict[str, Any]:
    """Try the operator's launchers in order; the first that opens the port wins."""
    attempts: list[str] = []
    for launcher in launchers:
        started = app_launch.launch_via(launcher, port)
        attempts.append(f"{launcher}: {started.get('ok')}")
        if not started.get("ok"):
            continue
        if _wait_for_port(port, wait_s):
            return {"ok": True, "port": port, "launched": True, "launcher": str(launcher),
                    "note": f"started through {launcher.name} — attachable on port {port}"}
    if app_launch.is_store_build(exe) or not exe:
        return {**app_launch.store_launch_error(port), "attempts": attempts}
    return {"ok": False, "error": "no launcher opened a debug port",
            "hint": "set NAVIG_PERPLEXITY_LAUNCHER to a shortcut or script that starts "
                    f"Perplexity with --remote-debugging-port={port}",
            "attempts": attempts}


def launch(port: int = DEFAULT_PORT, exe: Path | None = None, *, wait_s: float = 30.0) -> dict[str, Any]:
    """Open the app with a debug port and wait until that port answers as Perplexity.

    Refuses rather than fights: a port already taken by something else, or the app already
    running without a port, comes back as an error with the fix — never as a killed process.
    """
    existing = find_port()
    if existing:
        return {"ok": True, "port": existing, "launched": False,
                "note": f"already attachable on port {existing}"}

    exe = exe or find_exe()

    if is_running():
        return {
            "ok": False,
            "error": "Perplexity is already running without a debug port",
            "hint": "Quit the app completely (tray icon too), then run this again — it "
                    "reopens with your session and the port on.",
        }

    if exe is None:
        launchers = app_launch.launcher_candidates()
        if not launchers:
            return {
                "ok": False,
                "error": "Perplexity desktop app not found",
                "hint": "Install it from https://www.perplexity.ai/desktop, or set "
                        "NAVIG_PERPLEXITY_EXE to its executable. When the app is running, NAVIG "
                        "remembers its path; if it is a Store build, also set "
                        "NAVIG_PERPLEXITY_LAUNCHER to a shortcut that passes "
                        "--remote-debugging-port.",
            }
        return _launch_with_any(launchers, port, wait_s, exe=exe)

    if not port_free(port):
        # A browser (Comet, a debug Chrome) may already own the default port: take the next free
        # one. A port the caller chose is theirs to change.
        alternative = free_port() if port == DEFAULT_PORT else None
        if alternative is None:
            return {
                "ok": False,
                "error": f"port {port} is already in use",
                "hint": "Pass --port with a free port, or `navig cdp targets` to see who has it.",
            }
        port = alternative
    args = [str(exe), f"--remote-debugging-port={port}"]
    creationflags = 0
    if platform.system() == "Windows":
        # Own process group: closing the terminal must not take the app with it.
        creationflags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
    try:
        proc = subprocess.Popen(  # noqa: S603 - a resolved install path, no shell
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=creationflags,
            env=spawn_env(port),
        )
    except OSError as exc:
        launchers = app_launch.launcher_candidates()
        if launchers:
            return _launch_with_any(launchers, port, wait_s, exe=exe)
        if app_launch.is_store_build(exe):
            return {**app_launch.store_launch_error(port), "detail": str(exc)}
        return {"ok": False, "error": f"could not start {exe}: {exc}",
                "hint": "Start Perplexity once by hand to check that it opens."}

    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        if port_is_app(port, timeout=0.5):
            return {"ok": True, "port": port, "launched": True, "pid": proc.pid,
                    "note": f"Perplexity is attachable on port {port}"}
        time.sleep(0.4)

    return {
        "ok": False,
        "error": f"{exe.name} started but never opened a debug port on {port}",
        "pid": proc.pid,
        "hint": "Some builds ignore the flag when the app is already warm — quit it and "
                "run `navig perplexity attach` again.",
    }
