"""The Livebox router: the SoftAtHome handshake, DHCP parsing, import mapping, storage.

No test touches a real router: every HTTP exchange is a scripted fake, and the password
store lives in the isolated NAVIG config dir.
"""

from __future__ import annotations

import io
import json

import pytest

from navig_home import paths, router
from navig_home.errors import NotConfigured, UsageError
from navig_home.router import (
    Lease,
    LiveboxClient,
    RouterAuthError,
    RouterConnectionError,
    RouterError,
    RouterHost,
    RouterSnapshot,
)


# ── fake HTTP ────────────────────────────────────────────────────────────


class FakeResponse:
    def __init__(self, body: dict | str, *, cookies: list[str] | None = None,
                 status: int = 200) -> None:
        raw = body.encode("utf-8") if isinstance(body, str) else json.dumps(body).encode()
        self._stream = io.BytesIO(raw)
        self.headers = _FakeHeaders(cookies or [])
        self.status = status

    def read(self) -> bytes:
        return self._stream.read()

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *_exc: object) -> None:
        return None


class _FakeHeaders:
    def __init__(self, cookies: list[str]) -> None:
        self._cookies = cookies

    def get_all(self, name: str) -> list[str] | None:
        return self._cookies if name.lower() == "set-cookie" else None


def install_http(monkeypatch, handler) -> list:
    """Route urllib through ``handler(request)``; returns the captured request list."""
    captured: list = []

    def fake_urlopen(request, timeout=None, context=None):
        captured.append(request)
        return handler(request)

    monkeypatch.setattr(router.urllib.request, "urlopen", fake_urlopen)
    return captured


def _body(request) -> dict:
    return json.loads(request.data.decode("utf-8")) if request.data else {}


def _header(request, name: str) -> str:
    # urllib stores header keys capitalised ("X-context"), so probe both spellings.
    return request.get_header(name) or request.get_header(name.capitalize()) or ""


# ── the handshake ────────────────────────────────────────────────────────


def test_login_posts_create_context_and_captures_the_cookie(monkeypatch):
    captured = install_http(monkeypatch, lambda request: FakeResponse(
        {"status": 0, "data": {"contextID": "ctx-123"}},
        cookies=["sessid=abc123; path=/; HttpOnly"]))

    client = LiveboxClient("router-secret")
    assert client.login() == "ctx-123"

    request = captured[0]
    assert request.full_url == "http://192.168.1.1/ws"
    assert _header(request, "Authorization") == "X-Sah-Login"
    body = _body(request)
    assert body["service"] == "sah.Device.Information"
    assert body["method"] == "createContext"
    parameters = body["parameters"]
    assert parameters["username"] == "admin"
    assert parameters["password"] == "router-secret"
    assert "router-secret" not in client.router
    assert client._cookies == {"sessid": "abc123"}


def test_a_refused_login_is_actionable_without_leaking_the_password(monkeypatch):
    install_http(monkeypatch, lambda request: FakeResponse(
        {"status": 1, "data": {}}, status=200))
    with pytest.raises(RouterAuthError) as excinfo:
        LiveboxClient("wrong-password").login()
    assert "password" in excinfo.value.hint.lower()
    assert "wrong-password" not in str(excinfo.value)


def test_an_http_401_is_reported_as_a_rejected_password(monkeypatch):
    def handler(request):
        raise router.urllib.error.HTTPError(request.full_url, 401, "Unauthorized", {}, None)

    install_http(monkeypatch, handler)
    with pytest.raises(RouterAuthError) as excinfo:
        LiveboxClient("x").login()
    assert "sticker" in excinfo.value.hint


def test_calls_repeat_the_context_and_the_session_cookie(monkeypatch):
    captured = install_http(monkeypatch, lambda request: (
        FakeResponse({"data": {"contextID": "ctx-9"}}, cookies=["sessid=s1; path=/"])
        if _header(request, "Authorization") == "X-Sah-Login"
        else FakeResponse({"status": True})))

    client = LiveboxClient("pw")
    assert client.call("Time", "getTime") is True
    call_request = captured[1]
    assert _header(call_request, "Authorization") == "X-Sah ctx-9"
    assert _header(call_request, "X-Context") == "ctx-9"
    assert _header(call_request, "Cookie") == "sessid=s1"
    assert _body(call_request)["service"] == "Time"


