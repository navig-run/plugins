"""The microphones and speakers of this computer, under names that do not move.

A PortAudio index changes whenever something is plugged in, so it is never stored. On
Windows the identity is the endpoint id Windows itself assigns, read from ``winmm`` without
any extra package; it survives a replug and tells two speakers with the same name apart.
Elsewhere the identity is the driver's name for the device, and two devices sharing it are
reported as ambiguous rather than guessed at.

Listing never opens a device.
"""

from __future__ import annotations

import hashlib
import re
import sys
from dataclasses import dataclass
from typing import Any

from navig_voice.devices import DeviceError, DeviceProfile, host_id

INPUT, OUTPUT = "input", "output"


@dataclass(frozen=True)
class Endpoint:
    """One microphone or speaker."""

    id: str
    name: str
    kind: str
    default: bool = False
    #: Another endpoint of the same kind carries the same name.
    same_name: bool = False
    #: Two endpoints share one id, so neither can be chosen safely.
    ambiguous: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "kind": self.kind, "default": self.default,
                "same_name": self.same_name, "ambiguous": self.ambiguous}


_ADDRESS = re.compile(r"\b[0-9A-Fa-f]{2}(?:[:_\-][0-9A-Fa-f]{2}){5}\b")


def _public(name: str) -> str:
    """A name that is safe to store: Linux puts the Bluetooth address into some."""
    return " ".join(_ADDRESS.sub("", name).split())


def available() -> list[Endpoint]:
    """Every active endpoint, default first."""
    raw = _windows() if sys.platform == "win32" else _portaudio()
    names = [(kind, name) for _id, name, kind, _default in raw]
    ids = [(kind, eid) for eid, _name, kind, _default in raw]
    found = [Endpoint(eid, _public(name), kind, default, names.count((kind, name)) > 1, ids.count((kind, eid)) > 1)
             for eid, name, kind, default in raw]
    return sorted(found, key=lambda e: (e.kind, not e.default))


def find(endpoint_id: str, kind: str) -> Endpoint:
    """The active endpoint with this id; a missing one is an error, never a substitute."""
    what = "microphone" if kind == INPUT else "speaker"
    if not endpoint_id:
        raise DeviceError(f"no {what} is chosen", code=f"no_{kind}", hint="run setup and choose one")
    for endpoint in available():
        if endpoint.id == endpoint_id and endpoint.kind == kind:
            if endpoint.ambiguous:
                raise DeviceError(f"two {what}s share the name '{endpoint.name}'", code="ambiguous_endpoint",
                                  hint="rename one of them in the system sound settings")
            return endpoint
    raise DeviceError(f"the chosen {what} is not connected", code=f"{kind}_missing",
                      hint="reconnect it, or run repair to choose another")


def binding(profile: DeviceProfile) -> str:
    """What an audio observation was made on. Any change here makes it stale."""
    parts = (host_id(), profile.mode, profile.input_id, profile.output_id, profile.input_name,
             profile.output_name, _package_version("sounddevice"))
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]


def _package_version(name: str) -> str:
    from importlib.metadata import PackageNotFoundError, version  # noqa: PLC0415

    try:
        return version(name)
    except PackageNotFoundError:
        return ""


# ── PortAudio ────────────────────────────────────────────────────────────


def _sounddevice() -> Any:
    try:
        import sounddevice  # noqa: PLC0415 - optional extra
    except ImportError as exc:
        raise DeviceError("the audio package is not installed", code="audio_missing",
                          hint='navig store install "pip:navig-voice[capsula]"') from exc
    except OSError as exc:  # the PortAudio library itself is missing (Linux)
        raise DeviceError("the PortAudio library is not installed", code="audio_missing",
                          hint="install libportaudio2, then try again") from exc
    return sounddevice


def refresh() -> None:
    """Let PortAudio see devices plugged in since it started. No stream may be open."""
    sd = _sounddevice()
    sd._terminate()
    sd._initialize()


def index_of(endpoint_id: str, kind: str) -> int:
    """The PortAudio index of an endpoint right now."""
    endpoint = find(endpoint_id, kind)
    sd = _sounddevice()
    channels = "max_input_channels" if kind == INPUT else "max_output_channels"
    devices = [(i, d) for i, d in enumerate(sd.query_devices()) if d[channels] > 0]
    if sys.platform != "win32":
        hits = [i for i, d in devices if _portaudio_id(sd, d, kind) == endpoint_id]
    else:
        # PortAudio lists its MME devices in winmm order behind one "mapper" entry.
        mme = [(i, d) for i, d in devices if sd.query_hostapis(d["hostapi"])["name"] == "MME"][1:]
        order = [eid for eid, _short in _winmm(kind)]
        position = order.index(endpoint_id)
        short = _winmm(kind)[position][1]
        hits = [mme[position][0]] if position < len(mme) and mme[position][1]["name"][:31] == short[:31] else []
    if len(hits) != 1:
        raise DeviceError(f"'{endpoint.name}' is not ready yet", code=f"{kind}_missing",
                          hint="wait a moment after connecting it, then try again")
    return hits[0]


