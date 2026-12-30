"""Passive Wi-Fi survey — adapters, access points and client stations.

Why this lives beside ``wifi.py``: the owner's **Alfa AWUS036ACHM** (MediaTek MT7610U,
USB ``0e8d:7610``) only appears to Windows as a normal ``Wi-Fi 2`` adapter, and Windows
refuses ``netsh wlan show networks`` without Location/elevation. Monitor mode only works
inside the Kali VM, where ``mt76x0u`` + ``airmon-ng`` give ``wlan0mon``. This module keeps
that split explicit:

* **local** — on Linux, ``iw dev`` → ``airmon-ng`` (only if no monitor interface exists)
  → ``airodump-ng --band <band> --output-format csv`` for N seconds, then parse;
* **vm** — on Windows (or anywhere ``vmrun`` exists), run the same shell script in a
  configured VMware guest via ``vmrun``, copy the CSV back, parse it; the guest password
  and sudo password come from ``NAVIG_VM_PASSWORD`` (never YAML, never printed);
* no backend — a Windows box without a configured VM gets the exact boundary and the
  commands that fix it, not a pretend scan.

**Privacy by default:** station MACs are redacted into stable per-run tokens (vendor
prefix kept) and probed SSIDs are hidden unless ``--identifiers`` / ``--probes`` are asked
for; AP SSIDs/BSSIDs are beacon data and stay visible.

**Safety: passive receive only.** The generated script never deauthenticates, injects,
captures handshakes, or writes to a network; it runs ``airodump-ng`` in its default
listen-only mode and stops the monitor interface it started. A station seen in probe
requests is *visible*, not associated and certainly not controllable.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import textwrap
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import yaml

from navig_home import discovery, paths
from navig_home.errors import HomeError, NotConfigured, UsageError
from navig_home.providers.base import ProviderError

DEFAULT_SECONDS = 30
MIN_SECONDS = 5
MAX_SECONDS = 600
DEFAULT_BAND = "abg"
VALID_BANDS = ("a", "b", "g", "ab", "ag", "bg", "abg")
VM_PASSWORD_ENV = "NAVIG_VM_PASSWORD"
VM_DIR = "wifi-vm.yaml"
GUEST_ROOT = "/tmp/navig-survey"
PASSIVE_NOTE = ("passive receive only — no deauthentication, injection or handshake "
                "capture; SSIDs and client probes are observations, not association or "
                "control")
VM_BOUNDARY = (
    "Windows cannot run a Wi-Fi survey: it blocks WLAN scans without Location permission "
    "or elevation, and monitor mode needs the Alfa passed to the Kali VM. Configure the "
    "VM once: `navig home wifi vm config --vmx <path.vmx> --user kali`, then "
    "`navig home wifi vm start` and retry `navig home wifi survey --backend vm`")

Runner = Callable[..., Any]
_VMRUN_CANDIDATES = (
    r"C:\Program Files (x86)\VMware\VMware Workstation\vmrun.exe",
    r"C:\Program Files\VMware\VMware Workstation\vmrun.exe",
)
_MAC_RE = re.compile(r"^(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")


# ── small helpers ────────────────────────────────────────────────────────


def _run(command: list[str], *, timeout: float = 60.0,
         input_text: str | None = None) -> Any:
    try:
        return subprocess.run(  # noqa: S603 - fixed, operator-local commands only
            command, capture_output=True, text=True, timeout=timeout,
            input=input_text, encoding="utf-8", errors="replace")
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ProviderError(f"could not run {command[0]}: {str(exc)[:160]}",
                            "check that the program is installed and on PATH") from exc


def on_windows() -> bool:
    """OS check isolated so tests can exercise both branches without patching os."""
    return os.name == "nt"


def validate_seconds(seconds: Any) -> int:
    try:
        value = int(seconds)
    except (TypeError, ValueError) as exc:
        raise UsageError(f"--seconds must be a whole number, got {seconds!r}") from exc
    if value < MIN_SECONDS or value > MAX_SECONDS:
        raise UsageError(
            f"--seconds must be between {MIN_SECONDS} and {MAX_SECONDS}, got {value}",
            "a survey is a bounded passive listen; use a separate longer run if needed")
    return value


def validate_band(band: str) -> str:
    value = str(band or "").strip().lower()
    if value not in VALID_BANDS:
        raise UsageError(
            f"--band {band!r} is not supported",
            f"one of: {', '.join(VALID_BANDS)} (airodump-ng letters: a=5 GHz, "
            "b/g=2.4 GHz)")
    return value


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


# ── channel / security / station parsing ─────────────────────────────────


def band_for_channel(channel: Any) -> str:
    """The band a 802.11 channel belongs to (2.4 / 5 / 6 GHz)."""
    value = _int(channel, -1)
    if 1 <= value <= 14:
        return "2.4GHz"
    if 32 <= value <= 177:
        return "5GHz"
    if 178 <= value <= 233:
        return "6GHz"
    return ""


def security_label(privacy: str, cipher: str = "", auth: str = "") -> str:
    """Turn airodump's Privacy/Cipher/Authentication trio into a readable label."""
    value = str(privacy or "").strip().upper()
    if not value or value in ("OPN", "OPEN", "NONE"):
        return "Open"
    if "WEP" in value:
        return "WEP"
    parts: list[str] = []
    if "WPA3" in value:
        parts.append("WPA3")
    if "WPA2" in value:
        parts.append("WPA2")
    if "WPA" in value and not parts:
        parts.append("WPA")
    label = "/".join(parts) or value.replace(" ", "/")
    if "ENTERPRISE" in value:
        return label + " Enterprise"
    auth_value = str(auth or "").upper()
    if "MGT" in auth_value or "802.1X" in auth_value or "ENTERPRISE" in auth_value:
        label += " Enterprise"
    elif "SAE" in auth_value and "WPA3" in label:
        label += " SAE"
    return label


