"""Find the installed YouTube Music desktop app and prove which process/port is really it.

The app on NEURON is **Venipa's YouTube Music for Desktop** (``ytmdesktop.exe``, product
"YouTube Music for Desktop", upstream ``github.com/Venipa/ytmdesktop2``). It is NOT Pear
Desktop and NOT th-ch's YouTube Music: their APIs differ, so nothing here may assume a
different project's endpoints.

Three identity signals are required before any call is made — a port number alone is never
enough (another app, or a NAVIG CDP profile, can hold the same port):

1. the executable proves the product (path + Windows file version + running process),
2. the running main process proves the debug port (``--remote-debugging-port`` on its own
   command line, cross-checked with the user-data dir's ``DevToolsActivePort``),
3. the endpoint proves itself (``/json/version`` User-Agent names the app; the native API's
   ``GET /`` answers ``"YTMDesktop2 Api"``).

Platform coverage: Windows is fully implemented (that is where the app exists). On other
platforms the module reports the app as not installed with an explicit reason instead of
guessing a path.
"""

from __future__ import annotations

import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

#: The UA fragment the app's Chromium writes into ``/json/version`` (measured live: 1.8.4-rc.0).
UA_MARKER = "YouTubeMusicforDesktop/"

#: The native API's self-identification (``GET /`` → ``{"name": "YTMDesktop2 Api"}``).
API_NAME_MARKER = "ytmdesktop2 api"

#: Default port of the app's built-in local API (``app-settings.yml`` → ``api.port``).
DEFAULT_API_PORT = 13091

#: Ports the app's API accepts (the app clamps to this range on start).
API_PORT_MIN = 9999
API_PORT_MAX = 39999

#: Environment override for a custom install — the only thing tests need to point at a fake.
EXE_ENV = "NAVIG_YOUTUBE_MUSIC_EXE"

#: Environment override for the user-data dir (tests; a real install never needs it).
USER_DATA_ENV = "NAVIG_YOUTUBE_MUSIC_USER_DATA"

_PROCESS_NAME = "ytmdesktop.exe"


# ── install locations ────────────────────────────────────────────────────────


def default_user_data_dir() -> Path:
    """The app's ``--user-data-dir``: where app-settings.yml and DevToolsActivePort live."""
    override = os.environ.get(USER_DATA_ENV, "").strip()
    if override:
        return Path(override)
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA", "").strip()
        if appdata:
            return Path(appdata) / "YouTube Music for Desktop"
    # The app only ships Windows builds; keep a deterministic path for status messages.
    return Path.home() / ".config" / "YouTube Music for Desktop"


def install_candidates() -> list[Path]:
    """Known install locations, first existing wins. Overridable for custom installs."""
    override = os.environ.get(EXE_ENV, "").strip()
    if override:
        path = Path(override)
        return [path] if path.exists() else []
    local = os.environ.get("LOCALAPPDATA", "").strip()
    roots = []
    if local:
        roots.append(Path(local) / "Programs" / "YouTube Music for Desktop" / "ytmdesktop.exe")
    for base in (os.environ.get("ProgramFiles", ""), os.environ.get("ProgramFiles(x86)", "")):
        if base:
            roots.append(Path(base) / "YouTube Music for Desktop" / "ytmdesktop.exe")
    return [path for path in roots if path.exists()]


# ── Windows file version (stdlib only; psutil does not expose it) ────────────


def _win_version_string(path: Path | str, field_name: str) -> str:
    """Read one StringFileInfo field (ProductVersion, CompanyName, …). Windows only."""
    if sys.platform != "win32":
        return ""
    try:  # pragma: no cover - Windows-only diagnostic
        import ctypes
        from ctypes import wintypes

        version_dll = ctypes.WinDLL("version", use_last_error=True)
        size = version_dll.GetFileVersionInfoSizeW(str(path), None)
        if not size:
            return ""
        buffer = ctypes.create_string_buffer(size)
        if not version_dll.GetFileVersionInfoW(str(path), 0, size, buffer):
            return ""
        # The common English (US) table is what this app ships; try it, then "any" table.
        for lang in ("040904B0", "000004B0"):
            pointer = ctypes.c_void_p()
            length = wintypes.UINT()
            table = f"\\StringFileInfo\\{lang}\\{field_name}"
            if version_dll.VerQueryValueW(
                buffer, table, ctypes.byref(pointer), ctypes.byref(length)
            ):
                raw = ctypes.wstring_at(pointer.value, length.value)
                value = raw.split("\x00", 1)[0].strip()
                if value:
                    return value
        return ""
    except Exception:  # noqa: BLE001
        return ""


