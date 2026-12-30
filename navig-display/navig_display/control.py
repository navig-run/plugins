"""Selection, the four brightness actions, and the words every surface repeats.

The CLI, the Telegram hook and the skill all go through :func:`run`, which takes an
:class:`~navig_display.nl.Intent`. That is the only place that talks to hardware, so
the behaviour a test pins is the behaviour the operator gets.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from . import ddc, state
from .model import Monitor
from .nl import STEP, Intent

_log = logging.getLogger(__name__)

#: Words that mean "every monitor" when nothing else is named.
_ALL_WORDS = frozenset(
    {"all", "everything", "every", "both", "each", "screens", "displays", "monitors"}
)
#: Half-of-the-desktop selectors.
_HALF_WORDS = frozenset({"left", "right", "top", "bottom"})


class MonitorNotFound(ddc.DisplayError):
    """A selector matched no connected display."""


@dataclass(frozen=True)
class Row:
    monitor: Monitor
    percent: int | None  # after the action; None when it could not be applied
    error: str | None = None


@dataclass
class Outcome:
    action: str  # "set" | "step" | "restore" | "status"
    rows: list[Row] = field(default_factory=list)
    before: dict[str, int | None] = field(default_factory=dict)
    delta: int = 0  # step direction, for the headline
    note: str = ""

    @property
    def changed(self) -> list[Row]:
        return [row for row in self.rows if row.error is None]

    @property
    def failed(self) -> list[Row]:
        return [row for row in self.rows if row.error is not None]


# ── Selection ────────────────────────────────────────────────────────────────


def _normalise_selector(selector: str) -> str:
    value = " ".join(str(selector or "").lower().split())
    for prefix in ("monitor ", "display ", "screen "):
        if value.startswith(prefix):
            value = value[len(prefix) :].strip()
    return value.lstrip("#")


def _select_half(monitors: list[Monitor], half: str) -> list[Monitor]:
    """Monitors on one half of the desktop, split at the middle of every centre."""
    if not monitors:
        return []
    if half in ("left", "right"):
        centres = [m.left + m.width / 2 for m in monitors]
        middle = (min(centres) + max(centres)) / 2
        return [m for m, c in zip(monitors, centres) if (c < middle) == (half == "left")]
    centres = [m.top + m.height / 2 for m in monitors]
    middle = (min(centres) + max(centres)) / 2
    return [m for m, c in zip(monitors, centres) if (c < middle) == (half == "top")]


def _matches(monitor: Monitor, wanted: str) -> bool:
    if not wanted:
        return False
    if wanted.isdigit():
        return monitor.index == int(wanted)
    if wanted == "primary":
        return monitor.primary
    haystack = " ".join(
        (
            monitor.device.lower(),
            monitor.label.lower(),
            monitor.hardware_id.lower(),
            monitor.serial.lower(),
        )
    )
    # "the dells" / "both benqs" are how people name a pair; the label says "DELL".
    candidates = {wanted, wanted.rstrip("s")}
    return any(candidate and candidate in haystack for candidate in candidates)


def select(monitors: list[Monitor], selectors: list[str] | tuple[str, ...]) -> list[Monitor]:
    """Resolve selectors to monitors; empty/``all`` means every monitor.

    Raises :class:`MonitorNotFound` naming the selector and the connected panels, so a
    typo in chat is answered rather than silently dimming the wrong screen.
    """
    wanted = [_normalise_selector(selector) for selector in selectors]
    wanted = [item for item in wanted if item]
    if not wanted or set(wanted) <= _ALL_WORDS:
        return list(monitors)

    chosen: list[Monitor] = []
    for selector in wanted:
        if selector in _HALF_WORDS:
            matches = _select_half(monitors, selector)
        elif selector in _ALL_WORDS:
            matches = list(monitors)
        else:
            matches = [monitor for monitor in monitors if _matches(monitor, selector)]
        if not matches:
            connected = ", ".join(f"#{m.index} {m.label}" for m in monitors) or "none"
            raise MonitorNotFound(f"No monitor matches '{selector}'. Connected: {connected}.")
        for monitor in matches:
            if monitor not in chosen:
                chosen.append(monitor)
    return chosen


# ── Actions ──────────────────────────────────────────────────────────────────


def _clamp(percent: int) -> int:
    return max(0, min(100, int(percent)))


def _apply(
    action: str,
    chosen: list[Monitor],
    levels: dict[str, int],
    *,
    delta: int = 0,
) -> Outcome:
    """Write *levels* for *chosen*, remember the old values, report the read-back."""
    before = {monitor.key: monitor.percent for monitor in chosen if monitor.percent is not None}
    state.remember({key: value for key, value in before.items() if value is not None})
    errors = ddc.write_levels(levels)
    after = {monitor.device: monitor for monitor in ddc.read_monitors()}
    rows: list[Row] = []
    for monitor in chosen:
        if monitor.device in errors:
            rows.append(Row(monitor, None, errors[monitor.device]))
            continue
        updated = after.get(monitor.device, monitor)
        rows.append(Row(updated, updated.percent))
    return Outcome(action=action, rows=rows, before=before, delta=delta)


def set_level(level: int, selectors: list[str] | tuple[str, ...] = ()) -> Outcome:
    """Set every selected monitor to *level* percent."""
    monitors = ddc.read_monitors()
    chosen = select(monitors, selectors)
    level = _clamp(level)
    return _apply("set", chosen, {monitor.device: level for monitor in chosen})


def step(delta: int, selectors: list[str] | tuple[str, ...] = ()) -> Outcome:
    """Move every selected monitor by *delta* points from its current level."""
    monitors = ddc.read_monitors()
    chosen = select(monitors, selectors)
    levels = {
        monitor.device: _clamp((monitor.percent if monitor.percent is not None else 50) + delta)
        for monitor in chosen
    }
    return _apply("step", chosen, levels, delta=delta)


def restore(selectors: list[str] | tuple[str, ...] = ()) -> Outcome:
    """Put back the level recorded before the first change, then forget it."""
    saved = state.load().get("saved") or {}
    monitors = ddc.read_monitors()
    chosen = select(monitors, selectors)
    levels: dict[str, int] = {}
    for monitor in chosen:
        entry = saved.get(monitor.key)
        if isinstance(entry, dict) and isinstance(entry.get("percent"), int):
            levels[monitor.device] = _clamp(int(entry["percent"]))
    if not levels:
        return Outcome(
            action="restore",
            rows=[Row(monitor, monitor.percent) for monitor in chosen],
            note="nothing saved — no display has been changed since it was last restored",
        )
    outcome = _apply("restore", [m for m in chosen if m.device in levels], levels)
    # A screen that did not answer keeps its record, so the next restore can still reach it.
    state.take([row.monitor.key for row in outcome.rows if row.error is None])
    return outcome


def status(selectors: list[str] | tuple[str, ...] = ()) -> Outcome:
    monitors = ddc.read_monitors()
    chosen = select(monitors, selectors)
    return Outcome(action="status", rows=[Row(monitor, monitor.percent) for monitor in chosen])


def run(intent: Intent) -> Outcome:
    """Dispatch one parsed natural-language intent."""
    selectors = list(intent.selectors)
    if intent.action == "status":
        return status(selectors)
    if intent.action == "restore":
        return restore(selectors)
    if intent.action == "set":
        if intent.level is None:
            raise ddc.DisplayError("that did not include a brightness level")
        return set_level(intent.level, selectors)
    if intent.action == "step":
        return step(intent.delta or -STEP, selectors)
    raise ddc.DisplayError(f"unsupported brightness action {intent.action!r}")


# ── Words every surface repeats ──────────────────────────────────────────────


def headline(outcome: Outcome) -> str:
    """One plain sentence: what happened, to how many, ending at what level."""
    if outcome.action == "status":
        return f"{len(outcome.rows)} display{'' if len(outcome.rows) == 1 else 's'}"
    done = outcome.changed
    if not done:
        return "Nothing to restore" if outcome.action == "restore" else "No display could be changed"
    noun = "display" if len(done) == 1 else "displays"
    percentages = {row.percent for row in done if row.percent is not None}
    suffix = f" to {percentages.pop()}%" if len(percentages) == 1 else ""
    if outcome.action == "set":
        head = f"Set {len(done)} {noun}{suffix}"
    elif outcome.action == "restore":
        head = f"Restored {len(done)} {noun}{suffix}"
    else:
        verb = "Dimmed" if outcome.delta < 0 else "Brightened"
        head = f"{verb} {len(done)} {noun}{suffix}"
    if outcome.failed:
        head += f" ({len(outcome.failed)} could not change)"
    return head


def detail_lines(outcome: Outcome) -> list[str]:
    """One line per monitor, for chat replies and JSON-free CLI output."""
    lines: list[str] = []
    for row in outcome.rows:
        if row.error is not None:
            lines.append(f"{row.monitor.label}: {row.error}")
        elif row.percent is not None:
            lines.append(f"{row.monitor.label}: {row.percent}%")
        else:
            lines.append(f"{row.monitor.label}: no DDC/CI")
    return lines
