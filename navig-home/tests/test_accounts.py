"""Connecting a brand: details checked and kept in the vault, devices into the inventory."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from navig_home import accounts, discovery, finder, inventory
from navig_home.commands.home import app
from navig_home.errors import NotConfigured, UsageError
from navig_home.finder import Found
from navig_home.providers import alexa, base, lg, tuya, vesync
from navig_home.providers.base import ProviderError

MAC = "02:00:00:00:00:01"
OTHER_MAC = "02:00:00:00:00:02"
ROBOT = {
    "id": "robot-1", "name": "Aspirateur", "category": "sd", "key": "local-key-of-robot",
    "mac": MAC, "mapping": {
        "1": {"code": "power_go", "type": "Boolean", "values": {}},
        "2": {"code": "switch_charge", "type": "Boolean", "values": {}},
        "3": {"code": "battery_percentage", "type": "Integer", "values": {"max": 100}},
    },
}
TUYA = {"key": "id", "secret": "project-secret", "region": "eu"}


def seen(**what):
    """What the finder already knows."""
    item = Found(**{"key": what.get("mac") or what["ip"], "state": finder.NEEDS_YOU, **what})
    known = finder.load()
    known[item.key] = item
    finder.save(known)
    return item


@pytest.fixture
def tuya_project(monkeypatch):
    rows = [dict(ROBOT)]
    monkeypatch.setattr(tuya, "cloud_devices", lambda key, secret, region: rows)
    monkeypatch.setattr(tuya, "ready", lambda: base.Readiness("tuya", True))
    return rows


def test_a_found_device_is_added_with_its_key_in_the_vault_only(tuya_project, vault):
    seen(ip="192.0.2.3", mac=MAC, provider="tuya", version="3.3", dev_id="robot-1")
    result = accounts.connect("tuya", TUYA)
    [device] = inventory.load()
    assert result.added[0].id == device.id == "aspirateur"
    assert (device.kind, device.address, device.version) == ("vacuum", "192.0.2.3", "3.3")
    assert device.actions["start"] == "1=true"
    assert device.actions["dock"] == "2=true"
    assert vault["home/tuya/robot-1"] == "local-key-of-robot"
    assert "local-key-of-robot" not in json.dumps(device.as_dict())
    assert finder.load()[MAC].state == finder.READY


def test_a_device_on_another_network_is_named_not_added(tuya_project):
    result = accounts.connect("tuya", TUYA)
    assert result.away == ["Aspirateur"]
    assert inventory.load() == []


def test_details_that_do_not_work_are_not_kept(monkeypatch, vault):
    def refuse(*_args):
        raise ProviderError("Tuya refused: sign invalid")

    vault["home/tuya/secret"] = "the-old-one"
    monkeypatch.setattr(tuya, "cloud_devices", refuse)
    with pytest.raises(ProviderError):
        accounts.connect("tuya", {**TUYA, "secret": "wrong"})
    assert vault == {"home/tuya/secret": "the-old-one"}


def test_a_missing_or_wrong_field_is_refused_before_anything_is_kept(vault):
    with pytest.raises(UsageError, match="Access Secret"):
        accounts.connect("tuya", {"key": "id"})
    with pytest.raises(UsageError, match="Data centre"):
        accounts.connect("tuya", {**TUYA, "region": "mars"})
    assert vault == {}


def test_connecting_again_keeps_the_owners_names_and_mapping(tuya_project):
    seen(ip="192.0.2.3", mac=MAC, provider="tuya")
    accounts.connect("tuya", TUYA)
    [device] = inventory.load()
    device.name, device.room, device.actions = "Robbie", "hall", {"start": "9=true"}
    inventory.save([device])
    result = accounts.connect("tuya", TUYA)
    [after] = inventory.load()
    assert not result.added
    assert (after.name, after.room, after.actions) == ("Robbie", "hall", {"start": "9=true"})


def test_a_robot_known_through_alexa_moves_to_local_control(tuya_project):
    seen(ip="192.0.2.3", mac=MAC, provider="tuya")
    inventory.save([inventory.Device(
        id="robot", name="Robot", room="hall", kind="vacuum", provider="alexa",
        entity_id="alexa-id", actions={"start": "start robot"}, capabilities=["power", "vacuum"])])
    accounts.connect("tuya", TUYA)
    [device] = inventory.load()
    assert (device.id, device.room, device.provider) == ("robot", "hall", "tuya")
    assert device.entity_id == ""
    assert device.actions["start"] == "1=true"  # the words for Alexa are gone


def test_a_device_driven_another_way_is_left_alone(tuya_project):
    seen(ip="192.0.2.3", mac=MAC, provider="tuya")
    mine = inventory.Device(id="robot", name="Robot", kind="vacuum", provider="ha", mac=MAC,
                            entity_id="vacuum.robot")
    inventory.save([mine])
    result = accounts.connect("tuya", TUYA)
    assert result.others == ["Aspirateur"]
    assert inventory.load()[0].provider == "ha"


def test_alexa_gives_echos_and_a_vacuum_but_not_the_lamps(monkeypatch):
    monkeypatch.setattr(alexa, "ready", lambda: base.Readiness("alexa", True))
    lamp = {"entity_id": "e-lamp", "name": "Lamp", "kind": "light", "model": ""}
    robot = {"entity_id": "e-robot", "name": "Robot", "kind": "vacuum", "model": "",
             "actions": {"start": "start Robot"}}
    monkeypatch.setattr(alexa, "account_devices", lambda: (
        [{"dev_id": "S1", "name": "Kitchen", "model": "", "kind": "media", "mac": MAC}],
        [lamp, robot]))
    result = accounts.connect("alexa", {})
    assert {d.id: d.provider for d in inventory.load()} == {"kitchen": "alexa", "robot": "alexa"}
    assert result.others == ["Lamp"]


def test_alexa_without_a_sign_in_says_so(monkeypatch):
    monkeypatch.setattr(alexa, "ready", lambda: base.Readiness("alexa", False, "nobody", "go"))
    with pytest.raises(NotConfigured, match="nobody"):
        accounts.connect("alexa", {})


def _lg(monkeypatch, *kinds):
    monkeypatch.setattr(lg, "list_thinq_devices", lambda: [
        {"id": f"lg-{n}", "name": f"My {kind}", "kind": kind} for n, kind in enumerate(kinds)])


def test_an_lg_appliance_is_matched_by_its_kind(monkeypatch):
    seen(ip="192.0.2.2", mac=MAC, provider="lg", kind="washer")
    _lg(monkeypatch, "washer", "other")
    result = accounts.connect("lg", {"token": "t", "country": "FR"})
    [device] = inventory.load()
    assert (device.kind, device.mac) == ("washer", MAC)
    assert result.others == ["My other"]


def test_two_alike_are_never_guessed(monkeypatch):
    seen(ip="192.0.2.2", mac=MAC, provider="lg", kind="washer")
    _lg(monkeypatch, "washer", "washer")
    accounts.connect("lg", {"token": "t"})
    assert [d.mac for d in inventory.load()] == ["", ""]


# ── the finder and a connected account ───────────────────────────────────


@pytest.fixture
def network(monkeypatch):
    hosts = [discovery.Host(ip="192.0.2.3", mac=MAC, vendor="Tuya Smart", online=True)]
    monkeypatch.setattr(discovery, "local_subnets", lambda: ["192.0.2.0/24"])
    monkeypatch.setattr(discovery, "scan_many", lambda subnets, deep: list(hosts))
    monkeypatch.setattr(finder, "_names", dict)
    return hosts


def test_a_new_device_of_a_connected_brand_is_added_by_itself(tuya_project, network, vault):
    vault.update({"home/tuya/key": "id", "home/tuya/secret": "s"})
    [item] = finder.run()
    assert item.state == finder.READY
    assert [d.id for d in inventory.load()] == [item.device_id]


def test_a_device_the_owner_removed_stays_out(tuya_project, network, vault):
    vault.update({"home/tuya/key": "id", "home/tuya/secret": "s"})
    finder.run()
    inventory.save([])
    finder.run(now=9e9)
    assert inventory.load() == []


def test_an_account_is_asked_once_a_day(monkeypatch, network, vault):
    vault.update({"home/tuya/key": "id", "home/tuya/secret": "s"})
    asked = []
    monkeypatch.setattr(tuya, "cloud_devices", lambda *a: asked.append(1) or [])
    [item] = finder.run(now=1e9)
    assert "app first" in item.needs
    finder.run(now=1e9 + 900)
    assert len(asked) == 1
    finder.run(now=1e9 + 90000)
    assert len(asked) == 2


def test_an_account_that_fails_does_not_stop_the_pass(monkeypatch, network, vault):
    def fail(*_args):
        raise ProviderError("no internet")

    vault.update({"home/tuya/key": "id", "home/tuya/secret": "s"})
    monkeypatch.setattr(tuya, "cloud_devices", fail)
    assert finder.run()[0].state == finder.NEEDS_YOU


def test_an_appliance_that_was_off_is_recognised_when_it_comes_back(monkeypatch, network):
    _lg(monkeypatch, "washer")
    accounts.connect("lg", {"token": "t"})
    network[:] = [discovery.Host(ip="192.0.2.2", mac=OTHER_MAC, hostname="LG_Smart_Laundry2",
                                 online=True)]
    [item] = finder.run()
    assert item.state == finder.READY
    assert inventory.load()[0].mac == OTHER_MAC


# ── navig home connect ───────────────────────────────────────────────────

runner = CliRunner()


def test_the_list_names_every_brand():
    payload = json.loads(runner.invoke(app, ["connect", "--json"]).output)
    assert {row["brand"] for row in payload["brands"]} == set(accounts.BRANDS)
    assert not any(row["connected"] for row in payload["brands"])
    assert "Two-step" in runner.invoke(app, ["connect"]).output


def test_connect_reads_secrets_from_the_environment(monkeypatch, vault):
    monkeypatch.setattr(vesync, "account_devices", lambda: [
        {"dev_id": "c1", "name": "Air", "model": "Core300S", "mac": MAC, "kind": "purifier"}])
    monkeypatch.setenv("NAVIG_HOME_PASSWORD", "hidden-word")
    result = runner.invoke(app, ["connect", "vesync", "--email", "me@example.com", "--json"])
    assert result.exit_code == 0, result.output
    assert [d["name"] for d in json.loads(result.output)["added"]] == ["Air"]
    assert "hidden-word" not in result.output
    assert vesync.credentials() == ("me@example.com", "hidden-word")
    assert accounts.connected("vesync")

    assert runner.invoke(app, ["connect", "vesync", "--forget"]).exit_code == 0
    assert vault == {}
    assert not accounts.connected("vesync")


def test_connect_without_the_secret_names_it():
    result = runner.invoke(app, ["connect", "vesync", "--email", "me@example.com"])
    assert result.exit_code != 0
    assert "Password" in result.output


def test_a_brand_without_an_account_says_what_to_do():
    result = runner.invoke(app, ["connect", "govee"])
    assert result.exit_code != 0
    assert "LAN" in result.output
    assert runner.invoke(app, ["connect", "acme"]).exit_code != 0