def file_version(path: Path | str) -> str:
    """The executable's version as a human string (``1.8.4-rc.0``), or ``""``.

    Prefers the version *resource string* (the vendor's real version) over the four-part
    fixed version (``1.8.0.0`` for the same build) — the string is what the app reports and
    what operator-facing diagnostics should show.
    """
    string_version = _win_version_string(path, "ProductVersion") or _win_version_string(
        path, "FileVersion"
    )
    if string_version:
        return string_version
    if sys.platform != "win32":
        return ""
    try:  # pragma: no cover - exercised only on Windows
        import ctypes
        from ctypes import wintypes

        version_dll = ctypes.WinDLL("version", use_last_error=True)
        size = version_dll.GetFileVersionInfoSizeW(str(path), None)
        if not size:
            return ""
        buffer = ctypes.create_string_buffer(size)
        if not version_dll.GetFileVersionInfoW(str(path), 0, size, buffer):
            return ""
        pointer = ctypes.c_void_p()
        length = wintypes.UINT()
        if not version_dll.VerQueryValueW(
            buffer, "\\", ctypes.byref(pointer), ctypes.byref(length)
        ):
            return ""
        fixed = ctypes.cast(pointer, ctypes.POINTER(ctypes.c_uint32 * 4)).contents
        ms, ls = fixed[2], fixed[3]
        parts = [ms >> 16, ms & 0xFFFF, ls >> 16, ls & 0xFFFF]
        return ".".join(str(part) for part in parts)
    except Exception:  # noqa: BLE001 - a version string is diagnostic, never load-bearing
        return ""


@dataclass(frozen=True)
class ExeIdentity:
    path: str
    exists: bool
    product: str = ""
    company: str = ""
    version: str = ""
    size: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "exists": self.exists,
            "product": self.product,
            "company": self.company,
            "version": self.version,
            "size": self.size,
        }


def exe_identity(path: Path | str) -> ExeIdentity:
    target = Path(path)
    if not target.exists():
        return ExeIdentity(path=str(target), exists=False)
    version = file_version(target)
    product = _win_version_string(target, "ProductName")
    company = _win_version_string(target, "CompanyName")
    try:
        size_bytes = target.stat().st_size
    except OSError:
        size_bytes = 0
    return ExeIdentity(
        path=str(target),
        exists=True,
        product=product,
        company=company,
        version=version,
        size=size_bytes,
    )


def find_exe() -> Path | None:
    """The installed executable, or ``None`` when this machine has no app we can prove."""
    candidates = install_candidates()
    if candidates:
        return candidates[0]
    running = running_processes()
    if running:
        return Path(running[0].exe) if running[0].exe else None
    return None


# ── running process (psutil; a dependency, and the only portable way to read cmdlines) ──


@dataclass(frozen=True)
class AppProcess:
    pid: int
    name: str
    exe: str
    cmdline: list[str] = field(default_factory=list)
    parent_pid: int = 0

    @property
    def cdp_port(self) -> int | None:
        return cdp_port_from_cmdline(self.cmdline)

    def is_main(self) -> bool:
        """Electron's main process carries the app's own switch; renderers repeat it."""
        return not any(flag in " ".join(self.cmdline) for flag in ("--type=", "--utility-sub-type"))

    def as_dict(self) -> dict[str, Any]:
        return {
            "pid": self.pid,
            "name": self.name,
            "exe": self.exe,
            "parent_pid": self.parent_pid,
            "cdp_port": self.cdp_port,
            "main": self.is_main(),
        }


_CDP_PORT_RE = re.compile(r"--remote-debugging-port(?:=|\s+)(\d{2,5})")


def cdp_port_from_cmdline(cmdline: Iterable[str]) -> int | None:
    """The debug port the app was *launched with* — the strongest ownership signal."""
    joined = " ".join(str(part) for part in cmdline)
    match = _CDP_PORT_RE.search(joined)
    if not match:
        return None
    try:
        port = int(match.group(1))
    except ValueError:
        return None
    return port if 1 <= port <= 65535 else None


def _safe_process_iter() -> Iterable[Any]:
    try:
        import psutil  # noqa: PLC0415 - optional in a bare standalone install
    except ImportError:
        return []
    try:
        # Only pid/name here: asking psutil for cmdline/exe for EVERY process on Windows
        # measured ~34 s (it opens each process). The name list is cached and fast; the few
        # matching processes are then inspected individually (milliseconds).
        return psutil.process_iter(["pid", "name"])
    except Exception:  # noqa: BLE001 - a permission race must not break status
        return []


