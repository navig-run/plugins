"""Livebox session resilience, DHCP pools, and SSID/subnet discovery.

Built from the shapes the real router returned (``getDHCPServerPool``,
``NeMo.Intf.lan|guest:getMIBs base wlanradio wlanvap``), with the key-bearing fields
redacted in test fixtures so a failure can never print one.
"""

from __future__ import annotations

import json

import pytest

from navig_home import router
from navig_home.router import LiveboxClient, RouterAuthError, RouterError

# ── HTTP fixture helpers ─────────────────────────────────────────────────


class FakeResponse:
    def __init__(self, body: dict, cookies: list[str] | None = None) -> None:
        self._raw = json.dumps(body).encode("utf-8")
        self.headers = _Headers(cookies or [])

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *_exc: object) -> None:
        return None


class _Headers:
    def __init__(self, cookies: list[str]) -> None:
        self._cookies = cookies

    def get_all(self, name: str) -> list[str] | None:
        return self._cookies if name.lower() == "set-cookie" else None


def drive(monkeypatch, responses):
    """Serve the responses list in order; returns the request log."""
    requests: list = []
    queue = list(responses)

    def fake_urlopen(request, timeout=None, context=None):
        requests.append(request)
        if not queue:
            raise AssertionError("unexpected extra HTTP request")
        return queue.pop(0)

    monkeypatch.setattr(router.urllib.request, "urlopen", fake_urlopen)
    return requests


def _header(request, name: str) -> str:
    return (request.get_header(name) or request.get_header(name.capitalize()) or "")


def _login_response(context: str = "ctx-1", cookie: str = "sessid=one") -> FakeResponse:
    return FakeResponse({"data": {"contextID": context}}, cookies=[cookie])


def _body(request) -> dict:
    return json.loads(request.data.decode("utf-8"))


# ── session resilience ──────────────────────────────────────────────────


def test_permission_denied_re_authenticates_once_and_retries(monkeypatch):
    requests = drive(monkeypatch, [
        _login_response("ctx-1", "sessid=one"),
        FakeResponse({"status": 0, "errors": [
            {"error": 13, "description": "Permission denied", "info": ""}]}),
        _login_response("ctx-2", "sessid=two"),
        FakeResponse({"status": True}),
    ])
    client = LiveboxClient("pw")
    assert client.call("Devices", "get", {"expression": "physical"}) is True
    assert [(_header(req, "Authorization"), _header(req, "Cookie")) for req in requests] == [
        ("X-Sah-Login", ""),
        ("X-Sah ctx-1", "sessid=one"),
        ("X-Sah-Login", ""),
        ("X-Sah ctx-2", "sessid=two"),
    ]


class _Raising:
    def __init__(self, exc):
        self._exc = exc

    def __call__(self, request, timeout=None, context=None):
        raise self._exc


def test_an_http_401_on_a_call_also_re_authenticates(monkeypatch):
    requests = []
    responses = [
        _login_response("ctx-1"),
        _Raising(router.urllib.error.HTTPError("http://x", 401, "Unauthorized", {}, None)),
        _login_response("ctx-2"),
        FakeResponse({"status": True}),
    ]

    def fake_urlopen(request, timeout=None, context=None):
        requests.append(request)
        item = responses.pop(0)
        return item(request, timeout=timeout, context=context) if isinstance(item, _Raising) else item

    monkeypatch.setattr(router.urllib.request, "urlopen", fake_urlopen)
    client = LiveboxClient("pw")
    assert client.call("Time", "getTime") is True
    assert len(requests) == 4
    assert _header(requests[-1], "Authorization") == "X-Sah ctx-2"


def test_re_authentication_happens_at_most_once_per_call(monkeypatch):
    drive(monkeypatch, [
        _login_response("ctx-1"),
        FakeResponse({"errors": [{"error": 13, "description": "denied"}]}),
        _login_response("ctx-2"),
        FakeResponse({"errors": [{"error": 13, "description": "still denied"}]}),
    ])
    client = LiveboxClient("pw")
    with pytest.raises(RouterAuthError) as excinfo:
        client.call("Devices", "get")
    assert "dropped the session" in str(excinfo.value)


def test_a_rotated_session_cookie_is_reused(monkeypatch):
    requests = drive(monkeypatch, [
        _login_response("ctx-1", "sessid=one"),
        FakeResponse({"status": True}, cookies=["sessid=two"]),
        FakeResponse({"status": True}),
    ])
    client = LiveboxClient("pw")
    client.call("Time", "getTime")
    client.call("Time", "getTime")
    assert _header(requests[1], "Cookie") == "sessid=one"
    assert _header(requests[2], "Cookie") == "sessid=two"