def vendor_for(mac: str) -> str:
    if not _MAC_RE.match(str(mac or "").upper()):
        return ""
    try:
        return discovery.vendor_for(mac)
    except Exception:  # noqa: BLE001 - a vendor lookup must never break a survey
        return ""


def _split_sections(text: str) -> tuple[list[list[str]], list[list[str]]]:
    """Split airodump's CSV into its AP block and its station block."""
    body = str(text or "").lstrip("\ufeff")
    rows = list(csv.reader(io.StringIO(body)))
    ap_rows: list[list[str]] = []
    station_rows: list[list[str]] = []
    section = ""
    for row in rows:
        first = (row[0] if row else "").strip().lower()
        if first == "bssid":
            section = "ap"
            continue
        if first == "station mac":
            section = "station"
            continue
        if not any(str(cell).strip() for cell in row):
            continue
        if section == "ap":
            ap_rows.append(row)
        elif section == "station":
            station_rows.append(row)
    return ap_rows, station_rows


def parse_access_points(text: str, *, band: str = DEFAULT_BAND) -> list[dict[str, Any]]:
    """Parse the AP section of an ``airodump-ng`` CSV (malformed rows are skipped)."""
    rows, _stations = _split_sections(text)
    found: list[dict[str, Any]] = []
    for row in rows:
        cells = [str(cell).strip() for cell in row]
        if len(cells) < 14:
            continue
        bssid = cells[0].upper()
        if not _MAC_RE.match(bssid) or bssid == "00:00:00:00:00:00":
            continue
        channel = _int(cells[3], 0)
        if channel <= 0:
            continue
        essid = cells[13]
        hidden = not essid
        rssi = _int(cells[8], -100)
        beacons = _int(cells[9], 0)
        if rssi == -1 and beacons == 0:
            continue  # airodump's "not measured yet" row, not a real AP signal
        ap = {
            "ssid": essid or "<hidden>",
            "hidden": hidden,
            "bssid": bssid,
            "channel": channel,
            "band": band_for_channel(channel) or (band and "2.4GHz"),
            "rssi": rssi,
            "privacy": cells[5],
            "cipher": cells[6],
            "auth": cells[7],
            "security": security_label(cells[5], cells[6], cells[7]),
            "beacons": beacons,
            "iv": _int(cells[10], 0),
            "first_seen": cells[1],
            "last_seen": cells[2],
            "vendor": vendor_for(bssid),
        }
        found.append(ap)
    return sorted(found, key=lambda ap: (-int(ap["rssi"]), str(ap["bssid"])))


def parse_stations(text: str) -> list[dict[str, Any]]:
    """Parse the station section of an ``airodump-ng`` CSV."""
    _aps, rows = _split_sections(text)
    found: list[dict[str, Any]] = []
    for row in rows:
        cells = [str(cell).strip() for cell in row]
        if len(cells) < 6:
            continue
        mac = cells[0].upper()
        if not _MAC_RE.match(mac) or mac == "00:00:00:00:00:00":
            continue
        probed_raw = cells[6] if len(cells) > 6 else ""
        probed = [name.strip() for name in probed_raw.split(",") if name.strip()]
        found.append({
            "mac": mac,
            "vendor": vendor_for(mac),
            "rssi": _int(cells[3], -100),
            "packets": _int(cells[4], 0),
            "associated_bssid": cells[5].upper() if _MAC_RE.match(cells[5].upper()) else "",
            "probed_ssids": probed,
            "first_seen": cells[1],
            "last_seen": cells[2],
        })
    return sorted(found, key=lambda station: (-int(station["rssi"]), str(station["mac"])))


