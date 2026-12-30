"""The Livebox router — the DHCP truth tool.

The Orange/Sagemcom Livebox exposes its datamodel as JSON over HTTP at ``/ws`` (the
SoftAtHome "sysbus"). One authenticated read gives the complete device list the LAN
scan can miss: every DHCP lease, every connected host, including devices that answer no
probe at all.

The handshake, verified against the maintained clients (``liveboxapi`` and
``LiveboxMonitor``):

1. ``POST /ws`` with ``Authorization: X-Sah-Login`` and
   ``Content-Type: application/x-sah-ws-4-call+json``; body::

       {"service": "sah.Device.Information", "method": "createContext",
        "parameters": {"applicationName": "...", "username": "admin", "password": "..."}}

2. The box answers ``{"data": {"contextID": "..."}}`` (and sets a ``sessid`` cookie).
   Every later call repeats it in ``Authorization: X-Sah <ctx>`` + ``X-Context: <ctx>``.

3. Leases: ``DHCPv4.Server.Pool.default:getLeases`` (nested one level under a rule name);
   connected hosts: ``Devices:get`` with ``{"expression": "physical and !self and !voice"}``.
   Failures arrive as HTTP 200 with an ``errors`` list or a top-level ``error`` code, so
   the body is checked, never just the status code.

Two firmware quirks are handled: some builds require the ``sysbus.`` prefix on the service
name (retried once and remembered), and ``getLeases`` is absent on some models (falls back
to the static-lease list, marked reserved). Read-only: no configuration method is ever
called.

The admin password is owner-held (factory default: the first eight characters of the Wi-Fi
key on the router's sticker). It is read from the navig vault entry
``livebox/admin_password``, else from ``~/.navig/livebox/password`` (owner-only permissions),
and never printed, logged, or returned in a payload.
"""

from __future__ import annotations

import getpass
import ipaddress
import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from navig_home import paths
from navig_home.errors import HomeError, NotConfigured, UsageError
from navig_home.providers.base import vault_secret

try:  # NAVIG core's console codec; this plugin also runs standalone
    from navig.core.proc_text import console_encoding
except ImportError:  # pragma: no cover - standalone without navig core
    def console_encoding() -> str:
        return "utf-8"

DEFAULT_URL = "http://192.168.1.1/"
DEFAULT_USERNAME = "admin"
DEFAULT_APPLICATION = "navig-home"
DEFAULT_POOL = "default"
DEFAULT_TIMEOUT = 8.0
MAX_PASSWORD_BYTES = 256

_SERVICE_HEADERS = {
    "Accept": "*/*",
    "Authorization": "X-Sah-Login",
    "Content-Type": "application/x-sah-ws-4-call+json",
}
_CALL_HEADERS = {
    "Accept": "*/*",
    "Content-Type": "application/x-sah-ws-4-call+json; charset=UTF-8",
}
_DEVICE_EXPRESSIONS = ("physical", "physical and .Active==true",
                       "physical and !self and !voice")
"""Device expressions seen in the wild. ``physical`` is the one verified on this
firmware (27 devices); the other two are fallbacks for builds that reject it."""
_UNKNOWN_SERVICE_WORDS = (
    "unknown service", "unknown method", "not found", "does not exist",
    "no such", "permission denied", "not implemented",
)
_LEASE_PATH_MAC = re.compile(r"Lease\.01:([0-9a-fA-F:]+)$")

_DEFAULT_HINTS = (
    "check the router address (http://192.168.1.1/), that this machine is on the LAN, "
    "and the stored password (`navig home router login`)"
)


class RouterError(HomeError):
    """The Livebox answered, but not with what was asked for."""


class RouterAuthError(RouterError):
    """The Livebox refused the session (password, or a changed admin account)."""


class RouterConnectionError(RouterError):
    """The Livebox could not be reached at all."""


class RouterProtocolError(RouterError):
    """The Livebox answered something that is not the SoftAtHome JSON contract."""


@dataclass(frozen=True)
class Lease:
    """One DHCP lease (or a connected host that holds no lease record)."""

    ip: str
    mac: str = ""
    hostname: str = ""
    active: bool = False
    reserved: bool = False
    remaining_seconds: int = -1
    source: str = "lease"
    pool: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "ip": self.ip,
            "mac": self.mac,
            "hostname": self.hostname,
            "active": self.active,
            "reserved": self.reserved,
            "remaining_seconds": self.remaining_seconds,
            "source": self.source,
            "pool": self.pool,
        }


@dataclass(frozen=True)
class RouterHost:
    """One device the Livebox has seen (connected or not)."""

    mac: str
    name: str = ""
    ipv4: str = ""
    ipv6: tuple[str, ...] = ()
    active: bool = False
    device_type: str = ""
    interface: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "mac": self.mac,
            "name": self.name,
            "ipv4": self.ipv4,
            "ipv6": list(self.ipv6),
            "active": self.active,
            "device_type": self.device_type,
            "interface": self.interface,
        }


@dataclass(frozen=True)
class PoolInfo:
    """One DHCP pool (``default`` = private LAN, ``guest`` = the IoT network)."""

    name: str
    server: str = ""
    subnet: str = ""
    mask: str = ""
    interface: str = ""
    domain: str = ""
    enabled: bool = True
    lease_time: int = 0
    min_address: str = ""
    max_address: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name, "server": self.server, "subnet": self.subnet,
            "mask": self.mask, "interface": self.interface, "domain": self.domain,
            "enabled": self.enabled, "lease_time": self.lease_time,
            "min_address": self.min_address, "max_address": self.max_address,
        }


