"""Govee lights over Bluetooth LE, through the radio of a Linux host of yours.

The host needs only BlueZ (`gatttool`, `hcitool`) and passwordless sudo. A frame is
20 bytes: ``0x33``, a class byte, the payload, zero padding, and the XOR of the first
19 bytes. State is never read back from a characteristic: the controller only speaks
in a notification that answers a write.
"""

from __future__ import annotations

import re
import subprocess
import time
from typing import Any, Callable

from navig_lights.providers import LightsError

COMMAND_HANDLE = "0x0014"
NOTIFY_CCCD = "0x0011"
POWER, BRIGHTNESS = 0x01, 0x04
_MAC_RE = re.compile(r"^[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}$")
_HOST_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.@-]*$")


def frame(cls: int, payload: bytes = b"") -> bytes:
    if not 0 <= cls <= 0xFF:
        raise LightsError(f"frame class out of range: {cls}")
    body = bytes([0x33, cls]) + payload
    if len(body) > 19:
        raise LightsError("frame payload is too long (17 bytes at most)")
    body = body.ljust(19, b"\x00")
    checksum = 0
    for byte in body:
        checksum ^= byte
    return body + bytes([checksum])


def _checked(host: str, mac: str | None = None) -> None:
    # Both values end up in a remote shell command line.
    if not _HOST_RE.match(host or ""):
        raise LightsError("which ssh host has the Bluetooth radio?",
                          "pass --host or `navig config set lights.ble_host <host>`")
    if mac is not None and not _MAC_RE.match(mac or ""):
        raise LightsError(f"not a Bluetooth address: {mac!r}", "use aa:bb:cc:dd:ee:ff")


def _ssh(host: str, command: str) -> list[str]:
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host, command]


def parse_scan(output: str) -> list[dict[str, str]]:
    seen: dict[str, str] = {}
    for line in output.splitlines():
        parts = line.split(None, 1)
        if len(parts) == 2 and _MAC_RE.match(parts[0]):
            mac, name = parts[0].upper(), parts[1].strip()
            if name != "(unknown)" or mac not in seen:
                seen[mac] = name
    return [{"mac": mac, "name": name} for mac, name in sorted(seen.items())]


def scan(host: str, seconds: int = 10, *,
         runner: Callable[..., Any] = subprocess.run) -> list[dict[str, str]]:
    _checked(host)
    command = f"sudo -n timeout {int(seconds)} hcitool lescan --duplicates"
    try:
        result = runner(_ssh(host, command), capture_output=True, timeout=seconds + 30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LightsError(f"ssh to {host} failed: {exc}") from exc
    # `timeout` ends the scan with 124; anything else non-zero is a real failure.
    if result.returncode not in (0, 124):
        detail = (result.stderr or b"").decode("utf-8", "replace").strip()
        raise LightsError(f"Bluetooth scan failed: {detail[-200:] or result.returncode}")
    return parse_scan(result.stdout.decode("utf-8", "replace"))


def notifications(output: str) -> list[str]:
    return [line.split("value:", 1)[1].strip().replace(" ", "")
            for line in output.replace("\r", "").splitlines()
            if "Notification handle" in line and "value:" in line]


def write(host: str, mac: str, packet: bytes, *, address_type: str = "random",
          popen: Callable[..., Any] = subprocess.Popen,
          sleep: Callable[[float], None] = time.sleep) -> list[str]:
    """Send one frame and return the device's notification replies (hex).

    ``gatttool -I`` runs the next line while the previous one is still in flight, so
    each command is fed on its own with a pause after it.
    """
    _checked(host, mac)
    if address_type not in ("random", "public"):
        raise LightsError("--type must be random or public")
    command = f"sudo -n timeout 90 gatttool -b {mac} -t {address_type} -I"
    try:
        process = popen(_ssh(host, command), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT)
        try:
            for line, pause in (("connect", 5.0), (f"char-write-req {NOTIFY_CCCD} 0100", 1.5),
                                (f"char-write-req {COMMAND_HANDLE} {packet.hex()}", 4.0),
                                ("disconnect", 0.5), ("exit", 0.0)):
                process.stdin.write(f"{line}\n".encode())
                process.stdin.flush()
                sleep(pause)
        except (BrokenPipeError, OSError):
            pass  # the session ended early; its output says why
        output = process.communicate(timeout=105)[0].decode("utf-8", "replace")
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LightsError(f"ssh to {host} failed: {exc}") from exc
    if "Connection successful" not in output or "written successfully" not in output:
        lines = [line for line in output.strip().splitlines() if line.strip()]
        raise LightsError("the frame was not delivered: "
                          f"{lines[-1][-200:] if lines else 'no output'}",
                          "check the address, the range, and --type")
    return notifications(output)
