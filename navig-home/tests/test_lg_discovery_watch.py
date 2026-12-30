"""LG in discovery, the watch layer, and the README contract."""

from __future__ import annotations

from pathlib import Path

from navig_home import discovery, inventory, watch
from navig_home import router as router_module

README = Path(__file__).resolve().parents[1] / "README.md"


# ── OUI / hostname classification ───────────────────────────────────────


def test_lg_ouis_are_in_the_builtin_table():
    assert "LG Innotek" in discovery.vendor_for("D8:E3:5E:80:BC:D3")
    assert "LG Innotek" in discovery.vendor_for("B8:16:5F:92:C7:64")


def test_lg_appliance_kind_reads_the_hostname():
    assert discovery.lg_appliance_kind("LG_Smart_Laundry2_open") == "washer"
    assert discovery.lg_appliance_kind("LG_Smart_DishWasher2_open") == "dishwasher"
    assert discovery.lg_appliance_kind("LG_Smart_Dryer2_open") == "dryer"
    assert discovery.lg_appliance_kind("Washtower_Washer") == "washer"
    assert discovery.lg_appliance_kind("ESP32-1234") == ""


def test_classify_host_marks_an_lg_appliance_as_cloud_only():
    host = discovery.Host(ip="192.0.2.10", mac="D8:E3:5E:80:BC:D3",
                          vendor="LG Innotek (LG appliance)",
                          hostname="LG_Smart_DishWasher2_open")
    discovery.classify_host(host)
    assert host.kind == "dishwasher"
    assert host.protocol == "lg"
    assert any("ThinQ cloud" in line for line in host.evidence)


def test_classify_host_with_only_an_lg_oui_does_not_guess_the_appliance():
    host = discovery.Host(ip="192.0.2.11", mac="B8:16:5F:92:C7:64",
                          vendor="LG Innotek (LG appliance)", hostname="")
    discovery.classify_host(host)
    assert host.protocol == ""
    assert host.kind == "other"
    assert host.evidence


def test_router_import_guesses_lg_kinds():
    assert router_module.guess_kind(hostname="LG_Smart_Laundry2_open") == "washer"
    assert router_module.guess_kind(hostname="LG_Smart_DishWasher2_open") == "dishwasher"
    assert router_module.guess_kind(hostname="LG_Smart_Dryer2_open") == "dryer"
    assert router_module.guess_kind(hostname="Device-19", vendor="Tuya") == "other"


def test_scan_candidates_skip_lg_cloud_appliances():
    host = discovery.Host(ip="192.0.2.10", mac="D8:E3:5E:80:BC:D3",
                          vendor="LG Innotek (LG appliance)",
                          hostname="LG_Smart_DishWasher2_open", online=True)
    discovery.classify_host(host)
    assert inventory.from_scan_hosts([host]) == []


# ── watch transitions ───────────────────────────────────────────────────


def _row(kind: str = "washer", state: str = "running", error: str = "",
         power: str = "on") -> dict:
    return {"ok": True, "name": "Washer", "room": "laundry", "kind": kind,
            "power": power,
            "state": {"state": state, "attributes": {"state": state,
                                                     "error": error}}}


def test_watch_emits_a_kind_specific_finished_transition():
    for kind in ("washer", "dryer", "dishwasher"):
        events = watch.transitions({"w": _row(kind, "running")},
                                   {"w": _row(kind, "finished")})
        assert [event.event for event in events] == [f"{kind}_finished"]
        assert events[0].previous == "running"
        assert events[0].current == "finished"


def test_watch_emits_started_paused_and_error():
    started = watch.transitions({"w": _row("washer", "paused")},
                                {"w": _row("washer", "running")})
    assert [event.event for event in started] == ["washer_started"]
    paused = watch.transitions({"w": _row("dryer", "running")},
                               {"w": _row("dryer", "paused")})
    assert [event.event for event in paused] == ["dryer_paused"]
    error = watch.transitions({"w": _row("dishwasher", "running")},
                              {"w": _row("dishwasher", "error", "E1", "on")})
    assert [event.event for event in error] == ["dishwasher_error"]


def test_watch_ignores_a_finished_that_was_already_finished():
    events = watch.transitions({"w": _row("washer", "finished")},
                               {"w": _row("washer", "finished")})
    assert events == []


def test_watch_kinds_include_the_appliances():
    for kind in ("washer", "dryer", "dishwasher"):
        assert kind in watch.WATCH_KINDS


def test_watch_priorities_cover_the_new_events():
    for kind in ("washer", "dryer", "dishwasher"):
        assert watch.PRIORITY[f"{kind}_finished"] >= watch.PRIORITY["washer_started"]
        assert watch.PRIORITY[f"{kind}_error"] >= 100


def test_persona_has_a_finished_line_for_every_appliance():
    from navig_home import persona

    lines = persona.default().lines
    for kind in ("washer", "dryer", "dishwasher"):
        assert lines[f"{kind}_finished"]
        assert "finished" in lines[f"{kind}_finished"][0]


def test_watchable_includes_lg_devices():
    from navig_home.inventory import Device

    devices = [Device(id="washer", name="Washer", kind="washer", provider="lg",
                      dev_id="x")]
    assert [device.id for device in watch.watchable(devices)] == ["washer"]


def test_generic_watch_caches_lg_rows_for_300_seconds(monkeypatch):
    from navig_home.inventory import Device

    watch.reset_lg_cache()
    calls: list[str] = []
    monkeypatch.setattr(watch.control, "snapshot",
                        lambda device: calls.append(device.id)
                        or {"ok": True, "kind": device.kind, "state": {}})
    clock = [1000.0]
    monkeypatch.setattr(watch.time, "monotonic", lambda: clock[0])
    device = Device(id="washer", name="Washer", kind="washer", provider="lg",
                    dev_id="x")
    watch.snapshot([device])
    watch.snapshot([device])
    assert calls == ["washer"]
    clock[0] += 301
    watch.snapshot([device])
    assert calls == ["washer", "washer"]
    watch.reset_lg_cache()


# ── README contract ─────────────────────────────────────────────────────


def test_readme_documents_the_lg_two_backend_contract():
    text = README.read_text(encoding="utf-8")
    assert "## LG ThinQ appliances" in text
    assert "wideq" in text
    assert "thinqconnect" in text
    assert "NAVIG_LG_PAT" in text
    assert "Remote Start" in text
    assert "~/.navig/lg/session.json" in text
    assert "300" in text and "24" in text
    assert "lg watch" in text and "--announce" in text
    assert "ollo69" in text
    assert "stock PyPI" in text


def test_readme_uses_documentation_ranges_only():
    text = README.read_text(encoding="utf-8")
    for real in ("192.168.1.", "192.168.144.", "192.168.5.", "192.168.241.",
                 "192.168.249.", "10.10.10."):
        assert real not in text
    assert "192.0.2." in text
    for mac in ("D8:E3:5E", "B8:16:5F", "30:C9:22", "5C:E7:53", "5C:E7:53"):
        assert mac not in text