@dataclass(frozen=True)
class Network:
    """One Wi-Fi network served by the Livebox. The key NEVER leaves this object unsafely:
    it is excluded from :meth:`as_dict`, so ``--json`` and tables cannot leak it."""

    kind: str  # "private" | "guest"
    ssid: str
    bands: tuple[str, ...] = ()
    security: str = ""
    state: str = ""
    interfaces: tuple[str, ...] = ()
    subnet: str = ""
    pool: str = ""
    passphrase: str = field(default="", repr=False)

    @property
    def is_guest(self) -> bool:
        return self.kind == "guest"

    @property
    def has_key(self) -> bool:
        return bool(self.passphrase)

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "ssid": self.ssid,
            "bands": list(self.bands),
            "security": self.security,
            "state": self.state,
            "interfaces": list(self.interfaces),
            "subnet": self.subnet,
            "pool": self.pool,
            "has_key": self.has_key,
        }


@dataclass(frozen=True)
class RouterSnapshot:
    """Everything one read-only session returned."""

    router: str
    leases: tuple[Lease, ...]
    hosts: tuple[RouterHost, ...]
    pools: tuple[str, ...] = ()

    def merged(self) -> list[Lease]:
        """Leases plus active hosts that hold no lease record, one row per address."""
        by_ip = {lease.ip: lease for lease in self.leases if lease.ip}
        for host in self.hosts:
            if not host.ipv4 or host.ipv4 in by_ip:
                if host.ipv4 in by_ip and not by_ip[host.ipv4].hostname:
                    existing = by_ip[host.ipv4]
                    by_ip[host.ipv4] = Lease(
                        ip=existing.ip, mac=existing.mac or host.mac,
                        hostname=host.name, active=existing.active or host.active,
                        reserved=existing.reserved,
                        remaining_seconds=existing.remaining_seconds,
                        source=existing.source, pool=existing.pool)
                continue
            by_ip[host.ipv4] = Lease(
                ip=host.ipv4, mac=host.mac, hostname=host.name, active=host.active,
                reserved=False, remaining_seconds=-1, source="host", pool="")
        return sorted(by_ip.values(), key=_ip_sort_key)

    def as_dict(self) -> dict[str, Any]:
        return {
            "router": self.router,
            "pools": list(self.pools),
            "leases": [lease.as_dict() for lease in self.leases],
            "hosts": [host.as_dict() for host in self.hosts],
            "merged": [lease.as_dict() for lease in self.merged()],
        }


def _ip_sort_key(lease: Lease) -> tuple[int, ...]:
    try:
        return tuple(int(part) for part in lease.ip.split("."))
    except ValueError:
        return (999,)


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"true", "enabled", "on", "up", "yes", "1"}
    return False


def _as_int(value: Any, default: int = -1) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _subnet_of(server: str, mask: str) -> str:
    """``198.51.100.1`` + ``255.255.255.0`` → ``198.51.100.0/24``."""
    if not server:
        return ""
    try:
        if mask:
            return str(ipaddress.ip_network(f"{server}/{mask}", strict=False))
        return str(ipaddress.ip_network(f"{server}/24", strict=False))
    except ValueError:
        return ""


def _band_from_vap_name(name: str) -> str:
    lowered = name.lower()
    if "2g" in lowered:
        return "2.4GHz"
    if "5g" in lowered:
        return "5GHz"
    if "6g" in lowered:
        return "6GHz"
    return ""


def normalize_mac(value: Any) -> str:
    digits = re.sub(r"[^0-9a-fA-F]", "", str(value or "")).upper()
    if len(digits) != 12:
        return ""
    return ":".join(digits[i:i + 2] for i in range(0, 12, 2))


def is_random_mac(mac: str) -> bool:
    """True for a locally-administered address (phones rotate these by design).

    The second hexadecimal digit carries the locally-administered bit. A DHCP reservation
    on such an address breaks the day the phone rotates it, and the stale reservation then
    lingers forever — so these never become import candidates.
    """
    digits = re.sub(r"[^0-9a-fA-F]", "", str(mac or ""))
    if len(digits) != 12:
        return False
    try:
        return bool(int(digits[1], 16) & 0x2)
    except ValueError:  # pragma: no cover - regex already guarantees hex
        return False


def parse_lease(entry: dict[str, Any], *, source: str = "lease",
                pool: str = "") -> Lease | None:
    """Turn one ``getLeases`` entry into a :class:`Lease` (None when it has no address)."""
    ip = str(entry.get("IPAddress") or entry.get("ipaddress") or entry.get("IP")
             or entry.get("Address") or "").strip()
    if not ip:
        return None
    mac = ""
    match = _LEASE_PATH_MAC.search(str(entry.get("LeasePath") or ""))
    if match:
        # The path is authoritative: getStaticLeases repeats a bogus MACAddress.
        mac = normalize_mac(match.group(1))
    if not mac:
        mac = normalize_mac(entry.get("MACAddress") or entry.get("PhysAddress")
                            or entry.get("macaddress") or entry.get("MAC"))
    hostname = str(entry.get("FriendlyName") or entry.get("HostName")
                   or entry.get("hostname") or entry.get("Name") or "").strip()
    return Lease(
        ip=ip,
        mac=mac,
        hostname=hostname,
        active=_as_bool(entry.get("Active", entry.get("active", True))),
        reserved=_as_bool(entry.get("Reserved", entry.get("reserved", False))),
        remaining_seconds=_as_int(entry.get("LeaseTimeRemaining",
                                             entry.get("leasetime"))),
        source=source,
        pool=pool,
    )

