"""Internet-safe join/leave: duplicate guard, rollback, and stateless recovery."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from navig_home import router, wifi, wifi_safety
from navig_home.errors import UsageError
from navig_home.providers.base import ProviderError


def _proc(**kwargs):
    defaults = {"returncode": 0, "stdout": "", "stderr": ""}
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


def _snapshot(*, ethernet="Ethernet 2", eth_subnet="192.0.2.0/24",
              wifi_metric=40, default_interface="Ethernet 2") -> wifi_safety.Snapshot:
    eth = wifi_safety.Interface(name=ethernet, status="Up", metric=25,
                                description="Realtek 2.5GbE")
    eth.addresses = [eth_subnet.split("/")[0].replace(".0", ".18")]
    eth.subnets = [eth_subnet]
    wifi_iface = wifi_safety.Interface(name="Wi-Fi", status="Disabled",
                                      description="Intel Wi-Fi", metric=wifi_metric)
    return wifi_safety.Snapshot(
        default_route={"interface": default_interface, "metric": 25,
                       "next_hop": "192.0.2.1"},
        interfaces=[eth, wifi_iface])


class NetshRunner:
    def __init__(self, *, delete_fails=False, fallback_fails=False,
                 connect_rc=0):
        self.calls: list[list[str]] = []
        self.delete_fails = delete_fails
        self.fallback_fails = fallback_fails
        self.connect_rc = connect_rc

    def __call__(self, command, **kwargs):
        self.calls.append(list(command))
        joined = " ".join(command)
        if "wlan add profile" in joined:
            return _proc()
        if "wlan connect" in joined:
            return _proc(returncode=self.connect_rc,
                         stderr="" if self.connect_rc == 0 else "connect failed")
        if "wlan delete profile" in joined:
            if "name=NAVIG-GuestIoT" in joined and self.delete_fails:
                return _proc(returncode=1, stderr="not found")
            if "name=GuestIoT" in joined and self.fallback_fails:
                return _proc(returncode=1, stderr="not found")
            return _proc()
        if "wlan disconnect" in joined:
            return _proc()
        if "interface ipv4 set interface" in joined:
            return _proc()
        if "wlan show profiles" in joined:
            return _proc(stdout="")
        return _proc()


class FakeSafety:
    def __init__(self, *, snapshots=None, internet_before=True, internet_after=True,
                 profiles=None, current=None, state=None, metric_ok=True):
        self._snapshots = list(snapshots or [_snapshot()])
        self.internet_before = internet_before
        self.internet_after = internet_after
        self._profiles = list(profiles or [])
        self._current = dict(current or {"name": "Wi-Fi"})
        self._state = dict(state or {})
        self.deleted: list[str] = []
        self.metrics: list[tuple[str, object]] = []
        self.metric_ok = metric_ok

    def snapshot(self):
        if len(self._snapshots) > 1:
            return self._snapshots.pop(0)
        return self._snapshots[0]

    def internet(self):
        return self.internet_before

    def wait_internet(self):
        return {"internet": self.internet_after, "attempts": 1, "elapsed": 2.4}

    def profiles(self):
        return list(self._profiles)

    def current(self):
        return dict(self._current)

    def delete_profile(self, name):
        self.deleted.append(name)
        if name in self._profiles:
            self._profiles.remove(name)
        return True

    def set_metric(self, name, value):
        self.metrics.append((name, value))
        if self.metric_ok:
            for item in self._snapshots:
                target = item.interface(name)
                if target is not None:
                    target.metric = value if isinstance(value, int) else None
        return self.metric_ok

    def guard(self, snapshot, subnet, wifi_interface=""):
        return wifi_safety.guard_duplicate_subnet(snapshot, subnet,
                                                  wifi_interface=wifi_interface)


def _network(subnet="198.51.100.0/24", ssid="GuestIoT", kind="guest") -> router.Network:
    return router.Network(kind=kind, ssid=ssid, subnet=subnet,
                          passphrase="guest-secret-key")


@pytest.fixture
def join_env(monkeypatch, tmp_path):
    runner = NetshRunner()
    monkeypatch.setattr(wifi, "netsh", lambda: "netsh")
    monkeypatch.setattr(wifi, "current_connection", lambda runner=None: {"name": "Wi-Fi"})
    monkeypatch.setattr(wifi, "interface_metric", lambda interface, runner=None: 25)
    return runner, tmp_path / "wifi-state.json"


def _join(safety, state_file, networks=None, runner=None, **kwargs):
    return wifi.join("GuestIoT", networks=networks or [_network()], safety=safety,
                     state_file=state_file, runner=runner or NetshRunner(), **kwargs)


# ── duplicate-subnet guard ─────────────────────────────────────────────


def test_join_refuses_a_duplicate_ethernet_subnet(join_env):
    runner, state = join_env
    safety = FakeSafety(snapshots=[_snapshot(eth_subnet="192.0.2.0/24")])
    with pytest.raises(ProviderError) as excinfo:
        _join(safety, state, runner=runner, networks=[_network(subnet="192.0.2.0/24")])
    assert "already active on Ethernet 2" in str(excinfo.value)
    assert "--force" in excinfo.value.hint
    assert state.exists() is False


def test_join_force_bypasses_the_duplicate_guard(join_env):
    runner, state = join_env
    safety = FakeSafety(snapshots=[_snapshot(), _snapshot()])
    result = _join(safety, state, runner=runner, networks=[_network(subnet="192.0.2.0/24")],
                   force=True)
    assert result["ok"] is True
    assert state.exists() is True


def test_join_does_not_flag_the_wifi_interface_itself(join_env):
    runner, state = join_env
    snap = _snapshot()
    snap.interfaces[1].status = "Up"
    snap.interfaces[1].subnets = ["198.51.100.0/24"]
    safety = FakeSafety(snapshots=[snap, snap])
    result = _join(safety, state, runner=runner)
    assert result["ok"] is True


# ── internet verification / rollback ───────────────────────────────────


def test_join_success_reports_internet_and_state(join_env):
    runner, state = join_env
    safety = FakeSafety(snapshots=[_snapshot(), _snapshot()])
    result = _join(safety, state, runner=runner)
    assert result["internet"] is True
    assert result["route_moved"] is False
    saved = wifi.read_state(state)
    assert saved["profile"] == "NAVIG-GuestIoT"
    assert saved["phase"] == "joined"
    assert saved["previous_metric"] == 40
    assert saved["snapshot"]["default_route"]["interface"] == "Ethernet 2"


def test_join_rolls_back_when_internet_is_lost(join_env):
    runner, state = join_env
    safety = FakeSafety(internet_before=True, internet_after=False)
    with pytest.raises(ProviderError) as excinfo:
        _join(safety, state, runner=runner)
    assert "rolled back" in str(excinfo.value)
    assert "internet was lost" in str(excinfo.value)
    joined = " ".join(" ".join(call) for call in runner.calls)
    assert "wlan disconnect" in joined
    assert "delete profile" in joined
    assert state.exists() is False
    assert ("Wi-Fi", 40) in safety.metrics


def test_join_allow_no_internet_keeps_the_join(join_env):
    runner, state = join_env
    safety = FakeSafety(internet_before=True, internet_after=False)
    result = _join(safety, state, runner=runner, allow_no_internet=True)
    assert result["ok"] is True
    assert result["internet"] is False
    assert any("internet" in warning for warning in result["warnings"])
    joined = " ".join(" ".join(call) for call in runner.calls)
    assert "delete profile" not in joined


def test_join_keep_rolls_back_when_the_route_moves(join_env):
    runner, state = join_env
    post = _snapshot(default_interface="Wi-Fi")
    safety = FakeSafety(snapshots=[_snapshot(), post], internet_after=True)
    with pytest.raises(ProviderError) as excinfo:
        _join(safety, state, runner=runner, keep=True)
    assert "default route left Ethernet" in str(excinfo.value)
    assert state.exists() is False


def test_join_default_keeps_but_warns_when_the_route_moves(join_env):
    runner, state = join_env
    post = _snapshot(default_interface="Wi-Fi")
    safety = FakeSafety(snapshots=[_snapshot(), post], internet_after=True)
    result = _join(safety, state, runner=runner)
    assert result["ok"] is True
    assert result["route_moved"] is True
    assert any("default route moved" in warning for warning in result["warnings"])


def test_join_without_prior_internet_does_not_require_it(join_env):
    runner, state = join_env
    safety = FakeSafety(internet_before=False, internet_after=False)
    result = _join(safety, state, runner=runner)
    assert result["ok"] is True
    assert result["internet"] is False


def test_join_snapshot_failure_skips_checks(join_env, monkeypatch):
    runner, state = join_env
    safety = FakeSafety()

    def broken_snapshot():
        raise ProviderError("snapshot broken")

    safety.snapshot = broken_snapshot
    result = _join(safety, state, runner=runner)
    assert result["ok"] is True
    assert any("could not snapshot" in warning for warning in result["warnings"])
    assert wifi.read_state(state) is not None


def test_join_without_safety_is_unchanged(join_env):
    runner, state = join_env
    result = wifi.join("GuestIoT", networks=[_network()], state_file=state, runner=runner)
    assert result["ok"] is True
    assert result["internet"] is None
    assert wifi.read_state(state) is not None


# ── leave without state ────────────────────────────────────────────────


def _leave_env(monkeypatch, tmp_path):
    runner = NetshRunner()
    monkeypatch.setattr(wifi, "netsh", lambda: "netsh")
    return runner, tmp_path / "wifi-state.json"


def test_leave_without_state_finds_and_deletes_navig_profiles(monkeypatch, tmp_path):
    runner, state = _leave_env(monkeypatch, tmp_path)
    safety = FakeSafety(profiles=["GuestIoT", "NAVIG-GuestIoT"])
    payload = wifi.leave(state_file=state, safety=safety, runner=runner)
    assert payload["profiles_deleted"] == ["NAVIG-GuestIoT"]
    assert "GuestIoT" not in safety.deleted
    assert any("wlan disconnect" in " ".join(call) for call in runner.calls)
    assert ("Wi-Fi", "automatic") in safety.metrics
    assert payload["internet"] is True


def test_leave_without_state_and_no_navig_profiles_is_quiet(monkeypatch, tmp_path):
    runner, state = _leave_env(monkeypatch, tmp_path)
    safety = FakeSafety(profiles=["GuestIoT"])
    payload = wifi.leave(state_file=state, safety=safety, runner=runner)
    assert payload["profiles_deleted"] == []
    assert payload["warnings"]


def test_leave_leaves_a_manual_profile_without_force(monkeypatch, tmp_path):
    runner, state = _leave_env(monkeypatch, tmp_path)
    safety = FakeSafety(profiles=["GuestIoT"])
    payload = wifi.leave(ssid="GuestIoT", state_file=state, safety=safety, runner=runner)
    assert "GuestIoT" not in safety.deleted
    assert any("not proven NAVIG-created" in warning for warning in payload["warnings"])


def test_leave_deletes_an_explicit_manual_profile_with_force(monkeypatch, tmp_path):
    runner, state = _leave_env(monkeypatch, tmp_path)
    safety = FakeSafety(profiles=["GuestIoT"])
    payload = wifi.leave(ssid="GuestIoT", state_file=state, safety=safety, force=True, runner=runner)
    assert payload["profiles_deleted"] == ["GuestIoT"]


def test_leave_restores_the_saved_previous_metric(monkeypatch, tmp_path):
    runner, state = _leave_env(monkeypatch, tmp_path)
    wifi.write_state({"ssid": "GuestIoT", "profile": "NAVIG-GuestIoT", "interface": "Wi-Fi",
                      "previous_metric": 25}, state)
    safety = FakeSafety(profiles=["NAVIG-GuestIoT"])
    payload = wifi.leave(state_file=state, safety=safety, runner=runner)
    assert payload["restored_metric"] == 25
    assert ("Wi-Fi", 25) in safety.metrics
    assert state.exists() is False


def test_leave_reports_a_profile_it_cannot_delete(monkeypatch, tmp_path):
    runner = NetshRunner(delete_fails=True, fallback_fails=True)
    monkeypatch.setattr(wifi, "netsh", lambda: "netsh")
    state = tmp_path / "state.json"
    wifi.write_state({"ssid": "GuestIoT", "profile": "NAVIG-GuestIoT", "interface": "Wi-Fi"},
                     state)
    safety = FakeSafety(profiles=["NAVIG-GuestIoT"])
    with pytest.raises(ProviderError) as excinfo:
        wifi.leave(state_file=state, safety=safety, runner=runner)
    assert "Manage known networks" in excinfo.value.hint


def test_leave_warns_when_internet_is_still_down(monkeypatch, tmp_path):
    runner, state = _leave_env(monkeypatch, tmp_path)
    safety = FakeSafety(profiles=["NAVIG-GuestIoT"], internet_after=False)
    safety.internet = lambda: False
    payload = wifi.leave(state_file=state, safety=safety, runner=runner)
    assert payload["internet"] is False
    assert any("internet is not reachable" in warning for warning in payload["warnings"])


def test_leave_without_state_and_without_safety_still_needs_an_ssid(monkeypatch,
                                                                     tmp_path):
    monkeypatch.setattr(wifi, "netsh", lambda: "netsh")
    with pytest.raises(UsageError):
        wifi.leave(state_file=tmp_path / "missing.json")


def test_leave_uses_current_wi_fi_interface_when_state_has_none(monkeypatch, tmp_path):
    runner, state = _leave_env(monkeypatch, tmp_path)
    safety = FakeSafety(profiles=["NAVIG-GuestIoT"], current={"name": "Wi-Fi 2"})
    payload = wifi.leave(state_file=state, safety=safety, runner=runner)
    assert ("Wi-Fi 2", "automatic") in safety.metrics
    assert payload["restored_metric"] == "automatic"
