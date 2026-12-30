"""Network safety: host snapshot, internet proof, join/leave guards and the doctor."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from navig_home import wifi, wifi_safety
from navig_home.errors import NotConfigured
from navig_home.providers.base import ProviderError


def _proc(**kwargs):
    defaults = {"returncode": 0, "stdout": "", "stderr": ""}
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


def snapshot_json(*, route_interface="Ethernet 2", route_metric=25,
                  addresses=None, adapters=None, metrics=None) -> str:
    routes = [{"ifIndex": 9, "InterfaceAlias": route_interface,
               "NextHop": "192.0.2.1", "RouteMetric": 0, "ifMetric": route_metric}]
    if addresses is None:
        addresses = [
            {"InterfaceAlias": route_interface, "InterfaceIndex": 9,
             "IPAddress": "192.0.2.18", "PrefixLength": 24,
             "AddressState": "Preferred"},
            {"InterfaceAlias": "Wi-Fi", "InterfaceIndex": 12,
             "IPAddress": "198.51.100.21", "PrefixLength": 24,
             "AddressState": "Preferred"},
        ]
    if adapters is None:
        adapters = [
            {"Name": route_interface, "ifIndex": 9, "Status": "Up",
             "InterfaceDescription": "Realtek 2.5GbE"},
            {"Name": "Wi-Fi", "ifIndex": 12, "Status": "Up",
             "InterfaceDescription": "Intel Wi-Fi 6 AX200"},
        ]
    if metrics is None:
        metrics = [
            {"InterfaceAlias": route_interface, "InterfaceIndex": 9,
             "InterfaceMetric": 25},
            {"InterfaceAlias": "Wi-Fi", "InterfaceIndex": 12, "InterfaceMetric": 9000},
        ]
    return json.dumps({"routes": routes, "addresses": addresses,
                       "adapters": adapters, "metrics": metrics})


def make_snapshot(**kwargs) -> wifi_safety.Snapshot:
    return wifi_safety.parse_snapshot(snapshot_json(**kwargs))


def interface(name, *, status="Up", description="", metric=None,
              addresses=None) -> wifi_safety.Interface:
    item = wifi_safety.Interface(name=name, status=status, description=description,
                                 metric=metric)
    for address, prefix in addresses or []:
        item.addresses.append(address)
        item.subnets.append(str(__import__("ipaddress").ip_network(
            f"{address}/{prefix}", strict=False)))
    return item


# ── snapshot parsing ────────────────────────────────────────────────────


def test_parse_snapshot_reads_routes_addresses_adapters_metrics():
    snap = make_snapshot()
    assert snap.default_route == {"interface": "Ethernet 2", "index": 9,
                                  "next_hop": "192.0.2.1", "metric": 25}
    assert len(snap.interfaces) == 2
    ethernet = snap.interface("Ethernet 2")
    assert ethernet.up is True
    assert ethernet.addresses == ["192.0.2.18"]
    assert ethernet.subnets == ["192.0.2.0/24"]
    assert ethernet.metric == 25
    assert snap.wifi_interface == "Wi-Fi"


def test_parse_snapshot_picks_the_lowest_metric_route():
    data = json.loads(snapshot_json())
    data["routes"].append({"ifIndex": 12, "InterfaceAlias": "Wi-Fi", "NextHop": "0.0.0.0",
                           "RouteMetric": 0, "ifMetric": 5})
    snap = wifi_safety.parse_snapshot(json.dumps(data))
    assert snap.default_interface == "Wi-Fi"


def test_parse_snapshot_marks_gateways_only():
    snap = make_snapshot(addresses=[])
    assert snap.default_route is not None
    assert snap.interfaces[0].addresses == []


def test_parse_snapshot_skips_invalid_addresses():
    data = json.loads(snapshot_json(addresses=[
        {"InterfaceAlias": "Ethernet 2", "IPAddress": "not-an-ip", "PrefixLength": 24}]))
    snap = wifi_safety.parse_snapshot(json.dumps(data))
    assert snap.interface("Ethernet 2").addresses == []


def test_parse_snapshot_rejects_bad_json():
    with pytest.raises(ProviderError):
        wifi_safety.parse_snapshot("not json")


def test_parse_snapshot_empty_object():
    snap = wifi_safety.parse_snapshot("{}")
    assert snap.default_route is None
    assert snap.interfaces == []


def test_active_subnets_only_counts_up_interfaces():
    snap = wifi_safety.Snapshot(default_route=None, interfaces=[
        interface("Ethernet 2", addresses=[("192.0.2.18", 24)]),
        interface("Wi-Fi", status="Disabled", addresses=[("198.51.100.21", 24)]),
    ])
    assert snap.active_subnets() == {"192.0.2.0/24": ["Ethernet 2"]}


def test_snapshot_uses_powershell_and_parses(monkeypatch):
    monkeypatch.setattr(wifi, "platform_ok", lambda: True)
    monkeypatch.setattr(wifi.shutil, "which", lambda name: "powershell")
    seen: list[list[str]] = []

    def fake_run(command, timeout=None):
        seen.append(list(command))
        return _proc(stdout=snapshot_json())

    snap = wifi_safety.snapshot(runner=fake_run)
    assert snap.default_interface == "Ethernet 2"
    script = " ".join(seen[0])
    assert "Get-NetRoute" in script and "Get-NetIPAddress" in script
    assert "Get-NetAdapter" in script and "Get-NetIPInterface" in script


def test_snapshot_failure_is_a_provider_error(monkeypatch):
    monkeypatch.setattr(wifi, "platform_ok", lambda: True)
    monkeypatch.setattr(wifi.shutil, "which", lambda name: "powershell")
    with pytest.raises(ProviderError):
        wifi_safety.snapshot(runner=lambda *a, **k: _proc(returncode=1, stderr="boom"))


def test_snapshot_is_windows_only(monkeypatch):
    monkeypatch.setattr(wifi, "platform_ok", lambda: False)
    with pytest.raises(NotConfigured):
        wifi_safety.snapshot()


# ── internet proof ─────────────────────────────────────────────────────


def test_internet_available_first_probe(monkeypatch):
    calls: list[tuple] = []

    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_connect(address, timeout=None):
        calls.append(address)
        return Conn()

    monkeypatch.setattr(wifi_safety.socket, "create_connection", fake_connect)
    assert wifi_safety.internet_available() is True
    assert calls[0] == ("1.1.1.1", 53)


def test_internet_available_falls_back(monkeypatch):
    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    attempts = {"n": 0}

    def fake_connect(address, timeout=None):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise OSError("blocked")
        return Conn()

    monkeypatch.setattr(wifi_safety.socket, "create_connection", fake_connect)
    assert wifi_safety.internet_available() is True


def test_internet_available_all_fail(monkeypatch):
    def fake_connect(address, timeout=None):
        raise OSError("offline")

    monkeypatch.setattr(wifi_safety.socket, "create_connection", fake_connect)
    assert wifi_safety.internet_available() is False


def test_wait_for_internet_succeeds_after_attempts():
    results = iter([False, False, True])
    sleeps: list[float] = []
    outcome = wifi_safety.wait_for_internet(wait=10, step=1,
                                           checker=lambda: next(results),
                                           sleep=sleeps.append)
    assert outcome["internet"] is True
    assert outcome["attempts"] == 3
    assert sleeps == [1.0, 1.0]


def test_wait_for_internet_times_out(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(wifi_safety.time, "monotonic", lambda: clock[0])

    def sleep(seconds):
        clock[0] += seconds

    outcome = wifi_safety.wait_for_internet(wait=3, step=1, checker=lambda: False,
                                           sleep=sleep)
    assert outcome["internet"] is False


# ── duplicate subnet guard ─────────────────────────────────────────────


def test_duplicate_subnet_detects_ethernet_conflict():
    snap = wifi_safety.Snapshot(default_route={"interface": "Ethernet 2"},
                                interfaces=[interface("Ethernet 2",
                                                      addresses=[("192.0.2.18", 24)])])
    guard = wifi_safety.guard_duplicate_subnet(snap, "192.0.2.0/24",
                                               wifi_interface="Wi-Fi")
    assert guard == {"subnet": "192.0.2.0/24",
                     "conflicts": ["Ethernet 2"], "allowed": False}


def test_duplicate_subnet_excludes_the_wifi_interface():
    snap = wifi_safety.Snapshot(default_route=None, interfaces=[
        interface("Wi-Fi", addresses=[("192.0.2.21", 24)])])
    guard = wifi_safety.guard_duplicate_subnet(snap, "192.0.2.0/24",
                                               wifi_interface="Wi-Fi")
    assert guard["allowed"] is True
    assert guard["conflicts"] == []


def test_duplicate_subnet_no_subnet_is_allowed():
    snap = wifi_safety.Snapshot(default_route=None, interfaces=[])
    assert wifi_safety.guard_duplicate_subnet(snap, "")["allowed"] is True


# ── profiles / metric / state ──────────────────────────────────────────


PROFILES_OUTPUT = """Profiles on interface Wi-Fi:
Group policy profiles (read only)
---------------------------------
    <None>