def flatten_lease_entries(payload: Any) -> list[dict[str, Any]]:
    """Collect lease-shaped dicts from the box's nested rule structure."""
    found: list[dict[str, Any]] = []

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
            return
        if not isinstance(node, dict):
            return
        keys = {str(key) for key in node}
        if keys & {"IPAddress", "ipaddress", "MACAddress", "LeasePath", "FriendlyName"}:
            found.append(node)
            return
        for value in node.values():
            walk(value)

    walk(payload)
    return found


def parse_host(entry: dict[str, Any]) -> RouterHost | None:
    """Turn one ``Devices.get`` entry into a :class:`RouterHost`."""
    mac = normalize_mac(entry.get("PhysAddress") or entry.get("MACAddress")
                        or entry.get("MAC"))
    if not mac:
        return None
    ipv4 = ""
    addresses = entry.get("IPv4Address")
    if isinstance(addresses, list):
        for item in addresses:
            if isinstance(item, dict) and item.get("Address"):
                ipv4 = str(item["Address"])
                break
            if isinstance(item, str) and item:
                ipv4 = item
                break
    elif isinstance(addresses, str):
        ipv4 = addresses
    if not ipv4:
        ipv4 = str(entry.get("IPAddress") or entry.get("ipaddress") or "")
    ipv6: list[str] = []
    for item in entry.get("IPv6Address") or []:
        address = str(item.get("Address") if isinstance(item, dict) else item or "")
        if address and not address.lower().startswith("fe80"):
            ipv6.append(address)
    return RouterHost(
        mac=mac,
        name=str(entry.get("Name") or entry.get("Alias") or "").strip(),
        ipv4=ipv4,
        ipv6=tuple(ipv6),
        active=_as_bool(entry.get("Active")),
        device_type=str(entry.get("DeviceType") or ""),
        interface=str(entry.get("InterfaceName") or entry.get("Layer2Interface") or ""),
    )


# ── the client ────────────────────────────────────────────────────────────


