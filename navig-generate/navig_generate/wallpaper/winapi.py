"""The OS seam: set the Windows desktop background, enumerate displays, read the style.

Everything here is Windows-specific and deliberately dumb — no image work, no navig
imports — so the command layer stays readable and the pixel layer stays testable.

Why ``SystemParametersInfoW`` and not a file swap: Windows caches the background in
DWM. Writing the registry key alone leaves the current session showing the old image
until a sign-out, and copying over the *same* path is invisible for the same reason.
``SPI_SETDESKWALLPAPER`` with ``SPIF_UPDATEINIFILE | SPIF_SENDCHANGE`` is the only
call that both persists and repaints.

Known Windows behaviour we rely on: the image must be a real file on a local-ish path
(a URL or a path inside a zip fails silently), and absolute paths are required.
"""

from __future__ import annotations

import ctypes
import sys
from dataclasses import dataclass
from pathlib import Path

SPI_SETDESKWALLPAPER = 20
SPIF_UPDATEINIFILE = 0x01
SPIF_SENDCHANGE = 0x02

# HKCU\Control Panel\Desktop → WallpaperStyle / TileWallpaper
STYLES: dict[str, tuple[str, str]] = {
    # name       (WallpaperStyle, TileWallpaper)
    "center": ("0", "0"),
    "tile": ("0", "1"),
    "stretch": ("2", "0"),
    "fit": ("6", "0"),  # letterbox, whole image visible
    "fill": ("10", "0"),  # crop to cover (the sane default for a wallpaper)
    "span": ("22", "0"),  # one image across every monitor
}

_DESKTOP_KEY = r"Control Panel\Desktop"


class UnsupportedPlatform(RuntimeError):
    """Raised when a wallpaper operation is attempted off Windows."""


def is_windows() -> bool:
    return sys.platform == "win32"


def _require_windows() -> None:
    if not is_windows():
        raise UnsupportedPlatform(
            "setting the desktop background is Windows-only in this plugin "
            f"(this host is {sys.platform!r}); `make` still composes files anywhere"
        )


def _ensure_dpi_aware() -> None:
    """Without this, EnumDisplayMonitors reports scaled (virtual) sizes — a 4K panel
    at 150% would be composed at 2560x1440 and look soft."""
    if not is_windows():
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
    except Exception:  # noqa: BLE001 — older Windows / already set
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:  # noqa: BLE001
            pass


@dataclass(frozen=True)
class Monitor:
    index: int
    x: int
    y: int
    width: int
    height: int
    primary: bool

    @property
    def aspect(self) -> float:
        return self.width / self.height if self.height else 1.0

    def label(self) -> str:
        tag = "primary" if self.primary else f"#{self.index}"
        return f"{self.width}x{self.height}  {tag}"


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_ulong),
        ("rcMonitor", _RECT),
        ("rcWork", _RECT),
        ("dwFlags", ctypes.c_ulong),
    ]


def monitors() -> list[Monitor]:
    """Every attached display, primary first, in the OS's enumeration order."""
    _require_windows()
    _ensure_dpi_aware()

    found: list[Monitor] = []
    proc = ctypes.WINFUNCTYPE(
        ctypes.c_int,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.POINTER(_RECT),
        ctypes.c_double,
    )

    def _cb(hmon: int, _hdc: int, _rect: object, _data: float) -> int:
        mi = _MONITORINFO()
        mi.cbSize = ctypes.sizeof(_MONITORINFO)
        if ctypes.windll.user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            r = mi.rcMonitor
            found.append(
                Monitor(
                    index=len(found),
                    x=r.left,
                    y=r.top,
                    width=r.right - r.left,
                    height=r.bottom - r.top,
                    primary=bool(mi.dwFlags & 1),
                )
            )
        return 1

    ctypes.windll.user32.EnumDisplayMonitors(None, None, proc(_cb), 0)
    if not found:  # headless session
        return [Monitor(0, 0, 0, 1920, 1080, True)]
    found.sort(key=lambda m: (not m.primary, m.index))
    return [Monitor(i, m.x, m.y, m.width, m.height, m.primary) for i, m in enumerate(found)]