User profiles
-------------
    All User Profile     : GuestIoT
    All User Profile     : NAVIG-GuestIoT
    Current User Profile : GuestIoT
"""


def test_parse_profiles_ignores_the_current_marker():
    names = wifi_safety.parse_profiles(PROFILES_OUTPUT)
    assert names == ["GuestIoT", "NAVIG-GuestIoT"]


def test_navig_profiles_filters_the_prefix():
    assert wifi_safety.navig_profiles(["GuestIoT", "NAVIG-GuestIoT", "NAVIG-HomeNet"]) == [
        "NAVIG-GuestIoT", "NAVIG-HomeNet"]


def test_legacy_candidate_needs_the_exact_name():
    assert wifi_safety.legacy_candidate(["GuestIoT", "NAVIG-GuestIoT"], "GuestIoT") == "GuestIoT"
    assert wifi_safety.legacy_candidate(["GuestIoT"], "") == ""
    assert wifi_safety.legacy_candidate(["GuestIoT"], "HomeNet") == ""


def test_list_profiles_uses_netsh(monkeypatch):
    monkeypatch.setattr(wifi, "platform_ok", lambda: True)
    monkeypatch.setattr(wifi.shutil, "which", lambda name: "netsh")
    names = wifi_safety.list_profiles(runner=lambda *a, **k: _proc(stdout=PROFILES_OUTPUT), include_xml=False)
    assert "NAVIG-GuestIoT" in names


def test_list_profiles_tolerates_failure(monkeypatch):
    monkeypatch.setattr(wifi, "platform_ok", lambda: True)
    monkeypatch.setattr(wifi.shutil, "which", lambda name: "netsh")
    assert wifi_safety.list_profiles(runner=lambda *a, **k: _proc(returncode=1), include_xml=False) == []


def test_delete_profile_reports_result(monkeypatch):
    monkeypatch.setattr(wifi, "platform_ok", lambda: True)
    monkeypatch.setattr(wifi.shutil, "which", lambda name: "netsh")
    assert wifi_safety.delete_profile("NAVIG-GuestIoT",
                                     runner=lambda *a, **k: _proc()) is True
    assert wifi_safety.delete_profile("NAVIG-GuestIoT",
                                     runner=lambda *a, **k: _proc(returncode=1)) is False


def test_set_metric_builds_netsh_command(monkeypatch):
    monkeypatch.setattr(wifi, "platform_ok", lambda: True)
    monkeypatch.setattr(wifi.shutil, "which", lambda name: "netsh")
    calls: list[list[str]] = []

    def runner(command, **kwargs):
        calls.append(list(command))
        return _proc()

    assert wifi_safety.set_metric("Wi-Fi", "automatic", runner=runner) is True
    assert "metric=automatic" in calls[0]
    assert wifi_safety.set_metric("", "automatic", runner=runner) is False


def test_state_helpers():
    state = {"profile": "NAVIG-GuestIoT", "phase": "joined", "snapshot": {"a": 1}}
    assert wifi_safety.state_snapshot(state) == {"a": 1}
    assert wifi_safety.state_matches_profile(state, ["NAVIG-GuestIoT"]) is True
    assert wifi_safety.is_stale_state(state, ["NAVIG-GuestIoT"], {}) is False
    assert wifi_safety.is_stale_state(state, [], {}) is True
    assert wifi_safety.is_stale_state({**state, "phase": "joining"}, ["NAVIG-GuestIoT"],
                                      {}) is True


# ── doctor ─────────────────────────────────────────────────────────────


class FakeSafety:
    def __init__(self, snapshot, *, internet=True, profiles=None, state=None,
                 current=None):
        self._snapshot = snapshot
        self._internet = internet
        self._profiles = list(profiles or [])
        self._state = dict(state or {})
        self._current = dict(current or {})
        self.deleted: list[str] = []
        self.metrics: list[tuple[str, object]] = []

    def snapshot(self):
        return self._snapshot

    def internet(self):
        return self._internet

    def wait_internet(self):
        return {"internet": self._internet, "attempts": 1, "elapsed": 0.1}

    def profiles(self):
        return list(self._profiles)

    def current(self):
        return dict(self._current)

    def state(self):
        return dict(self._state)

    def delete_profile(self, name):
        self.deleted.append(name)
        if name in self._profiles:
            self._profiles.remove(name)
        return True

    def set_metric(self, name, value):
        self.metrics.append((name, value))
        target = self._snapshot.interface(name)
        if target is not None:
            target.metric = value if isinstance(value, int) else None
        return True

    def guard(self, snapshot, subnet, wifi_interface=""):
        return wifi_safety.guard_duplicate_subnet(snapshot, subnet,
                                                  wifi_interface=wifi_interface)


def healthy_snapshot() -> wifi_safety.Snapshot:
    return wifi_safety.Snapshot(
        default_route={"interface": "Ethernet 2", "metric": 25,
                       "next_hop": "192.0.2.1"},
        interfaces=[
            interface("Ethernet 2", metric=25,
                      addresses=[("192.0.2.18", 24)]),
            interface("Wi-Fi", status="Disabled", description="Intel Wi-Fi",
                      metric=9000, addresses=[("198.51.100.21", 24)]),
        ])


def test_doctor_healthy_host():
    safety = FakeSafety(healthy_snapshot())
    payload = wifi_safety.doctor(safety=safety)
    assert payload["healthy"] is True
    assert payload["internet"] is True
    assert {finding["id"] for finding in payload["findings"]} >= {
        "default_route", "internet", "state", "wifi_adapter", "ethernet"}
    assert payload["fixes_applied"] == []


def test_doctor_no_default_route_is_a_risk():
    snap = wifi_safety.Snapshot(default_route=None, interfaces=[])
    payload = wifi_safety.doctor(safety=FakeSafety(snap))
    assert payload["healthy"] is False
    assert any(f["severity"] == "risk" for f in payload["findings"])


def test_doctor_internet_failure_is_a_risk():
    payload = wifi_safety.doctor(safety=FakeSafety(healthy_snapshot(), internet=False))
    assert payload["healthy"] is False
    assert any(f["id"] == "internet" and f["severity"] == "risk"
               for f in payload["findings"])


def test_doctor_duplicate_subnet_is_a_risk():
    snap = wifi_safety.Snapshot(default_route={"interface": "Ethernet 2"}, interfaces=[
        interface("Ethernet 2", addresses=[("192.0.2.18", 24)]),
        interface("Wi-Fi", addresses=[("192.0.2.21", 24)]),
    ])
    payload = wifi_safety.doctor(safety=FakeSafety(snap))
    assert any(f["id"] == "duplicate_subnet" and f["severity"] == "risk"
               for f in payload["findings"])


def test_doctor_apipa_and_vm_findings():
    snap = wifi_safety.Snapshot(default_route={"interface": "Ethernet 2"}, interfaces=[
        interface("Ethernet 2", addresses=[("192.0.2.18", 24)]),
        interface("VMware Network Adapter VMnet8", status="Up",
                  description="VMware Virtual Ethernet Adapter",
                  addresses=[("169.254.10.1", 16)]),
    ])
    payload = wifi_safety.doctor(safety=FakeSafety(snap))
    assert any(f["id"] == "apipa" for f in payload["findings"])
    assert any(f["id"] == "vm_adapters" for f in payload["findings"])


def test_doctor_warns_about_a_leftover_navig_metric():
    snap = healthy_snapshot()
    snap.interfaces[1].status = "Up"
    payload = wifi_safety.doctor(safety=FakeSafety(snap, profiles=["GuestIoT"]))
    finding = next(f for f in payload["findings"] if f["id"] == "wifi_metric")
    assert finding["severity"] == "warn"


def test_doctor_warns_about_navig_profiles_and_manual_profile_too():
    safety = FakeSafety(healthy_snapshot(), profiles=["GuestIoT", "NAVIG-GuestIoT"])
    payload = wifi_safety.doctor(safety=safety)
    assert any(f["id"] == "navig_profiles" and f["severity"] == "warn"
               for f in payload["findings"])


def test_doctor_manual_profile_is_info_only():
    state = {"ssid": "GuestIoT", "profile": "NAVIG-GuestIoT"}
    safety = FakeSafety(healthy_snapshot(), profiles=["GuestIoT"], state=state)
    payload = wifi_safety.doctor(safety=safety)
    manual = next(f for f in payload["findings"] if f["id"] == "manual_profile")
    assert manual["severity"] == "info"
    assert "'GuestIoT'" in manual["detail"]


def test_doctor_manual_profile_follows_the_joined_network_not_a_fixed_name():
    """Any home's network: the check keys on the SSID NAVIG joined, never a literal."""
    state = {"ssid": "Bistro Guest", "profile": "NAVIG-Bistro Guest"}
    safety = FakeSafety(healthy_snapshot(), profiles=["Bistro Guest", "Office"], state=state)
    manual = next(f for f in wifi_safety.doctor(safety=safety)["findings"]
                  if f["id"] == "manual_profile")
    assert "'Bistro Guest'" in manual["detail"]
    # Nothing joined: an unrelated saved network is never called clutter.
    quiet = wifi_safety.doctor(safety=FakeSafety(healthy_snapshot(), profiles=["Office"]))
    assert not any(f["id"] == "manual_profile" for f in quiet["findings"])