def test_the_sysbus_prefix_is_retried_once_and_remembered(monkeypatch):
    services: list[str] = []

    def handler(request):
        service = _body(request)["service"]
        services.append(service)
        if not service.startswith("sysbus."):
            return FakeResponse({"errors": [
                {"error": 7, "description": "unknown service", "info": ""}]})
        return FakeResponse({"status": "ok"})

    install_http(monkeypatch, handler)
    client = LiveboxClient("pw")
    # login is the first request; give it a context
    services.clear()

    def handler_with_login(request):
        if _header(request, "Authorization") == "X-Sah-Login":
            return FakeResponse({"data": {"contextID": "ctx"}})
        return handler(request)

    monkeypatch.setattr(router.urllib.request, "urlopen",
                        lambda request, timeout=None, context=None: handler_with_login(request))
    assert client.call("Time", "getTime") == "ok"
    assert services == ["Time", "sysbus.Time"]
    assert client._service_prefix == "sysbus."


def test_a_real_error_is_not_masked_by_the_prefix_retry(monkeypatch):
    requests: list[str] = []

    def handler(request):
        requests.append(_body(request)["service"])
        if _header(request, "Authorization") == "X-Sah-Login":
            return FakeResponse({"data": {"contextID": "ctx"}})
        return FakeResponse({"errors": [
            {"error": 9, "description": "unable to get leases", "info": ""}]})

    install_http(monkeypatch, handler)
    with pytest.raises(RouterError) as excinfo:
        LiveboxClient("pw").call("DHCPv4.Server.Pool.default", "getLeases")
    assert "unable to get leases" in str(excinfo.value)
    # one login + exactly one call: a real refusal is not retried with another prefix
    assert requests == ["sah.Device.Information", "DHCPv4.Server.Pool.default"]


def test_a_top_level_error_code_is_detected():
    assert LiveboxClient._first_error({"error": 5, "description": "boom"}) == (5, "boom", "")
    assert LiveboxClient._first_error({"errors": [{"error": 3, "info": "x"}]}) == (3, "", "x")
    assert LiveboxClient._first_error({"status": 0}) is None


def test_an_unreachable_router_is_a_connection_error(monkeypatch):
    def handler(request):
        raise router.urllib.error.URLError("timed out")

    install_http(monkeypatch, handler)
    with pytest.raises(RouterConnectionError) as excinfo:
        LiveboxClient("pw").login()
    assert "could not reach" in str(excinfo.value)


def test_a_non_json_answer_is_a_protocol_error(monkeypatch):
    install_http(monkeypatch, lambda request: FakeResponse("<html>login</html>"))
    with pytest.raises(router.RouterProtocolError):
        LiveboxClient("pw").login()


# ── leases and hosts ─────────────────────────────────────────────────────


def test_parse_lease_reads_the_real_mac_from_lease_path():
    lease = router.parse_lease({
        "IPAddress": "192.0.2.20", "MACAddress": "AA:BB:CC:DD:EE:FF",
        "LeasePath": "Lease.01:11:22:33:44:55:66", "FriendlyName": "Laptop",
        "Active": True, "Reserved": False, "LeaseTimeRemaining": 3600,
    }, pool="default")
    assert lease is not None
    assert lease.mac == "11:22:33:44:55:66"
    assert lease.ip == "192.0.2.20"
    assert lease.hostname == "Laptop"
    assert lease.active is True
    assert lease.remaining_seconds == 3600
    assert lease.pool == "default"


def test_parse_lease_skips_rows_without_an_address():
    assert router.parse_lease({"MACAddress": "aa:bb:cc:dd:ee:ff"}) is None


def test_flatten_lease_entries_finds_entries_under_rule_names():
    payload = {"rule1": {"01:aa:bb:cc:dd:ee": {"IPAddress": "192.0.2.30"},
                         "02:aa:bb:cc:dd:ee": {"IPAddress": "192.0.2.31"}}}
    entries = router.flatten_lease_entries(payload)
    assert [entry["IPAddress"] for entry in entries] == ["192.0.2.30", "192.0.2.31"]


