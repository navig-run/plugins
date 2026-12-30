"""uiautomator over plain adb — dependency-free "eyes and hands" for Android.

The richer UI layer (``navig mobile ui …``) drives **agent-device**, a Node CLI. This
module covers the same loop with nothing but adb, which is what makes an emulator
useful out of the box and keeps the plugin pure-Python:

    dump the accessibility tree → give every actionable node a stable ``@eN`` ref
    → tap / type / swipe / key by ref or by coordinate.

Two traps it encodes rather than hides:

* ``uiautomator dump`` fails with "could not get idle state" while the screen animates —
  transient, so it is retried instead of reported as "no UI".
* ``adb shell input text`` is ASCII-only and passes literal spaces as separate
  arguments: spaces become ``%s``, and non-ASCII is refused with a real message
  instead of silently typing nothing. (Cyrillic/CJK needs an IME that accepts
  broadcasts, e.g. ADBKeyboard.)

Coordinates are device pixels: bounds come straight from the dump, so it works at any
resolution/density without scaling the numbers.
"""

from __future__ import annotations

import re
import tempfile
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from navig_mobile.engine.android import adb
from navig_mobile.engine.base import DeviceError

from navig_sdk.host import command_name  # noqa: E402

CMD = command_name("mobile")

_BOUNDS_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")
_REMOTE_PATHS = ("/sdcard/navig_ui.xml", "/data/local/tmp/navig_ui.xml")

#: Named Android key events accepted by ``input key``.
KEYS: dict[str, int] = {
    "back": 4, "home": 3, "menu": 82, "enter": 66, "tab": 61, "escape": 111,
    "delete": 67, "del": 67, "forward-del": 112, "space": 62,
    "up": 19, "down": 20, "left": 21, "right": 22,
    "power": 26, "wakeup": 224, "sleep": 223, "camera": 27,
    "volume-up": 24, "volume-down": 25, "mute": 164,
    "app-switch": 187, "recent": 187, "search": 84, "page-up": 92, "page-down": 93,
}


@dataclass
class UINode:
    """One accessibility node, with the ref an agent can act on."""

    ref: str
    class_name: str
    text: str = ""
    desc: str = ""
    resource_id: str = ""
    package: str = ""
    bounds: tuple[int, int, int, int] = (0, 0, 0, 0)
    clickable: bool = False
    editable: bool = False
    checkable: bool = False
    checked: bool = False
    scrollable: bool = False
    enabled: bool = True
    password: bool = False
    focused: bool = False
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def center(self) -> tuple[int, int]:
        x1, y1, x2, y2 = self.bounds
        return (x1 + x2) // 2, (y1 + y2) // 2

    @property
    def label(self) -> str:
        return self.text or self.desc or self.resource_id.rsplit("/", 1)[-1] or self.class_name

    @property
    def actionable(self) -> bool:
        return bool(self.clickable or self.editable or self.scrollable or self.checkable
                    or self.text or self.desc)

    def to_dict(self) -> dict[str, Any]:
        d = dict(self.__dict__)
        d["bounds"] = list(self.bounds)
        d["center"] = list(self.center)
        d["label"] = self.label
        return d


# ── dump ─────────────────────────────────────────────────────────────────────

def _true(value: str | None) -> bool:
    return (value or "").strip().lower() == "true"


