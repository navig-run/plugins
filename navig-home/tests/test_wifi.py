"""The Wi-Fi helper: router-derived SSIDs, reversible netsh join, no key leakage."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from navig_home import router, wifi
from navig_home.commands.home import app
from navig_home.errors import NotConfigured, UsageError
from navig_home.providers.base import ProviderError

runner_cli = CliRunner()


class Proc:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def guest_network(passphrase: str = "guest-secret-key") -> router.Network:
    return router.Network(
        kind="guest", ssid="GuestIoT", bands=("2.4GHz", "5GHz"),
        security="WPA2-Personal", state="up",
        interfaces=("vap2g0guest0", "vap5g0guest0"),
        subnet="198.51.100.0/24", pool="guest", passphrase=passphrase)


def private_network() -> router.Network:
    return router.Network(
        kind="private", ssid="HomeNet", bands=("5GHz",), security="WPA3-Personal",
        state="up", interfaces=("vap5g0priv0",), subnet="192.0.2.0/24",
        pool="default", passphrase="private-secret-key")


class FakeNetsh:
    """A scripted ``netsh``: records commands, answers by substring."""

    def __init__(self, *, metric_ok: bool = True, add_ok: bool = True,
                 connect_ok: bool = True, delete_ok: bool = True,
                 current: str = "") -> None:
        self.calls: list[list[str]] = []
        self.metric_ok = metric_ok
        self.add_ok = add_ok
        self.connect_ok = connect_ok
        self.delete_ok = delete_ok
        self.current = current or (
            "\n".join([
                "There is 1 interface on the system:",
                "",
                "    Name                   : Wi-Fi",
                "    Description            : Intel(R) Wi-Fi 6 AX201",
                "    State                  : connected",
                "    SSID                   : GuestIoT",
                "    BSSID                  : 58:1d:d8:5a:7c:2a",
                "    Signal                 : 92%",
            ]))

    def __call__(self, command, **_kwargs) -> Proc:
        self.calls.append(list(command))
        joined = " ".join(command)
        if "wlan show interfaces" in joined:
            return Proc(0, self.current)
        if "interface ipv4 show interfaces" in joined:
            return Proc(0, "Idx     Met         MTU          State                Name\n"
                            "---  ----------  ----------  -----------  ------------------\n"
                            "  7          25        1500  connected     Wi-Fi\n")
        if "wlan add profile" in joined:
            return Proc(0 if self.add_ok else 1, "", "" if self.add_ok else "access denied")
        if "wlan connect" in joined:
            return Proc(0 if self.connect_ok else 1, "",
                        "" if self.connect_ok else "network not found")
        if "interface ipv4 set interface" in joined:
            return Proc(0 if self.metric_ok else 1, "",
                        "" if self.metric_ok else "access is denied")
        if "wlan delete profile" in joined:
            return Proc(0 if self.delete_ok else 1, "",
                        "" if self.delete_ok else "profile not found")
        if "wlan disconnect" in joined:
            return Proc(0, "", "")
        return Proc(1, "", "unexpected command")


@pytest.fixture
def windows(monkeypatch):
    monkeypatch.setattr(wifi, "platform_ok", lambda: True)
    monkeypatch.setattr(wifi.shutil, "which", lambda name: "C:/Windows/System32/netsh.exe")
    return True


def test_profile_xml_escapes_values():
    xml = wifi.profile_xml("Café & Co", "key<&>")
    assert "<name>Café &amp; Co</name>" in xml
    assert "<keyMaterial>key&lt;&amp;&gt;</keyMaterial>" in xml
    assert "WPA2PSK" in xml


def test_networks_as_dict_never_contains_the_key():
    payload = guest_network().as_dict()
    assert "guest-secret-key" not in json.dumps(payload)
    assert payload["has_key"] is True
    assert "passphrase" not in payload


def test_status_contains_networks_and_the_current_connection(windows, monkeypatch):
    monkeypatch.setattr(router, "read_networks", lambda: [guest_network()])
    payload = wifi.status(runner=FakeNetsh())
    assert payload["networks"][0]["ssid"] == "GuestIoT"
    assert payload["current"]["ssid"] == "GuestIoT"
    assert "guest-secret-key" not in json.dumps(payload)


def test_current_connection_parses_netsh_output(windows):
    connection = wifi.current_connection(FakeNetsh())
    assert connection["name"] == "Wi-Fi"
    assert connection["state"] == "connected"
    assert connection["ssid"] == "GuestIoT"


def test_current_connection_falls_back_to_the_profile_list(windows):
    class Netsh(FakeNetsh):
        def __call__(self, command, **kwargs):
            joined = " ".join(command)
            if "wlan show interfaces" in joined:
                self.calls.append(list(command))
                return Proc(1, "", "Network shell commands need location permission")
            if "wlan show profiles" in joined:
                self.calls.append(list(command))
                return Proc(0, "Profiles on interface Wi-Fi:\n\nUser profiles\n"
                               "    Current User Profile : GuestIoT\n")
            return super().__call__(command, **kwargs)

    connection = wifi.current_connection(Netsh())
    assert connection["ssid"] == "GuestIoT"
    assert connection["source"] == "profiles"


def test_current_connection_falls_back_to_powershell_when_netsh_is_blocked(windows):
    class Netsh(FakeNetsh):
        def __call__(self, command, **kwargs):
            joined = " ".join(command)
            if "wlan show interfaces" in joined:
                self.calls.append(list(command))
                return Proc(1, "", "Network shell commands need location permission")
            if "wlan show profiles" in joined:
                self.calls.append(list(command))
                return Proc(0, "Profiles on interface Wi-Fi:\n\nUser profiles\n"
                               "    All User Profile : GuestIoT\n")
            if "Get-NetConnectionProfile" in joined:
                self.calls.append(list(command))
                return Proc(0, "GuestIoT\n", "")
            return super().__call__(command, **kwargs)

    connection = wifi.current_connection(Netsh())
    assert connection["ssid"] == "GuestIoT"
    assert connection["source"] == "netprofile"


def test_current_connection_is_empty_off_windows(monkeypatch):
    monkeypatch.setattr(wifi, "platform_ok", lambda: False)
    assert wifi.current_connection(FakeNetsh()) == {}


def test_join_unknown_ssid_lists_the_networks(windows):
    with pytest.raises(UsageError) as excinfo:
        wifi.join("GuestIoT", networks=[private_network()], runner=FakeNetsh())
    assert "HomeNet" in excinfo.value.hint


def test_join_without_a_key_is_an_honest_error(windows):
    with pytest.raises(ProviderError) as excinfo:
        wifi.join("GuestIoT", networks=[guest_network(passphrase="")], runner=FakeNetsh())
    assert "did not expose the passphrase" in str(excinfo.value)


def test_join_is_windows_only(monkeypatch):
    monkeypatch.setattr(wifi, "platform_ok", lambda: False)
    with pytest.raises(NotConfigured) as excinfo:
        wifi.join("GuestIoT", networks=[guest_network()])
    assert "Windows only" in str(excinfo.value)


def test_join_writes_a_profile_connects_and_raises_the_metric(windows, tmp_path):
    netsh = FakeNetsh()
    result = wifi.join("GuestIoT", networks=[guest_network()], runner=netsh,
                       state_file=tmp_path / "wifi-state.json")
    joined = " ".join(" ".join(call) for call in netsh.calls)
    assert "wlan add profile" in joined
    assert "wlan connect" in joined
    assert "metric=9000" in joined
    assert result["ssid"] == "GuestIoT"
    assert result["subnet"] == "198.51.100.0/24"
    assert result["interface"] == "Wi-Fi"
    assert result["metric"] == 9000
    assert "guest-secret-key" not in json.dumps(result)
    profile_files = list((Path(result["state_file"]).parent.parent / "wifi").glob("*.xml"))
    assert profile_files == []  # the key-bearing file was deleted
    state = json.loads((tmp_path / "wifi-state.json").read_text(encoding="utf-8"))
    assert state["ssid"] == "GuestIoT"
    assert state["previous_metric"] == 25
    assert "guest-secret-key" not in json.dumps(state)


def test_join_still_succeeds_when_the_metric_needs_elevation(windows, tmp_path):
    netsh = FakeNetsh(metric_ok=False)
    result = wifi.join("GuestIoT", networks=[guest_network()], runner=netsh,
                       state_file=tmp_path / "state.json")
    assert result["ok"] is True
    assert result["metric"] is None
    assert "elevated" in result["note"]


def test_join_reports_a_profile_failure_and_deletes_the_file(windows, tmp_path):
    netsh = FakeNetsh(add_ok=False)
    with pytest.raises(ProviderError) as excinfo:
        wifi.join("GuestIoT", networks=[guest_network()], runner=netsh,
                  state_file=tmp_path / "state.json")
    assert "elevated" in excinfo.value.hint
    assert "guest-secret-key" not in str(excinfo.value)
    assert list((tmp_path / "wifi").glob("*.xml")) == []


def test_join_reports_a_connection_failure(windows, tmp_path):
    with pytest.raises(ProviderError) as excinfo:
        wifi.join("GuestIoT", networks=[guest_network()], runner=FakeNetsh(connect_ok=False),
                  state_file=tmp_path / "state.json")
    assert "could not join" in str(excinfo.value)


def test_leave_disconnects_deletes_and_restores_the_metric(windows, tmp_path):
    state_file = tmp_path / "wifi-state.json"
    state_file.write_text(json.dumps({
        "ssid": "GuestIoT", "profile": "NAVIG-GuestIoT", "interface": "Wi-Fi",
        "previous_metric": 25, "metric": 9000,
    }), encoding="utf-8")
    netsh = FakeNetsh()
    payload = wifi.leave(runner=netsh, state_file=state_file)
    joined = " ".join(" ".join(call) for call in netsh.calls)
    assert "wlan disconnect" in joined
    assert "wlan delete profile" in joined
    assert "metric=25" in joined
    assert payload["restored_metric"] == 25
    assert state_file.exists() is False


def test_leave_without_state_needs_an_ssid(windows):
    with pytest.raises(UsageError) as excinfo:
        wifi.leave(runner=FakeNetsh())
    assert "pass the SSID" in excinfo.value.hint


def test_leave_reports_a_profile_that_will_not_delete(windows, tmp_path):
    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps({"ssid": "GuestIoT", "profile": "NAVIG-GuestIoT"}),
                          encoding="utf-8")
    with pytest.raises(ProviderError) as excinfo:
        wifi.leave(runner=FakeNetsh(delete_ok=False), state_file=state_file)
    assert "Manage known networks" in excinfo.value.hint


def test_interface_metric_reads_the_table(windows):
    assert wifi.interface_metric("Wi-Fi", FakeNetsh()) == 25
    assert wifi.interface_metric("", FakeNetsh()) is None


# ── the CLI ──────────────────────────────────────────────────────────────


def test_wifi_status_cli_table_and_json(windows, monkeypatch):
    monkeypatch.setattr(router, "read_networks", lambda: [guest_network()])
    monkeypatch.setattr(wifi, "current_connection", lambda runner=None: {"ssid": "GuestIoT"})
    text = runner_cli.invoke(app, ["wifi", "status"])
    assert text.exit_code == 0, text.output
    assert "GuestIoT" in text.output
    payload = json.loads(runner_cli.invoke(app, ["wifi", "status", "--json"]).output)
    assert payload["networks"][0]["ssid"] == "GuestIoT"
    assert "guest-secret-key" not in json.dumps(payload)


def test_wifi_status_without_a_router_password_is_exit_2(monkeypatch):
    def missing():
        raise NotConfigured("no Livebox password is stored yet",
                            "run `navig home router login`")

    monkeypatch.setattr(router, "read_networks", missing)
    result = runner_cli.invoke(app, ["wifi", "status"])
    assert result.exit_code == 2
    assert "router login" in result.output


def test_wifi_join_cli_reports_the_reversible_join(monkeypatch):
    monkeypatch.setattr(wifi, "join", lambda ssid, metric=wifi.METRIC, **kwargs: {
        "ok": True, "ssid": ssid, "kind": "guest",
        "subnet": "198.51.100.0/24", "profile": "NAVIG-GuestIoT",
        "interface": "Wi-Fi", "metric": 9000, "state_file": "x"})
    result = runner_cli.invoke(app, ["wifi", "join", "GuestIoT"])
    assert result.exit_code == 0, result.output
    assert "joined GuestIoT" in result.output
    assert "wifi leave GuestIoT" in result.output


def test_wifi_leave_cli_reports_the_restored_metric(monkeypatch):
    monkeypatch.setattr(wifi, "leave", lambda ssid="", **kwargs: {
        "ok": True, "ssid": "GuestIoT", "profile": "NAVIG-GuestIoT",
        "profiles_deleted": ["NAVIG-GuestIoT"], "restored_metric": 25,
        "internet": True, "warnings": []})
    result = runner_cli.invoke(app, ["wifi", "leave", "GuestIoT"])
    assert result.exit_code == 0
    assert "NAVIG-GuestIoT" in result.output
    assert "25" in result.output
