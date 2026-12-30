"""Windows DDC/CI backend — ``dxva2.dll`` through ``ctypes``, plus EDID labels.

No third-party binary and no PowerShell: a brightness *write* is `SetMonitorBrightness`
on the physical monitor behind a display path, which is exactly the MCCS VCP 0x10 the
monitor's own buttons drive.  Names come from the EDID text blocks in the registry, so
two identical panels stay distinguishable by serial.
"""

from __future__ import annotations

import ctypes
import logging
import re
import time
import winreg
from contextlib import contextmanager
from ctypes import wintypes
from dataclasses import dataclass, replace
from typing import Iterator

from .model import Monitor

_log = logging.getLogger(__name__)

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_dxva2 = ctypes.WinDLL("dxva2", use_last_error=True)

_HMONITOR = ctypes.c_void_p
_HDC = ctypes.c_void_p
_LPARAM = ctypes.c_ssize_t

#: 16-bit PNP vendor ids (EDID bytes 8-9) → the name people actually say.
_VENDORS: dict[str, str] = {
    "ACR": "Acer",
    "AOC": "AOC",
    "AUS": "ASUS",
    "BNQ": "BenQ",
    "DEL": "Dell",
    "EIZ": "Eizo",
    "GBT": "Gigabyte",
    "GSM": "LG",
    "HWP": "HP",
    "IVM": "Iiyama",
    "LEN": "Lenovo",
    "MSI": "MSI",
    "NEC": "NEC",
    "PHI": "Philips",
    "SAM": "Samsung",
    "VSC": "ViewSonic",
}


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class _MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", _RECT),
        ("rcWork", _RECT),
        ("dwFlags", wintypes.DWORD),
        ("szDevice", ctypes.c_wchar * 32),
    ]


class _PHYSICAL_MONITOR(ctypes.Structure):
    _fields_ = [
        ("hPhysicalMonitor", ctypes.c_void_p),
        ("szPhysicalMonitorDescription", ctypes.c_wchar * 128),
    ]


class _DISPLAY_DEVICEW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("DeviceName", ctypes.c_wchar * 32),
        ("DeviceString", ctypes.c_wchar * 128),
        ("StateFlags", wintypes.DWORD),
        ("DeviceID", ctypes.c_wchar * 128),
        ("DeviceKey", ctypes.c_wchar * 128),
    ]


_MONITORENUMPROC = ctypes.WINFUNCTYPE(
    wintypes.BOOL, _HMONITOR, _HDC, ctypes.POINTER(_RECT), _LPARAM
)

_user32.EnumDisplayMonitors.argtypes = [_HDC, ctypes.c_void_p, _MONITORENUMPROC, _LPARAM]
_user32.EnumDisplayMonitors.restype = wintypes.BOOL
_user32.GetMonitorInfoW.argtypes = [_HMONITOR, ctypes.POINTER(_MONITORINFOEXW)]
_user32.GetMonitorInfoW.restype = wintypes.BOOL
_user32.EnumDisplayDevicesW.argtypes = [
    ctypes.c_wchar_p,
    wintypes.DWORD,
    ctypes.POINTER(_DISPLAY_DEVICEW),
    wintypes.DWORD,
]
_user32.EnumDisplayDevicesW.restype = wintypes.BOOL

_dxva2.GetNumberOfPhysicalMonitorsFromHMONITOR.argtypes = [
    _HMONITOR,
    ctypes.POINTER(wintypes.DWORD),
]
_dxva2.GetNumberOfPhysicalMonitorsFromHMONITOR.restype = wintypes.BOOL
_dxva2.GetPhysicalMonitorsFromHMONITOR.argtypes = [
    _HMONITOR,
    wintypes.DWORD,
    ctypes.POINTER(_PHYSICAL_MONITOR),
]
_dxva2.GetPhysicalMonitorsFromHMONITOR.restype = wintypes.BOOL
_dxva2.GetMonitorBrightness.argtypes = [
    ctypes.c_void_p,
    ctypes.POINTER(wintypes.DWORD),
    ctypes.POINTER(wintypes.DWORD),
    ctypes.POINTER(wintypes.DWORD),
]
_dxva2.GetMonitorBrightness.restype = wintypes.BOOL
_dxva2.SetMonitorBrightness.argtypes = [ctypes.c_void_p, wintypes.DWORD]
_dxva2.SetMonitorBrightness.restype = wintypes.BOOL
_dxva2.DestroyPhysicalMonitors.argtypes = [wintypes.DWORD, ctypes.POINTER(_PHYSICAL_MONITOR)]
_dxva2.DestroyPhysicalMonitors.restype = wintypes.BOOL


