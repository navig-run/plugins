"""The webcam's own controls, over Windows' standard camera interface.

DirectShow exposes every USB camera's controls through two interfaces on its
capture filter: ``IAMVideoProcAmp`` (brightness, contrast, saturation,
sharpness, gamma, white balance, backlight, gain) and ``IAMCameraControl``
(pan, tilt, zoom, exposure, focus). Setting them does NOT open a video stream,
so it works while OBS is capturing the camera — the values live in the camera
itself (that is also why another app, such as the vendor's own controller,
can overwrite them).

Each control has a range (min, max, step, default) and a mode: ``auto`` or
``manual``. Windows only; elsewhere every call raises :class:`CameraError`.
"""

from __future__ import annotations

import ctypes
import sys
from ctypes import HRESULT, POINTER, byref, c_long
from dataclasses import dataclass
from typing import Any

# VideoProcAmpProperty / CameraControlProperty (strmif.h)
PROCAMP = {
    "brightness": 0, "contrast": 1, "hue": 2, "saturation": 3, "sharpness": 4,
    "gamma": 5, "color": 6, "white_balance": 7, "backlight": 8, "gain": 9,
}
CAMCTRL = {
    "pan": 0, "tilt": 1, "roll": 2, "zoom": 3, "exposure": 4, "iris": 5, "focus": 6,
}
CONTROLS = {**{k: ("procamp", v) for k, v in PROCAMP.items()},
            **{k: ("camera", v) for k, v in CAMCTRL.items()}}
FLAG_AUTO, FLAG_MANUAL = 0x1, 0x2


class CameraError(RuntimeError):
    pass


@dataclass(frozen=True)
class Control:
    name: str
    value: int
    auto: bool
    min: int
    max: int
    step: int
    default: int
    can_auto: bool

    def as_dict(self) -> dict[str, Any]:
        return {"value": self.value, "auto": self.auto, "min": self.min, "max": self.max,
                "step": self.step, "default": self.default, "can_auto": self.can_auto}


def _com():
    if sys.platform != "win32":
        raise CameraError("camera controls are Windows-only")
    try:
        import comtypes
        import comtypes.automation  # noqa: F401  (VARIANT, used as comtypes.automation)
        import comtypes.client  # noqa: F401
        from comtypes import COMMETHOD, GUID, IUnknown
    except ImportError as exc:
        raise CameraError("camera controls need the 'comtypes' package (pip install comtypes)") from exc
    return comtypes, COMMETHOD, GUID, IUnknown


_IFACES: dict[str, Any] = {}


def _interfaces() -> dict[str, Any]:
    if _IFACES:
        return _IFACES
    comtypes, COMMETHOD, GUID, IUnknown = _com()
    from ctypes.wintypes import DWORD, LPOLESTR

    class IEnumMoniker(IUnknown):
        _iid_ = GUID("{00000102-0000-0000-C000-000000000046}")

    class IPropertyBag(IUnknown):
        _iid_ = GUID("{55272A00-42CB-11CE-8135-00AA004BB851}")
        _methods_ = [
            COMMETHOD([], HRESULT, "Read", (["in"], LPOLESTR, "name"),
                      (["in"], POINTER(comtypes.automation.VARIANT), "var"),
                      (["in"], ctypes.c_void_p, "log")),
            COMMETHOD([], HRESULT, "Write", (["in"], LPOLESTR, "name"),
                      (["in"], POINTER(comtypes.automation.VARIANT), "var")),
        ]

    class IMoniker(IUnknown):
        _iid_ = GUID("{0000000F-0000-0000-C000-000000000046}")
        _methods_ = [
            COMMETHOD([], HRESULT, "GetClassID", (["out"], POINTER(GUID))),
            COMMETHOD([], HRESULT, "IsDirty"),
            COMMETHOD([], HRESULT, "Load", (["in"], ctypes.c_void_p)),
            COMMETHOD([], HRESULT, "Save", (["in"], ctypes.c_void_p), (["in"], ctypes.c_int)),
            COMMETHOD([], HRESULT, "GetSizeMax", (["out"], POINTER(ctypes.c_ulonglong))),
            COMMETHOD([], HRESULT, "BindToObject", (["in"], ctypes.c_void_p), (["in"], ctypes.c_void_p),
                      (["in"], POINTER(GUID)), (["out"], POINTER(POINTER(IUnknown)))),
            COMMETHOD([], HRESULT, "BindToStorage", (["in"], ctypes.c_void_p), (["in"], ctypes.c_void_p),
                      (["in"], POINTER(GUID)), (["out"], POINTER(POINTER(IUnknown)))),
        ]

    IEnumMoniker._methods_ = [
        COMMETHOD([], HRESULT, "Next", (["in"], ctypes.c_ulong, "celt"),
                  (["out"], POINTER(POINTER(IMoniker)), "rgelt"),
                  (["out"], POINTER(ctypes.c_ulong), "fetched")),
        COMMETHOD([], HRESULT, "Skip", (["in"], ctypes.c_ulong)),
        COMMETHOD([], HRESULT, "Reset"),
        COMMETHOD([], HRESULT, "Clone", (["out"], POINTER(POINTER(IEnumMoniker)))),
    ]

    class ICreateDevEnum(IUnknown):
        _iid_ = GUID("{29840822-5B84-11D0-BD3B-00A0C911CE86}")
        _methods_ = [
            COMMETHOD([], HRESULT, "CreateClassEnumerator", (["in"], POINTER(GUID), "clsid"),
                      (["out"], POINTER(POINTER(IEnumMoniker)), "enum"),
                      (["in"], DWORD, "flags")),
        ]

    def _amp(iid: str) -> Any:
        class _I(IUnknown):
            _iid_ = GUID(iid)
            _methods_ = [
                COMMETHOD([], HRESULT, "GetRange", (["in"], c_long, "prop"),
                          (["out"], POINTER(c_long)), (["out"], POINTER(c_long)),
                          (["out"], POINTER(c_long)), (["out"], POINTER(c_long)),
                          (["out"], POINTER(c_long))),
                COMMETHOD([], HRESULT, "Set", (["in"], c_long, "prop"), (["in"], c_long, "value"),
                          (["in"], c_long, "flags")),
                COMMETHOD([], HRESULT, "Get", (["in"], c_long, "prop"),
                          (["out"], POINTER(c_long)), (["out"], POINTER(c_long))),
            ]
        return _I

    _IFACES.update(
        IPropertyBag=IPropertyBag, IMoniker=IMoniker, ICreateDevEnum=ICreateDevEnum,
        procamp=_amp("{C6E13360-30AC-11D0-A18C-00A0C9118956}"),
        camera=_amp("{C6E13370-30AC-11D0-A18C-00A0C9118956}"),
        GUID=GUID,
    )
    return _IFACES