def test_parse_host_reads_addresses_and_filters_link_local_ipv6():
    host = router.parse_host({
        "PhysAddress": "40-a9-cf-e8-34-d4", "Name": "Fire TV", "Active": True,
        "DeviceType": "Mobile", "InterfaceName": "vap5g0priv0",
        "IPv4Address": [{"Address": "192.0.2.12"}],
        "IPv6Address": [{"Address": "fe80::1"}, {"Address": "2a01::2"}],
    })
    assert host is not None
    assert host.mac == "40:A9:CF:E8:34:D4"
    assert host.ipv4 == "192.0.2.12"
    assert host.ipv6 == ("2a01::2",)
    assert host.interface == "vap5g0priv0"


def test_is_random_mac_follows_the_locally_administered_bit():
    assert router.is_random_mac("82:C4:78:B6:04:CD") is True
    assert router.is_random_mac("EE:60:EB:AC:95:76") is True
    assert router.is_random_mac("40:A9:CF:E8:34:D4") is False
    assert router.is_random_mac("") is False


def _snapshot() -> RouterSnapshot:
    return RouterSnapshot(
        router="http://192.0.2.1/",
        leases=(
            Lease(ip="192.0.2.12", mac="40:A9:CF:E8:34:D4", hostname="Android",
                  active=True, pool="default"),
            Lease(ip="198.51.100.28", mac="30:C9:22:41:74:B0",
                  hostname="Levoit-Purifier", active=True, pool="guest"),
        ),
        hosts=(
            RouterHost(mac="00:90:A9:EA:53:EF", name="CLOUD", ipv4="192.0.2.34",
                       active=True, device_type="Computer", interface="ETH1"),
            RouterHost(mac="40:A9:CF:E8:34:D4", name="Android", ipv4="192.0.2.12",
                       active=True, interface="vap5g0priv0"),
        ),
        pools=("default", "guest"),
    )


def test_snapshot_merges_hosts_that_hold_no_lease():
    rows = {row.ip: row for row in _snapshot().merged()}
    assert set(rows) == {"192.0.2.12", "198.51.100.28", "192.0.2.34"}
    assert rows["192.0.2.34"].source == "host"
    assert rows["192.0.2.12"].pool == "default"


def test_snapshot_reads_every_pool_and_tags_the_leases(monkeypatch):
    def fake_call(service, method, parameters=None):
        if service == "DHCPv4.Server":
            return {"default": {"Enable": True}, "guest": {"Enable": True},
                    "bridge_ctr": {"Enable": False}}
        if method == "getLeases":
            pool = service.rsplit(".", 1)[-1]
            if pool == "guest":
                return {"rule": {"x": {"IPAddress": "198.51.100.28",
                                       "MACAddress": "30:C9:22:41:74:B0"}}}
            return {"rule": {"y": {"IPAddress": "192.0.2.12",
                                   "MACAddress": "40:A9:CF:E8:34:D4"}}}
        if method == "getStaticLeases":
            return []
        if service == "Devices":
            return [{"PhysAddress": "00:90:A9:EA:53:EF", "Name": "CLOUD",
                     "IPv4Address": [{"Address": "192.0.2.34"}], "Active": True}]
        raise AssertionError(f"unexpected call {service}:{method}")

    client = LiveboxClient("pw")
    monkeypatch.setattr(client, "call", fake_call)
    snapshot = client.snapshot("all")
    assert snapshot.pools == ("default", "guest")
    assert {lease.pool for lease in snapshot.leases} == {"default", "guest"}
    assert any(host.name == "CLOUD" for host in snapshot.hosts)


def test_leases_fall_back_to_static_reservations(monkeypatch):
    def fake_call(service, method, parameters=None):
        if method == "getLeases":
            raise RouterError("not supported")
        if method == "getStaticLeases":
            return [{"IPAddress": "192.0.2.18",
                     "LeasePath": "Lease.01:BC:FC:E7:2C:F8:3A", "Active": True}]
        raise AssertionError(method)

    client = LiveboxClient("pw")
    monkeypatch.setattr(client, "call", fake_call)
    leases = client.leases("default")
    assert len(leases) == 1
    assert leases[0].reserved is True
    assert leases[0].mac == "BC:FC:E7:2C:F8:3A"


# ── import mapping ───────────────────────────────────────────────────────