def summarize(aps: list[dict[str, Any]], stations: list[dict[str, Any]]) -> dict[str, Any]:
    bands: dict[str, int] = {}
    security: dict[str, int] = {}
    for ap in aps:
        bands[ap["band"]] = bands.get(ap["band"], 0) + 1
        security[ap["security"]] = security.get(ap["security"], 0) + 1
    return {
        "access_points": len(aps),
        "stations": len(stations),
        "hidden": sum(1 for ap in aps if ap["hidden"]),
        "open": sum(1 for ap in aps if ap["security"] == "Open"),
        "by_band": dict(sorted(bands.items())),
        "by_security": dict(sorted(security.items(), key=lambda item: (-item[1],
                                                                       item[0]))),
        "associated_stations": sum(1 for station in stations
                                   if station["associated_bssid"]),
    }


# ── privacy: identifiers and probes are opt-in ──────────────────────────


def redact_mac(mac: str, salt: str) -> str:
    """A stable per-run token that keeps the vendor prefix but hides the device.

    ``aa:bb:cc:12:34:56`` + salt → ``aa:bb:cc:<hash>:<hash>:<hash>``. The OUI is
    visible anyway (it is in every beacon) and lets the vendor column stay useful; the
    device-specific half is unlinkable without this run's salt.
    """
    value = str(mac or "").upper()
    if not _MAC_RE.match(value):
        return "**:**:**:**:**:**"
    prefix = value[:8].lower()
    digest = hashlib.sha256(f"{salt}:{value}".encode()).hexdigest()
    tail = ":".join(digest[index:index + 2] for index in range(0, 6, 2))
    return f"{prefix}:{tail}"


def station_privacy(stations: list[dict[str, Any]], *, identifiers: bool = False,
                    probes: bool = False, salt: str = "") -> list[dict[str, Any]]:
    """Apply the default redaction policy to parsed stations.

    Identifiers off (the default): device MACs become per-run stable hashes (vendor
    prefix kept). Probes off (the default): probed SSIDs are withheld, but the count is
    still shown so an operator knows a client was looking for something.
    """
    if not stations:
        return []
    active_salt = "" if identifiers else (salt or secrets.token_hex(8))
    rows: list[dict[str, Any]] = []
    for station in stations:
        row = dict(station)
        row["probed_count"] = len(station.get("probed_ssids") or [])
        row["probes_visible"] = bool(probes)
        if not identifiers:
            row["mac"] = redact_mac(str(station.get("mac") or ""), active_salt)
        if not probes:
            row["probed_ssids"] = []
        rows.append(row)
    return rows


def safety_payload(*, identifiers: bool = False, probes: bool = False) -> dict[str, Any]:
    return {
        "passive_only": True,
        "note": PASSIVE_NOTE,
        "identifiers": "full" if identifiers else "redacted",
        "probes": bool(probes),
    }


def privacy_notice(*, identifiers: bool = False, probes: bool = False) -> str:
    """The one-line human notice shown above every survey/monitor table."""
    if identifiers:
        parts = ["passive receive only", "station identifiers visible"]
    else:
        parts = ["passive receive only",
                 "station identifiers redacted (--identifiers to show)"]
    if probes:
        parts.append("probed SSIDs visible")
    else:
        parts.append("probed SSIDs hidden (--probes to show)")
    return " · ".join(parts)


# ── capture script (pure, testable) ─────────────────────────────────────


def build_capture_script(*, seconds: int, band: str, iface: str = "",
                         root: str = GUEST_ROOT) -> str:
    """The passive guest/local script. It contains no secret and never injects.

    The sudo password, when one is needed, is read from ``.sudo`` beside the script and
    deleted by the EXIT trap; the monitor interface is stopped only when this script
    started it.
    """
    safe_iface = re.sub(r"[^A-Za-z0-9_.:-]", "", str(iface or ""))
    safe_band = re.sub(r"[^abg]", "", str(band or DEFAULT_BAND))
    safe_root = re.sub(r"[^A-Za-z0-9_./-]", "", str(root or GUEST_ROOT))
    return textwrap.dedent(f"""\
        #!/bin/bash
        exec > {safe_root}/run.out 2>&1
        set -u
        DIR={safe_root}
        IFACE="${{IFACE:-{safe_iface}}}"
        BAND="{safe_band}"
        DURATION={int(seconds)}
        OUT="$DIR/capture"
        mkdir -p "$DIR"
        SUDO_PASS=""
        if [ -f "$DIR/.sudo" ]; then IFS= read -r SUDO_PASS < "$DIR/.sudo"; fi
        if [ "$(id -u)" -eq 0 ]; then
            sudo_run() {{ "$@" ; }}
        else
            sudo_run() {{ printf '%s\\n' "$SUDO_PASS" | sudo -S "$@" 2>/dev/null ; }}
        fi
        STARTED=0
        MON=""
        find_monitor() {{
            iw dev 2>/dev/null | awk '/Interface/{{i=$2}} /type monitor/{{print i; exit}}'
        }}
        MON=$(find_monitor)
        if [ -z "$MON" ] && [ -n "$IFACE" ]; then
            sudo_run airmon-ng start "$IFACE" >/dev/null 2>&1
            STARTED=1
            MON=$(find_monitor)
        fi
        cleanup() {{
            if [ "$STARTED" = "1" ] && [ -n "$MON" ]; then
                sudo_run airmon-ng stop "$MON" >/dev/null 2>&1
            fi
            # Keep the result/log files until the host copies them; drop the secret
            # and the airodump working files.
            rm -f "$DIR/.sudo" "$DIR/run.sh" "$OUT"-*.csv 2>/dev/null
        }}
        trap cleanup EXIT INT TERM
        if [ -z "$MON" ]; then
            echo "NO_MONITOR iface=$IFACE"
            exit 3
        fi
        sudo_run timeout "$DURATION" airodump-ng "$MON" --band "$BAND" \\
            --output-format csv --write-interval 1 -w "$OUT" >/dev/null 2>&1
        RC=$?
        if [ -f "$OUT-01.csv" ]; then
            cp "$OUT-01.csv" "$DIR/result.csv"
            rm -f "$OUT"-*.csv
            echo "OK band=$BAND seconds=$DURATION"
            exit 0
        fi
        echo "NO_CSV rc=$RC"
        exit 4
        """)


