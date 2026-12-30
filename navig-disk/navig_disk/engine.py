"""Disk inventory + SMART health engine for navig-disk.

Windows inventory: ``Get-PhysicalDisk`` / ``Get-Volume`` via one PowerShell CIM
call (structured JSON, no locale-dependent parsing). SMART: optional external
``smartctl -j -a`` (GPL) — NVMe reads work without admin, SATA/USB need elevation.
Everything is read-only.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import psutil

_SMARTCTL_CANDIDATES = [
    r"C:\Program Files\smartmontools\bin\smartctl.exe",
    r"C:\Program Files (x86)\smartmontools\bin\smartctl.exe",
    str(Path.home() / ".navig" / "tools" / "smartctl" / "smartctl.exe"),
]

_WIN_INVENTORY = r"""
$disks = Get-PhysicalDisk -ErrorAction SilentlyContinue | ForEach-Object {
  [pscustomobject]@{
    id = [int]$_.DeviceId; name = $_.FriendlyName; media = [string]$_.MediaType
    bus = [string]$_.BusType; size = [int64]$_.Size; health = [string]$_.HealthStatus
    status = @($_.OperationalStatus | ForEach-Object { [string]$_ })
    serial = $_.SerialNumber; firmware = $_.FirmwareVersion
  }
}
$volumes = Get-Volume -ErrorAction SilentlyContinue | Where-Object { $_.DriveLetter } | ForEach-Object {
  [pscustomobject]@{
    letter = [string]$_.DriveLetter; label = $_.FileSystemLabel; fs = [string]$_.FileSystem
    size = [int64]$_.Size; free = [int64]$_.SizeRemaining
    health = [string]$_.HealthStatus; drive_type = [string]$_.DriveType
  }
}
[pscustomobject]@{ disks = @($disks); volumes = @($volumes) } | ConvertTo-Json -Depth 5 -Compress
"""


class DiskError(RuntimeError):
    """A disk/SMART operation could not complete."""


def _no_window() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _run(cmd: list[str], timeout: float = 30.0) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        cmd, capture_output=True, timeout=timeout, creationflags=_no_window(),
    )
    return subprocess.CompletedProcess(
        proc.args, proc.returncode, _decode(proc.stdout), _decode(proc.stderr)
    )


def _decode(raw: bytes | None) -> str:
    """smartctl and PowerShell write different codecs, so decode from the bytes."""
    try:
        from navig.core.proc_text import decode_console_output
    except ImportError:  # standalone install: UTF-8 first, then the OEM code page
        try:
            return (raw or b"").decode("utf-8")
        except UnicodeDecodeError:
            return (raw or b"").decode("oem" if os.name == "nt" else "utf-8", "replace")
    return decode_console_output(raw)


def _as_list(value) -> list:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def fmt_bytes(size: int) -> str:
    value = float(size or 0)
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if value < 1024 or unit == "PB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} PB"


# ── smartctl discovery ───────────────────────────────────────────────────────

def find_smartctl() -> str | None:
    env = os.environ.get("SMARTCTL")
    if env and os.path.isfile(env):
        return env
    for name in ("smartctl.exe", "smartctl"):
        found = shutil.which(name)
        if found:
            return found
    for candidate in _SMARTCTL_CANDIDATES:
        if os.path.isfile(candidate):
            return candidate
    return None


def parse_smart_scan(text: str) -> list[dict]:
    """Parse ``smartctl --scan`` lines into ``{device, type, index}``.

    On Windows /dev/sdX maps to ``\\\\.\\PhysicalDrive(X-1)``, so the letter index
    lets us join SMART data to Get-PhysicalDisk's DeviceId.
    """
    devices: list[dict] = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = re.match(r"^(\S+)\s+-d\s+(\S+)", line)
        if not match:
            continue
        device, device_type = match.group(1), match.group(2)
        index = None
        suffix = re.search(r"/dev/sd([a-z]+)$", device)
        if suffix:
            index = 0
            for char in suffix.group(1):
                index = index * 26 + (ord(char) - ord("a") + 1)
            index -= 1
        devices.append({"device": device, "type": device_type, "index": index})
    return devices


def smart_devices() -> list[dict]:
    exe = find_smartctl()
    if not exe:
        return []
    try:
        proc = _run([exe, "--scan"], timeout=30)
    except (OSError, subprocess.SubprocessError):
        return []
    return parse_smart_scan(proc.stdout or "")


def _nested(data: dict, *keys):
    value = data
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def normalize_smart(data: dict) -> dict:
    """Pull the useful fields out of smartctl's JSON (NVMe and ATA)."""
    raw_nvme = data.get("nvme_smart_health_information_log") or {}
    nvme = None
    if raw_nvme:
        nvme = {
            key: raw_nvme.get(key) for key in (
                "percentage_used", "available_spare", "available_spare_threshold",
                "media_errors", "critical_warning", "temperature", "unsafe_shutdowns",
                "num_err_log_entries", "data_units_written", "data_units_read",
                "power_cycles", "power_on_hours",
            ) if raw_nvme.get(key) is not None
        }
        if raw_nvme.get("temperature_sensors") is not None:
            nvme["temperature_sensors"] = raw_nvme.get("temperature_sensors")

    ata = None
    table = _nested(data, "ata_smart_attributes", "table") or []
    if table:
        by_id = {int(attr.get("id") or 0): attr for attr in table}

        def raw_value(attr_id: int):
            attr = by_id.get(attr_id)
            if not attr:
                return None
            try:
                return int(_nested(attr, "raw", "value"))
            except (TypeError, ValueError):
                return None

        power_hours = _nested(data, "power_on_time", "hours")
        ata = {
            "reallocated": raw_value(5),
            "power_on_hours": power_hours if power_hours is not None else raw_value(9),
            "temperature": raw_value(194),
            "pending": raw_value(197),
            "uncorrectable": raw_value(198),
            "crc": raw_value(199),
            "wear": raw_value(202) if raw_value(202) is not None else raw_value(233),
        }
        ata = {key: value for key, value in ata.items() if value is not None}

    error = None
    exit_status = int(_nested(data, "smartctl", "exit_status") or 0)
    if exit_status & 0x3:  # command-line parse error / device open failed / command failed
        messages = _nested(data, "smartctl", "messages") or []
        for message in _as_list(messages):
            if isinstance(message, dict) and message.get("string"):
                error = message["string"]
                break
        if not error:
            error = f"smartctl exit status {exit_status} (run elevated?)"

    return {
        "model": data.get("model_name"),
        "serial": data.get("serial_number"),
        "firmware": data.get("firmware_version"),
        "passed": _nested(data, "smart_status", "passed"),
        "temperature": _nested(data, "temperature", "current"),
        "power_on_hours": _nested(data, "power_on_time", "hours"),
        "nvme": nvme,
        "ata": ata,
        "error": error,
    }