def running_processes(exe_hint: str = "") -> list[AppProcess]:
    """Every running instance of *this* app (matched by name and, when known, by exe path)."""
    wanted_exe = (exe_hint or "").strip().lower()
    found: list[AppProcess] = []
    for proc in _safe_process_iter():
        info = getattr(proc, "info", {}) or {}
        name = str(info.get("name") or "").lower()
        if name != _PROCESS_NAME:
            continue
        try:
            pid = int(info.get("pid") or 0)
            exe = str(proc.exe() or "")
            cmdline = [str(part) for part in (proc.cmdline() or [])]
            parent_pid = int(proc.ppid() or 0)
        except Exception:  # noqa: BLE001 - a process exiting mid-scan is normal
            continue
        if wanted_exe and exe and os.path.normcase(exe.lower()) != os.path.normcase(wanted_exe):
            continue
        found.append(
            AppProcess(
                pid=pid,
                name=str(info.get("name") or ""),
                exe=exe,
                cmdline=cmdline,
                parent_pid=parent_pid,
            )
        )
    return sorted(found, key=lambda item: item.pid)


def main_process(processes: list[AppProcess] | None = None) -> AppProcess | None:
    """The Electron main process: it owns the single-instance lock and the debug port."""
    procs = processes if processes is not None else running_processes()
    mains = [proc for proc in procs if proc.is_main()]
    with_port = [proc for proc in mains if proc.cdp_port]
    if with_port:
        return with_port[0]
    return mains[0] if mains else (procs[0] if procs else None)


# ── app settings (api.port / api.enabled / api.authRequired) ─────────────────


def settings_path(user_data: Path | None = None) -> Path:
    return (user_data or default_user_data_dir()) / "app-settings.yml"


def read_api_settings(user_data: Path | None = None) -> dict[str, Any]:
    """Parse the small ``api:`` block from ``app-settings.yml`` without a YAML dependency.

    The app writes this file itself (fixed two-space indentation). A missing or malformed
    file is reported as ``configured=False`` rather than guessed: the plugin then falls back
    to the default port *and says so*.
    """
    path = settings_path(user_data)
    result: dict[str, Any] = {
        "path": str(path),
        "configured": False,
        "enabled": False,
        "port": DEFAULT_API_PORT,
        "auth_required": False,
        "error": "",
    }
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        result["error"] = f"could not read app settings: {exc}"
        return result
    in_api = False
    seen_api = False
    for line in lines:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line.startswith((" ", "\t")):
            in_api = line.strip() == "api:"
            if in_api:
                seen_api = True
            continue
        if not in_api:
            continue
        key, _, raw = line.strip().partition(":")
        key = key.strip()
        value = raw.strip().strip("'\"")
        if key == "enabled":
            result["enabled"] = value.lower() == "true"
        elif key == "port":
            try:
                port = int(value)
            except ValueError:
                result["error"] = f"api.port is not a number: {value!r}"
                continue
            if not API_PORT_MIN <= port <= API_PORT_MAX:
                result["error"] = (
                    f"api.port {port} is outside the app's supported "
                    f"{API_PORT_MIN}-{API_PORT_MAX} range; the app falls back to {DEFAULT_API_PORT}"
                )
                continue
            result["port"] = port
        elif key == "authRequired":
            result["auth_required"] = value.lower() == "true"
    result["configured"] = bool(seen_api)
    return result


def devtools_active_port(user_data: Path | None = None) -> int | None:
    """Read Chromium's ``DevToolsActivePort`` (written when the app exposes CDP)."""
    path = (user_data or default_user_data_dir()) / "DevToolsActivePort"
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    if not lines:
        return None
    try:
        port = int(lines[0].strip())
    except ValueError:
        return None
    return port if 1 <= port <= 65535 else None


# ── endpoint liveness (never a port number alone) ───────────────────────────