def test_doctor_stale_state_warns_and_fix_clears_it(monkeypatch, tmp_path):
    state = {"profile": "NAVIG-Gone", "ssid": "Gone", "phase": "joined"}
    safety = FakeSafety(healthy_snapshot(), profiles=[], state=state)
    monkeypatch.setattr(wifi, "read_state", lambda path=None: dict(state))
    cleared: list[bool] = []
    monkeypatch.setattr(wifi, "clear_state", lambda path=None: cleared.append(True))
    payload = wifi_safety.doctor(safety=safety)
    assert any(f["id"] == "state" and f["severity"] == "warn"
               for f in payload["findings"])
    fixed = wifi_safety.doctor(safety=safety, fix=True)
    assert cleared
    assert any(fix["id"] == "state" for fix in fixed["fixes_applied"])


def test_doctor_fix_restores_navig_metric(monkeypatch, tmp_path):
    snap = healthy_snapshot()
    snap.interfaces[1].status = "Up"
    safety = FakeSafety(snap)
    monkeypatch.setattr(wifi, "read_state", lambda path=None: {})
    payload = wifi_safety.doctor(safety=safety, fix=True)
    assert ("Wi-Fi", "automatic") in safety.metrics
    assert any(fix["id"] == "wifi_metric" for fix in payload["fixes_applied"])