# ── EDID (labels and serials) ────────────────────────────────────────────────


def _registry_string(key: int, name: str) -> str:
    try:
        value, _kind = winreg.QueryValueEx(key, name)
    except OSError:
        return ""
    return value if isinstance(value, str) else ""


def _edid_map() -> dict[str, bytes]:
    """``{driver key "{class-guid}\\0004": EDID bytes}`` from the display enum.

    The monitor device id under ``Enum\\DISPLAY\\<hardware-id>\\<instance>`` carries
    a ``Driver`` value that is exactly the suffix of the adapter's ``DeviceID``, so it
    is the join key between an HMONITOR's monitor and its EDID block.
    """
    out: dict[str, bytes] = {}
    try:
        root = winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Enum\DISPLAY"
        )
    except OSError:
        return out
    try:
        for i in range(winreg.QueryInfoKey(root)[0]):
            try:
                hardware = winreg.EnumKey(root, i)
                hardware_key = winreg.OpenKey(root, hardware)
            except OSError:
                continue
            try:
                for j in range(winreg.QueryInfoKey(hardware_key)[0]):
                    try:
                        instance_key = winreg.OpenKey(hardware_key, winreg.EnumKey(hardware_key, j))
                    except OSError:
                        continue
                    try:
                        driver = _registry_string(instance_key, "Driver")
                        if not driver or driver.lower() in out:
                            continue
                        try:
                            params = winreg.OpenKey(instance_key, r"Device Parameters")
                        except OSError:
                            continue
                        try:
                            edid, _kind = winreg.QueryValueEx(params, "EDID")
                        except OSError:
                            edid = b""
                        finally:
                            winreg.CloseKey(params)
                        if isinstance(edid, (bytes, bytearray)) and len(edid) >= 128:
                            out[driver.lower()] = bytes(edid)
                    finally:
                        winreg.CloseKey(instance_key)
            finally:
                winreg.CloseKey(hardware_key)
    finally:
        winreg.CloseKey(root)
    return out


def _edid_text(edid: bytes) -> tuple[str, str, str]:
    """``(vendor, product, serial)`` from an EDID block; blanks where it says nothing."""
    vendor = product = serial = ""
    if len(edid) < 128:
        return vendor, product, serial
    if edid[8] or edid[9]:
        code = (edid[8] << 8) | edid[9]
        letters = "".join(chr(((code >> shift) & 0x1F) + 0x40) for shift in (10, 5, 0))
        if letters.isalpha():
            vendor = _VENDORS.get(letters, letters)
    for offset in range(54, 126, 18):
        block = edid[offset : offset + 18]
        if len(block) < 18 or block[0] or block[1] or block[2]:
            continue  # a timing descriptor, not a text block
        tag = block[3]
        text = block[5:18].split(b"\x0a", 1)[0].decode("ascii", "ignore").strip()
        if not text:
            continue
        if tag == 0xFC and not product:
            product = text
        elif tag == 0xFF and not serial:
            serial = text
    return vendor, product, serial


def _label(vendor: str, product: str, driver_string: str) -> str:
    if product:
        if vendor and not product.lower().startswith(vendor.lower()):
            return f"{vendor} {product}"
        return product
    if driver_string and driver_string.lower() != "generic pnp monitor":
        return driver_string
    return "Display"


# ── Enumeration ──────────────────────────────────────────────────────────────


@dataclass
class _Physical:
    monitor: Monitor
    handle: int
    array: object
    count: int


def _device_number(device: str) -> tuple[int, str]:
    match = re.search(r"(\d+)$", device)
    return (int(match.group(1)) if match else 0, device)