def _portaudio_id(sd: Any, device: Any, kind: str) -> str:
    api = sd.query_hostapis(device["hostapi"])["name"]
    return "pa:" + hashlib.sha256(f"{api}|{kind}|{device['name']}".encode()).hexdigest()[:16]


def _portaudio() -> list[tuple[str, str, str, bool]]:
    sd = _sounddevice()
    rows = []
    for kind, key, default in ((INPUT, "max_input_channels", 0), (OUTPUT, "max_output_channels", 1)):
        for index, device in enumerate(sd.query_devices()):
            if device[key] > 0:
                rows.append((_portaudio_id(sd, device, kind), str(device["name"]), kind,
                             index == sd.default.device[default]))
    return rows


# ── Windows ──────────────────────────────────────────────────────────────


def _windows() -> list[tuple[str, str, str, bool]]:
    rows = []
    for kind in (INPUT, OUTPUT):
        for position, (eid, short) in enumerate(_winmm(kind)):
            # winmm puts the default device first and cuts names at 31 characters.
            rows.append((eid, _registry_name(eid, kind) or short, kind, position == 0))
    return rows


def _winmm(kind: str) -> list[tuple[str, str]]:
    """``(endpoint id, short name)`` in winmm order."""
    import ctypes  # noqa: PLC0415
    from ctypes import wintypes  # noqa: PLC0415

    class Caps(ctypes.Structure):
        _fields_ = [("manufacturer", wintypes.WORD), ("product", wintypes.WORD),
                    ("version", wintypes.DWORD), ("name", wintypes.WCHAR * 32),
                    ("formats", wintypes.DWORD), ("channels", wintypes.WORD),
                    ("reserved", wintypes.WORD), ("support", wintypes.DWORD)]

    winmm = ctypes.WinDLL("winmm")
    prefix = "waveIn" if kind == INPUT else "waveOut"
    message = getattr(winmm, f"{prefix}Message")
    message.argtypes = [ctypes.c_void_p, wintypes.UINT, ctypes.c_void_p, ctypes.c_void_p]
    message.restype = wintypes.UINT
    caps_of = getattr(winmm, f"{prefix}GetDevCapsW")
    caps_of.argtypes = [ctypes.c_size_t, ctypes.c_void_p, wintypes.UINT]
    size_query, id_query = 0x0812, 0x0811  # DRV_QUERYFUNCTIONINSTANCEIDSIZE / …ID
    # WAVEINCAPS is WAVEOUTCAPS without its last field.
    caps_size = ctypes.sizeof(Caps) - (4 if kind == INPUT else 0)
    rows = []
    for index in range(getattr(winmm, f"{prefix}GetNumDevs")()):
        caps, size = Caps(), wintypes.ULONG()
        if caps_of(index, ctypes.byref(caps), caps_size) or message(index, size_query, ctypes.byref(size), None):
            continue
        text = ctypes.create_unicode_buffer(size.value // 2 + 1)
        if message(index, id_query, text, size.value) == 0 and text.value:
            rows.append((text.value, caps.name))
    return rows


def _registry_name(endpoint_id: str, kind: str) -> str:
    """The full name Windows shows, e.g. ``Speakers (Capsula)``."""
    import winreg  # noqa: PLC0415

    flow = "Capture" if kind == INPUT else "Render"
    key = (r"SOFTWARE\Microsoft\Windows\CurrentVersion\MMDevices\Audio" + f"\\{flow}\\"
           + endpoint_id.rpartition(".")[2] + r"\Properties")
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key) as handle:
            label = winreg.QueryValueEx(handle, "{a45c254e-df1c-4efd-8020-67d146a850e0},2")[0]
            adapter = winreg.QueryValueEx(handle, "{b3f8fa53-0004-438e-9003-51a46e139bfc},6")[0]
    except OSError:
        return ""
    return f"{label} ({adapter})"


__all__ = ["Endpoint", "INPUT", "OUTPUT", "available", "binding", "find", "index_of", "refresh"]
