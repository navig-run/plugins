"""Govee BLE frames and the gatttool session — recorded output, no radio."""

from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from navig_lights import ble
from navig_lights.commands.lights import app
from navig_lights.providers import LightsError

MAC = "AA:BB:CC:00:00:01"


@pytest.mark.parametrize("cls,payload,expected", [
    (0x01, b"\x00", "33010000000000000000000000000000000000" "32"),
    (0x04, b"\x4d\x00\x32", "33044d0032000000000000000000000000000048"),
])
def test_frames_match_captured_packets(cls, payload, expected):
    assert ble.frame(cls, payload).hex() == expected


def _popen(output):
    sent = []

    def popen(argv, **kwargs):
        stdin = SimpleNamespace(write=sent.append, flush=lambda: None)
        return SimpleNamespace(stdin=stdin, communicate=lambda timeout: (output, None))

    return popen, sent


def test_write_returns_replies_and_sends_paced_lines():
    popen, sent = _popen(b"Connection successful\nCharacteristic value was written successfully\n"
                         b"Notification handle = 0x0010 value: 33 01 00\n")
    replies = ble.write("box", MAC, ble.frame(1, b"\x01"), popen=popen, sleep=lambda s: None)
    assert replies == ["330100"]
    assert sent[0] == b"connect\n" and b"char-write-req 0x0014 3301" in sent[2]


def test_undelivered_frame_is_a_failure():
    popen, _ = _popen(b"Error: connect error: Connection refused\n")
    with pytest.raises(LightsError):
        ble.write("box", MAC, ble.frame(1), popen=popen, sleep=lambda s: None)


@pytest.mark.parametrize("host,mac", [("box", "x; reboot"), ("-oX=y", MAC), ("", MAC)])
def test_shell_unsafe_values_are_refused(host, mac):
    with pytest.raises(LightsError):
        ble.write(host, mac, ble.frame(1), popen=None)


def test_scan_prefers_named_rows():
    out = f"LE Scan ...\n{MAC} (unknown)\n{MAC} Govee_X\n{MAC} (unknown)\n"
    assert ble.parse_scan(out) == [{"mac": MAC, "name": "Govee_X"}]


def test_dry_run_sends_nothing(monkeypatch):
    monkeypatch.setattr(ble, "write", lambda *a, **k: pytest.fail("sent"))
    result = CliRunner().invoke(app, ["ble", "on", MAC, "--dry-run"])
    assert result.exit_code == 0 and "3301" in result.output