def test_doctor_fix_deletes_navig_but_not_manual_profiles(monkeypatch):
    snap = healthy_snapshot()
    snap.interfaces[1].status = "Up"
    safety = FakeSafety(snap, profiles=["GuestIoT", "NAVIG-GuestIoT"])
    monkeypatch.setattr(wifi, "read_state", lambda path=None: {})
    payload = wifi_safety.doctor(safety=safety, fix=True)
    assert safety.deleted == ["NAVIG-GuestIoT"]
    assert "GuestIoT" not in safety.deleted
    assert any(fix["id"] == "navig_profiles" for fix in payload["fixes_applied"])


def test_doctor_fix_is_idempotent(monkeypatch):
    snap = healthy_snapshot()
    snap.interfaces[1].status = "Up"
    snap.interfaces[1].metric = 9000
    safety = FakeSafety(snap, profiles=["NAVIG-GuestIoT"])
    monkeypatch.setattr(wifi, "read_state", lambda path=None: {})
    first = wifi_safety.doctor(safety=safety, fix=True)
    second = wifi_safety.doctor(safety=safety, fix=True)
    assert first["fixes_applied"]
    assert second["fixes_applied"] == []


def test_doctor_json_shape():
    payload = wifi_safety.doctor(safety=FakeSafety(healthy_snapshot()))
    for key in ("ok", "healthy", "fix_mode", "fixes_applied", "internet",
                "default_route", "findings", "checked_at"):
        assert key in payload
    assert all({"id", "severity", "detail", "next"} <= set(f) for f in payload["findings"])


