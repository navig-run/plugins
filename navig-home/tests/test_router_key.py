"""`router wifi-key` / `status` and the vault-first password — invented responses."""

import json

from typer.testing import CliRunner

from navig_home import router
from navig_home.commands.home import app

runner = CliRunner()
NETWORKS = [router.Network(kind="private", ssid="Home", passphrase="s3cret-passphrase"),
            router.Network(kind="guest", ssid="Visitors", passphrase="")]


def test_key_is_masked_unless_revealed(monkeypatch):
    monkeypatch.setattr(router, "read_networks", lambda url: NETWORKS)
    for args in (["router", "wifi-key"], ["router", "wifi-key", "--json"]):
        result = runner.invoke(app, args)
        assert result.exit_code == 0, result.output
        assert "s3cret" not in result.output
    shown = runner.invoke(app, ["router", "wifi-key", "--reveal", "--json"])
    assert json.loads(shown.stdout)["networks"][0]["key"] == "s3cret-passphrase"
    assert runner.invoke(app, ["router", "wifi-key", "--network", "guest"]).exit_code == 1


def test_vault_password_wins_over_file(monkeypatch):
    router.store_password("from-file")
    assert router.resolve_password() == "from-file"
    monkeypatch.setattr(router, "vault_password", lambda: "from-vault")
    assert router.resolve_password() == "from-vault"


def test_status_drops_serial(monkeypatch):
    answers = {"DeviceInfo": {"ProductClass": "Box 7", "SerialNumber": "SECRET-SN"},
               "NMC": {"WanState": "up"}}
    monkeypatch.setattr(router.LiveboxClient, "call",
                        lambda self, service, method, parameters=None: answers[service])
    monkeypatch.setattr(router, "resolve_password", lambda: "x")
    result = runner.invoke(app, ["router", "status", "--json"])
    assert result.exit_code == 0, result.output
    assert "SECRET-SN" not in result.output and json.loads(result.stdout)["wan_state"] == "up"
