"""`navig home find` — recorded scans, no network."""

from __future__ import annotations

import asyncio
import json

import pytest
from typer.testing import CliRunner

from navig_home import discovery, finder, inventory, paths
from navig_home.commands.home import app
from navig_home.discovery import Host, Service
from navig_home.errors import InventoryError

MAC = "02:00:00:00:00:01"


def host(ip="192.0.2.10", mac=MAC, hostname="", vendor="", services=(), **details):
    return Host(ip=ip, mac=mac, hostname=hostname, vendor=vendor, online=True,
                services=list(services), details=details)


def govee(ip="192.0.2.10", mac=MAC, hostname=""):
    return host(ip, mac, hostname, "Govee", [Service("govee", protocol="govee")],
                sku="H6159", dev_id="AB:CD")


@pytest.fixture()
def scan(monkeypatch):
    """Set ``scan.hosts``, then call ``finder.run()``."""
    class Scan:
        hosts: list = []
        names: dict = {}

    monkeypatch.setattr(discovery, "local_subnets", lambda: ["192.0.2.0/24"])
    monkeypatch.setattr(discovery, "scan_many", lambda subnets, deep: list(Scan.hosts))
    monkeypatch.setattr(finder, "_names", lambda: Scan.names)
    return Scan


@pytest.mark.parametrize("seen, label, provider", [
    (host(services=[Service("govee", protocol="govee")]), "Govee light", "govee"),
    (host(services=[Service("wiz", 38899, "wiz")]), "WiZ lamp", ""),
    (host(hostname="LG_Smart_Laundry2"), "LG washer", "lg"),
    (host(services=[Service("tuya", protocol="tuya")]), "Smart Life device", "tuya"),
    (host(vendor="Tuya Smart"), "Smart Life device", "tuya"),
    (host(vendor="Amazon Technologies"), "Echo speaker", "alexa"),
    (host(vendor="Amazon Technologies", services=[Service("cast", 8009, "tcp")]), "Fire TV", "tv"),
    (host(hostname="Levoit-Purifier"), "Levoit purifier", "vesync"),
    (host(services=[Service("_hue._tcp", 443, "mdns")]), "Philips Hue", ""),
])
def test_home_devices_are_recognised(seen, label, provider):
    found = finder.recognise(seen)
    assert found and (found[0], found[2]) == (label, provider)


@pytest.mark.parametrize("seen", [
    host(vendor="Intel Corporate"), host(vendor="Wiznet"), host(hostname="someones-iphone"),
    host(vendor="Espressif (ESP32)"), host(services=[Service("smb", 445, "tcp")]),
])
def test_computers_and_phones_are_not_home_devices(seen):
    assert finder.recognise(seen) is None


@pytest.mark.parametrize("hostname, name", [
    ("device-94.home", ""), ("wlan0-6.home", ""), ("espressif", ""), ("unknown", ""),
    ("levoit-purifier.home", "levoit-purifier"), ("Desk lamp", "Desk lamp"),
    ("esp32s3-20f7cc.home", "esp32s3-20f7cc"),
])
def test_made_up_names_are_not_shown(hostname, name):
    assert finder.clean_name(hostname) == name


def test_a_device_that_needs_nothing_is_added_once(scan):
    scan.hosts, scan.names = [govee()], {MAC: "Desk lamp"}
    finder.run()
    finder.run()
    devices = inventory.load()
    assert [(d.id, d.provider, d.address, d.model) for d in devices] == [
        ("desk-lamp", "govee", "192.0.2.10", "H6159")]


def test_a_removed_device_is_never_added_back(scan):
    scan.hosts = [govee()]
    finder.run()
    inventory.remove(inventory.load()[0].id)
    row = finder.run()[0]
    assert inventory.load() == [] and "removed" in row.needs


def test_a_new_address_follows_the_device(scan):
    scan.hosts = [govee()]
    finder.run()
    scan.hosts = [govee(ip="192.0.2.77")]
    finder.run()
    assert [d.address for d in inventory.load()] == ["192.0.2.77"]


def test_a_device_added_by_hand_is_not_doubled(scan):
    inventory.add(inventory.Device(id="lamp", name="Lamp", kind="light", provider="govee",
                                   address="192.0.2.10"))
    scan.hosts = [govee()]
    row = finder.run()[0]
    assert [d.id for d in inventory.load()] == ["lamp"] and row.device_id == "lamp"


