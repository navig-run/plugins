"""`ios info/health/devmode/syslog` and the screenshot fallback — fake runner only."""

import json
import sys

import pytest
from typer.testing import CliRunner

from navig_mobile.commands.mobile import mobile_app
from navig_mobile.engine.base import DeviceError
from navig_mobile.engine.ios import device as idev
from navig_mobile.engine.ios import diagnostics

runner = CliRunner()

LOCKDOWN = {
    "DeviceName": "Test phone", "ProductType": "iPhone15,2", "ProductVersion": "17.5",
    "UniqueDeviceID": "00000000-FAKEUDID0001", "SerialNumber": "FAKESERIAL01",
    "PhoneNumber": "+10000000000", "UnlistedSecretId": "LEAK-ME",
}


def _device(answers, calls=None):
    def run(args, *, timeout=60, parse_json=False):
        if calls is not None:
            calls.append(args)
        return answers(args)

    return idev.IosDevice("00000000-FAKEUDID0001", runner=run)


def _patch(monkeypatch, dev):
    from navig_mobile.engine.base import DeviceInfo, Platform

    import navig_mobile.engine.android.device as adev

    monkeypatch.setattr(adev, "ensure_available", lambda: None)
    monkeypatch.setattr(adev, "list_devices", lambda: [])
    monkeypatch.setattr(idev, "ensure_available", lambda: None)
    monkeypatch.setattr(idev, "list_devices",
                        lambda: [DeviceInfo(udid=dev.udid, platform=Platform.IOS)])
    monkeypatch.setattr(idev, "get_device", lambda u: dev)


def test_info_masks_identifiers_unless_revealed(monkeypatch):
    _patch(monkeypatch, _device(lambda a: dict(LOCKDOWN)))
    masked = runner.invoke(mobile_app, ["ios", "info", "--json"])
    assert masked.exit_code == 0, masked.output
    data = json.loads(masked.stdout)
    assert data["iOS"] == "17.5"
    for secret in ("FAKEUDID0001", "FAKESERIAL01", "+10000000000", "LEAK-ME"):
        assert secret not in masked.stdout
    shown = runner.invoke(mobile_app, ["ios", "info", "--json", "--reveal"])
    assert json.loads(shown.stdout)["Serial"] == "FAKESERIAL01"
    assert "LEAK-ME" not in shown.stdout


def test_health_and_missing_capacity():
    full = diagnostics.battery_health(
        {"DesignCapacity": 3000, "AppleRawMaxCapacity": 2700, "Temperature": 3050})
    assert full["health_percent"] == 90.0 and full["temperature_c"] == 30.5
    assert diagnostics.battery_health({})["health_percent"] is None


def test_devmode_status_and_unreadable(monkeypatch):
    _patch(monkeypatch, _device(lambda a: "false\n"))
    r = runner.invoke(mobile_app, ["ios", "devmode"])
    assert r.exit_code == 0 and "off" in r.output
    _patch(monkeypatch, _device(lambda a: "garbage"))
    assert runner.invoke(mobile_app, ["ios", "devmode"]).exit_code == 1


def test_devmode_enable_needs_confirmation(monkeypatch):
    calls = []
    _patch(monkeypatch, _device(lambda a: "", calls))
    assert runner.invoke(mobile_app, ["ios", "devmode", "enable"]).exit_code == 1
    assert not calls
    r = runner.invoke(mobile_app, ["ios", "devmode", "enable", "--yes"])
    assert r.exit_code == 0, r.output
    assert calls[0][:2] == ["amfi", "enable-developer-mode"]


def test_screenshot_falls_back_and_keeps_old_file_on_failure(tmp_path):
    target = tmp_path / "shot.png"
    target.write_bytes(b"old")

    def fail(args):
        raise DeviceError("no tunnel")

    with pytest.raises(DeviceError):
        _device(fail).screenshot(str(target))
    assert target.read_bytes() == b"old"

    def legacy_only(args):
        if args[1] == "dvt":
            raise DeviceError("no dvt")
        from pathlib import Path

        Path(args[2]).write_bytes(b"new")
        return ""

    _device(legacy_only).screenshot(str(target))
    assert target.read_bytes() == b"new"
    assert not list(tmp_path.glob(".*partial*"))


def test_syslog_capture_is_bounded_by_lines_and_time():
    noisy = [sys.executable, "-c",
             "import time\nfor i in range(50): print('line', i, flush=True)\ntime.sleep(30)"]
    assert len(diagnostics.capture_syslog(noisy, seconds=20, max_lines=3)) == 3
    silent = [sys.executable, "-c", "import time; time.sleep(30)"]
    assert diagnostics.capture_syslog(silent, seconds=1, max_lines=3) == []
    with pytest.raises(DeviceError):
        diagnostics.capture_syslog([sys.executable, "-c", "raise SystemExit(3)"],
                                   seconds=20, max_lines=3)


def test_apps_filter(monkeypatch, fake_ios_run):
    _patch(monkeypatch, idev.IosDevice("UDID123", runner=fake_ios_run))
    r = runner.invoke(mobile_app, ["apps", "list", "--system", "--filter", "maps", "--json"])
    assert [a["app_id"] for a in json.loads(r.stdout)] == ["com.apple.Maps"]
