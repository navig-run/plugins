"""navig-tv — full control of an Android TV / Fire TV over ADB.

ADB is the supported remote-control path for Fire TV and Android TV (no vendor cloud, no scraping):
once the TV has *ADB debugging* enabled and the PC is authorized, the whole remote is a key event
away — power/wake, d-pad, media keys, text search, launching apps, volume and screenshots.

The plugin finds the `adb` binary (env → NAVIG's platform-tools → the Android SDK), picks a device
(explicit serial, `NAVIG_TV`, configured default, or the first network device) and runs one command
per call. Nothing here changes a device it was not pointed at.
"""

from __future__ import annotations

import concurrent.futures
import os
import re
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

KEYS: dict[str, int] = {
    "home": 3, "back": 4, "select": 23, "ok": 23, "up": 19, "down": 20, "left": 21, "right": 22,
    "power": 26, "wake": 224, "sleep": 223, "menu": 82, "search": 84, "info": 165,
    "play_pause": 85, "play": 126, "pause": 127, "stop": 86, "next": 87, "prev": 88,
    "rewind": 89, "forward": 90, "volume_up": 24, "volume_down": 25, "mute": 164,
    "tv_input": 178, "settings": 176, "delete": 67, "enter": 66,
}

APPS: dict[str, str] = {
    "youtube": "com.amazon.firetv.youtube",
    "prime": "com.amazon.avod.thirdpartyclient",
    "primevideo": "com.amazon.avod.thirdpartyclient",
    "netflix": "com.netflix.ninja",
    "disney": "com.disney.disneyplus",
    "disneyplus": "com.disney.disneyplus",
    "plex": "com.plexapp.android",
    "spotify": "com.spotify.tv.android",
    "kodi": "org.xbmc.kodi",
    "launcher": "com.amazon.tv.launcher",
}

REMOTE_PORT = 5555


class TvError(RuntimeError):
    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.hint = hint


def tools_dir() -> Path:
    """Where NAVIG keeps its own copy of platform-tools on this system."""
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "navig"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "navig"
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "navig"


def install_adb() -> Path:
    """Download Google's platform-tools for this system; returns the adb it holds."""
    import io  # noqa: PLC0415 - only this command needs them
    import urllib.request  # noqa: PLC0415
    import zipfile  # noqa: PLC0415

    system = {"win32": "windows", "darwin": "darwin"}.get(sys.platform, "linux")
    url = f"https://dl.google.com/android/repository/platform-tools-latest-{system}.zip"
    destination = tools_dir()
    try:
        with urllib.request.urlopen(url, timeout=120) as response:  # noqa: S310 - fixed host
            zipfile.ZipFile(io.BytesIO(response.read())).extractall(destination)
    except (OSError, zipfile.BadZipFile) as exc:
        raise TvError(f"could not download platform-tools: {str(exc)[:160]}") from exc
    adb = destination / "platform-tools" / ("adb.exe" if system == "windows" else "adb")
    if not adb.exists():
        raise TvError("the download holds no adb", "install the package adb of your system")
    adb.chmod(0o755)  # a zip does not carry the executable bit through extractall
    return adb


def adb_path() -> str:
    """Locate adb: env → NAVIG's platform-tools → the Android SDK on this machine."""
    candidates: list[str] = []
    override = os.environ.get("NAVIG_ADB", "").strip()
    if override:
        candidates.append(override)
    candidates += [
        str(Path(os.environ.get("LOCALAPPDATA", "")) / "navig" / "platform-tools" / "adb.exe"),
        str(Path.home() / "AppData" / "Local" / "Android" / "Sdk" / "platform-tools" / "adb.exe"),
        str(Path(os.environ.get("PROGRAMFILES", "C:/Program Files")) / "Android" / "platform-tools" / "adb.exe"),
        str(tools_dir() / "platform-tools" / "adb"),
        "/usr/bin/adb",
    ]
    for candidate in candidates:
        if Path(candidate).exists():
            return candidate
    found = shutil.which("adb")
    if found:
        return found
    raise TvError(
        "adb is not installed",
        "install Android platform-tools (adb) or set NAVIG_ADB to its path; "
        "`navig tv install-adb` downloads the official build",
    )