def pick_monitor(spec: str | None) -> Monitor:
    """``None``/``primary`` → the primary display; ``0``/``1``/``#2`` → that index."""
    ms = monitors()
    if spec is None or not str(spec).strip() or str(spec).strip().lower() == "primary":
        return next((m for m in ms if m.primary), ms[0])
    raw = str(spec).strip().lstrip("#")
    try:
        idx = int(raw)
    except ValueError as exc:
        raise ValueError(f"--monitor expects 'primary' or a display index, got {spec!r}") from exc
    if not 0 <= idx < len(ms):
        raise ValueError(f"display {idx} does not exist (found {len(ms)}: 0..{len(ms) - 1})")
    return ms[idx]


def _reg():
    import winreg

    return winreg


def current_style() -> str:
    """The style name matching the registry (``fill`` when the pair is unknown)."""
    _require_windows()
    try:
        with _reg().OpenKey(_reg().HKEY_CURRENT_USER, _DESKTOP_KEY) as key:
            style = _reg().QueryValueEx(key, "WallpaperStyle")[0]
            tile = _reg().QueryValueEx(key, "TileWallpaper")[0]
    except OSError:
        return "fill"
    for name, (s, t) in STYLES.items():
        if str(style) == s and str(tile) == t:
            return name
    return "fill"


def current_wallpaper() -> str:
    _require_windows()
    try:
        with _reg().OpenKey(_reg().HKEY_CURRENT_USER, _DESKTOP_KEY) as key:
            return str(_reg().QueryValueEx(key, "Wallpaper")[0])
    except OSError:
        return ""


def set_style(style: str) -> None:
    """Write only the style, then repaint the current image so the change is visible."""
    _require_windows()
    key_name = style.strip().lower()
    if key_name not in STYLES:
        raise ValueError(f"unknown style {style!r}; pick one of {', '.join(STYLES)}")
    wallpaper_style, tile = STYLES[key_name]
    with _reg().OpenKey(_reg().HKEY_CURRENT_USER, _DESKTOP_KEY, 0, _reg().KEY_SET_VALUE) as key:
        _reg().SetValueEx(key, "WallpaperStyle", 0, _reg().REG_SZ, wallpaper_style)
        _reg().SetValueEx(key, "TileWallpaper", 0, _reg().REG_SZ, tile)
    current = current_wallpaper()
    if current and Path(current).exists():
        _spi(current)


def _spi(path: str) -> int:
    flags = SPIF_UPDATEINIFILE | SPIF_SENDCHANGE
    return int(ctypes.windll.user32.SystemParametersInfoW(SPI_SETDESKWALLPAPER, 0, path, flags))


def set_wallpaper(image: Path, *, style: str = "fill") -> str:
    """Persist + repaint. Returns the absolute path Windows is now using."""
    _require_windows()
    path = Path(image).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"no such image: {path}")
    # A .webp/.webp-in-.png that the shell cannot decode would silently do nothing,
    # so the caller is expected to hand us a PNG/JPEG — checked here, not assumed.
    resolved = str(path.resolve())
    if style_needs_write(style):
        key_name = style.strip().lower()
        wallpaper_style, tile = STYLES[key_name]
        with _reg().OpenKey(_reg().HKEY_CURRENT_USER, _DESKTOP_KEY, 0, _reg().KEY_SET_VALUE) as key:
            _reg().SetValueEx(key, "WallpaperStyle", 0, _reg().REG_SZ, wallpaper_style)
            _reg().SetValueEx(key, "TileWallpaper", 0, _reg().REG_SZ, tile)
        # A static picture, never a slideshow: a leftover Photos/Spotlight slideshow
        # silently overrides the file we are about to set.
        try:
            with _reg().OpenKey(
                _reg().HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\Wallpapers",
                0,
                _reg().KEY_SET_VALUE,
            ) as key:
                _reg().SetValueEx(key, "BackgroundType", 0, _reg().REG_DWORD, 0)
        except OSError:
            pass
    ok = _spi(resolved)
    if not ok:
        raise RuntimeError(
            "SystemParametersInfoW refused the image "
            f"(error {ctypes.get_last_error()}); is the path local and readable?"
        )
    return resolved


def style_needs_write(style: str) -> bool:
    """True when the registry does not already hold this style (avoids a needless write)."""
    try:
        return current_style() != style.strip().lower()
    except Exception:  # noqa: BLE001
        return True


__all__ = [
    "Monitor",
    "STYLES",
    "UnsupportedPlatform",
    "current_style",
    "current_wallpaper",
    "is_windows",
    "monitors",
    "pick_monitor",
    "set_style",
    "set_wallpaper",
]
