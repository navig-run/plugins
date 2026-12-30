"""The thin layer over systemd user units. systemd is the only process manager used."""

from __future__ import annotations

import shutil
import socket
import subprocess
from typing import Optional


def run(cmd: list[str], timeout: float = 30, cwd: object = None,
        env: Optional[dict[str, str]] = None) -> subprocess.CompletedProcess:
    """Run a command and never raise: a missing tool or a timeout is a non-zero result."""
    try:
        return subprocess.run(cmd, capture_output=True, timeout=timeout,
                              cwd=str(cwd) if cwd else None, env=env, encoding="utf-8", errors="replace")
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 124, "", f"timed out after {timeout:.0f} s")
    except OSError as exc:
        return subprocess.CompletedProcess(cmd, 127, "", str(exc))


def systemctl(*args: str, timeout: float = 60) -> subprocess.CompletedProcess:
    return run(["systemctl", "--user", *args], timeout=timeout)


def available() -> bool:
    return bool(shutil.which("systemctl")) and systemctl("show-environment", timeout=10).returncode == 0


def active(unit: str) -> bool:
    return systemctl("is-active", "--quiet", unit).returncode == 0


def exists(unit: str) -> bool:
    return systemctl("cat", unit).returncode == 0


def memory_mb(unit: str) -> Optional[int]:
    out = systemctl("show", "-p", "MemoryCurrent", "--value", unit).stdout.strip()
    if not out.isdigit() or int(out) > 1 << 60:
        return None
    return round(int(out) / 1048576)


def journal(unit: str, lines: int) -> str:
    res = run(["journalctl", "--user", "-u", unit, "-n", str(lines), "--no-pager"])
    return (res.stdout or res.stderr).rstrip()


def port_open(port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection(("localhost", port), timeout=timeout):
            return True
    except OSError:
        return False


def mem_available_mb(meminfo: str = "/proc/meminfo") -> Optional[int]:
    """MiB the kernel says it can still hand out, or None where that cannot be read."""
    try:
        with open(meminfo, encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except OSError:
        pass
    return None