def _run(adb: str, args: list[str], *, timeout: float = 30.0, serial: str = "") -> str:
    command = [adb]
    if serial:
        command += ["-s", serial]
    command += args
    try:
        result = subprocess.run(  # noqa: S603 - fixed adb binary
            command, capture_output=True, text=True, timeout=timeout, check=False,
            encoding="utf-8", errors="replace",
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise TvError(f"adb failed: {str(exc)[:160]}") from exc
    output = (result.stdout or "") + (result.stderr or "")
    if result.returncode != 0:
        raise TvError(f"adb error: {output.strip()[:300]}")
    return output


def parse_devices(output: str) -> list[dict[str, str]]:
    """`adb devices -l` → [{serial, state, model, device}]."""
    devices: list[dict[str, str]] = []
    for line in (output or "").splitlines():
        line = line.strip()
        if not line or line.startswith("List of devices") or line.startswith("*"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        entry = {"serial": parts[0], "state": parts[1]}
        for token in parts[2:]:
            if ":" in token:
                key, value = token.split(":", 1)
                if key in ("model", "device", "product", "transport_id"):
                    entry[key] = value.replace("_", " ")
        devices.append(entry)
    return devices


def _config_value(key: str) -> str:
    node: Any = None
    candidates = [Path(os.environ.get("NAVIG_CONFIG_DIR", "")) / "config.yaml"] if os.environ.get("NAVIG_CONFIG_DIR") else []
    candidates.append(Path.home() / ".navig" / "config.yaml")
    for path in candidates:
        try:
            import yaml  # noqa: PLC0415 - ships with navig core
        except ImportError:  # pragma: no cover
            yaml = None
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        if yaml is not None:
            try:
                node = yaml.safe_load(text) or {}
            except Exception:  # noqa: BLE001
                node = {}
            break
    if not isinstance(node, dict):
        return ""
    for part in key.split("."):
        if not isinstance(node, dict) or part not in node:
            return ""
        node = node[part]
    return str(node) if node is not None else ""


def configured_serial() -> str:
    return os.environ.get("NAVIG_TV", "").strip() or _config_value("tv.device").strip()


def devices(adb: str) -> list[dict[str, str]]:
    return parse_devices(_run(adb, ["devices", "-l"]))


def pick_serial(listed: list[dict[str, str]], preferred: str = "") -> str:
    """Explicit serial or NAVIG_TV wins; else the first authorized network/TV device."""
    wanted = (preferred or configured_serial()).strip()
    if wanted:
        for device in listed:
            if device["serial"] == wanted:
                return wanted
        raise TvError(f"no device with serial {wanted!r}", "run `navig tv devices`")
    network = [d for d in listed if d.get("state") == "device" and (":" in d["serial"])]
    # Prefer a TV: Fire TV / Android TV models, else the classic ADB port 5555.
    tv_like = [d for d in network
               if str(d.get("model", "")).lower().startswith(("aft", "fire"))
               or d.get("serial", "").endswith(":5555")]
    for group in (tv_like, [d for d in network if d.get("serial", "").endswith(":5555")], network):
        if group:
            return group[0]["serial"]
    authorized = [d for d in listed if d.get("state") == "device"]
    if authorized:
        return authorized[0]["serial"]
    if listed:
        raise TvError("the TV is connected but not authorized",
                      "on the TV, accept the USB debugging prompt (Settings → My Fire TV → Developer Options)")
    raise TvError("no TV is connected",
                  "`navig tv discover` finds a TV on the LAN, then `navig tv connect <ip>`")


def key_name(name: str) -> int:
    key = str(name or "").strip().lower().replace("-", "_").replace(" ", "_")
    if key in KEYS:
        return KEYS[key]
    if key.isdigit():
        return int(key)
    raise TvError(f"unknown key {name!r}", "keys: " + ", ".join(sorted(KEYS)))


def press(adb: str, name: str, *, serial: str = "") -> dict[str, Any]:
    code = key_name(name)
    _run(adb, ["shell", "input", "keyevent", str(code)], serial=serial)
    return {"ok": True, "key": name, "code": code, "serial": serial}


def text(adb: str, value: str, *, serial: str = "") -> dict[str, Any]:
    if not str(value or "").strip():
        raise TvError("nothing to type")
    escaped = str(value).replace(" ", "%s")
    _run(adb, ["shell", "input", "text", escaped], serial=serial)
    return {"ok": True, "typed": value, "serial": serial}


def _local_subnet() -> str:
    """The machine's /24 prefix, so discovery follows the network it is actually on."""
    import socket as socketmod

    sock = socketmod.socket(socketmod.AF_INET, socketmod.SOCK_DGRAM)
    try:
        sock.connect(("192.0.2.1", 80))  # documentation address: no packet leaves
        ip = sock.getsockname()[0]
    except OSError:
        ip = "192.0.2.1"
    finally:
        sock.close()
    return ip.rsplit(".", 1)[0] + "."


def discover(timeout: float = 0.4, subnet: str = "") -> list[str]:
    """Scan the local /24 (or NAVIG_TV_SUBNET) for hosts with TCP 5555 open."""
    prefix = subnet or os.environ.get("NAVIG_TV_SUBNET", "").strip() or _local_subnet()
    if not prefix.endswith("."):
        prefix += "."
    hosts: list[str] = [f"{prefix}{i}" for i in range(1, 255)]
    found: list[str] = []

    def probe(host: str) -> bool:
        sock = socket.socket()
        sock.settimeout(timeout)
        try:
            return sock.connect_ex((host, REMOTE_PORT)) == 0
        finally:
            sock.close()

    with concurrent.futures.ThreadPoolExecutor(max_workers=128) as pool:
        for host, ok in zip(hosts, pool.map(probe, hosts)):
            if ok:
                found.append(host)
    return found


def connect(adb: str, host: str) -> dict[str, Any]:
    address = host if ":" in host else f"{host}:{REMOTE_PORT}"
    _run(adb, ["connect", address], timeout=20)
    listed = devices(adb)
    for device in listed:
        if device["serial"] == address:
            return {"ok": device["state"] == "device", "serial": address, "state": device["state"]}
    return {"ok": False, "serial": address, "state": "connecting",
            "note": "accept the debug prompt on the TV if asked"}


def state(adb: str, *, serial: str = "") -> dict[str, Any]:
    power = _run(adb, ["shell", "dumpsys", "power"], serial=serial)
    display = next((line.strip() for line in power.splitlines() if "Display Power" in line), "")
    model = _run(adb, ["shell", "getprop", "ro.product.model"], serial=serial).strip()
    activity = _run(adb, ["shell", "dumpsys", "activity", "activities"], serial=serial)
    current = ""
    for line in activity.splitlines():
        if "mResumedActivity" in line or "topResumedActivity" in line:
            current = line.split("u0 ", 1)[-1].strip().split(" ")[0]
            break
    return {"ok": True, "serial": serial, "model": model, "display": display,
            "awake": "state=ON" in display, "current_app": current}


def apps(adb: str, *, serial: str = "") -> list[str]:
    output = _run(adb, ["shell", "pm", "list", "packages"], serial=serial)
    return sorted(line.replace("package:", "").strip() for line in output.splitlines()
                  if line.startswith("package:"))


def launch(adb: str, target: str, *, serial: str = "") -> dict[str, Any]:
    """Launch an app by friendly name or package (`monkey` accepts every launcher)."""
    package = APPS.get(str(target or "").strip().lower(), str(target or "").strip())
    if not package:
        raise TvError("name an app or package")
    if not re.fullmatch(r"[A-Za-z0-9_.]+", package):  # it reaches a shell on the TV
        raise TvError(f"{target!r} is not an app NAVIG knows, nor a package name",
                      "known apps: " + ", ".join(sorted(APPS)))
    _run(adb, ["shell", "monkey", "-p", package, "-c", "android.intent.category.LAUNCHER", "1"],
         serial=serial)
    return {"ok": True, "package": package, "serial": serial}


_VOLUME = re.compile(r"volume is (\d+) in range \[(\d+)\.\.(\d+)\]")


def volume(adb: str, level: float | None = None, *, serial: str = "") -> float | None:
    """Read the media volume (0.0-1.0), or set it. None when this TV does not report one:
    many sticks leave volume to the television, which only knows up and down."""
    for tool in ("cmd media_session volume", "media volume"):  # Android 11 and later, then older
        try:
            found = _VOLUME.search(_run(adb, ["shell", f"{tool} --stream 3 --get"],
                                        serial=serial))
        except TvError:
            continue
        if not found:
            continue
        now, low, high = (int(part) for part in found.groups())
        if high <= low:
            continue
        if level is None:
            return round((now - low) / (high - low), 2)
        wanted = low + round(min(max(level, 0.0), 1.0) * (high - low))
        _run(adb, ["shell", f"{tool} --show --stream 3 --set {wanted}"], serial=serial)
        return round((wanted - low) / (high - low), 2)
    return None


def screenshot(adb: str, *, serial: str = "", out: Path | None = None) -> dict[str, Any]:
    command = [adb] + (["-s", serial] if serial else []) + ["exec-out", "screencap", "-p"]
    try:
        result = subprocess.run(command, capture_output=True, timeout=30, check=False)  # noqa: S603
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise TvError(f"adb screenshot failed: {str(exc)[:160]}") from exc
    if result.returncode != 0 or not result.stdout:
        raise TvError("the TV returned no screenshot")
    if out is None:
        out = Path(os.environ.get("TEMP", ".")) / "navig-tv.png"
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(result.stdout)
    return {"ok": True, "path": str(out), "bytes": len(result.stdout), "serial": serial}
