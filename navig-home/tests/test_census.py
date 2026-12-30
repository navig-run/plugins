"""`navig home census` / `why` — invented sources only."""

import json

import pytest
from typer.testing import CliRunner

from navig_home import census, discovery, router
from navig_home.commands.home import app
from navig_home.errors import NotConfigured

runner = CliRunner()

CURATED = {"subnets": [{"devices": [{"ip": "192.168.1.10", "identity": "NAS",
                                     "access": "owned", "evidence": "A"}],
                        "arp_only": [{"ip": "192.168.1.10", "identity": "stub"},
                                     {"ip": "192.168.1.50", "mac": "02:00:00:00:00:11"}]}]}


@pytest.fixture(autouse=True)
def sources(monkeypatch):
    def leases(*a, **k):
        raise NotConfigured("no password stored")

    monkeypatch.setattr(router, "read_leases", leases)
    monkeypatch.setattr(discovery, "read_arp", lambda: [
        discovery.ArpEntry(ip="192.168.1.20", mac="02:00:00:00:00:20"),
        discovery.ArpEntry(ip="224.0.0.251", mac="01:00:5e:00:00:fb"),
        discovery.ArpEntry(ip="10.255.255.255", mac="ff:ff:ff:ff:ff:ff"),
    ])
    monkeypatch.setattr(discovery, "default_subnet", lambda: "192.168.1.0/24")
    monkeypatch.setattr(discovery, "ping_sweep", lambda hosts, **k: ["192.168.1.20"])


def test_merge_sweep_and_missing_router(tmp_path):
    path = tmp_path / "records.json"
    path.write_text(json.dumps(CURATED), encoding="utf-8")
    result = runner.invoke(app, ["census", "--curated", str(path), "--live", "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    rows = {r["ip"]: r for r in data["devices"]}
    assert sorted(rows) == ["192.168.1.10", "192.168.1.20", "192.168.1.50"]
    assert rows["192.168.1.10"]["name"] == "NAS" and rows["192.168.1.10"]["state"] == "silent"
    assert rows["192.168.1.20"]["new"] and rows["192.168.1.20"]["state"] == "live"
    assert "no password" in data["notes"][0]


def test_why_and_unknown_address():
    assert runner.invoke(app, ["why", "192.168.1.20"]).exit_code == 0
    assert runner.invoke(app, ["why", "192.168.1.100"]).exit_code == 1


def test_bad_curated_file_fails(tmp_path):
    result = runner.invoke(app, ["census", "--curated", str(tmp_path / "nope.json")])
    assert result.exit_code != 0


def test_public_addresses_are_never_listed():
    assert census.is_noise("8.8.8.8") and not census.is_noise("10.0.0.5")