def smart_health(device: str, device_type: str) -> dict:
    exe = find_smartctl()
    if not exe:
        raise DiskError("smartctl not found (install smartmontools or set SMARTCTL)")
    try:
        proc = _run([exe, "-j", "-a", device, "-d", device_type], timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        raise DiskError(f"could not run smartctl: {exc}") from exc
    raw = (proc.stdout or "").strip()
    if not raw:
        raise DiskError(f"smartctl returned no data for {device} (run elevated for SATA/USB)")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise DiskError(f"could not parse smartctl JSON for {device}: {exc}") from exc
    result = normalize_smart(data)
    result.update({"device": device, "type": device_type})
    return result


# ── inventory ────────────────────────────────────────────────────────────────

def _parse_windows_inventory(payload: dict) -> dict:
    disks: list[dict] = []
    for item in _as_list(payload.get("disks")):
        disks.append({
            "id": int(item.get("id") or 0),
            "name": str(item.get("name") or "?"),
            "media": str(item.get("media") or ""),
            "bus": str(item.get("bus") or ""),
            "size": int(item.get("size") or 0),
            "health": str(item.get("health") or ""),
            "status": [str(status) for status in _as_list(item.get("status")) if status],
            "serial": str(item.get("serial") or ""),
            "firmware": str(item.get("firmware") or ""),
        })
    volumes: list[dict] = []
    for item in _as_list(payload.get("volumes")):
        volumes.append({
            "letter": str(item.get("letter") or ""),
            "label": str(item.get("label") or ""),
            "fs": str(item.get("fs") or ""),
            "size": int(item.get("size") or 0),
            "free": int(item.get("free") or 0),
            "health": str(item.get("health") or ""),
            "drive_type": str(item.get("drive_type") or ""),
        })
    return {"disks": disks, "volumes": volumes}


def inventory() -> dict:
    if os.name == "nt":
        try:
            proc = _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", _WIN_INVENTORY])
            raw = (proc.stdout or "").strip()
            payload = json.loads(raw) if raw else {}
            data = _parse_windows_inventory(payload)
            if data["disks"] or data["volumes"]:
                return data
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
            pass

    volumes: list[dict] = []
    for partition in psutil.disk_partitions(all=False):
        try:
            usage = psutil.disk_usage(partition.mountpoint)
        except OSError:
            continue
        volumes.append({
            "letter": partition.device.rstrip(":\\/") or partition.mountpoint,
            "label": "", "fs": partition.fstype,
            "size": usage.total, "free": usage.free, "health": "", "drive_type": "",
        })
    return {"disks": [], "volumes": volumes}


# ── verdict ──────────────────────────────────────────────────────────────────

_CRITICAL_WARNING_FLAGS = (
    (0x01, "spare below threshold"), (0x02, "temperature threshold"),
    (0x04, "reliability degraded"), (0x08, "read-only mode"),
    (0x10, "volatile-memory backup failed"),
)


def verdict(disk: dict, smart: dict | None) -> dict:
    """Turn raw numbers into a level + plain-language reasons."""
    critical: list[str] = []
    warning: list[str] = []

    health = (disk.get("health") or "").strip().lower()
    if health and health != "healthy":
        critical.append(f"Windows reports {disk.get('health')}")
    for status in disk.get("status") or []:
        if str(status).strip().lower() not in ("ok", "online", ""):
            warning.append(f"operational status {status}")

    if smart:
        # A device that opens only partially (usual for SATA/USB without admin) is
        # unknown, not faulty — report it as watch, not warning.
        if (
            smart.get("error")
            and not (smart.get("nvme") or smart.get("ata"))
            and not critical
        ):
            return {
                "level": "watch",
                "reasons": ["SMART unavailable — run an elevated shell for SATA/USB drives"],
            }
        if smart.get("error"):
            warning.append(str(smart["error"]))
        if smart.get("passed") is False:
            critical.append("SMART self-assessment failed")

        nvme = smart.get("nvme") or {}
        if nvme:
            critical_warning = int(nvme.get("critical_warning") or 0)
            if critical_warning:
                flags = [label for bit, label in _CRITICAL_WARNING_FLAGS if critical_warning & bit]
                critical.append("NVMe critical warning: " + (", ".join(flags) or f"0x{critical_warning:x}"))
            used = nvme.get("percentage_used")
            if used is not None:
                if used >= 90:
                    critical.append(f"NVMe wear {used}% used")
                elif used >= 80:
                    warning.append(f"NVMe wear {used}% used")
            spare = nvme.get("available_spare")
            threshold = nvme.get("available_spare_threshold") or 10
            if spare is not None and spare < threshold:
                warning.append(f"spare {spare}% below {threshold}%")
            media_errors = nvme.get("media_errors")
            if media_errors:
                warning.append(f"{media_errors} media error(s)")

        ata = smart.get("ata") or {}
        for key, label, is_critical in (
            ("reallocated", "reallocated sector(s)", False),
            ("pending", "pending sector(s)", True),
            ("uncorrectable", "uncorrectable error(s)", True),
            ("crc", "CRC error(s)", False),
        ):
            value = ata.get(key)
            if value:
                (critical if is_critical else warning).append(f"{value} {label}")

        temperature = smart.get("temperature")
        if temperature is None:
            temperature = ata.get("temperature")
        if temperature is not None:
            if temperature >= 70:
                critical.append(f"temperature {temperature}°C")
            elif temperature >= 55:
                warning.append(f"temperature {temperature}°C")

    if critical:
        level = "critical"
    elif warning:
        level = "warning"
    elif smart:
        level = "healthy"
    else:
        level = "watch"
        reasons = ["no SMART data — run elevated for SATA/USB drives"]
        return {"level": level, "reasons": reasons}
    return {"level": level, "reasons": critical + warning}


# ── collection ───────────────────────────────────────────────────────────────

def collect(attempt_all: bool = False) -> dict:
    """Inventory + SMART (NVMe by default; all devices with ``attempt_all``)."""
    data = inventory()
    exe = find_smartctl()
    devices_by_index = {
        device["index"]: device for device in smart_devices() if device.get("index") is not None
    }
    for disk in data["disks"]:
        device = devices_by_index.get(int(disk.get("id", -1)))
        disk["smart"] = None
        disk["smart_error"] = None
        if device:
            is_nvme = device["type"].lower().startswith("nvme")
            if attempt_all or is_nvme:
                try:
                    disk["smart"] = smart_health(device["device"], device["type"])
                except DiskError as exc:
                    disk["smart_error"] = str(exc)
        elif exe:
            disk["smart_error"] = "no matching SMART device"
        disk["verdict"] = verdict(disk, disk["smart"])
    for volume in data["volumes"]:
        used = volume["size"] - volume["free"]
        volume["used_pct"] = round(used / volume["size"] * 100, 1) if volume["size"] else 0.0
        volume["verdict"] = (
            "warning" if volume.get("health", "").lower() not in ("healthy", "")
            else "healthy"
        )
    data["smartctl"] = {"present": exe is not None, "path": exe}
    return data