def test_the_sysbus_prefix_retry_does_not_trigger_a_re_login(monkeypatch):
    requests = drive(monkeypatch, [
        _login_response("ctx-1"),
        FakeResponse({"errors": [{"error": 7, "description": "unknown service"}]}),
        FakeResponse({"status": "ok"}),
    ])
    client = LiveboxClient("pw")
    assert client.call("Time", "getTime") == "ok"
    assert len(requests) == 3
    assert client._service_prefix == "sysbus."


def test_a_successful_prefixed_call_remembers_the_prefix(monkeypatch):
    requests = drive(monkeypatch, [
        _login_response("ctx-1"),
        FakeResponse({"errors": [{"error": 7, "description": "unknown service"}]}),
        FakeResponse({"status": "ok"}),
        FakeResponse({"status": "ok"}),
    ])
    client = LiveboxClient("pw")
    client.call("Time", "getTime")
    client.call("Time", "getTime")
    assert _body(requests[-1])["service"] == "sysbus.Time"


# ── pools and subnets ───────────────────────────────────────────────────

POOL_PAYLOAD = {
    "default": {"Enable": True, "Server": "192.0.2.1", "SubnetMask": "255.255.255.0",
                "Interface": "bridge", "DomainName": "home", "LeaseTime": 86400,
                "MinAddress": "192.0.2.10", "MaxAddress": "192.0.2.150"},
    "guest": {"Enable": True, "Server": "198.51.100.1",
              "SubnetMask": "255.255.255.0", "Interface": "brguest",
              "DomainName": "guest", "LeaseTime": 600,
              "MinAddress": "198.51.100.2", "MaxAddress": "198.51.100.254"},
    "bridge_ctr": {"Enable": False, "Server": "203.0.113.1",
                   "SubnetMask": "255.255.255.0", "Interface": "br0"},
}


def _client_with(monkeypatch, handler) -> LiveboxClient:
    client = LiveboxClient("pw")
    monkeypatch.setattr(client, "call", handler)
    return client


def test_pool_details_expose_server_subnet_and_interface(monkeypatch):
    client = _client_with(monkeypatch,
                          lambda service, method, params=None: POOL_PAYLOAD)
    pools = {pool.name: pool for pool in client.pool_details()}
    assert pools["default"].subnet == "192.0.2.0/24"
    assert pools["guest"].subnet == "198.51.100.0/24"
    assert pools["guest"].interface == "brguest"
    assert pools["guest"].lease_time == 600
    assert pools["bridge_ctr"].enabled is False


def test_subnets_include_the_guest_network(monkeypatch):
    client = _client_with(monkeypatch,
                          lambda service, method, params=None: POOL_PAYLOAD)
    assert client.subnets() == ["192.0.2.0/24", "198.51.100.0/24"]


def test_read_subnets_uses_the_stored_password(monkeypatch):
    router.store_password("stored-secret")
    seen: dict = {}

    class FakeClient:
        def __init__(self, password, *, url=router.DEFAULT_URL):
            seen["password"] = password

        def subnets(self):
            return ["192.0.2.0/24", "198.51.100.0/24"]

        def close(self):
            return None

    monkeypatch.setattr(router, "LiveboxClient", FakeClient)
    assert router.read_subnets() == ["192.0.2.0/24", "198.51.100.0/24"]
    assert seen["password"] == "stored-secret"


# ── SSIDs / bands ───────────────────────────────────────────────────────

WLAN_MIBS_PRIVATE = {
    "base": {"vap2g0priv0": {"Enable": True, "LLIntf": {"rad2g0": {}}},
             "vap5g0priv0": {"Enable": True, "LLIntf": {"rad5g0": {}}}},
    "wlanradio": {"rad2g0": {"OperatingFrequencyBand": "2.4GHz"},
                  "rad5g0": {"OperatingFrequencyBand": "5GHz"}},
    "wlanvap": {
        "vap2g0priv0": {"SSID": "HomeNet", "VAPStatus": "Up", "Security": {
            "ModeEnabled": "WPA3-Personal", "KeyPassPhrase": "private-key-value"}},
        "vap5g0priv0": {"SSID": "HomeNet", "VAPStatus": "Up", "Security": {
            "ModeEnabled": "WPA3-Personal", "KeyPassPhrase": "private-key-value"}},
    },
}

WLAN_MIBS_GUEST = {
    "base": {"vap2g0guest0": {"Enable": True, "LLIntf": {"rad2g0": {}}},
             "vap5g0guest0": {"Enable": True, "LLIntf": {"rad5g0": {}}}},
    "wlanradio": {"rad2g0": {"OperatingFrequencyBand": "2.4GHz"},
                  "rad5g0": {"OperatingFrequencyBand": "5GHz"}},
    "wlanvap": {
        "vap2g0guest0": {"SSID": "GuestIoT", "VAPStatus": "Up", "Security": {
            "ModeEnabled": "WPA2-Personal", "KeyPassPhrase": "guest-key-value"}},
        "vap5g0guest0": {"SSID": "GuestIoT", "VAPStatus": "Up", "Security": {
            "ModeEnabled": "WPA2-Personal", "KeyPassPhrase": "guest-key-value"}},
    },
}


