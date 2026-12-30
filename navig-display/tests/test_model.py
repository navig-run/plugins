"""The monitor model's arithmetic — the number the operator sees."""

from __future__ import annotations

from navig_display.model import Monitor


def _monitor(**overrides) -> Monitor:
    base = dict(
        index=1,
        device="\\\\.\\DISPLAY1",
        label="Dell S3422DW",
        hardware_id="DELD102",
        serial="9RYVZL3",
        primary=True,
        left=0,
        top=0,
        width=2752,
        height=1152,
        minimum=0,
        current=50,
        maximum=100,
    )
    base.update(overrides)
    return Monitor(**base)


def test_percent_maps_the_panels_own_range():
    monitor = _monitor(minimum=10, current=30, maximum=110)
    assert monitor.percent == 20


def test_percent_is_none_without_ddc():
    assert _monitor(minimum=None, current=None, maximum=None).percent is None
    assert _monitor(minimum=0, current=50, maximum=0).percent is None


def test_supported_only_when_a_range_was_read():
    assert _monitor().supported is True
    assert _monitor(minimum=None, current=None, maximum=None).supported is False


def test_key_prefers_the_serial_so_replugging_keeps_the_saved_level():
    assert _monitor().key == "DELD102:9RYVZL3"
    assert _monitor(serial="").key == "\\\\.\\DISPLAY1"


def test_describe_is_one_readable_line():
    assert _monitor().describe() == "Dell S3422DW (2752x1152, 50%)"
    assert _monitor(minimum=None, current=None, maximum=None).describe().endswith("no DDC/CI)")