def _parse(xml_text: str) -> list[UINode]:
    """Parse a uiautomator dump into refs, in document order (stable per screen)."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise DeviceError(f"uiautomator dump was not valid XML: {exc}") from exc
    nodes: list[UINode] = []
    n = 0
    for el in root.iter("node"):
        match = _BOUNDS_RE.match(el.get("bounds", "") or "")
        if not match:
            continue
        x1, y1, x2, y2 = (int(g) for g in match.groups())
        if x2 <= x1 or y2 <= y1:
            continue  # invisible / zero-area (uiautomator emits these)
        node = UINode(
            ref="",
            class_name=el.get("class", "") or "",
            text=(el.get("text", "") or "").strip(),
            desc=(el.get("content-desc", "") or "").strip(),
            resource_id=el.get("resource-id", "") or "",
            package=el.get("package", "") or "",
            bounds=(x1, y1, x2, y2),
            clickable=_true(el.get("clickable")),
            editable=el.get("class", "").endswith("EditText"),
            checkable=_true(el.get("checkable")),
            checked=_true(el.get("checked")),
            scrollable=_true(el.get("scrollable")),
            enabled=_true(el.get("enabled")) or el.get("enabled") is None,
            password=_true(el.get("password")),
            focused=_true(el.get("focused")),
        )
        if node.actionable:
            n += 1
            node.ref = f"@e{n}"
        nodes.append(node)
    if not nodes:
        raise DeviceError("uiautomator returned an empty tree — is the screen locked/off?")
    return nodes


def dump(serial: str, *, timeout: float = 30.0, retries: int = 2) -> list[UINode]:
    """Snapshot the current screen's accessibility tree (``@e1…`` refs included)."""
    last = ""
    for attempt in range(max(1, retries + 1)):
        for remote in _REMOTE_PATHS:
            rc, out = adb.shell(serial, f"uiautomator dump {remote}", timeout=timeout)
            last = out.strip()
            if rc != 0 or "dumped" not in out.lower():
                continue  # try the other path, then retry the loop
            with tempfile.TemporaryDirectory(prefix="navig-ui-") as tmp:
                local = Path(tmp) / "ui.xml"
                prc, pout = adb.run(["pull", remote, str(local)], serial=serial, timeout=30)
                if prc != 0 or not local.is_file() or local.stat().st_size == 0:
                    last = pout.strip() or "pull of the UI dump failed"
                    continue
                return _parse(local.read_text(encoding="utf-8", errors="replace"))
        if attempt < retries:
            time.sleep(0.7)  # the screen was mid-animation; let it settle
    first = last.splitlines()[0].rstrip() if last else ""
    hint = ""
    if "idle state" in last.lower():
        hint = (
            " The screen never went idle — an indeterminate spinner/animation is "
            "running, so uiautomator refuses to dump it. Navigate to a static screen "
            "(or open the target screen by hand) and retry, or use the agent-device "
            "path: `navig mobile ui snapshot`."
        )
    raise DeviceError(
        "uiautomator dump failed"
        + (f" — {first.rstrip('.')}" if first else "")
        + "."
        + hint
        + ("" if hint else f" Unlock the screen and retry, or use `{CMD} ui snapshot`.")
    )


# ── find ─────────────────────────────────────────────────────────────────────

def find(
    nodes: list[UINode],
    needle: str,
    *,
    by: str = "auto",
    exact: bool = False,
) -> list[UINode]:
    """Nodes matching ``needle`` — by ref, text, content-desc, resource-id or class."""
    if not needle:
        return []
    if needle.startswith("@"):
        return [n for n in nodes if n.ref == needle]
    target = needle if exact else needle.lower()

    def hit(value: str) -> bool:
        if not value:
            return False
        return value == target if exact else target in value.lower()

    fields = {
        "text": ("text",),
        "desc": ("desc",),
        "id": ("resource_id",),
        "class": ("class_name",),
        "auto": ("text", "desc", "resource_id", "class_name"),
    }.get(by, ("text", "desc", "resource_id", "class_name"))
    out: list[UINode] = []
    for node in nodes:
        if any(hit(str(getattr(node, f, "") or "")) for f in fields):
            out.append(node)
    return out


def by_ref(nodes: list[UINode], ref: str) -> UINode:
    hit = find(nodes, ref if ref.startswith("@") else f"@{ref}")
    if not hit:
        raise DeviceError(f"No element {ref!r} on this screen — re-run `dump` for fresh refs.")
    return hit[0]


def focused_node(nodes: list[UINode]) -> UINode | None:
    """The node holding input focus (the D-pad/remote cursor), if any."""
    return next((n for n in nodes if n.focused), None)


# ── hands ────────────────────────────────────────────────────────────────────

def tap(serial: str, x: int, y: int) -> None:
    rc, out = adb.shell(serial, f"input tap {int(x)} {int(y)}")
    if rc != 0:
        raise DeviceError(out.strip() or "input tap failed")


