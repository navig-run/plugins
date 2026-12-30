"""Selection, the four actions, and the restore record — against a fake panel set.

The real backend is DDC/CI over a monitor cable; the behaviour the CLI and the chat
surface promise is decided in ``control``, so that is what these pin.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from navig_display import control, ddc, state
from navig_display.model import Monitor


def _panel(index: int, label: str, device: str, percent: int = 50, **extra) -> Monitor:
    base = dict(
        hardware_id=label.split()[0].upper(),
        serial=f"SN{index}",
        primary=False,
        left=0,
        top=0,
        width=100,
        height=100,
        minimum=0,
        current=percent,
        maximum=100,
    )
    base.update(extra)
    return Monitor(index=index, label=label, device=device, **base)


class FakePanels:
    """A monitor set where a write changes what the next read reports."""

    def __init__(self, monitors: list[Monitor]):
        self.monitors = list(monitors)
        self.writes: list[dict[str, int]] = []

    def read_monitors(self) -> list[Monitor]:
        return list(self.monitors)

    def write_levels(self, levels: dict[str, int]) -> dict[str, str]:
        self.writes.append(dict(levels))
        self.monitors = [
            replace(m, current=max(0, min(100, self._level(m, levels)))) for m in self.monitors
        ]
        return {}

    @staticmethod
    def _level(monitor: Monitor, levels: dict[str, int]) -> int:
        return levels.get(monitor.device, monitor.current or 0)


@pytest.fixture
def panels(monkeypatch, tmp_path) -> FakePanels:
    fake = FakePanels(
        [
            _panel(1, "BenQ EW3270U", "\\\\.\\DISPLAY1", left=3000, top=0),
            _panel(2, "DELL S3422DW", "\\\\.\\DISPLAY2", left=0, top=0, primary=True),
            _panel(3, "DELL S3422DW", "\\\\.\\DISPLAY3", left=0, top=1200),
            _panel(4, "BenQ EW3270U", "\\\\.\\DISPLAY4", left=3000, top=1200),
        ]
    )
    monkeypatch.setattr(ddc, "read_monitors", fake.read_monitors)
    monkeypatch.setattr(ddc, "write_levels", fake.write_levels)
    monkeypatch.setattr(state, "state_path", lambda: tmp_path / "display-state.json")
    return fake


def test_empty_and_all_mean_every_monitor(panels):
    assert len(control.select(panels.monitors, ())) == 4
    assert len(control.select(panels.monitors, ["all"])) == 4


def test_selectors_by_number_label_and_vendor_plural(panels):
    assert [m.index for m in control.select(panels.monitors, ["2"])] == [2]
    assert [m.index for m in control.select(panels.monitors, ["dell"])] == [2, 3]
    assert [m.index for m in control.select(panels.monitors, ["dells"])] == [2, 3]
    assert [m.index for m in control.select(panels.monitors, ["benq"])] == [1, 4]
    assert [m.index for m in control.select(panels.monitors, ["primary"])] == [2]


def test_half_selectors_split_the_desktop(panels):
    assert [m.index for m in control.select(panels.monitors, ["left"])] == [2, 3]
    assert [m.index for m in control.select(panels.monitors, ["right"])] == [1, 4]
    assert [m.index for m in control.select(panels.monitors, ["top"])] == [1, 2]
    assert [m.index for m in control.select(panels.monitors, ["bottom"])] == [3, 4]


def test_unknown_selector_is_named_with_the_connected_panels(panels):
    with pytest.raises(control.MonitorNotFound) as exc:
        control.select(panels.monitors, ["fridge"])
    assert "fridge" in str(exc.value)
    assert "DELL S3422DW" in str(exc.value)


def test_set_level_writes_only_the_selected_panels(panels):
    outcome = control.set_level(30, ["benq"])
    assert panels.writes == [{"\\\\.\\DISPLAY1": 30, "\\\\.\\DISPLAY4": 30}]
    assert [row.percent for row in outcome.rows] == [30, 30]
    assert control.headline(outcome) == "Set 2 displays to 30%"


def test_step_reads_the_current_level_and_clamps(monkeypatch):
    panicking = FakePanels([_panel(1, "DELL S3422DW", "\\\\.\\DISPLAY9", percent=10)])
    monkeypatch.setattr(ddc, "read_monitors", panicking.read_monitors)
    monkeypatch.setattr(ddc, "write_levels", panicking.write_levels)
    outcome = control.step(-40)
    assert outcome.rows[0].percent == 0
    assert control.headline(outcome) == "Dimmed 1 display to 0%"


def test_dim_twice_still_restores_the_original_level(panels):
    control.set_level(30)
    control.set_level(10)
    outcome = control.restore()
    assert [row.percent for row in outcome.rows] == [50, 50, 50, 50]
    assert control.headline(outcome) == "Restored 4 displays to 50%"


def test_restore_without_a_record_says_so_instead_of_guessing(panels):
    outcome = control.restore()
    assert [row.percent for row in outcome.rows] == [50, 50, 50, 50]  # current state
    assert panels.writes == []  # nothing was written
    assert "nothing saved" in outcome.note


def test_restore_is_scoped_to_the_selected_panels(panels):
    control.set_level(20)
    outcome = control.restore(["dell"])
    assert [row.monitor.label for row in outcome.rows] == ["DELL S3422DW", "DELL S3422DW"]
    assert panels.monitors[0].percent == 20  # the BenQ was left where it was
    assert panels.monitors[1].percent == 50


def test_run_dispatches_each_intent(panels):
    from navig_display.nl import Intent

    assert control.run(Intent("status")).action == "status"
    assert control.run(Intent("set", level=40)).rows[0].percent == 40
    assert control.run(Intent("step", delta=-20)).action == "step"
    assert control.run(Intent("restore")).action == "restore"

    with pytest.raises(ddc.DisplayError):
        control.run(Intent("nope"))


def test_detail_lines_report_errors_per_panel(panels):
    outcome = control.Outcome(action="set", rows=[control.Row(panels.monitors[0], None, "no DDC/CI")])
    assert control.detail_lines(outcome) == ["BenQ EW3270U: no DDC/CI"]


def test_a_screen_that_did_not_answer_can_still_be_restored(panels, monkeypatch):
    control.set_level(20)
    write = panels.write_levels
    silent = "\\\\.\\DISPLAY2"

    def flaky(levels):
        write({k: v for k, v in levels.items() if k != silent})
        return {silent: "no answer"}

    monkeypatch.setattr(ddc, "write_levels", flaky)
    control.restore()
    monkeypatch.setattr(ddc, "write_levels", write)
    outcome = control.restore()
    assert [row.monitor.device for row in outcome.rows] == [silent]
    assert panels.monitors[1].percent == 50
