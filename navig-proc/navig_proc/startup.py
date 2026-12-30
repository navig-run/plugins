"""Startup inventory — the clean-room Autoruns.

Four sources, all local:
  * HKCU/HKLM ``Run`` / ``RunOnce`` (both registry views),
  * the user and machine Startup folders (shortcut targets resolved when possible),
  * Windows services (``HKLM\\SYSTEM\\CurrentControlSet\\Services``),
  * scheduled tasks (via the OS's own ``Get-ScheduledTask`` cmdlet).

Read-only. Nothing is enabled, disabled or deleted here.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .console import console_text

try:  # Windows-only module; the package still imports on other platforms
    import winreg
except ImportError:  # pragma: no cover
    winreg = None  # type: ignore[assignment]


@dataclass(frozen=True)
class StartupEntry:
    source: str        # registry | startup-folder | service | task
    name: str
    command: str
    location: str
    enabled: bool = True
    detail: str = ""

    def as_dict(self) -> dict:
        return {
            "source": self.source, "name": self.name, "command": self.command,
            "location": self.location, "enabled": self.enabled, "detail": self.detail,
        }


def _run_key_specs() -> list[tuple[int, str, str, int]]:
    if winreg is None:
        return []
    specs = [
        (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", "HKCU", 0),
        (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\RunOnce", "HKCU", 0),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\Microsoft\Windows\CurrentVersion\Run", "HKLM", winreg.KEY_WOW64_64KEY),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\Microsoft\Windows\CurrentVersion\RunOnce", "HKLM", winreg.KEY_WOW64_64KEY),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\Microsoft\Windows\CurrentVersion\Run", "HKLM", winreg.KEY_WOW64_32KEY),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\Microsoft\Windows\CurrentVersion\RunOnce", "HKLM", winreg.KEY_WOW64_32KEY),
    ]
    return specs


def registry_values() -> dict[str, str]:
    """Flattened Run/RunOnce values as ``<hive>|<path>|<name>`` → command (for capture)."""
    out: dict[str, str] = {}
    if winreg is None:
        return out
    for hive, path, hive_name, view in _run_key_specs():
        try:
            with winreg.OpenKey(hive, path, 0, winreg.KEY_READ | view) as key:
                index = 0
                while True:
                    try:
                        name, value, _ = winreg.EnumValue(key, index)
                    except OSError:
                        break
                    out[f"{hive_name}|{path}|{name}"] = str(value)
                    index += 1
        except OSError:
            continue
    return out


def _collect_registry() -> list[StartupEntry]:
    entries: list[StartupEntry] = []
    seen: set[tuple[str, str]] = set()
    if winreg is None:
        return entries
    for hive, path, hive_name, view in _run_key_specs():
        try:
            with winreg.OpenKey(hive, path, 0, winreg.KEY_READ | view) as key:
                index = 0
                while True:
                    try:
                        name, value, _ = winreg.EnumValue(key, index)
                    except OSError:
                        break
                    key_id = (hive_name + "\\" + path, name)
                    if key_id not in seen:
                        seen.add(key_id)
                        entries.append(StartupEntry(
                            source="registry", name=name, command=str(value),
                            location=f"{hive_name}\\{path}",
                        ))
                    index += 1
        except OSError:
            continue
    return entries


def _shortcut_target(path: Path) -> str:
    if os.name != "nt":
        return ""
    try:
        import win32com.client  # pywin32, optional at call time

        shell = win32com.client.Dispatch("WScript.Shell")
        shortcut = shell.CreateShortcut(str(path))
        return str(shortcut.TargetPath or "")
    except Exception:
        return ""


def _collect_startup_folders() -> list[StartupEntry]:
    if os.name != "nt":
        return []
    entries: list[StartupEntry] = []
    for env in ("APPDATA", "ProgramData"):
        base = os.environ.get(env)
        if not base:
            continue
        folder = Path(base) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
        if not os.path.isdir(folder):
            continue
        for item in sorted(folder.iterdir(), key=lambda p: p.name.lower()):
            if item.name.lower().startswith("desktop.ini"):
                continue
            target = _shortcut_target(item) if item.suffix.lower() == ".lnk" else ""
            entries.append(StartupEntry(
                source="startup-folder", name=item.name,
                command=target or str(item), location=str(folder),
            ))
    return entries


def _collect_services() -> list[StartupEntry]:
    if winreg is None:
        return []
    entries: list[StartupEntry] = []
    root = r"SYSTEM\CurrentControlSet\Services"
    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, root, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY
        ) as services:
            index = 0
            while True:
                try:
                    name = winreg.EnumKey(services, index)
                except OSError:
                    break
                index += 1
                try:
                    with winreg.OpenKey(services, name) as key:
                        def read(value: str, default: str = "") -> str:
                            try:
                                data, _ = winreg.QueryValueEx(key, value)
                                return str(data)
                            except OSError:
                                return default

                        service_type = int(read("Type", "0") or 0)
                        if not (service_type & 0x10 or service_type & 0x20):
                            continue  # drivers and adapters are not autostart entries
                        start = int(read("Start", "3") or 3)
                        entries.append(StartupEntry(
                            source="service",
                            name=read("DisplayName", name),
                            command=read("ImagePath"),
                            location=f"HKLM\\{root}\\{name}",
                            enabled=start != 4,
                            detail={0: "boot", 1: "system", 2: "auto", 3: "manual", 4: "disabled"}.get(start, str(start)),
                        ))
                except OSError:
                    continue
    except OSError:
        pass
    return entries


def _collect_tasks() -> list[StartupEntry]:
    if os.name != "nt":
        return []
    script = (
        "Get-ScheduledTask | ForEach-Object { "
        "$a = @($_.Actions) | Select-Object -First 1; "
        "[pscustomobject]@{ name = $_.TaskName; path = $_.TaskPath; state = [string]$_.State; "
        "exe = if ($a) { $a.Execute } else { $null }; args = if ($a) { $a.Arguments } else { $null } } "
        "} | ConvertTo-Json -Compress"
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, timeout=60,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        raw = console_text(proc.stdout).strip()
        if not raw:
            return []
        data = json.loads(raw)
        if isinstance(data, dict):
            data = [data]
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return []
    entries: list[StartupEntry] = []
    for item in data:
        name = str(item.get("name") or "")
        if not name:
            continue
        state = str(item.get("state") or "")
        exe = str(item.get("exe") or "").strip()
        args = str(item.get("args") or "").strip()
        entries.append(StartupEntry(
            source="task",
            name=name,
            # Only a real action exe is a target. A ComHandler/task with no exe has no
            # statable target, so it must not be reported as "missing" in the audit.
            command=(f"{exe} {args}".strip() if exe else ""),
            location=str(item.get("path") or "\\"),
            enabled=state.lower() != "disabled",
            detail=state,
        ))
    return entries


def collect(include_tasks: bool = True) -> list[StartupEntry]:
    """Every autostart entry the OS exposes (read-only)."""
    if os.name != "nt":
        return []
    entries = _collect_registry() + _collect_startup_folders() + _collect_services()
    if include_tasks:
        entries += _collect_tasks()
    return entries


def entry_target(entry: StartupEntry) -> Optional[str]:
    """Best-effort executable path an entry would run (for signature/existence checks)."""
    command = (entry.command or "").strip()
    if not command:
        return None
    if command.startswith("\\??\\"):
        command = command[4:]
    if command.startswith("\\SystemRoot\\"):
        command = os.environ.get("SystemRoot", r"C:\Windows") + command[len("\\SystemRoot"):]
    if command.startswith('"'):
        end = command.find('"', 1)
        token = command[1:end] if end > 0 else command
    else:
        # Unquoted service paths routinely contain spaces ("C:\Program Files\X\svc.exe -k"),
        # so cut at the executable suffix rather than at the first space.
        match = re.match(r"^(.+?\.(?:exe|com|bat|cmd|ps1))(?:\s|$)", command, re.IGNORECASE)
        token = match.group(1) if match else (command.split()[0] if command.split() else "")
    token = os.path.expandvars(token.strip('"'))
    return token or None
