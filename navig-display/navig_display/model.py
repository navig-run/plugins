"""One physical panel behind one Windows display path, plus its DDC/CI brightness."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Monitor:
    """A monitor as NAVIG sees it: a display path, a label, and a brightness range.

    ``index`` is 1-based and sorted by display-path number, so ``#2`` keeps meaning
    the same output across invocations. ``minimum``/``current``/``maximum`` are the
    panel's OWN DDC units (usually 0-100, but not guaranteed) — read
    :attr:`percent` for the human number.
    """

    index: int
    device: str  # r"\\.\DISPLAY2" — the Win32 display path
    label: str  # "Dell S3422DW" from EDID, else the driver's own string
    hardware_id: str  # "DELD102" (the PnP hardware id)
    serial: str  # EDID serial string/number; "" when the panel has none
    primary: bool
    left: int
    top: int
    width: int
    height: int
    minimum: int | None = None
    current: int | None = None
    maximum: int | None = None

    @property
    def supported(self) -> bool:
        """True when the panel answered a DDC/CI brightness read."""
        return (
            self.current is not None
            and self.minimum is not None
            and self.maximum is not None
            and self.maximum > self.minimum
        )

    @property
    def percent(self) -> int | None:
        """Current brightness as 0-100, or ``None`` when the panel has no DDC/CI."""
        if not self.supported:
            return None
        assert self.minimum is not None and self.current is not None and self.maximum is not None
        span = self.maximum - self.minimum
        return round((self.current - self.minimum) * 100 / span)

    @property
    def key(self) -> str:
        """Identity for saved levels: the serial when the EDID has one, else the path."""
        return f"{self.hardware_id}:{self.serial}" if self.serial else self.device

    def describe(self) -> str:
        """One plain line for logs, chat and the CLI's success message."""
        size = f"{self.width}x{self.height}"
        state = f"{self.percent}%" if self.supported else "no DDC/CI"
        return f"{self.label} ({size}, {state})"