@contextmanager
def _physical_monitors() -> Iterator[list[_Physical]]:
    """Every HMONITOR's physical panel, with its DDC handle open for the block's life."""
    hmonitors: list[int] = []

    def _collect(hmonitor: int, _hdc: int, _rect: object, _param: int) -> bool:
        hmonitors.append(hmonitor)
        return True

    _user32.EnumDisplayMonitors(None, None, _MONITORENUMPROC(_collect), 0)
    edids = _edid_map()
    collected: list[_Physical] = []
    try:
        for hmonitor in hmonitors:
            info = _MONITORINFOEXW()
            info.cbSize = ctypes.sizeof(_MONITORINFOEXW)
            if not _user32.GetMonitorInfoW(hmonitor, ctypes.byref(info)):
                continue
            adapter = _DISPLAY_DEVICEW()
            adapter.cb = ctypes.sizeof(_DISPLAY_DEVICEW)
            _user32.EnumDisplayDevicesW(info.szDevice, 0, ctypes.byref(adapter), 0)
            parts = (adapter.DeviceID or "").split("\\")
            hardware_id = parts[1] if len(parts) > 1 else ""
            driver_key = "\\".join(parts[2:]).lower() if len(parts) > 2 else ""
            edid = edids.get(driver_key, b"")
            vendor, product, serial = _edid_text(edid)

            count = wintypes.DWORD()
            ok = _dxva2.GetNumberOfPhysicalMonitorsFromHMONITOR(
                hmonitor, ctypes.byref(count)
            )
            if not ok or count.value == 0:
                continue
            array = (_PHYSICAL_MONITOR * count.value)()
            if not _dxva2.GetPhysicalMonitorsFromHMONITOR(hmonitor, count, array):
                continue
            try:
                for index in range(count.value):
                    physical = array[index]
                    minimum = wintypes.DWORD()
                    current = wintypes.DWORD()
                    maximum = wintypes.DWORD()
                    readable = bool(
                        _dxva2.GetMonitorBrightness(
                            physical.hPhysicalMonitor,
                            ctypes.byref(minimum),
                            ctypes.byref(current),
                            ctypes.byref(maximum),
                        )
                    )
                    monitor = Monitor(
                        index=0,  # renumbered after the sort below
                        device=info.szDevice,
                        label=_label(vendor, product, adapter.DeviceString),
                        hardware_id=hardware_id,
                        serial=serial,
                        primary=bool(info.dwFlags & 0x1),  # MONITORINFOF_PRIMARY
                        left=info.rcMonitor.left,
                        top=info.rcMonitor.top,
                        width=info.rcMonitor.right - info.rcMonitor.left,
                        height=info.rcMonitor.bottom - info.rcMonitor.top,
                        minimum=minimum.value if readable else None,
                        current=current.value if readable else None,
                        maximum=maximum.value if readable else None,
                    )
                    collected.append(
                        _Physical(
                            monitor=monitor,
                            handle=physical.hPhysicalMonitor,
                            array=array,
                            count=count.value,
                        )
                    )
            except Exception:  # noqa: BLE001 — a broken panel must not hide the others
                _log.debug("display: reading a physical monitor failed", exc_info=True)
        collected.sort(key=lambda item: _device_number(item.monitor.device))
        for number, item in enumerate(collected, start=1):
            item.monitor = replace(item.monitor, index=number)
        yield collected
    finally:
        destroyed: set[int] = set()
        for item in collected:
            identity = id(item.array)
            if identity in destroyed:
                continue
            destroyed.add(identity)
            try:
                _dxva2.DestroyPhysicalMonitors(item.count, item.array)
            except Exception:  # noqa: BLE001 — closing a handle is best-effort
                _log.debug("display: DestroyPhysicalMonitors failed", exc_info=True)


def list_monitors() -> list[Monitor]:
    with _physical_monitors() as items:
        return [item.monitor for item in items]


def _percent_to_raw(monitor: Monitor, percent: int) -> int:
    minimum = monitor.minimum or 0
    maximum = monitor.maximum if monitor.maximum is not None else 100
    span = max(1, maximum - minimum)
    return minimum + round(span * max(0, min(100, int(percent))) / 100)


def set_levels(levels: dict[str, int]) -> dict[str, str]:
    """Apply ``{device: percent}``; returns ``{device: error}`` for the ones that failed."""
    errors: dict[str, str] = {}
    with _physical_monitors() as items:
        for item in items:
            monitor = item.monitor
            if monitor.device not in levels:
                continue
            if not monitor.supported:
                errors[monitor.device] = "panel does not answer DDC/CI"
                continue
            target = int(levels[monitor.device])
            raw = _percent_to_raw(monitor, target)
            if not _dxva2.SetMonitorBrightness(item.handle, raw):
                errors[monitor.device] = (
                    f"SetMonitorBrightness failed (error {ctypes.get_last_error()})"
                )
                continue
            # Some panels acknowledge the write but apply it a frame later; read back a
            # few times so a successful command never reports the old value.
            for _ in range(6):
                current = wintypes.DWORD()
                minimum = wintypes.DWORD()
                maximum = wintypes.DWORD()
                if not _dxva2.GetMonitorBrightness(
                    item.handle,
                    ctypes.byref(minimum),
                    ctypes.byref(current),
                    ctypes.byref(maximum),
                ):
                    break
                span = max(1, maximum.value - minimum.value)
                applied = round((current.value - minimum.value) * 100 / span)
                if abs(applied - target) <= 1:
                    break
                time.sleep(0.08)
    return errors