def tap_node(serial: str, node: UINode) -> None:
    tap(serial, *node.center)


def swipe(serial: str, x1: int, y1: int, x2: int, y2: int, *, duration_ms: int = 300) -> None:
    rc, out = adb.shell(
        serial, f"input swipe {int(x1)} {int(y1)} {int(x2)} {int(y2)} {int(duration_ms)}")
    if rc != 0:
        raise DeviceError(out.strip() or "input swipe failed")


def long_press(serial: str, x: int, y: int, *, duration_ms: int = 800) -> None:
    # `input` has no long-press verb: a swipe that never moves *is* a long press.
    swipe(serial, x, y, x, y, duration_ms=duration_ms)


def scroll(serial: str, direction: str = "down", *, percent: float = 0.6) -> None:
    """Swipe within the middle band of the screen — scrolls the focused scrollable."""
    w, h = screen_size(serial)
    cx, cy = w // 2, h // 2
    span = int(h * min(0.9, max(0.1, percent)) / 2)
    vectors = {
        "down": (cx, cy + span, cx, cy - span),
        "up": (cx, cy - span, cx, cy + span),
        "right": (cx - span, cy, cx + span, cy),
        "left": (cx + span, cy, cx - span, cy),
    }
    if direction not in vectors:
        raise DeviceError(f"Unknown scroll direction {direction!r} — use up/down/left/right.")
    swipe(serial, *vectors[direction], duration_ms=400)


def screen_size(serial: str) -> tuple[int, int]:
    rc, out = adb.shell(serial, "wm size")
    m = re.search(r"(\d+)\s*x\s*(\d+)", out or "")
    if rc != 0 or not m:
        return 1080, 1920
    w, h = int(m.group(1)), int(m.group(2))
    override = re.search(r"Override size:\s*(\d+)\s*x\s*(\d+)", out or "")
    if override:  # a resized display still reports the physical size first
        w, h = int(override.group(1)), int(override.group(2))
    return w, h


def _input_arg(text: str) -> str:
    """``input text`` wants spaces as ``%s`` and cannot type non-ASCII."""
    if any(ord(ch) > 127 for ch in text):
        raise DeviceError(
            "`input text` is ASCII-only — non-ASCII text (Cyrillic, CJK, emoji) cannot be "
            "typed this way. Options: type via the on-screen IME, or install an "
            "adb-broadcast IME (ADBKeyboard) and use it. ASCII text (URLs, codes, emails) "
            "works as-is."
        )
    return adb.shell_quote(text.replace(" ", "%s"))


def type_text(serial: str, text: str) -> None:
    rc, out = adb.shell(serial, f"input text {_input_arg(text)}")
    if rc != 0:
        raise DeviceError(out.strip() or "input text failed")


def key(serial: str, name: str) -> None:
    token = str(name).strip()
    code = int(token) if token.isdigit() else KEYS.get(token.lower())
    if code is None:
        raise DeviceError(
            f"Unknown key {name!r} — use a name ({', '.join(sorted(KEYS))}) or a keycode."
        )
    rc, out = adb.shell(serial, f"input keyevent {code}")
    if rc != 0:
        raise DeviceError(out.strip() or "input keyevent failed")


def erase(serial: str, count: int = 40) -> None:
    """Backspace ``count`` times (a text field has no clear verb over adb)."""
    n = max(1, min(int(count), 200))
    rc, out = adb.shell(serial, "; ".join(["input keyevent 67"] * n), timeout=60)
    if rc != 0:
        raise DeviceError(out.strip() or "erase failed")


# ── context ──────────────────────────────────────────────────────────────────

def foreground(serial: str) -> str:
    """Current focused window (``package/activity``) — cheap proof of what's on screen."""
    rc, out = adb.shell(serial, "dumpsys window | grep -E 'mCurrentFocus|mFocusedApp'")
    for line in (out or "").splitlines():
        if "mCurrentFocus" in line and "=" in line:
            return line.split("=", 1)[1].strip()
    return ""