def test_snapshot_interface_lookup_is_case_insensitive():
    snap = wifi_safety.Snapshot(default_route=None, interfaces=[
        interface("Ethernet 2")])
    assert snap.interface("ethernet 2") is not None
    assert snap.interface("missing") is None


def test_duplicate_guard_accepts_a_different_subnet():
    snap = wifi_safety.Snapshot(default_route=None, interfaces=[
        interface("Ethernet 2", addresses=[("192.0.2.18", 24)])])
    guard = wifi_safety.guard_duplicate_subnet(snap, "198.51.100.0/24",
                                               wifi_interface="Wi-Fi")
    assert guard["allowed"] is True
    assert guard["conflicts"] == []


def test_doctor_fix_keeps_the_profile_it_is_connected_to(monkeypatch):
    snap = healthy_snapshot()
    snap.interfaces[1].status = "Up"
    safety = FakeSafety(snap, profiles=["NAVIG-GuestIoT"], current={"ssid": "GuestIoT"})
    monkeypatch.setattr(wifi, "read_state", lambda path=None: {})
    wifi_safety.doctor(safety=safety, fix=True)
    assert "NAVIG-GuestIoT" not in safety.deleted


def test_doctor_fix_does_not_touch_non_navig_profiles(monkeypatch):
    snap = healthy_snapshot()
    snap.interfaces[1].status = "Up"
    safety = FakeSafety(snap, profiles=["GuestIoT", "HomeNetwork", "NAVIG-GuestIoT"])
    monkeypatch.setattr(wifi, "read_state", lambda path=None: {})
    wifi_safety.doctor(safety=safety, fix=True)
    assert safety.deleted == ["NAVIG-GuestIoT"]