def _wifi_handler(service, method, params=None):
    if service == "DHCPv4.Server":
        return POOL_PAYLOAD
    if service == "NeMo.Intf.lan":
        return WLAN_MIBS_PRIVATE
    if service == "NeMo.Intf.guest":
        return WLAN_MIBS_GUEST
    raise AssertionError(f"unexpected {service}:{method}")


def test_wifi_networks_merges_bands_and_never_serialises_keys(monkeypatch):
    client = _client_with(monkeypatch, _wifi_handler)
    networks = client.wifi_networks()
    by_ssid = {network.ssid: network for network in networks}
    assert set(by_ssid) == {"HomeNet", "GuestIoT"}
    guest = by_ssid["GuestIoT"]
    assert guest.kind == "guest"
    assert guest.bands == ("2.4GHz", "5GHz")
    assert guest.security == "WPA2-Personal"
    assert guest.state == "up"
    assert guest.subnet == "198.51.100.0/24"
    assert guest.passphrase == "guest-key-value"
    assert "guest-key-value" not in json.dumps(guest.as_dict())
    assert guest.as_dict()["has_key"] is True


def test_wifi_networks_reads_private_and_guest_groups(monkeypatch):
    client = _client_with(monkeypatch, _wifi_handler)
    networks = client.wifi_networks()
    assert [network.kind for network in networks] == ["private", "guest"]
    assert networks[0].subnet == "192.0.2.0/24"


def test_a_guest_group_that_fails_leaves_the_private_networks(monkeypatch):
    def handler(service, method, params=None):
        if service == "DHCPv4.Server":
            return POOL_PAYLOAD
        if service == "NeMo.Intf.lan":
            return WLAN_MIBS_PRIVATE
        raise RouterError("guest MIBs unavailable")

    client = _client_with(monkeypatch, handler)
    networks = client.wifi_networks()
    assert [network.ssid for network in networks] == ["HomeNet"]


def test_read_networks_returns_objects_without_keys_in_serialisation(monkeypatch):
    router.store_password("stored-secret")
    seen: dict = {}

    class FakeClient:
        def __init__(self, password, *, url=router.DEFAULT_URL):
            seen["password"] = password

        def wifi_networks(self):
            return [router.Network(kind="guest", ssid="GuestIoT", subnet="198.51.100.0/24",
                                   passphrase="guest-key-value")]

        def close(self):
            return None

    monkeypatch.setattr(router, "LiveboxClient", FakeClient)
    networks = router.read_networks()
    assert networks[0].passphrase == "guest-key-value"
    assert "guest-key-value" not in json.dumps([net.as_dict() for net in networks])
    assert seen["password"] == "stored-secret"


def test_detect_networks_without_a_password_is_a_soft_failure():
    payload = router.detect_networks()
    assert payload["available"] is False
    assert "router login" in payload["hint"]


def test_detect_networks_collects_subnets_and_ssids(monkeypatch):
    class FakeClient:
        def __init__(self, password, *, url=router.DEFAULT_URL):
            pass

        def wifi_networks(self):
            return [router.Network(kind="guest", ssid="GuestIoT",
                                   subnet="198.51.100.0/24")]

        def subnets(self):
            return ["192.0.2.0/24", "198.51.100.0/24"]

        def close(self):
            return None

    router.store_password("stored-secret")
    monkeypatch.setattr(router, "LiveboxClient", FakeClient)
    payload = router.detect_networks()
    assert payload["available"] is True
    assert payload["subnets"] == ["192.0.2.0/24", "198.51.100.0/24"]
    assert payload["networks"][0].ssid == "GuestIoT"


def test_an_unreachable_router_makes_detect_networks_soft(monkeypatch):
    class FakeClient:
        def __init__(self, password, *, url=router.DEFAULT_URL):
            raise router.RouterConnectionError("no route to host")

    router.store_password("stored-secret")
    monkeypatch.setattr(router, "LiveboxClient", FakeClient)
    payload = router.detect_networks()
    assert payload["available"] is False
    assert "no route" in payload["reason"]


def test_lease_as_dict_carries_the_pool(monkeypatch):
    lease = router.Lease(ip="198.51.100.28", mac="30:C9:22:41:74:B0",
                         hostname="Levoit-Purifier", active=True, pool="guest")
    payload = lease.as_dict()
    assert payload["pool"] == "guest"
    assert payload["hostname"] == "Levoit-Purifier"