def _lease(ip: str, mac: str, hostname: str = "", *, pool: str = "default",
           active: bool = True) -> Lease:
    return Lease(ip=ip, mac=mac, hostname=hostname, active=active, pool=pool)


def test_import_skips_router_self_and_randomised_macs():
    entries = [
        _lease("192.168.1.1", "58:1D:D8:5A:7C:20", "router"),
        _lease("192.0.2.18", "BC:FC:E7:2C:F8:3A", "NEURON"),
        _lease("192.0.2.11", "82:C4:78:B6:04:CD", "iPhone"),
        _lease("198.51.100.28", "30:C9:22:41:74:B0", "Levoit-Purifier", pool="guest"),
    ]
    devices = router.leases_to_devices(entries, self_ips=("192.0.2.18",))
    assert [device.id for device in devices] == ["levoit-purifier"]
    assert devices[0].provider == "manual"
    assert devices[0].kind == "purifier"
    assert "guest pool" in devices[0].notes


def test_import_can_include_randomised_macs_when_asked():
    entries = [_lease("192.0.2.11", "82:C4:78:B6:04:CD", "iPhone")]
    assert router.leases_to_devices(entries) == []
    devices = router.leases_to_devices(entries, include_randomised=True)
    assert len(devices) == 1


def test_import_respects_only_active():
    entries = [_lease("192.0.2.30", "00:11:22:33:44:01", "old", active=False)]
    assert router.leases_to_devices(entries, only_active=True) == []
    assert len(router.leases_to_devices(entries, only_active=False)) == 1


def test_import_builds_unique_ids_and_guesses_kinds():
    entries = [
        _lease("192.0.2.12", "40:A9:CF:E8:34:D4", "Fire-TV"),
        _lease("192.0.2.40", "00:11:22:33:44:02", "Bedroom lamp"),
        _lease("192.0.2.50", "00:11:22:33:44:03", "Levoit-Purifier"),
    ]
    devices = router.leases_to_devices(entries)
    assert [device.id for device in devices] == ["fire-tv", "bedroom-lamp",
                                                 "levoit-purifier"]
    assert [device.kind for device in devices] == ["media", "light", "purifier"]


def test_guess_kind_recognises_the_house():
    assert router.guess_kind(hostname="Levoit-Purifier") == "purifier"
    assert router.guess_kind(hostname="aspirateur") == "vacuum"
    assert router.guess_kind(hostname="fire-tv") == "media"
    assert router.guess_kind(hostname="CLOUD", device_type="Computer") == "other"
    assert router.guess_kind(hostname="Device-25", vendor="Govee") == "light"


def test_a_random_hex_suffix_does_not_look_like_climate_equipment():
    # "…75ac51…" contains the letters "ac" — a naive substring check calls this climate.
    hostname = "Android_0c397a611e0942508ee74675ac51e33e"
    assert router.guess_kind(hostname=hostname) == "other"


def test_randomised_leases_are_reported_for_the_preview():
    entries = [_lease("192.0.2.11", "82:C4:78:B6:04:CD", "iPhone"),
               _lease("192.0.2.12", "40:A9:CF:E8:34:D4", "Android")]
    assert [lease.ip for lease in router.randomised_leases(entries)] == ["192.0.2.11"]


def test_describe_lease_flags_the_randomised_mac_and_network():
    lease = _lease("192.0.2.11", "82:C4:78:B6:04:CD", "iPhone", pool="guest")
    info = router.describe_lease(lease)
    assert info["randomised"] is True
    assert info["pool"] == "guest"
    assert info["vendor"]


# ── password storage ─────────────────────────────────────────────────────


def test_password_round_trips_without_a_bom():
    target = router.store_password("s3cret-value")
    assert target == paths.livebox_password_path()
    assert target.read_bytes() == b"s3cret-value"
    assert router.read_password() == "s3cret-value"


def test_a_utf8_bom_from_windows_tools_is_stripped():
    target = paths.livebox_password_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("s3cret-value", encoding="utf-8-sig")
    assert target.read_bytes().startswith(b"\xef\xbb\xbf")
    assert router.read_password() == "s3cret-value"


def test_a_missing_password_is_a_configuration_error():
    with pytest.raises(NotConfigured) as excinfo:
        router.read_password()
    assert "router login" in excinfo.value.hint


