"""The light ring: one pure function from assistant state to colours.

Everything that shows the assistant's state draws the same frames: a physical ring, the
terminal preview and the settings page. Nothing here knows about hardware — a
:class:`RingAdapter` receives finished frames, and until a supported Capsula interface
exists the only adapters are previews.
"""

from __future__ import annotations

import math
import time
from typing import Any, Callable, Protocol

STATES = ("offline", "idle", "listening", "processing", "speaking", "muted", "error")
PIXELS = 12
MAX_FPS = 20
LOOP_SECONDS = 2.0
ERROR_SECONDS = 1.5

Frame = list[tuple[int, int, int]]

_CYAN = (0, 200, 220)
_BLUE = (30, 90, 255)
_GREEN = (40, 210, 140)
_RED = (230, 30, 30)
_WHITE = (150, 160, 170)


def frame(state: str, t: float = 0.0, *, level: float = 0.0, brightness: float = 0.6,
          reduced_motion: bool = False, quiet: bool = False, pixels: int = PIXELS) -> Frame:
    """The ring at *t* seconds into *state*. *level* (0–1) is the loudness being spoken."""
    limit = max(0.0, min(1.0, brightness)) * (0.25 if quiet else 1.0)
    phase = 0.0 if reduced_motion else (t % LOOP_SECONDS) / LOOP_SECONDS

    def solid(colour: tuple[int, int, int], amount: float) -> Frame:
        return [_scale(colour, amount * limit)] * pixels

    if state == "offline":
        return solid((0, 0, 0), 0)
    if state == "listening":
        return solid(_CYAN, 0.9 + 0.1 * math.sin(2 * math.pi * phase))
    if state == "processing":
        if reduced_motion:
            return solid(_BLUE, 0.5)
        head = phase * pixels
        return [_scale(_BLUE, limit * max(0.06, 1 - ((head - i) % pixels) / (pixels / 2)))
                for i in range(pixels)]
    if state == "speaking":
        lit = 0.35 if reduced_motion else 0.25 + 0.75 * max(0.0, min(1.0, level))
        return solid(_GREEN, lit)
    if state == "muted":
        # Steady and red on every surface: "it cannot hear you" must never need motion.
        return solid(_RED, 0.6)
    if state == "error":
        return solid(_RED, 1.0 if reduced_motion or int(t * 4) % 2 == 0 else 0.1)
    return solid(_WHITE, 0.08)


def _scale(colour: tuple[int, int, int], amount: float) -> tuple[int, int, int]:
    amount = max(0.0, min(1.0, amount))
    return tuple(int(round(c * amount)) for c in colour)  # type: ignore[return-value]


def loop(state: str, *, fps: int = 12, **options: Any) -> dict[str, Any]:
    """A ready-to-play loop as hex colours: what a settings page animates."""
    count = int(LOOP_SECONDS * fps)
    frames = []
    for i in range(count):
        # The preview has no real speech, so it breathes like a short sentence would.
        level = 0.5 + 0.5 * math.sin(2 * math.pi * 3 * i / count)
        frames.append(["#%02x%02x%02x" % p for p in frame(state, i / fps, level=level, **options)])
    return {"state": state, "fps": fps, "pixels": PIXELS, "frames": frames}


class RingAdapter(Protocol):
    """Hardware or preview. ``restore`` hands the ring back as it was found."""

    def show(self, pixels: Frame) -> None: ...

    def restore(self) -> None: ...


class Ring:
    """Drives one adapter: rate limited, and never able to break a turn."""

    def __init__(self, adapter: RingAdapter, *, brightness: float = 0.6, reduced_motion: bool = False,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.adapter = adapter
        self.brightness = brightness
        self.reduced_motion = reduced_motion
        self._clock = clock
        self._state = ""
        self._since = 0.0
        self._last: float | None = None
        self.failed = ""

    def update(self, state: str, level: float = 0.0) -> None:
        now = self._clock()
        changed = state != self._state
        if changed:
            self._state, self._since = state, now
        if not changed and self._last is not None and now - self._last < 1 / MAX_FPS:
            return
        self._last = now
        shown = state
        if state == "error" and now - self._since > ERROR_SECONDS:
            shown = "idle"
        self._call(lambda: self.adapter.show(frame(
            shown, now - self._since, level=level, brightness=self.brightness,
            reduced_motion=self.reduced_motion)))

    def close(self) -> None:
        self._call(self.adapter.restore)

    def _call(self, action: Callable[[], None]) -> None:
        if self.failed:
            return
        try:
            action()
        except Exception as exc:  # noqa: BLE001 - lights are decoration, not a dependency
            self.failed = f"{type(exc).__name__}: {exc}"


__all__ = ["Frame", "MAX_FPS", "PIXELS", "Ring", "RingAdapter", "STATES", "frame", "loop"]