def test_xml_profile_store_lists_profiles_on_disabled_adapters(tmp_path):
    interface_dir = tmp_path / "some-guid"
    interface_dir.mkdir()
    (interface_dir / "GuestIoT.xml").write_text(
        "<WLANProfile><name>GuestIoT</name><SSIDConfig><SSID><name>GuestIoT</name>"
        "</SSID></SSIDConfig></WLANProfile>", encoding="utf-8")
    (interface_dir / "NAVIG-GuestIoT.xml").write_text(
        "<WLANProfile><name>NAVIG-GuestIoT</name></WLANProfile>", encoding="utf-8")
    assert wifi_safety.list_xml_profiles(tmp_path) == ["GuestIoT", "NAVIG-GuestIoT"]


def test_list_profiles_merges_netsh_and_xml(tmp_path):
    root = tmp_path / "interfaces"
    (root / "guid").mkdir(parents=True)
    (root / "guid" / "GuestIoT.xml").write_text("<name>GuestIoT</name>", encoding="utf-8")
    (root / "guid" / "NAVIG-GuestIoT.xml").write_text("<name>NAVIG-GuestIoT</name>",
                                                 encoding="utf-8")
    merged = wifi_safety.list_profiles(
        runner=lambda *a, **k: _proc(stdout=PROFILES_OUTPUT),
        xml_root=root, include_xml=True)
    # The merge answers WHICH profiles exist; directory order differs per filesystem, so
    # the set is the contract and the order is not asserted here.
    assert sorted(merged) == sorted(["GuestIoT", "NAVIG-GuestIoT"])
