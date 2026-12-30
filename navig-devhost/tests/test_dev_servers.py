"""Dev server lifecycle against a fake systemd."""

import json
import subprocess

import pytest

from navig_devhost.engine import apps as apps_file
from navig_devhost.engine import paths, servers, units


class FakeSystemd:
    def __init__(self):
        self.installed = {"web-dev", "api-dev", "web-preview"}
        self.active: set[str] = set()
        self.listening: set[int] = set()
        self.stuck: set[str] = set()

    def systemctl(self, verb, *args, **_):
        unit = args[-1] if args else ""
        code = 0
        if verb == "is-active":
            code = 0 if unit in self.active else 3
        elif verb == "cat":
            code = 0 if unit in self.installed else 1
        elif verb == "start":
            self.active.add(unit)
        elif verb == "stop" and unit not in self.stuck:
            self.active.discard(unit)
        return subprocess.CompletedProcess([verb], code, "", "")


@pytest.fixture
def box(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "devhost_dir", lambda: tmp_path)
    fake = FakeSystemd()
    monkeypatch.setattr(units, "systemctl", fake.systemctl)
    monkeypatch.setattr(units, "port_open", lambda port, timeout=1.0: port in fake.listening)
    monkeypatch.setattr(units, "mem_available_mb", lambda: 8000)
    (tmp_path / "apps.json").write_text(json.dumps({"wait_seconds": 0, "apps": {
        "web": {"port": 3000, "preview": {"repo": str(tmp_path), "port": 3001, "start": ["node", "s.js"]}},
        "api": {"port": 4000},
    }}), encoding="utf-8")
    fake.listening = {3000, 4000}
    return fake


def _state(tmp_path):
    return json.loads((tmp_path / "servers.json").read_text(encoding="utf-8"))


def test_up_records_a_time_box_and_refuses_a_second(box, tmp_path):
    apps, log = apps_file.load(), []
    assert servers.up(apps, "web", log=log.append) == 0
    assert _state(tmp_path)["web"]["ttl_min"] == 90
    assert servers.up(apps, "api", log=log.append) == 3
    assert "api-dev" not in box.active
    assert servers.up(apps, "api", only=True, log=log.append) == 0
    assert box.active == {"api-dev"}


def test_low_memory_refuses(box, monkeypatch):
    monkeypatch.setattr(units, "mem_available_mb", lambda: 100)
    assert servers.up(apps_file.load(), "web", log=lambda m: None) == 3
    assert not box.active


def test_a_server_that_never_listens_fails_but_stays_time_boxed(box, tmp_path):
    box.listening = set()
    assert servers.up(apps_file.load(), "web", log=lambda m: None) == 1
    assert "web" in _state(tmp_path)


def test_reap_adopts_then_stops_expired_and_keeps_preview(box, tmp_path):
    apps = apps_file.load()
    box.active = {"web-dev", "web-preview"}
    assert servers.status(apps)[0]["ttl_left_min"] is None
    assert not (tmp_path / "servers.json").exists()  # status writes nothing
    servers.reap(apps, log=lambda m: None)
    state = _state(tmp_path)
    state["web"]["since"] -= 3600 * 3
    (tmp_path / "servers.json").write_text(json.dumps(state), encoding="utf-8")
    assert servers.reap(apps, log=lambda m: None) == 0
    assert box.active == {"web-preview"}
    assert _state(tmp_path) == {}


def test_down_reports_a_unit_that_will_not_stop(box):
    box.active = {"web-dev"}
    box.stuck = {"web-dev"}
    assert servers.down(apps_file.load(), "web", log=lambda m: None) == 1


def test_doctor_fails_on_a_unit_with_no_listener(box, monkeypatch):
    monkeypatch.setattr(units, "available", lambda: True)
    box.active, box.listening = {"web-dev"}, set()
    assert any(level == "fail" and what == "web" for level, what, _ in servers.doctor(apps_file.load()))


def test_apps_file_errors_say_what_is_wrong(box, tmp_path):
    (tmp_path / "apps.json").write_text('{"apps": {"web": {"port": 1, "preview": {"repo": "."}}}}', encoding="utf-8")
    with pytest.raises(apps_file.AppsError, match="preview needs 'port'"):
        apps_file.load()


def test_without_systemd_status_and_down_fail_instead_of_saying_stopped(box, monkeypatch):
    from typer.testing import CliRunner

    from navig_devhost.commands.server import server_app

    monkeypatch.setattr(units, "available", lambda: False)
    for args in (["status"], ["down", "all"], ["reap"]):
        result = CliRunner().invoke(server_app, args)
        assert result.exit_code == 1, args