# ── adapters ─────────────────────────────────────────────────────────────


def _powershell_adapters_script() -> str:
    return (
        "$adapters = @(Get-NetAdapter -Physical -ErrorAction SilentlyContinue | "
        "Select-Object Name,InterfaceDescription,Status,MacAddress,DriverVersion,PnPDeviceID); "
        "$pnp = @(Get-PnpDevice -Class Net -PresentOnly -ErrorAction SilentlyContinue | "
        "Select-Object FriendlyName,Status,InstanceId); "
        "@{adapters=$adapters; pnp=$pnp} | ConvertTo-Json -Compress -Depth 4"
    )


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def parse_windows_adapters(text: str) -> list[dict[str, Any]]:
    """Parse the PowerShell JSON from :func:`_powershell_adapters_script`."""
    try:
        data = json.loads(str(text or "").strip() or "{}")
    except ValueError:
        return []
    if not isinstance(data, dict):
        return []
    adapters = _as_list(data.get("adapters"))
    pnp = _as_list(data.get("pnp"))
    usb_ids: dict[str, str] = {}
    for entry in pnp:
        if not isinstance(entry, dict):
            continue
        instance = str(entry.get("InstanceId") or "")
        name = str(entry.get("FriendlyName") or "")
        match = re.search(r"VID_([0-9A-F]{4})&PID_([0-9A-F]{4})", instance.upper())
        if match:
            usb_ids[name] = f"{match.group(1)}:{match.group(2)}"
    result: list[dict[str, Any]] = []
    for entry in adapters:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("Name") or "").strip()
        description = str(entry.get("InterfaceDescription") or "").strip()
        pnp_id = str(entry.get("PnPDeviceID") or "").strip()
        text_value = f"{name} {description}".lower()
        wireless = any(word in text_value for word in
                       ("wi-fi", "wifi", "wireless", "wlan", "802.11", "alfa",
                        "mediatek"))
        match = re.search(r"VID_([0-9A-F]{4})&PID_([0-9A-F]{4})", pnp_id.upper())
        vid_pid = f"{match.group(1)}:{match.group(2)}" if match else usb_ids.get(name, "")
        alfa = vid_pid == "0E8D:7610" or "awus036" in text_value
        mac = str(entry.get("MacAddress") or "").strip()
        result.append({
            "name": name,
            "description": description,
            "status": str(entry.get("Status") or ""),
            "mac": mac,
            "driver": str(entry.get("DriverVersion") or ""),
            "pnp_id": pnp_id,
            "vid_pid": vid_pid,
            "wireless": wireless,
            "alfa": alfa,
            "vendor": vendor_for(mac) if _MAC_RE.match(mac.upper()) else "",
            "monitor": ("unknown on Windows — monitor mode needs the Kali VM"
                        if wireless else "not a wireless interface"),
        })
    return result


def parse_linux_adapters(iw_text: str, ethtool: dict[str, str] | None = None) -> list[dict]:
    """Parse ``iw dev`` and optional per-interface ``ethtool -i`` output."""
    ethtool = ethtool or {}
    interfaces: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    phy = ""
    for line in str(iw_text or "").splitlines():
        stripped = line.strip()
        if stripped.lower().startswith("phy#"):
            phy = stripped
            continue
        if stripped.lower().startswith("interface "):
            current = {"name": stripped.split(None, 1)[1].strip(), "phy": phy,
                       "type": "", "channel": ""}
            interfaces.append(current)
            continue
        if current is None:
            continue
        key, _, value = stripped.partition(" ")
        if key.lower() == "type":
            current["type"] = value.strip()
        elif key.lower() == "channel":
            current["channel"] = value.strip()
    for interface in interfaces:
        info = parse_ethtool(ethtool.get(interface["name"], ""))
        driver = info.get("driver", "")
        interface.update(info)
        if interface["type"].lower() == "monitor":
            interface["monitor"] = "supported (monitor interface active)"
        elif driver in ("mt76x0u", "mt76x2u", "8812au", "rtl88xxau", "rt2800usb"):
            interface["monitor"] = f"likely (driver {driver} supports monitor mode)"
        else:
            interface["monitor"] = "unknown (check the driver / Kali)"
        interface["alfa"] = driver == "mt76x0u"
        interface["wireless"] = True
        interface["vendor"] = vendor_for(interface.get("mac", "")) \
            if _MAC_RE.match(str(interface.get("mac", "")).upper()) else ""
    return interfaces