def test_an_empty_password_file_is_rejected():
    target = paths.livebox_password_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n", encoding="utf-8")
    with pytest.raises(NotConfigured):
        router.read_password()


def test_store_password_refuses_empty_and_multiline_values():
    with pytest.raises(UsageError):
        router.store_password("")
    with pytest.raises(UsageError):
        router.store_password("two\nlines")


def test_store_password_writes_owner_only_on_posix():
    import os

    if os.name == "nt":
        pytest.skip("Windows has no POSIX mode bits; the ACL hardening is best-effort")
    target = router.store_password("secret")
    assert oct(target.stat().st_mode & 0o777) == "0o600"


def test_forget_password_removes_the_file():
    router.store_password("secret")
    assert router.forget_password() is True
    assert router.forget_password() is False
    assert router.password_status()["configured"] is False


def test_password_status_reports_configured_without_reading_it():
    status = router.password_status()
    assert status["configured"] is False
    router.store_password("secret")
    status = router.password_status()
    assert status["configured"] is True
    assert "secret" not in json.dumps(status)


# ── prompting ────────────────────────────────────────────────────────────


def test_gui_password_window_returns_the_value():
    events: list[str] = []

    class Root:
        def withdraw(self):
            events.append("withdraw")

        def destroy(self):
            events.append("destroy")

    module = type("FakeTk", (), {})()
    module.Tk = lambda: Root()
    module.simpledialog = type("Dialogs", (), {
        "askstring": staticmethod(lambda *a, **k: "from-window")})()

    assert router.ask_password_gui(tkinter_factory=lambda: module) == "from-window"
    assert events == ["withdraw", "destroy"]


def test_gui_cancel_returns_none():
    class Root:
        def withdraw(self):
            return None

        def destroy(self):
            return None

    module = type("FakeTk", (), {})()
    module.Tk = lambda: Root()
    module.simpledialog = type("Dialogs", (), {
        "askstring": staticmethod(lambda *a, **k: None)})()
    assert router.ask_password_gui(tkinter_factory=lambda: module) is None


def test_no_display_falls_back_to_the_terminal(monkeypatch):
    def factory():
        raise RuntimeError("no display")

    monkeypatch.setattr(router.getpass, "getpass", lambda prompt="": "from-terminal")
    assert router.prompt_password(tkinter_factory=factory) == ("from-terminal", "terminal")


def test_no_interactive_terminal_is_explained(monkeypatch):
    def factory():
        raise RuntimeError("no display")

    def no_tty(prompt=""):
        raise EOFError

    monkeypatch.setattr(router.getpass, "getpass", no_tty)
    with pytest.raises(NotConfigured) as excinfo:
        router.prompt_password(tkinter_factory=factory)
    assert "write the admin password" in excinfo.value.hint


# ── one-shot operations ──────────────────────────────────────────────────


def test_login_verifies_then_stores_without_returning_the_secret(monkeypatch):
    seen: dict = {}

    class FakeClient:
        router = "http://192.0.2.1/"

        def __init__(self, password, *, url="http://192.0.2.1/"):
            seen["password"] = password
            seen["url"] = url

        def login(self):
            return "ctx"

        def time(self):
            return True

        def close(self):
            seen["closed"] = True

    monkeypatch.setattr(router, "LiveboxClient", FakeClient)
    monkeypatch.setenv("NAVIG_LIVEBOX_PASSWORD", "env-password")
    payload = router.login()
    assert seen["password"] == "env-password"
    assert seen["closed"] is True
    assert payload["source"] == "environment"
    assert "env-password" not in json.dumps(payload)
    assert router.read_password() == "env-password"


def test_read_leases_uses_the_stored_password(monkeypatch):
    router.store_password("stored-secret")
    seen: dict = {}

    class FakeClient:
        def __init__(self, password, *, url="http://192.0.2.1/"):
            seen["password"] = password

        def snapshot(self, pool):
            seen["pool"] = pool
            return _snapshot()

        def close(self):
            seen["closed"] = True

    monkeypatch.setattr(router, "LiveboxClient", FakeClient)
    snapshot = router.read_leases()
    assert seen == {"password": "stored-secret", "pool": "all", "closed": True}
    assert snapshot.router.startswith("http://192.0.2.1")
