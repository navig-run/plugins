"""`navig home wifi guest` — recorded output, no ssh."""

from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from navig_home import guest
from navig_home.commands.home import app
from navig_home.errors import UsageError

runner = CliRunner()
UP = {"host": "box", "ssid": "Guest Net", "psk_file": "/etc/k", "address": "10.0.0.42/24"}


def test_up_command_quotes_values_and_sends_no_key():
    command = guest.remote_command("up", guest.target("up", **UP))
    assert "SSID='Guest Net'" in command and "SUBNET=10.0.0.0/24" in command
    assert command.endswith("bash -s -- up")


@pytest.mark.parametrize("change", [
    {"host": "-oProxyCommand=x"}, {"ssid": 'a"b'}, {"address": "8.8.8.8/24"},
    {"address": "10.0.0.5/8"}, {"vif": "eth0"}, {"psk_file": "relative"},
])
def test_unsafe_values_are_refused(change):
    with pytest.raises(UsageError):
        guest.target("up", **{**UP, **change})


def test_parse_devices_sorts_and_skips_noise():
    out = ("Starting\nHOST\t10.0.0.15\t02:aa:00:00:00:02\tlamp\n"
           "HOST\t10.0.0.2\t\t\n")
    rows = guest.parse_devices(out)
    assert [r["ip"] for r in rows] == ["10.0.0.2", "10.0.0.15"]
    assert rows[1]["mac"] == "02:AA:00:00:00:02" and rows[1]["name"] == "lamp"


def test_persist_puts_the_script_where_the_unit_runs_it():
    command = guest.remote_command("install", guest.target("install", **UP))
    script = guest.SCRIPT.read_text(encoding="utf-8")
    assert f"cat > {guest.INSTALLED_SCRIPT}" in command
    assert f"SCRIPT_FILE={guest.INSTALLED_SCRIPT}" in script
    assert "SSID='Guest Net'" in command


def test_the_firewall_is_up_before_the_interface():
    """The guest LAN must never see this host unprotected, and `down` removes it last."""
    script = guest.SCRIPT.read_text(encoding="utf-8")
    prepare = script.split("prepare() {")[1].split("\n}")[0]
    assert prepare.index("firewall_up") < prepare.index("interface add") < prepare.index("link set")
    detach = script.split("detach() {")[1].split("\n}")[0]
    assert detach.index("iw dev") < detach.index("firewall_down")
    rules = script.split("<<RULES")[1].split("\nRULES")[0]
    assert rules.count("drop") == 3 and "hook forward" in rules
    assert "default" not in prepare.replace("default route", "")


def test_local_host_runs_here_without_ssh(monkeypatch):
    seen = {}

    def fake(argv, **kwargs):
        seen["argv"] = argv
        return SimpleNamespace(returncode=0, stdout=b"attached\n", stderr=b"")

    where = guest.target("up", **{**UP, "host": "local"})
    monkeypatch.setattr(guest.sys, "platform", "linux")
    assert guest.run("up", where, runner=fake) == "attached\n"
    assert seen["argv"][:2] == ["bash", "-c"]
    monkeypatch.setattr(guest.sys, "platform", "win32")
    with pytest.raises(UsageError):
        guest.run("up", where, runner=fake)


def test_up_persist_uses_the_install_mode(monkeypatch):
    seen = {}

    def fake(argv, **kwargs):
        seen["command"] = argv[-1]
        return SimpleNamespace(returncode=0, stdout=b"attached\n", stderr=b"")

    monkeypatch.setattr(guest.run, "__kwdefaults__", {"runner": fake})
    result = runner.invoke(app, ["wifi", "guest", "up", "--persist", "--host", "box", "--ssid",
                                 "Net", "--psk-file", "/etc/k", "--address", "10.0.0.42/24"])
    assert result.exit_code == 0 and "reboot" in result.output
    assert " install" in seen["command"]


def test_remote_failure_exits_non_zero(monkeypatch):
    seen = {}

    def fake(argv, **kwargs):
        seen["script"] = kwargs["input"]
        return SimpleNamespace(returncode=1, stdout=b"", stderr=b"ERROR: no wireless phy")

    monkeypatch.setattr(guest.run, "__kwdefaults__", {"runner": fake})
    result = runner.invoke(app, ["wifi", "guest", "down", "--host", "box"])
    assert result.exit_code != 0 and "no wireless phy" in result.output
    assert b"\r" not in seen["script"]