def _devices() -> list[tuple[str, Any]]:
    """(friendly name, moniker) for every video capture device."""
    import comtypes
    import comtypes.automation  # noqa: F401
    import comtypes.client

    i = _interfaces()
    GUID = i["GUID"]
    comtypes.CoInitialize()
    dev_enum = comtypes.client.CreateObject(
        GUID("{62BE5D10-60EB-11D0-BD3B-00A0C911CE86}"), interface=i["ICreateDevEnum"])
    try:
        enum = dev_enum.CreateClassEnumerator(GUID("{860BB310-5D01-11D0-BD3B-00A0C911CE86}"), 0)
    except (OSError, ValueError):
        return []
    if not enum:
        return []
    out = []
    while True:
        try:
            mon, fetched = enum.Next(1)
        except (OSError, ValueError):
            break
        if not fetched:
            break
        bag = mon.BindToStorage(None, None, byref(i["IPropertyBag"]._iid_))
        bag = bag.QueryInterface(i["IPropertyBag"])
        var = comtypes.automation.VARIANT()
        try:
            bag.Read("FriendlyName", byref(var), None)
            name = str(var.value)
        except (OSError, ValueError):
            name = "?"
        out.append((name, mon))
    return out


def list_cameras() -> list[str]:
    return [n for n, _ in _devices()]


class Camera:
    """One camera's controls. ``name`` matches a friendly name (substring)."""

    def __init__(self, name: str | None = None) -> None:
        import comtypes

        i = _interfaces()
        devs = _devices()
        pick = [d for d in devs if (name or "").lower() in d[0].lower()] if name else devs
        # Skip virtual cameras: they have no controls of their own.
        real = [d for d in pick if "virtual" not in d[0].lower()]
        if not (real or pick):
            raise CameraError(f"no camera matching {name!r} (found: {', '.join(n for n, _ in devs) or 'none'})")
        self.name, mon = (real or pick)[0]
        unk = mon.BindToObject(None, None, byref(comtypes.IUnknown._iid_))
        self._ifaces: dict[str, Any] = {}
        for key in ("procamp", "camera"):
            try:
                self._ifaces[key] = unk.QueryInterface(i[key])
            except (OSError, comtypes.COMError):
                pass

    def _iface(self, control: str) -> tuple[Any, int]:
        if control not in CONTROLS:
            raise CameraError(f"unknown control {control!r} (one of: {', '.join(CONTROLS)})")
        kind, prop = CONTROLS[control]
        iface = self._ifaces.get(kind)
        if iface is None:
            raise CameraError(f"{self.name} has no {kind} controls")
        return iface, prop

    def read(self, control: str) -> Control | None:
        iface, prop = self._iface(control)
        import comtypes

        try:
            lo, hi, step, default, caps = iface.GetRange(prop)
            value, flags = iface.Get(prop)
        except (OSError, ValueError, comtypes.COMError):
            return None  # the camera does not support this control
        return Control(control, value, bool(flags & FLAG_AUTO), lo, hi, step, default, bool(caps & FLAG_AUTO))

    def read_all(self) -> dict[str, Control]:
        out = {}
        for name in CONTROLS:
            try:
                c = self.read(name)
            except CameraError:
                c = None
            if c is not None:
                out[name] = c
        return out

    def write(self, control: str, value: int | None = None, *, auto: bool = False) -> Control:
        """Set a value (manual) or hand the control back to the camera (auto)."""
        cur = self.read(control)
        if cur is None:
            raise CameraError(f"{self.name} does not support {control}")
        iface, prop = self._iface(control)
        if auto:
            if not cur.can_auto:
                raise CameraError(f"{control} has no auto mode on {self.name}")
            iface.Set(prop, cur.value, FLAG_AUTO)
        else:
            v = cur.value if value is None else int(value)
            v = max(cur.min, min(cur.max, v))
            if cur.step > 1:
                v = cur.min + round((v - cur.min) / cur.step) * cur.step
            iface.Set(prop, v, FLAG_MANUAL)
        new = self.read(control)
        assert new is not None
        return new