def test_a_secret_is_asked_for_and_nothing_is_added(scan):
    scan.hosts = [host(hostname="LG_Smart_Laundry2")]
    row = finder.run()[0]
    assert row.state == finder.NEEDS_YOU and "LG account" in row.needs
    assert inventory.load() == []


def test_one_missed_answer_does_not_undo_a_ready_device(scan):
    scan.hosts = [govee()]
    finder.run()
    scan.hosts = [host(vendor="Govee")]  # it is there, but its LAN answer was lost
    assert finder.run()[0].state == finder.READY


def test_new_devices_are_told_once_in_one_message(scan):
    told = []

    def announce(items):
        told.append(finder.summary(items))
        return True

    scan.hosts = [govee(), host("192.0.2.11", "02:00:00:00:00:02", "LG_Smart_Laundry2"),
                  host("192.0.2.12", "02:00:00:00:00:03", "someones-iphone")]
    finder.run(announce=announce)
    finder.run(announce=announce)
    assert len(told) == 1
    title, body = told[0]
    assert title == "Found 2 new devices at home"
    assert "ready to use" in body and "connect your LG account" in body and "iphone" not in body


def test_a_message_that_was_not_recorded_is_sent_again(scan):
    scan.hosts = [govee()]
    finder.run(announce=lambda items: False)
    again = []
    finder.run(announce=lambda items: bool(again.append(items) or True))
    assert len(again) == 1


def test_an_unreadable_memory_stops_before_anything_changes(scan):
    paths.ensure_dir()
    (paths.home_dir() / "found.json").write_text("{broken", encoding="utf-8")
    scan.hosts = [govee()]
    with pytest.raises(InventoryError):
        finder.run()
    assert inventory.load() == []
    assert (paths.home_dir() / "found.json").read_text(encoding="utf-8") == "{broken"


def test_strangers_are_forgotten_and_devices_are_not(scan):
    scan.hosts = [host(hostname="LG_Smart_Laundry2"),
                  host("192.0.2.12", "02:00:00:00:00:03", "someones-iphone")]
    finder.run(now=0.0)
    scan.hosts = []
    assert [row.label for row in finder.run(now=finder.FORGET_AFTER + 1.0)] == ["LG washer"]


def test_the_background_is_off_until_asked(monkeypatch, isolated_home):
    monkeypatch.setattr(finder, "run", lambda **kw: pytest.fail("scanned without being asked"))
    assert finder.enabled() is False
    asyncio.run(finder.tick())
    (isolated_home / "config.yaml").write_text("home:\n  finder:\n    enabled: true\n",
                                               encoding="utf-8")
    assert finder.enabled() is True


def test_find_lists_what_each_device_needs(scan):
    scan.hosts = [govee(), host("192.0.2.12", "02:00:00:00:00:03", "someones-iphone")]
    result = CliRunner().invoke(app, ["find"])
    assert result.exit_code == 0 and "Govee light" in result.output
    assert "iphone" not in result.output and "1 other(s)" in result.output
    data = json.loads(CliRunner().invoke(app, ["find", "--json"]).output)
    assert [d["state"] for d in data["devices"]] == ["ready", "unknown"]


def test_the_daemon_loop_calls_the_finder_only_when_switched_on(monkeypatch, isolated_home):
    engine = pytest.importorskip("navig.agent.proactive.engine")
    from navig_home import plugin

    calls = []

    async def fake_tick():
        calls.append(1)

    monkeypatch.setattr(engine, "_WATCHERS", {})
    monkeypatch.setattr(plugin, "_module_on", lambda: True)
    monkeypatch.setattr(finder, "tick", fake_tick)
    plugin._register_finder()
    tick, has_work = engine._WATCHERS["home"]
    assert has_work() is False
    monkeypatch.setattr(finder, "enabled", lambda: True)
    assert has_work() is True
    asyncio.run(tick())
    assert calls == [1]


def test_a_pass_runs_beside_the_loop_and_not_twice(monkeypatch):
    pytest.importorskip("navig.core.background")
    runs = []
    monkeypatch.setattr(finder, "enabled", lambda: True)
    monkeypatch.setattr(finder, "_next_run", 0.0)
    monkeypatch.setattr(finder, "_running", False)
    monkeypatch.setattr(finder, "run", lambda announce: runs.append(announce))

    async def main():
        await finder.tick()
        await finder.tick()  # the first is still running, and the next is not due
        while finder._running:
            await asyncio.sleep(0.01)
        await finder.tick()

    asyncio.run(main())
    assert runs == [finder.tell]