class LiveboxClient:
    """One authenticated, read-only conversation with a Livebox."""

    def __init__(
        self,
        password: str,
        *,
        url: str = DEFAULT_URL,
        username: str = DEFAULT_USERNAME,
        application_name: str = DEFAULT_APPLICATION,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        if not password:
            raise NotConfigured("the Livebox password is empty",
                                "run `navig home router login` to store it")
        self._password = password
        self._url = url.rstrip("/") + "/"
        self._ws_url = self._url + "ws"
        self._username = username
        self._application_name = application_name
        self._timeout = timeout
        self._context_id: str | None = None
        self._cookies: dict[str, str] = {}
        self._service_prefix = ""
        self._auth_retry_used = False
        self.router = self._url

    # -- low level

    def _post(self, body: dict[str, Any], *, login: bool = False) -> dict[str, Any]:
        headers = dict(_SERVICE_HEADERS if login else _CALL_HEADERS)
        if not login:
            if not self._context_id:  # pragma: no cover - login() guards this
                raise RouterAuthError("no router session", _DEFAULT_HINTS)
            headers["Authorization"] = f"X-Sah {self._context_id}"
            headers["X-Context"] = self._context_id
            if self._cookies:
                headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in self._cookies.items())
        request = urllib.request.Request(
            self._ws_url, data=json.dumps(body).encode("utf-8"), method="POST",
            headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:  # noqa: S310
                raw = response.read()
                for cookie in response.headers.get_all("Set-Cookie") or []:
                    name, _, rest = cookie.partition("=")
                    if name and rest:
                        self._cookies[name.strip()] = rest.split(";", 1)[0].strip()
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise RouterAuthError(
                    "the Livebox refused the session "
                    f"(HTTP {exc.code})",
                    "check the admin password: it is on the router's sticker (first 8 "
                    "characters of the Wi-Fi key), or set through `navig home router login`",
                ) from exc
            raise RouterProtocolError(
                f"the Livebox returned HTTP {exc.code} on {body.get('service')}",
                _DEFAULT_HINTS) from exc
        except (urllib.error.URLError, OSError) as exc:
            raise RouterConnectionError(
                f"could not reach the Livebox at {self._url}: {str(exc)[:160]}",
                "check the router address and that this machine is on its LAN",
            ) from exc
        try:
            payload = json.loads(raw.decode("utf-8", "replace"))
        except ValueError as exc:
            raise RouterProtocolError(
                "the Livebox answered something that is not JSON",
                "another service may be listening on this address") from exc
        if not isinstance(payload, dict):
            raise RouterProtocolError("the Livebox answered with a non-object payload",
                                      _DEFAULT_HINTS)
        return payload

    # -- session

    def login(self) -> str:
        payload = self._post({
            "service": "sah.Device.Information",
            "method": "createContext",
            "parameters": {
                "applicationName": self._application_name,
                "username": self._username,
                "password": self._password,
            },
        }, login=True)
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        context = str(data.get("contextID") or payload.get("contextID") or "")
        if not context:
            raise RouterAuthError(
                "the Livebox did not open a session — the password was refused",
                "use the router's admin password (sticker: first 8 characters of the "
                "Wi-Fi key). `navig home router login` stores it; nothing is printed",
            )
        self._context_id = context
        return context

    @property
    def logged_in(self) -> bool:
        return self._context_id is not None

    def close(self) -> None:
        self._context_id = None
        self._cookies.clear()

    # -- json-rpc calls

    @staticmethod
    def _first_error(payload: dict[str, Any]) -> tuple[int, str, str] | None:
        errors = payload.get("errors")
        if isinstance(errors, list):
            for entry in errors:
                if isinstance(entry, dict) and entry.get("error"):
                    return (_as_int(entry.get("error"), 1),
                            str(entry.get("description") or ""),
                            str(entry.get("info") or ""))
        code = payload.get("error")
        if isinstance(code, int) and code:
            return (code, str(payload.get("description") or ""),
                    str(payload.get("info") or ""))
        return None

    @classmethod
    def _looks_like_unknown_service(cls, error: tuple[int, str, str]) -> bool:
        text = f"{error[1]} {error[2]}".lower()
        return any(word in text for word in _UNKNOWN_SERVICE_WORDS)

    def call(self, service: str, method: str,
             parameters: dict[str, Any] | None = None) -> Any:
        """Call one datamodel method; returns ``data``/``status``, raises on refusals.

        A live Livebox drops a context after a reboot or a long idle and answers
        ``error 13`` / HTTP 401 until it is re-created. The session is re-opened **once**
        per call and the same call retried once — the ``sessid`` cookie is preserved and
        re-sent, which is what the box actually checks. A real refusal (anything else)
        is never retried or masked.
        """
        self._auth_retry_used = False
        try:
            return self._call_once(service, method, parameters)
        except RouterAuthError:
            if self._auth_retry_used:
                raise
            self._auth_retry_used = True
            self._context_id = None
            self._cookies.clear()
            self.login()
            return self._call_once(service, method, parameters)

    def _call_once(self, service: str, method: str,
                   parameters: dict[str, Any] | None = None) -> Any:
        if not self._context_id:
            self.login()
        prefixes = [self._service_prefix] if self._service_prefix else ["", "sysbus."]
        response: dict[str, Any] = {}
        error: tuple[int, str, str] | None = None
        for prefix in prefixes:
            response = self._post({
                "service": f"{prefix}{service}",
                "method": method,
                "parameters": dict(parameters or {}),
            })
            error = self._first_error(response)
            if error and error[0] == 13:
                # 13 = permission denied: in practice an expired/absent session cookie.
                raise RouterAuthError(
                    f"the Livebox dropped the session ({service}:{method})",
                    "re-authenticating once; if this persists run `navig home router login`")
            if error and not self._service_prefix and not prefix \
                    and self._looks_like_unknown_service(error) and len(prefixes) > 1:
                continue  # this firmware may want the sysbus. prefix: try once more
            if not error and prefix:
                self._service_prefix = prefix  # remember what this box accepts
            break
        if error:
            raise RouterError(
                f"the Livebox refused {service}:{method} — "
                f"{error[1] or error[2] or f'error {error[0]}'}",
                "this firmware may not expose that method; try `navig home router "
                "devices` or read the leases with `--pool default`",
            )
        if "result" in response:
            return response["result"]
        data = response.get("data")
        if isinstance(data, (dict, list)) and data not in ({}, []):
            return data
        if "status" in response:
            return response["status"]
        return data if data is not None else []

    # -- datamodel reads

    def time(self) -> Any:
        return self.call("Time", "getTime")

    def devices(self) -> list[RouterHost]:
        """Connected hosts. Tries the verified expression, then the legacy fallback."""
        rows: list[dict[str, Any]] = []
        for expression in _DEVICE_EXPRESSIONS:
            payload = self.call("Devices", "get", {"expression": expression})
            candidate = payload if isinstance(payload, list) else []
            if not candidate and isinstance(payload, dict):
                for key in ("status", "data", "devices"):
                    if isinstance(payload.get(key), list):
                        candidate = payload[key]
                        break
            rows = [row for row in candidate if isinstance(row, dict)]
            if rows:
                break
        return [host for host in (parse_host(row) for row in rows) if host is not None]

    def pools(self) -> list[str]:
        """Enabled DHCP pools. A Livebox 7 serves ``default`` (LAN) and ``guest``."""
        payload = self.call("DHCPv4.Server", "getDHCPServerPool")
        names: list[str] = []
        if isinstance(payload, dict):
            for name, config in payload.items():
                if not isinstance(config, dict):
                    continue
                if config.get("Enable") is False:
                    continue
                names.append(str(name))
        return sorted(names) or [DEFAULT_POOL]

    def pool_details(self) -> list[PoolInfo]:
        """Every pool's server, mask, subnet and interface (enabled or not)."""
        payload = self.call("DHCPv4.Server", "getDHCPServerPool")
        details: list[PoolInfo] = []
        if not isinstance(payload, dict):
            return details
        for name, config in payload.items():
            if not isinstance(config, dict):
                continue
            server = str(config.get("Server") or "")
            mask = str(config.get("SubnetMask") or "")
            details.append(PoolInfo(
                name=str(name),
                server=server,
                subnet=_subnet_of(server, mask),
                mask=mask,
                interface=str(config.get("Interface") or ""),
                domain=str(config.get("DomainName") or ""),
                enabled=config.get("Enable") is not False,
                lease_time=_as_int(config.get("LeaseTime"), 0),
                min_address=str(config.get("MinAddress") or ""),
                max_address=str(config.get("MaxAddress") or ""),
            ))
        return sorted(details, key=lambda pool: (pool.name != DEFAULT_POOL, pool.name))

    def subnets(self) -> list[str]:
        """CIDRs this router serves — the guest/IoT subnet included."""
        subnets: list[str] = []
        for pool in self.pool_details():
            if pool.enabled and pool.subnet and pool.subnet not in subnets:
                subnets.append(pool.subnet)
        return subnets

    def wifi_networks(self) -> list[Network]:
        """SSIDs, bands, security and state for the private and guest networks.

        The passphrase stays inside the returned objects and never appears in
        ``as_dict()``; the wifi helper uses it only to write a profile file that is
        deleted immediately after.
        """
        pools = {pool.name: pool for pool in self.pool_details()}
        networks: list[Network] = []
        for group, kind, pool_name in (("lan", "private", DEFAULT_POOL),
                                       ("guest", "guest", "guest")):
            pool = pools.get(pool_name)
            subnet = pool.subnet if pool else ""
            try:
                networks.extend(self._group_networks(group, kind, pool_name, subnet))
            except RouterError:
                continue
        return sorted(networks, key=lambda item: (item.kind == "guest", item.ssid))

    def _group_networks(self, group: str, kind: str, pool_name: str,
                        subnet: str) -> list[Network]:
        """Read one interface group's wlanvap/wlanradio MIBs and merge by SSID."""
        mibs = self.call(f"NeMo.Intf.{group}", "getMIBs",
                         {"mibs": "base wlanradio wlanvap"})
        if not isinstance(mibs, dict):
            return []
        base = mibs.get("base") or {}
        radios = mibs.get("wlanradio") or {}
        vaps = mibs.get("wlanvap") or {}
        merged: dict[str, dict[str, Any]] = {}
        for vap_key, vap in vaps.items():
            if not isinstance(vap, dict):
                continue
            ssid = str(vap.get("SSID") or "").strip()
            if not ssid:
                continue
            band = ""
            base_entry = base.get(vap_key) if isinstance(base, dict) else None
            if isinstance(base_entry, dict):
                low_level = base_entry.get("LLIntf")
                if isinstance(low_level, dict):
                    for intf_key in low_level:
                        radio = radios.get(intf_key)
                        if isinstance(radio, dict) and radio.get("OperatingFrequencyBand"):
                            band = str(radio["OperatingFrequencyBand"])
                            break
            if not band:
                band = _band_from_vap_name(str(vap_key))
            security = ""
            security_block = vap.get("Security")
            if isinstance(security_block, dict):
                security = str(security_block.get("ModeEnabled") or "")
            passphrase = ""
            if isinstance(security_block, dict):
                for key in ("KeyPassPhrase", "PreSharedKey", "WEPKey"):
                    if security_block.get(key):
                        passphrase = str(security_block[key])
                        break
            entry = merged.setdefault(ssid, {"bands": set(), "interfaces": set(),
                                             "state": set(), "security": set(),
                                             "passphrase": ""})
            if band:
                entry["bands"].add(band)
            entry["interfaces"].add(str(vap_key))
            entry["state"].add(str(vap.get("VAPStatus") or ""))
            if security:
                entry["security"].add(security)
            if passphrase and not entry["passphrase"]:
                entry["passphrase"] = passphrase
        result: list[Network] = []
        for ssid, entry in merged.items():
            states = {state for state in entry["state"] if state}
            up = any(state.lower() == "up" for state in states)
            result.append(Network(
                kind=kind,
                ssid=ssid,
                bands=tuple(sorted(entry["bands"])) or ("2.4GHz",),
                security=", ".join(sorted(entry["security"])),
                state="up" if up else (", ".join(sorted(states)) or "unknown"),
                interfaces=tuple(sorted(entry["interfaces"])),
                subnet=subnet,
                pool=pool_name,
                passphrase=entry["passphrase"],
            ))
        return result

    def summary(self) -> dict[str, Any]:
        """Model, firmware, uptime and WAN link state. Serial and MACs are not returned."""
        info = self.call("DeviceInfo", "get")
        wan = self.call("NMC", "getWANStatus")
        info = info if isinstance(info, dict) else {}
        wan = wan if isinstance(wan, dict) else {}
        fields = {
            "model": info.get("ProductClass") or info.get("ModelName"),
            "firmware": info.get("SoftwareVersion"),
            "uptime_seconds": info.get("UpTime"),
            "wan_state": wan.get("WanState"),
            "link_type": wan.get("LinkType"),
            "link_state": wan.get("LinkState"),
            "protocol": wan.get("Protocol"),
            "connection": wan.get("ConnectionState"),
            "ipv4": wan.get("IPAddress"),
        }
        return {key: value for key, value in fields.items() if value not in (None, "")}

    def leases(self, pool: str = DEFAULT_POOL) -> list[Lease]:
        """Every lease in one pool; falls back to the static list on old firmware."""
        service = f"DHCPv4.Server.Pool.{pool}"
        failures: list[str] = []
        dynamic: list[Lease] = []
        try:
            payload = self.call(service, "getLeases")
            for entry in flatten_lease_entries(payload):
                lease = parse_lease(entry, pool=pool)
                if lease is not None:
                    dynamic.append(lease)
        except RouterError as exc:
            failures.append(str(exc))
        static: dict[str, Lease] = {}
        try:
            payload = self.call(service, "getStaticLeases")
            for entry in payload if isinstance(payload, list) else []:
                if not isinstance(entry, dict):
                    continue
                lease = parse_lease(entry, source="reservation", pool=pool)
                if lease is not None:
                    static[lease.mac or lease.ip] = Lease(
                        ip=lease.ip, mac=lease.mac, hostname=lease.hostname,
                        active=lease.active, reserved=True,
                        remaining_seconds=lease.remaining_seconds,
                        source="reservation", pool=pool)
        except RouterError as exc:
            failures.append(str(exc))
        merged = {lease.ip: lease for lease in dynamic}
        for key, lease in static.items():
            existing = merged.get(lease.ip)
            if existing is not None:
                merged[lease.ip] = Lease(
                    ip=existing.ip, mac=existing.mac or lease.mac,
                    hostname=existing.hostname or lease.hostname,
                    active=existing.active, reserved=True,
                    remaining_seconds=existing.remaining_seconds,
                    source=existing.source, pool=existing.pool)
            else:
                merged[lease.ip] = lease
        if not merged and failures:
            raise RouterError(
                "could not read DHCP leases: " + " | ".join(failures)[:220],
                "the Livebox may use a different pool or firmware; try "
                "`navig home router devices` (connected hosts still list)",
            )
        return sorted(merged.values(), key=_ip_sort_key)

    def snapshot(self, pool: str = "all") -> RouterSnapshot:
        """Read leases from one pool (or every enabled pool) plus the connected hosts."""
        try:
            pools = self.pools()
        except RouterError:
            pools = [DEFAULT_POOL]
        wanted = pools if pool in ("", "all", "*") else [pool]
        leases: list[Lease] = []
        for name in wanted:
            try:
                leases.extend(self.leases(name))
            except RouterError:
                if len(wanted) == 1:
                    raise
        try:
            hosts = self.devices()
        except RouterError:
            hosts = []
        return RouterSnapshot(router=self.router, leases=tuple(leases),
                              hosts=tuple(hosts), pools=tuple(wanted))


# ── password storage ─────────────────────────────────────────────────────


def password_path(path: Path | None = None) -> Path:
    return Path(path) if path is not None else paths.livebox_password_path()


VAULT_LABEL = "livebox/admin_password"


def vault_password() -> str:
    """The admin password kept in the navig vault, or "" — never logged."""
    return vault_secret(VAULT_LABEL)


def resolve_password() -> str:
    """Vault first, then the file written by ``navig home router login``."""
    return vault_password() or read_password()


def read_password(path: Path | None = None) -> str:
    """The stored admin password; a configuration error when absent or empty.

    Reads with ``utf-8-sig``: Windows tools (including PowerShell 5.1's ``Out-File``)
    write a UTF-8 BOM, and a BOM left in the password is a wrong password. The BOM is
    stripped here so the owner can write the file any way their tool does it.
    """
    target = password_path(path)
    try:
        text = target.read_text(encoding="utf-8-sig")
    except FileNotFoundError as exc:
        raise NotConfigured(
            "no Livebox password is stored yet",
            "run `navig home router login` (a password window), or have the owner write "
            f"{target}",
        ) from exc
    except OSError as exc:
        raise NotConfigured(f"could not read {target}: {exc}",
                            "check the file's permissions") from exc
    password = text.lstrip("\ufeff").rstrip("\r\n")
    if not password:
        raise NotConfigured(f"the Livebox password file at {target} is empty",
                            "run `navig home router login` to store it again")
    if len(password) > MAX_PASSWORD_BYTES:
        raise NotConfigured(f"{target} does not look like a router password",
                            "write only the admin password on the first line")
    return password


def _restrict_windows_acl(target: Path) -> bool:
    """Best-effort owner-only ACL on Windows (chmod cannot express 0600 there)."""
    if os.name != "nt":  # pragma: no cover - POSIX uses chmod
        return False
    try:
        user = getpass.getuser()
    except Exception:  # noqa: BLE001 - no user database: skip the hardening
        return False
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result = subprocess.run(  # noqa: S603 - fixed, operator-local command
            ["icacls", str(target), "/inheritance:r", "/grant:r", f"{user}:F"],
            capture_output=True, text=True, timeout=15, creationflags=flags,
            encoding=console_encoding(), errors="replace")
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def store_password(password: str, path: Path | None = None) -> Path:
    """Store the password 0600 under an owner-only 0700 directory. Never echoes it."""
    value = str(password or "")
    if not value.strip():
        raise UsageError("the password is empty — nothing to store")
    if "\n" in value or "\r" in value:
        raise UsageError("the password must not contain a newline")
    target = password_path(path)
    directory = target.parent
    try:
        directory.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(directory, 0o700)
        except OSError:  # pragma: no cover - Windows chmod is advisory
            pass
        temporary = target.with_name(target.name + ".tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(value)
        finally:
            try:
                os.chmod(temporary, 0o600)
            except OSError:  # pragma: no cover - Windows chmod is advisory
                pass
        os.replace(temporary, target)
    except OSError as exc:
        raise RouterError(f"could not store the Livebox password at {target}: {exc}",
                          "check the directory's permissions") from exc
    _restrict_windows_acl(target)
    _restrict_windows_acl(directory)
    return target


def forget_password(path: Path | None = None) -> bool:
    target = password_path(path)
    try:
        target.unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise RouterError(f"could not remove {target}: {exc}") from exc


def password_status(path: Path | None = None) -> dict[str, Any]:
    target = password_path(path)
    return {"configured": target.is_file() and target.stat().st_size > 0,
            "path": str(target)}


# ── prompting ────────────────────────────────────────────────────────────


def ask_password_gui(*, tkinter_factory: Any = None) -> str | None:
    """A modal password dialog; None when there is a display but it was cancelled,
    or when tkinter/display is unavailable (the caller falls back to getpass)."""
    try:
        if tkinter_factory is not None:
            tk = tkinter_factory()
        else:
            import tkinter as tk  # noqa: PLC0415 - only when the GUI is actually used
            from tkinter import simpledialog  # noqa: PLC0415
            tk.simpledialog = simpledialog  # type: ignore[attr-defined]
        root = tk.Tk()
        root.withdraw()
        try:
            value = tk.simpledialog.askstring(
                "NAVIG — Livebox", "Livebox admin password:", show="*", parent=root)
        finally:
            root.destroy()
    except Exception:  # noqa: BLE001 - no display, no tkinter, TclError: all mean "no GUI"
        return None
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def prompt_password(*, use_gui: bool = True, tkinter_factory: Any = None,
                    prompt: str = "Livebox admin password: ") -> tuple[str, str]:
    """Ask for the password: GUI window first (Windows), then the terminal."""
    if use_gui:
        value = ask_password_gui(tkinter_factory=tkinter_factory)
        if value:
            return value, "window"
    try:
        value = getpass.getpass(prompt)
    except (EOFError, OSError) as exc:
        raise NotConfigured(
            "no way to ask for the Livebox password here",
            "run this in an interactive terminal, or write the admin password to "
            f"{paths.livebox_password_path()}",
        ) from exc
    if not value.strip():
        raise UsageError("the password is empty — nothing to store")
    return value.strip(), "terminal"


# ── one-shot operations ──────────────────────────────────────────────────


def login(password: str = "", *, url: str = DEFAULT_URL, use_gui: bool = True,
          tkinter_factory: Any = None, store: bool = True) -> dict[str, Any]:
    """Verify the admin password against the router, then store it owner-only."""
    source = "argument"
    value = str(password or "").strip()
    env_password = os.environ.get("NAVIG_LIVEBOX_PASSWORD", "").strip()
    if not value and env_password:
        value, source = env_password, "environment"
    if not value:
        value, source = prompt_password(use_gui=use_gui, tkinter_factory=tkinter_factory)
    client = LiveboxClient(value, url=url)
    try:
        client.login()
        client.time()  # a refused context is sometimes reported only by the next call
    finally:
        client.close()
    stored_at = ""
    if store:
        stored_at = str(store_password(value))
    return {"ok": True, "router": client.router, "source": source,
            "stored": stored_at}


def read_leases(url: str = DEFAULT_URL, *, pool: str = "all",
                password: str = "") -> RouterSnapshot:
    """Read the router's leases + hosts with the stored password (read-only).

    ``pool`` defaults to ``all``: a Livebox 7 keeps its IoT gear on the **guest** pool
    (192.168.144.x) and the computers on the default LAN (192.168.1.x), and reading only
    the default pool hides exactly the devices this tool exists to find.
    """
    value = password or resolve_password()
    client = LiveboxClient(value, url=url)
    try:
        return client.snapshot(pool)
    finally:
        client.close()


def read_networks(url: str = DEFAULT_URL, *, password: str = "") -> list[Network]:
    """The Livebox's SSIDs, bands, security and subnets. Keys are never returned."""
    value = password or resolve_password()
    client = LiveboxClient(value, url=url)
    try:
        return client.wifi_networks()
    finally:
        client.close()


def read_summary(url: str = DEFAULT_URL, *, password: str = "") -> dict[str, Any]:
    """Router model, firmware and WAN state (read-only)."""
    client = LiveboxClient(password or resolve_password(), url=url)
    try:
        return client.summary()
    finally:
        client.close()


def read_subnets(url: str = DEFAULT_URL, *, password: str = "") -> list[str]:
    """Every CIDR the router serves (private LAN + guest/IoT network)."""
    value = password or resolve_password()
    client = LiveboxClient(value, url=url)
    try:
        return client.subnets()
    finally:
        client.close()


def detect_networks(url: str = DEFAULT_URL) -> dict[str, Any]:
    """Best-effort: router networks + subnets, or ``{"available": False}`` with a reason.

    Used by ``navig home scan --all-subnets`` so the scan learns the guest/IoT subnet
    without a second command. A missing password / unreachable router is not an error here:
    the scan simply covers the local subnets it can see.
    """
    try:
        password = resolve_password()
    except NotConfigured as exc:
        return {"available": False, "reason": str(exc), "hint": exc.hint}
    try:
        client = LiveboxClient(password, url=url)
    except HomeError as exc:
        return {"available": False, "reason": str(exc), "hint": exc.hint}
    try:
        networks = client.wifi_networks()
        subnets = client.subnets()
        return {"available": True, "networks": networks, "subnets": subnets}
    except HomeError as exc:
        return {"available": False, "reason": str(exc), "hint": exc.hint}
    finally:
        client.close()


# ── inventory candidates ─────────────────────────────────────────────────

_MEDIA_WORDS = ("tv", "fire", "chromecast", "appletv", "apple-tv", "roku", "speaker",
                "echo", "sonos", "projector", "cast")
_VACUUM_WORDS = ("lefant", "vacuum", "aspirateur", "roborock", "dreame", "robot")
_LIGHT_WORDS = ("lamp", "light", "govee", "hue", "somneo", "bulb")
_CLIMATE_WORDS = ("ac", "air", "climate", "thermostat", "heat")
_PURIFIER_WORDS = ("purifier", "levoit", "vesync")
_HUMID_WORDS = ("humid", "dreo")


def _mentions(text: str, words: tuple[str, ...]) -> bool:
    """Word-ish match: short signals ('ac', 'tv') need boundaries, brands do not.

    A hostname is often a device name plus a random hex suffix; a bare substring check for
    ``ac`` then classifies ``android_0c397a…75ac51…`` as a climate device. Short tokens are
    matched with letter/digit boundaries, longer ones as substrings.
    """
    for word in words:
        if len(word) <= 3:
            if re.search(rf"(?<![a-z0-9]){re.escape(word)}(?![a-z0-9])", text):
                return True
        elif word in text:
            return True
    return False


def guess_kind(*, hostname: str = "", vendor: str = "", device_type: str = "") -> str:
    text = f"{hostname} {vendor} {device_type}".lower()
    if "lg innotek" in text or hostname.lower().startswith("lg_"):
        if "dish" in text:
            return "dishwasher"
        if "dryer" in text:
            return "dryer"
        if any(word in text for word in ("laundry", "washer", "washcombo", "washtower")):
            return "washer"
    for words, kind in ((_VACUUM_WORDS, "vacuum"), (_MEDIA_WORDS, "media"),
                        (_PURIFIER_WORDS, "purifier"), (_LIGHT_WORDS, "light"),
                        (_HUMID_WORDS, "humidifier"), (_CLIMATE_WORDS, "climate")):
        if _mentions(text, words):
            return kind
    if "nas" in text or "disk" in text:
        return "other"
    return "other"


def leases_to_devices(
    entries: list[Lease],
    *,
    router_ip: str = "192.168.1.1",
    self_ips: tuple[str, ...] | list[str] = (),
    host_map: dict[str, RouterHost] | None = None,
    only_active: bool = False,
    include_randomised: bool = False,
) -> list[Any]:
    """Map lease rows to ``navig home add`` candidates (provider ``manual``).

    The router can see devices but cannot control them, so every candidate is honest
    about that: ``manual`` + a note saying where it came from. Skipped: the router
    itself, this machine's own addresses, rows without an address, and — unless asked —
    randomised MACs (phones rotate those; a reservation on one goes stale forever).
    """
    from navig_home import inventory  # noqa: PLC0415 - avoids an import cycle

    hosts = host_map or {}
    own = set(self_ips or ())
    taken: list[str] = []
    devices: list[Any] = []
    for lease in entries:
        if not lease.ip or lease.ip == router_ip or lease.ip in own:
            continue
        if lease.ip.endswith(".255"):
            continue
        if only_active and not lease.active:
            continue
        if lease.mac and is_random_mac(lease.mac) and not include_randomised:
            continue
        host = hosts.get(lease.mac.upper()) if lease.mac else None
        hostname = lease.hostname or (host.name if host else "")
        vendor = ""
        try:
            from navig_home.discovery import vendor_for  # noqa: PLC0415 - reuse OUI map

            vendor = vendor_for(lease.mac)
        except Exception:  # noqa: BLE001 - the OUI table is a nicety, not required
            vendor = ""
        kind = guess_kind(hostname=hostname, vendor=vendor,
                          device_type=host.device_type if host else "")
        base = inventory.slugify(hostname or f"device-{lease.ip.replace('.', '-')}")
        device_id = inventory.unique_id(base, taken)
        taken.append(device_id)
        name = hostname or (vendor or "DHCP device")
        notes = (f"imported from the Livebox DHCP ({lease.mac or 'no MAC'}); "
                 "no control provider configured")
        if lease.pool:
            notes += f" · {lease.pool} pool"
        if lease.reserved:
            notes += " · static reservation"
        device = inventory.Device(
            id=device_id,
            name=name,
            kind=kind,
            provider="manual",
            address=lease.ip,
            mac=lease.mac,
            capabilities=inventory.infer_capabilities(kind),
            notes=notes,
        )
        devices.append(device)
    return devices


def randomised_leases(entries: list[Lease]) -> list[Lease]:
    """The leases import skips because their MAC is locally administered (randomised)."""
    return [lease for lease in entries if lease.mac and is_random_mac(lease.mac)]


def describe_lease(lease: Lease, host: RouterHost | None = None) -> dict[str, Any]:
    """One table row for the CLI: lease fields plus the vendor guess."""
    from navig_home.discovery import vendor_for  # noqa: PLC0415 - reuse OUI map

    return {
        "ip": lease.ip,
        "mac": lease.mac,
        "host": lease.hostname or (host.name if host else ""),
        "vendor": vendor_for(lease.mac) if lease.mac else "",
        "active": lease.active,
        "reserved": lease.reserved,
        "randomised": bool(lease.mac) and is_random_mac(lease.mac),
        "remaining_seconds": lease.remaining_seconds,
        "source": lease.source,
        "pool": lease.pool,
        "interface": host.interface if host else "",
        "kind": guess_kind(hostname=lease.hostname or (host.name if host else ""),
                           vendor=vendor_for(lease.mac) if lease.mac else "",
                           device_type=host.device_type if host else ""),
    }