def parse_ethtool(text: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in str(text or "").splitlines():
        key, separator, value = line.partition(":")
        if separator:
            result[key.strip().lower()] = value.strip()
    return result


def windows_adapters(runner: Runner | None = None) -> list[dict[str, Any]]:
    run = runner or _run
    powershell = shutil.which("powershell") or shutil.which("pwsh")
    if not powershell:
        raise NotConfigured("PowerShell is not available", "install PowerShell / Windows")
    proc = run([powershell, "-NoProfile", "-NonInteractive", "-Command",
                _powershell_adapters_script()], timeout=30)
    if getattr(proc, "returncode", 1) != 0:
        raise ProviderError("Windows could not enumerate network adapters",
                            (getattr(proc, "stderr", "") or "").strip()[:160])
    return parse_windows_adapters(getattr(proc, "stdout", ""))


def linux_adapters(runner: Runner | None = None) -> list[dict[str, Any]]:
    run = runner or _run
    iw = shutil.which("iw")
    if not iw:
        raise NotConfigured("iw is not installed",
                            "install wireless-tools/iw — or use the VM backend on Windows")
    proc = run([iw, "dev"], timeout=15)
    if getattr(proc, "returncode", 1) != 0:
        raise ProviderError("could not read Wi-Fi interfaces", "run `iw dev` by hand")
    interfaces = parse_linux_adapters(getattr(proc, "stdout", ""))
    ethtool = shutil.which("ethtool")
    if ethtool:
        for interface in interfaces:
            info = run([ethtool, "-i", interface["name"]], timeout=10)
            if getattr(info, "returncode", 1) == 0:
                parsed = parse_ethtool(getattr(info, "stdout", ""))
                interface.update(parsed)
                if parsed.get("driver") == "mt76x0u":
                    interface["alfa"] = True
                    interface["monitor"] = "likely (driver mt76x0u supports monitor mode)"
    return interfaces


def adapters(*, runner: Runner | None = None) -> list[dict[str, Any]]:
    """Every wireless interface this OS can see, with an honest monitor-mode note."""
    if on_windows():
        return windows_adapters(runner)
    return linux_adapters(runner)


# ── VM configuration / lifecycle ────────────────────────────────────────


@dataclass
class VmConfig:
    vmx: str
    user: str = "kali"
    iface: str = "wlan0"

    def as_dict(self) -> dict[str, Any]:
        return {"vmx": self.vmx, "user": self.user, "iface": self.iface}


def vm_config_path(path: Path | None = None) -> Path:
    return Path(path) if path is not None else paths.wifi_vm_path()


def read_vm_config(path: Path | None = None) -> VmConfig | None:
    target = vm_config_path(path)
    try:
        text = target.read_text(encoding="utf-8")
    except (FileNotFoundError, OSError):
        return None
    if not text.strip():
        return None
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise HomeError(f"the Wi-Fi VM config at {target} is not valid YAML: "
                        f"{str(exc)[:160]}") from exc
    if not isinstance(data, dict) or not str(data.get("vmx") or "").strip():
        return None
    return VmConfig(
        vmx=str(data["vmx"]).strip(),
        user=str(data.get("user") or "kali").strip() or "kali",
        iface=str(data.get("iface") or "wlan0").strip() or "wlan0",
    )


def write_vm_config(config: VmConfig, path: Path | None = None) -> Path:
    target = vm_config_path(path)
    if not config.vmx.lower().endswith(".vmx"):
        raise UsageError("the VM path must point to a .vmx file",
                         "e.g. C:\\VMs\\kali\\kali.vmx")
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(target.parent, 0o700)
    except OSError:  # pragma: no cover - Windows advisory
        pass
    target.write_text(yaml.safe_dump(config.as_dict(), sort_keys=False),
                      encoding="utf-8")
    try:
        os.chmod(target, 0o600)
    except OSError:  # pragma: no cover - Windows advisory
        pass
    return target


def vm_password() -> str:
    value = os.environ.get(VM_PASSWORD_ENV, "").strip()
    if not value:
        raise NotConfigured(
            f"the Wi-Fi VM needs its guest/sudo password in {VM_PASSWORD_ENV}",
            "set it in the environment for the command only: "
            f"$env:{VM_PASSWORD_ENV}='…'; it is never written to YAML or printed")
    return value


def password_configured() -> bool:
    return bool(os.environ.get(VM_PASSWORD_ENV, "").strip())


def vmrun_path() -> str:
    override = os.environ.get("NAVIG_VMRUN", "").strip()
    if override:
        if not Path(override).exists():
            raise NotConfigured(f"NAVIG_VMRUN does not point to a file: {override}")
        return override
    for candidate in _VMRUN_CANDIDATES:
        if Path(candidate).exists():
            return candidate
    found = shutil.which("vmrun")
    if found:
        return found
    raise NotConfigured("vmrun was not found",
                        "install VMware Workstation/Fusion, or set NAVIG_VMRUN")


def _vmrun(args: list[str], *, runner: Runner | None = None,
           timeout: float = 60.0) -> Any:
    run = runner or _run
    return run([vmrun_path(), "-T", "ws", *args], timeout=timeout)


def _vmrun_list(runner: Runner | None = None) -> list[str]:
    proc = _vmrun(["list"], runner=runner, timeout=30)
    if getattr(proc, "returncode", 1) != 0:
        raise ProviderError(
            f"vmrun could not list VMs: {(getattr(proc, 'stderr', '') or '').strip()[:160]}",
            "check that VMware Workstation is installed and running")
    lines = str(getattr(proc, "stdout", "") or "").splitlines()
    return [line.strip() for line in lines if line.strip().lower().endswith(".vmx")]


def _same_vmx(left: str, right: str) -> bool:
    def normalized(value: str) -> str:
        return os.path.normcase(os.path.normpath(str(value or "")))

    return normalized(left) == normalized(right)


def vm_status(config: VmConfig | None = None, *, runner: Runner | None = None) -> dict:
    cfg = config or read_vm_config()
    if cfg is None:
        raise NotConfigured(
            "no Wi-Fi VM is configured",
            "navig home wifi vm config --vmx <path.vmx> --user kali "
            "(then set NAVIG_VM_PASSWORD for guest operations)")
    running = any(_same_vmx(cfg.vmx, path) for path in _vmrun_list(runner))
    return {
        "ok": True,
        "vmx": cfg.vmx,
        "vmx_exists": Path(cfg.vmx).exists(),
        "user": cfg.user,
        "iface": cfg.iface,
        "running": running,
        "vmrun": vmrun_path(),
        "password_set": password_configured(),
    }


def vm_start(config: VmConfig | None = None, *, runner: Runner | None = None) -> dict:
    cfg = config or read_vm_config()
    if cfg is None:
        raise NotConfigured("no Wi-Fi VM is configured",
                            "navig home wifi vm config --vmx <path.vmx> --user kali")
    if any(_same_vmx(cfg.vmx, path) for path in _vmrun_list(runner)):
        return {"ok": True, "started": False, "running": True, "vmx": cfg.vmx}
    proc = _vmrun(["start", cfg.vmx, "nogui"], runner=runner, timeout=120)
    if getattr(proc, "returncode", 1) != 0:
        raise ProviderError(
            f"vmrun could not start the VM: {(getattr(proc, 'stderr', '') or '').strip()[:180]}",
            "start it from VMware Workstation, then retry")
    return {"ok": True, "started": True, "running": True, "vmx": cfg.vmx}


def vm_stop(config: VmConfig | None = None, *, runner: Runner | None = None) -> dict:
    cfg = config or read_vm_config()
    if cfg is None:
        raise NotConfigured("no Wi-Fi VM is configured",
                            "navig home wifi vm config --vmx <path.vmx> --user kali")
    if not any(_same_vmx(cfg.vmx, path) for path in _vmrun_list(runner)):
        return {"ok": True, "stopped": False, "running": False, "vmx": cfg.vmx}
    proc = _vmrun(["stop", cfg.vmx, "soft"], runner=runner, timeout=120)
    if getattr(proc, "returncode", 1) != 0:
        raise ProviderError(
            f"vmrun could not stop the VM: {(getattr(proc, 'stderr', '') or '').strip()[:180]}",
            "stop it from VMware Workstation")
    return {"ok": True, "stopped": True, "running": False, "vmx": cfg.vmx}


# ── capture through the VM ──────────────────────────────────────────────


def _guest_credentials(cfg: VmConfig) -> tuple[str, str]:
    return cfg.user, vm_password()


def _copy_to_guest(cfg: VmConfig, host_path: Path, guest_path: str,
                   *, runner: Runner | None = None) -> None:
    user, password = _guest_credentials(cfg)
    proc = _vmrun(["-gu", user, "-gp", password, "copyFileFromHostToGuest", cfg.vmx,
                   str(host_path), guest_path], runner=runner, timeout=60)
    if getattr(proc, "returncode", 1) != 0:
        raise ProviderError(
            "could not copy the survey script into the VM",
            (getattr(proc, "stderr", "") or "").strip()[:160])


def _copy_from_guest(cfg: VmConfig, guest_path: str, host_path: Path,
                     *, runner: Runner | None = None) -> None:
    user, password = _guest_credentials(cfg)
    proc = _vmrun(["-gu", user, "-gp", password, "copyFileFromGuestToHost", cfg.vmx,
                   guest_path, str(host_path)], runner=runner, timeout=60)
    if getattr(proc, "returncode", 1) != 0:
        raise ProviderError(
            "could not copy the survey result out of the VM",
            (getattr(proc, "stderr", "") or "").strip()[:160])


def _delete_guest(cfg: VmConfig, guest_path: str, *, runner: Runner | None = None) -> None:
    user, password = _guest_credentials(cfg)
    _vmrun(["-gu", user, "-gp", password, "deleteFileInGuest", cfg.vmx, guest_path],
           runner=runner, timeout=30)


def _run_guest_script(cfg: VmConfig, script_name: str,
                      *, runner: Runner | None = None, timeout: float = 120.0) -> Any:
    user, password = _guest_credentials(cfg)
    return _vmrun(["-gu", user, "-gp", password, "runProgramInGuest", cfg.vmx,
                   "/bin/bash", f"{GUEST_ROOT}/{script_name}"],
                  runner=runner, timeout=timeout)


def vm_capture_csv(config: VmConfig | None = None, *, seconds: int = DEFAULT_SECONDS,
                   band: str = DEFAULT_BAND, runner: Runner | None = None) -> str:
    """Capture N seconds of airodump CSV inside the VM and return the text."""
    cfg = config or read_vm_config()
    if cfg is None:
        raise NotConfigured("no Wi-Fi VM is configured", VM_BOUNDARY)
    status = vm_status(cfg, runner=runner)
    if not status["running"]:
        raise NotConfigured(
            "the Wi-Fi VM is not running",
            "start it with `navig home wifi vm start`, then retry the survey")
    vm_password()  # fail before touching the guest when the secret is missing
    with tempfile.TemporaryDirectory(prefix="navig-wifi-") as temporary:
        host_dir = Path(temporary)
        script_path = host_dir / "capture.sh"
        sudo_path = host_dir / ".sudo"
        result_path = host_dir / "result.csv"
        output_path = host_dir / "run.out"
        # LF endings matter: a guest bash script with CRLF silently does nothing.
        script_path.write_bytes(
            build_capture_script(seconds=int(seconds), band=band,
                                 iface=cfg.iface, root=GUEST_ROOT).encode("utf-8"))
        sudo_path.write_bytes((vm_password() + "\n").encode("utf-8"))
        try:
            os.chmod(sudo_path, 0o600)
        except OSError:  # pragma: no cover - Windows advisory
            pass
        guest_script = f"{GUEST_ROOT}/capture.sh"
        guest_sudo = f"{GUEST_ROOT}/.sudo"
        guest_result = f"{GUEST_ROOT}/result.csv"
        guest_output = f"{GUEST_ROOT}/run.out"
        try:
            _vmrun(["-gu", cfg.user, "-gp", vm_password(), "createDirectoryInGuest",
                    cfg.vmx, GUEST_ROOT], runner=runner, timeout=30)
            _copy_to_guest(cfg, script_path, guest_script, runner=runner)
            _copy_to_guest(cfg, sudo_path, guest_sudo, runner=runner)
        finally:
            sudo_path.unlink(missing_ok=True)
        try:
            proc = _run_guest_script(cfg, "capture.sh", runner=runner,
                                     timeout=float(seconds) + 120.0)
            copied = False
            try:
                _copy_from_guest(cfg, guest_result, result_path, runner=runner)
                copied = result_path.exists()
            except HomeError:
                copied = False
            if not copied:
                # Bring back the script log so the failure can be explained honestly.
                try:
                    _copy_from_guest(cfg, guest_output, output_path, runner=runner)
                except HomeError:
                    pass
                detail = ""
                if output_path.exists():
                    detail = output_path.read_text(encoding="utf-8", errors="replace")[:220]
                rc = getattr(proc, "returncode", 1)
                raise ProviderError(
                    f"the VM capture produced no CSV (script exit {rc})"
                    + (f": {detail.strip()}" if detail else ""),
                    "check in the VM that `iw dev` shows an interface and that "
                    "`airmon-ng start wlan0` can enter monitor mode") from None
        finally:
            for guest in (guest_script, guest_sudo, guest_result, guest_output):
                try:
                    _delete_guest(cfg, guest, runner=runner)
                except HomeError:
                    pass
        if not result_path.exists():
            raise ProviderError("the VM capture produced no CSV", "retry the survey")
        return result_path.read_text(encoding="utf-8", errors="replace")


# ── local (Linux) capture ───────────────────────────────────────────────


def _local_sudo_available(runner: Runner) -> bool:
    proc = runner(["sudo", "-n", "true"], timeout=10)
    return getattr(proc, "returncode", 1) == 0


def local_capture_csv(*, seconds: int = DEFAULT_SECONDS, band: str = DEFAULT_BAND,
                      iface: str = "", runner: Runner | None = None) -> str:
    """Run the passive capture on this Linux host; requires passwordless sudo."""
    run = runner or _run
    if on_windows():
        raise NotConfigured(
            "the local Linux backend is not available on Windows",
            VM_BOUNDARY)
    for tool in ("iw", "airmon-ng", "airodump-ng", "timeout"):
        if shutil.which(tool) is None:
            raise NotConfigured(
                f"the local survey needs {tool}",
                "install aircrack-ng/iw (Kali has them), or use the VM backend")
    if not _local_sudo_available(run):
        raise NotConfigured(
            "the local survey needs passwordless sudo for airmon-ng/airodump-ng",
            "run NAVIG as root or grant passwordless sudo; the Windows route is the "
            "Kali VM backend")
    with tempfile.TemporaryDirectory(prefix="navig-wifi-") as temporary:
        root = Path(temporary)
        script = root / "capture.sh"
        script.write_bytes(build_capture_script(seconds=int(seconds), band=band,
                                                iface=iface,
                                                root=str(root)).encode("utf-8"))
        proc = run(["/bin/bash", str(script)], timeout=float(seconds) + 120.0)
        result = root / "result.csv"
        output = root / "run.out"
        if not result.exists():
            detail = output.read_text(encoding="utf-8", errors="replace")[:220] \
                if output.exists() else str(getattr(proc, "stderr", "") or "")[:220]
            raise ProviderError(
                "the local capture produced no CSV"
                + (f": {detail.strip()}" if detail else ""),
                "check `iw dev` and `airmon-ng` in this environment")
        return result.read_text(encoding="utf-8", errors="replace")


# ── backend selection + public survey/monitor ──────────────────────────


def resolve_backend(backend: str = "auto", config: VmConfig | None = None) -> str:
    value = str(backend or "auto").strip().lower()
    if value not in ("auto", "local", "vm"):
        raise UsageError(f"--backend {backend!r} is not one of auto, local, vm")
    if value != "auto":
        return value
    if on_windows():
        return "vm"  # unconfigured is handled by capture_csv with the exact boundary
    return "local"


def capture_csv(seconds: int, band: str, *, backend: str = "auto",
                config: VmConfig | None = None,
                runner: Runner | None = None) -> tuple[str, str]:
    """Return ``(csv_text, backend_used)`` for one bounded passive capture."""
    seconds = validate_seconds(seconds)
    band = validate_band(band)
    chosen = resolve_backend(backend, config)
    if chosen == "vm":
        if not on_windows() and backend == "auto":
            raise NotConfigured("auto chose the VM backend unexpectedly", VM_BOUNDARY)
        cfg = config or read_vm_config()
        if cfg is None:
            raise NotConfigured(
                "Windows cannot run this survey without the Kali VM, and no Wi-Fi VM "
                "is configured", VM_BOUNDARY)
        return vm_capture_csv(cfg, seconds=seconds, band=band, runner=runner), "vm"
    if on_windows():
        raise NotConfigured(
            "Windows cannot run a local Wi-Fi survey (no monitor mode, WLAN scans "
            "blocked without Location/elevation)", VM_BOUNDARY)
    return local_capture_csv(seconds=seconds, band=band, runner=runner), "local"


def survey(*, seconds: int = DEFAULT_SECONDS, band: str = DEFAULT_BAND,
           backend: str = "auto", config: VmConfig | None = None,
           identifiers: bool = False, probes: bool = False,
           runner: Runner | None = None) -> dict[str, Any]:
    csv_text, used = capture_csv(seconds, band, backend=backend, config=config,
                                 runner=runner)
    aps = parse_access_points(csv_text, band=band)
    stations = parse_stations(csv_text)
    return {
        "ok": True,
        "backend": used,
        "seconds": validate_seconds(seconds),
        "band": validate_band(band),
        "captured_at": now_iso(),
        "identifiers": "full" if identifiers else "redacted",
        "probes": bool(probes),
        "safety": safety_payload(identifiers=identifiers, probes=probes),
        "summary": summarize(aps, stations),
        "aps": aps,
        "stations": station_privacy(stations, identifiers=identifiers,
                                    probes=probes),
    }


def monitor(*, seconds: int = DEFAULT_SECONDS, band: str = DEFAULT_BAND,
            backend: str = "auto", config: VmConfig | None = None,
            identifiers: bool = False, probes: bool = False,
            runner: Runner | None = None) -> dict[str, Any]:
    csv_text, used = capture_csv(seconds, band, backend=backend, config=config,
                                 runner=runner)
    aps = parse_access_points(csv_text, band=band)
    stations = parse_stations(csv_text)
    return {
        "ok": True,
        "backend": used,
        "seconds": validate_seconds(seconds),
        "band": validate_band(band),
        "captured_at": now_iso(),
        "identifiers": "full" if identifiers else "redacted",
        "probes": bool(probes),
        "safety": safety_payload(identifiers=identifiers, probes=probes),
        "summary": summarize(aps, stations),
        "stations": station_privacy(stations, identifiers=identifiers,
                                    probes=probes),
        "aps": aps,
    }