def tcp_accepts(port: int, host: str = "127.0.0.1", timeout: float = 0.4) -> bool:
    """Something is listening on the port (not the same as "the app answers")."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def http_json(url: str, timeout: float = 1.5) -> dict[str, Any] | None:
    """GET a loopback JSON document, or ``None``. Never raises, never leaves loopback."""
    if not is_loopback_url(url):
        return None
    try:
        with open_loopback(url, timeout=timeout) as response:
            raw = response.read()
    except (urllib.error.URLError, OSError, ValueError):
        return None
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


#: A proxy would break loopback control (and a system proxy silently swallows the request).
#: Every loopback call goes through one opener with proxies disabled — deterministic on a
#: machine that has a corporate/system proxy configured (this one does).
_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def open_loopback(url_or_request, timeout: float = 1.5):
    """Open a loopback URL with proxies disabled. The caller closes the response."""
    return _LOOPBACK_OPENER.open(url_or_request, timeout=timeout)


def is_loopback_url(url: str) -> bool:
    """Binding rule: every endpoint NAVIG talks to for this app must be loopback."""
    from urllib.parse import urlsplit  # noqa: PLC0415 - tiny, keeps import surface small

    try:
        parsed = urlsplit(str(url).strip())
    except ValueError:
        return False
    if parsed.scheme.lower() not in {"http", "https", "ws", "wss"}:
        return False
    host = (parsed.hostname or "").strip("[]").lower()
    return host in {"127.0.0.1", "localhost", "::1"}


def cdp_version(port: int, timeout: float = 1.5) -> dict[str, Any] | None:
    return http_json(f"http://127.0.0.1:{port}/json/version", timeout=timeout)


def cdp_is_app(port: int, timeout: float = 1.5) -> bool:
    """Prove the CDP endpoint is this app by its User-Agent, never by the port."""
    info = cdp_version(port, timeout=timeout)
    return bool(info) and UA_MARKER.lower() in str(info.get("User-Agent", "")).lower()


def api_root(port: int, timeout: float = 1.5) -> dict[str, Any] | None:
    return http_json(f"http://127.0.0.1:{port}/", timeout=timeout)


def api_is_app(port: int, timeout: float = 1.5) -> bool:
    info = api_root(port, timeout=timeout)
    return bool(info) and API_NAME_MARKER in str(info.get("name", "")).lower()


def port_owner_hint(port: int) -> str:
    """Best-effort description of who holds a port, for honest diagnostics."""
    try:
        from navig_browser import targets  # noqa: PLC0415 - reuse NAVIG's CDP ownership probe
    except ImportError:
        return ""
    try:
        for row in targets.list_debug_browsers():
            if int(row.get("port") or 0) == port:
                return f"{row.get('app') or 'unknown'} (pid {row.get('pid')})"
    except Exception:  # noqa: BLE001 - ownership is a diagnostic, never load-bearing
        return ""
    return ""


# ── assembled local status (no network beyond loopback probes) ──────────────


def local_status() -> dict[str, Any]:
    """What can be proven locally: install, process, ports. Transport health is the service."""
    exe = find_exe()
    identity = exe_identity(exe) if exe else ExeIdentity(path="", exists=False)
    processes = running_processes(str(exe) if exe else "")
    main = main_process(processes)
    user_data = default_user_data_dir()
    api = read_api_settings(user_data)
    devtools_port = devtools_active_port(user_data)
    cdp_port = main.cdp_port if main else None
    if cdp_port is None and devtools_port:
        cdp_port = devtools_port
    return {
        "installed": bool(exe and Path(exe).exists()),
        "exe": identity.as_dict(),
        "user_data_dir": str(user_data),
        "running": bool(processes),
        "processes": [proc.as_dict() for proc in processes],
        "main_pid": main.pid if main else None,
        "cdp": {
            "port": cdp_port,
            "listening": tcp_accepts(cdp_port) if cdp_port else False,
            "app_verified": cdp_is_app(cdp_port) if cdp_port else False,
            "devtools_active_port": devtools_port,
        },
        "api": {
            **api,
            "listening": tcp_accepts(api["port"]),
            "app_verified": api_is_app(api["port"]),
        },
    }


def port_free(port: int) -> bool:
    """True when nothing listens on the port (used to explain collisions, never to launch)."""
    return not tcp_accepts(port)


def listening_addresses(port: int) -> list[str]:
    """Bind addresses for a listening port — the honest answer to "is this loopback-only?"

    ``psutil.net_connections`` needs no elevation for a same-user listener on Windows. An
    empty list means "could not tell", which doctor reports as unverified rather than safe.
    """
    addresses: list[str] = []
    try:
        import psutil  # noqa: PLC0415
    except ImportError:
        return addresses
    try:
        connections = psutil.net_connections(kind="tcp")
    except Exception:  # noqa: BLE001 - permission/edge case → unverified
        return addresses
    for connection in connections:
        try:
            if int(connection.laddr.port) == int(port) and connection.status == psutil.CONN_LISTEN:
                host = str(connection.laddr.ip)
                if host not in addresses:
                    addresses.append(host)
        except Exception:  # noqa: BLE001
            continue
    return addresses


def exposure(port: int) -> dict[str, Any]:
    """Classify a listener's reachability: loopback / any-interface / unknown."""
    addresses = listening_addresses(port)
    wildcard = {"0.0.0.0", "::", ""}
    if not addresses:
        return {"verified": False, "addresses": [], "scope": "unknown", "loopback_only": False}
    loopback_hosts = {"127.0.0.1", "::1", "localhost"}
    loopback_only = all(address in loopback_hosts for address in addresses)
    scope = "loopback" if loopback_only else ("any-interface" if wildcard & set(addresses) else "non-loopback")
    return {
        "verified": True,
        "addresses": addresses,
        "scope": scope,
        "loopback_only": loopback_only,
    }


def wait_until(predicate, *, timeout: float, interval: float = 0.25) -> bool:
    """Bounded poll helper — the only waiting primitive the plugin uses."""
    deadline = time.monotonic() + max(0.0, timeout)
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False
