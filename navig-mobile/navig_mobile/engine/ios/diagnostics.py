"""Own-device iOS diagnostics: identifier masking, battery health, developer mode
and a time-bounded syslog capture. All device I/O goes through ``IosDevice``'s
injectable runner, so everything here is testable without a device."""

from __future__ import annotations

import subprocess
import threading
from typing import Any

from navig_mobile.engine.base import DeviceError

# lockdown key -> label, for `ios info`. Order is display order.
INFO_FIELDS = (
    ("DeviceName", "Name"),
    ("ProductType", "Model"),
    ("HardwareModel", "Board"),
    ("HardwarePlatform", "SoC"),
    ("ProductVersion", "iOS"),
    ("BuildVersion", "Build"),
    ("CPUArchitecture", "Arch"),
    ("RegionInfo", "Region"),
    ("ActivationState", "Activation"),
    ("PasswordProtected", "Passcode lock"),
    ("BasebandVersion", "Baseband"),
    ("UniqueDeviceID", "UDID"),
    ("SerialNumber", "Serial"),
    ("PhoneNumber", "Phone number"),
    ("InternationalMobileEquipmentIdentity", "IMEI"),
    ("WiFiAddress", "Wi-Fi MAC"),
    ("BluetoothAddress", "Bluetooth MAC"),
)

IDENTIFIER_KEYS = frozenset({
    "UniqueDeviceID", "SerialNumber", "PhoneNumber",
    "InternationalMobileEquipmentIdentity", "WiFiAddress", "BluetoothAddress",
})


def mask(value: Any) -> str:
    """Keep the first and last two characters; short values are fully hidden."""
    s = str(value)
    if len(s) <= 4:
        return "*" * len(s)
    return s[:2] + "*" * (len(s) - 4) + s[-2:]


def device_summary(values: dict[str, Any], *, reveal: bool = False) -> list[tuple[str, str]]:
    """``(label, value)`` rows. Identifiers are masked unless ``reveal``. Only the
    listed keys are ever returned, so an unknown identifier cannot leak."""
    rows = []
    for key, label in INFO_FIELDS:
        value = values.get(key)
        if value in (None, ""):
            continue
        if key in IDENTIFIER_KEYS and not reveal:
            value = mask(value)
        rows.append((label, str(value)))
    return rows


def battery_health(data: dict[str, Any]) -> dict[str, Any]:
    """Summarise ``diagnostics battery single``. A value the device did not report
    is ``None`` — never a computed 0 %."""
    design = data.get("DesignCapacity")
    full = data.get("AppleRawMaxCapacity")
    temp = data.get("Temperature")
    return {
        "cycles": data.get("CycleCount"),
        "design_mah": design,
        "full_charge_mah": full,
        "health_percent": round(full / design * 100, 1) if design and full else None,
        "charge_percent": data.get("CurrentCapacity"),
        "temperature_c": round(temp / 100, 1) if temp is not None else None,
        "charging": data.get("IsCharging"),
        "voltage_mv": data.get("Voltage"),
    }


def read_battery(dev) -> dict[str, Any]:
    data = dev._run(dev._dev_args(["diagnostics", "battery", "single"]),
                    parse_json=True, timeout=60)
    if not isinstance(data, dict):
        raise DeviceError("The device returned no battery data.")
    return battery_health(data)


def developer_mode_status(dev) -> bool:
    out = str(dev._run(dev._dev_args(["amfi", "developer-mode-status"]), timeout=60))
    answer = out.strip().splitlines()[-1].strip().lower() if out.strip() else ""
    if answer not in ("true", "false"):
        raise DeviceError("Could not read the Developer Mode state from the device.")
    return answer == "true"


def enable_developer_mode(dev) -> None:
    dev._run(dev._dev_args(["amfi", "enable-developer-mode"]), timeout=180)


def capture_syslog(argv: list[str], *, seconds: float, max_lines: int,
                   match: str | None = None) -> list[str]:
    """Read a streaming command for at most ``seconds`` / ``max_lines``. A timer
    kills the child, so a silent device cannot block past the deadline."""
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace")
    expired = threading.Event()

    def _stop() -> None:
        expired.set()
        proc.kill()

    timer = threading.Timer(seconds, _stop)
    timer.start()
    lines: list[str] = []
    last = ""
    capped = False
    try:
        for line in proc.stdout or ():
            last = line.rstrip()
            if match and match.lower() not in last.lower():
                continue
            lines.append(last)
            if len(lines) >= max_lines:
                capped = True
                break
    finally:
        timer.cancel()
        if proc.poll() is None and (capped or expired.is_set()):
            proc.kill()
        proc.wait(timeout=10)
    if not capped and not expired.is_set() and proc.returncode != 0:
        raise DeviceError(f"syslog stream failed: {last or f'exit {proc.returncode}'}")
    return lines
