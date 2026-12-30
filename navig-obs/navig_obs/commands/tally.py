"""`navig obs tally` — the studio's ON AIR light, on the desk.

    navig obs tally            open the light (a thin always-on-top strip)
    navig obs tally status     print the state once (--json for scripts)

The light reads ``~/.navig/obs-show/tally.json``, which the show bridge in the
gateway keeps true from OBS's own events. It never talks to OBS itself, so
there is exactly one source of truth and no second connection.

Where: the top edge of the PRIMARY (work) screen, centred — right under a
webcam sitting between the two centre displays, so it is in view whenever you
look at the lens, and on a screen that never goes on air. It is click-through
and never takes focus.

| state                    | colour                 |
|--------------------------|------------------------|
| ON AIR (streaming)       | red, solid             |
| REC (recording only)     | amber, solid           |
| GOING LIVE / RECONNECTING| amber, pulsing         |
| OFF AIR                  | dim slate — never green|
| NO TALLY (bridge silent) | grey, dashed text      |
"""

from __future__ import annotations

import sys
from typing import Annotated

import typer

from navig_obs.commands._common import console, emit
from navig_obs.show import tally as tl

tally_app = typer.Typer(
    name="tally",
    help="The ON AIR light: a thin strip that shows what OBS is really doing.",
    invoke_without_command=True,
)

# (background, text colour, label). Red/amber/slate: never red-vs-green, so
# the states stay apart for colour-blind eyes too.
LOOK = {
    "live": ("#E5322D", "#FFFFFF", "ON AIR"),
    "rec": ("#F2A43A", "#1A1206", "REC"),
    "starting": ("#F2A43A", "#1A1206", "GOING LIVE"),
    "reconnecting": ("#F2A43A", "#1A1206", "RECONNECTING"),
    "off": ("#2A3140", "#7D879A", "OFF AIR"),
    "stale": ("#1B1F27", "#5A6272", "NO TALLY"),
}
PULSE = {"starting", "reconnecting"}


def look_for(snap: dict) -> tuple[str, str, str, bool]:
    """(bg, fg, label, pulses) for a tally snapshot."""
    key = "stale" if snap.get("stale") else str(snap.get("state") or "off")
    bg, fg, label = LOOK.get(key, LOOK["off"])
    return bg, fg, label, key in PULSE


@tally_app.callback()
def tally_light(
    ctx: typer.Context,
    width: Annotated[int, typer.Option("--width", help="Strip width in px.")] = 760,
    height: Annotated[int, typer.Option("--height", help="Strip height in px.")] = 18,
    edge: Annotated[str, typer.Option("--edge", help="top | bottom of the work screen.")] = "top",
) -> None:
    """Open the light (stays until closed from the taskbar or Ctrl+C)."""
    if ctx.invoked_subcommand:
        return
    try:
        import tkinter as tk
    except ImportError:  # pragma: no cover — tkinter ships with python.org builds
        console.print("[red]tkinter is not available in this Python[/red]")
        raise typer.Exit(1)

    root = tk.Tk()
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
    w = min(width, sw)
    x = (sw - w) // 2
    y = 0 if edge == "top" else sh - height
    root.geometry(f"{w}x{height}+{x}+{y}")
    label = tk.Label(root, font=("Segoe UI", max(7, height // 2 - 1), "bold"), bd=0)
    label.pack(fill="both", expand=True)
    _click_through(root)

    phase = {"on": True}

    def tick() -> None:
        bg, fg, text, pulses = look_for(tl.read_state())
        if pulses:
            phase["on"] = not phase["on"]
            if not phase["on"]:
                bg = LOOK["off"][0]
        label.configure(bg=bg, fg=fg, text="  ".join(text))  # spaced, like the HUD
        root.configure(bg=bg)
        root.after(500, tick)

    tick()
    try:
        root.mainloop()
    except KeyboardInterrupt:
        pass


def _click_through(root) -> None:  # noqa: ANN001 — a tkinter root
    """Windows: never take focus or clicks; no taskbar button of its own."""
    if sys.platform != "win32":
        return
    import ctypes

    root.update_idletasks()
    hwnd = ctypes.windll.user32.GetParent(root.winfo_id()) or root.winfo_id()
    GWL_EXSTYLE = -20
    WS_EX_LAYERED, WS_EX_TRANSPARENT = 0x80000, 0x20
    WS_EX_TOOLWINDOW, WS_EX_NOACTIVATE, WS_EX_TOPMOST = 0x80, 0x8000000, 0x8
    style = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
    ctypes.windll.user32.SetWindowLongW(
        hwnd, GWL_EXSTYLE,
        style | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TOPMOST,
    )
    # LWA_ALPHA: fully opaque, but layered (required for click-through).
    ctypes.windll.user32.SetLayeredWindowAttributes(hwnd, 0, 255, 0x2)


@tally_app.command("status")
def tally_status(as_json: Annotated[bool, typer.Option("--json")] = False) -> None:
    """The tally once: state, stream, recording, and whether the bridge is alive."""
    snap = tl.read_state()

    def render(d: dict) -> None:
        bg, _fg, text, _p = look_for(d)
        console.print(f"[bold {bg}]●[/] {text}"
                      + ("  [dim](no heartbeat — is the gateway's show bridge on?)[/dim]"
                         if d.get("stale") else ""))

    emit(snap, render, as_json=as_json)
