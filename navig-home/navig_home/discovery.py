"""Read-only LAN discovery — who is on this network, and what are they likely to be?

Nothing here writes, configures, or authenticates: the scan answers "what exists" and
stops. Techniques, cheapest first:

* the **ARP table** (instant, already populated; gives MAC → vendor),
* an ICMP **ping sweep** of the requested subnet (fills the ARP cache),
* **TCP probes** for the ports smart-home gear uses (Home Assistant 8123, Tuya 6668,
  Android TV/ADB 5555, Govee control 4003, MQTT 1883, NAS 445/2049, PJLink 4352…),
* **SSDP** M-SEARCH on 239.255.255.250:1900 (routers, media renderers, DIAL screens),
* **mDNS** PTR queries on 224.0.0.251:5353 (Chromecast, AirPlay, HomeKit, Matter, Alexa,
  Android TV remote),
* the **Govee LAN** discovery datagram on 239.255.255.250:4001 (replies on 4002),
* a **WiZ** question to each host that answered (UDP 38899),
* with ``deep``: the **Tuya** announcements devices broadcast every few seconds.

On a machine with several networks each multicast question goes out on the interface that
belongs to the scanned subnet, not on the default route.

Every probe is best-effort: a blocked socket, a busy port, or a silent device degrades
to "not seen", never to a crash. The only device NAVIG may control is one the operator
adds to the inventory; a scan result is a suggestion, not a permission.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import select
import socket
import struct
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from navig_home.errors import UsageError
from navig_home.providers import govee as govee_provider

SSDP_ADDRESS = "239.255.255.250"
SSDP_PORT = 1900
MDNS_ADDRESS = "224.0.0.251"
MDNS_PORT = 5353
MAX_SWEEP_HOSTS = 1024
WIZ_PORT = 38899
TUYA_PORTS = (6666, 6667)
DEFAULT_PING_TIMEOUT_MS = 350
DEFAULT_TCP_TIMEOUT = 0.35

#: TCP ports probed on every responsive host. Kept short so a /24 scan stays quick.
BASE_PORTS: tuple[int, ...] = (445, 1883, 4352, 5000, 5555, 6668, 8009, 8123)
#: ``--deep`` adds the slower, more generic services and a longer settle window.
DEEP_PORTS: tuple[int, ...] = BASE_PORTS + (22, 80, 443, 2049, 8080, 9000, 9100, 32400, 62078)

SERVICE_NAMES: dict[int, str] = {
    22: "ssh",
    80: "http",
    443: "https",
    445: "smb",
    1883: "mqtt",
    2049: "nfs",
    4352: "pjlink",
    5000: "http",
    5555: "adb",
    6668: "tuya",
    8009: "cast",
    8080: "http",
    8123: "home-assistant",
    9000: "http",
    9100: "printer",
    32400: "plex",
    62078: "apple-sync",
    4001: "govee-discover",
    4003: "govee-control",
}

#: Port → (kind, provider, human detail). The best single-signal guess we can make.
PORT_SIGNALS: dict[int, tuple[str, str, str]] = {
    8123: ("other", "ha", "Home Assistant"),
    6668: ("switch", "tuya", "Tuya local protocol"),
    5555: ("media", "", "Android TV / Fire TV ADB"),
    445: ("other", "", "NAS (SMB)"),
    2049: ("other", "", "NAS (NFS)"),
    4352: ("media", "", "projector (PJLink)"),
    1883: ("sensor", "", "MQTT broker"),
    8009: ("media", "", "Chromecast / Cast"),
    32400: ("media", "", "Plex"),
    9100: ("other", "", "network printer"),
}

#: mDNS service type → (kind, provider, detail). First match wins.
MDNS_SIGNALS: list[tuple[str, tuple[str, str, str]]] = [
    ("_googlecast", ("media", "", "Chromecast")),
    ("_airplay", ("media", "", "AirPlay")),
    ("_raop", ("media", "", "AirPlay audio")),
    ("_androidtvremote2", ("media", "", "Android TV remote")),
    ("_amzn-wplay", ("media", "", "Amazon device (Fire TV / Echo)")),
    ("_spotify-connect", ("media", "", "Spotify Connect")),
    ("_hue.", ("light", "hue", "Philips Hue bridge")),
    ("_hap", ("other", "", "HomeKit accessory")),
    ("_matter", ("other", "ha", "Matter device (commission via Home Assistant)")),
    ("_matterc", ("other", "ha", "Matter device (commission via Home Assistant)")),
    ("_home-assistant", ("other", "ha", "Home Assistant")),
    ("_esphomelib", ("switch", "", "ESPHome device")),
    ("_tasmota", ("switch", "", "Tasmota device")),
    ("_shelly", ("switch", "", "Shelly device")),
    ("_ipp", ("other", "", "network printer")),
    ("_printer", ("other", "", "network printer")),
    ("_adb-tls-connect", ("media", "", "Android device (ADB)")),
    ("_sonos", ("media", "", "Sonos")),
]

#: A deliberately small built-in OUI table — the vendors a home LAN actually shows up
#: as. ``nmap-mac-prefixes`` (when installed, or via NAVIG_NMAP_MAC_PREFIXES) extends it.
OUI_VENDORS: dict[str, str] = {
    "000C29": "VMware",
    "00090A": "Western Digital",
    "0090A9": "Western Digital",
    "001788": "Philips Lighting (Hue)",
    "001A11": "Google",
    "00248C": "ASUSTek Computer",
    "080027": "Oracle VirtualBox",
    "0C47C9": "Amazon Technologies",
    "10D561": "Tuya Smart",
    "18FE34": "Espressif (ESP8266)",
    "1C1AC0": "Apple",
    "240AC4": "Espressif (ESP32)",
    "24B2DE": "Espressif (ESP32)",
    "2C3AE8": "Espressif (ESP32)",
    "3C6105": "Espressif (ESP32)",
    "3C71BF": "Espressif (ESP32)",
    "40A9CF": "Amazon Technologies",
    "44650D": "Amazon Technologies",
    "48A6B8": "Sonos",
    "581DD8": "Sagemcom Broadband (Orange Livebox)",
    "5CAAFD": "Sonos",
    "5CCF7F": "Espressif (ESP8266)",
    "5CE753": "Govee",
    "645D86": "Intel Corporate",
    "6854FD": "Amazon Technologies",
    "74C246": "Amazon Technologies",
    "7811DC": "Xiaomi Communications",
    "840D8E": "Espressif (ESP32)",
    "844709": "Shenzhen IP3 Century",
    "84F3EB": "Espressif (ESP8266)",
    "8C8D28": "Signify (Philips Hue)",
    "A4CF12": "Espressif (ESP32)",
    "B4E62D": "Espressif (ESP32)",
    "B8165F": "LG Innotek (LG appliance)",
    "B827EB": "Raspberry Pi Foundation",
    "CC50E3": "Espressif (ESP8266)",
    "D8E35E": "LG Innotek (LG appliance)",
    "DCA632": "Raspberry Pi Trading",
    "DC4F22": "Espressif (ESP32)",
    "ECB5FA": "Signify (Philips Hue)",
    "ECFABC": "Espressif (ESP32)",
    "F0B429": "Xiaomi Communications",
    "F4F5D8": "Google",
    "FCFBFB": "Cisco",
}

_OUI_FILE_CANDIDATES = (
    "/usr/share/nmap/nmap-mac-prefixes",
    "/usr/local/share/nmap/nmap-mac-prefixes",
    "/opt/homebrew/share/nmap/nmap-mac-prefixes",
    "C:/Program Files (x86)/Nmap/nmap-mac-prefixes",
    "C:/Program Files/Nmap/nmap-mac-prefixes",
)

_MDNS_QUERIES = (
    "_services._dns-sd._udp.local",
    "_googlecast._tcp.local",
    "_airplay._tcp.local",
    "_raop._tcp.local",
    "_hue._tcp.local",
    "_hap._tcp.local",
    "_matter._tcp.local",
    "_matterc._udp.local",
    "_amzn-wplay._tcp.local",
    "_androidtvremote2._tcp.local",
    "_adb-tls-connect._tcp.local",
    "_esphomelib._tcp.local",
    "_shelly._tcp.local",
    "_home-assistant._tcp.local",
)


class DiscoveryError(UsageError):
    """The scan could not even be attempted (bad subnet, no route)."""


@dataclass
class ArpEntry:
    ip: str
    mac: str = ""
    interface: str = ""
    kind: str = ""


@dataclass
class Service:
    """One observed protocol on one host."""

    name: str
    port: int = 0
    protocol: str = ""  # tcp | ssdp | mdns | govee
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "port": self.port, "via": self.protocol, "detail": self.detail}

    def label(self) -> str:
        if self.port:
            return f"{self.name}:{self.port}"
        return self.name


@dataclass
class Host:
    ip: str
    mac: str = ""
    vendor: str = ""
    hostname: str = ""
    online: bool = False
    services: list[Service] = field(default_factory=list)
    kind: str = "other"
    protocol: str = ""
    evidence: list[str] = field(default_factory=list)
    #: What the device said about itself: dev_id, sku/model, protocol version.
    details: dict[str, str] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ip": self.ip,
            "mac": self.mac,
            "vendor": self.vendor,
            "hostname": self.hostname,
            "online": self.online,
            "kind": self.kind,
            "protocol": self.protocol,
            "services": [s.as_dict() for s in self.services],
            "evidence": list(self.evidence),
            "details": {key: value for key, value in self.details.items() if value},
        }

    def service_names(self) -> list[str]:
        return [s.label() for s in self.services]


# ── MAC/OUI vendor lookup ────────────────────────────────────────────────


def normalize_mac(mac: str) -> str:
    """``58-1d-d8-5a-7c-20`` / ``58:1d:d8:…`` → ``58:1D:D8:5A:7C:20`` (or "" if unusable)."""
    digits = re.sub(r"[^0-9a-fA-F]", "", mac or "").upper()
    if len(digits) != 12:
        return ""
    return ":".join(digits[i:i + 2] for i in range(0, 12, 2))


def oui_key(mac: str) -> str:
    return re.sub(r"[^0-9a-fA-F]", "", mac or "").upper()[:6]


def load_oui(extra_path: str = "") -> dict[str, str]:
    """Built-in table, extended by ``nmap-mac-prefixes`` when one is available."""
    table = dict(OUI_VENDORS)
    candidates: list[Path] = []
    if extra_path:
        candidates.append(Path(extra_path).expanduser())
    env_path = os.environ.get("NAVIG_NMAP_MAC_PREFIXES", "").strip()
    if env_path:
        candidates.append(Path(env_path).expanduser())
    candidates.extend(Path(p) for p in _OUI_FILE_CANDIDATES)
    for candidate in candidates:
        try:
            text = candidate.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split(None, 1)
            if len(parts) != 2:
                continue
            key = re.sub(r"[^0-9A-Fa-f]", "", parts[0]).upper()
            if len(key) == 6 and key not in table:
                table[key] = parts[1].strip()
        break
    return table


def vendor_for(mac: str, table: dict[str, str] | None = None) -> str:
    key = oui_key(mac)
    if not key:
        return ""
    lookup = table if table is not None else OUI_VENDORS
    if key in lookup:
        return lookup[key]
    # A locally administered bit means a randomized/private MAC — say so instead of lying.
    try:
        first = int(key[:2], 16)
    except ValueError:
        return ""
    if first & 0x02:
        return "private (randomized MAC)"
    return ""


# ── ARP table ────────────────────────────────────────────────────────────

_WINDOWS_ARP_RE = re.compile(
    r"^\s*(?P<ip>\d{1,3}(?:\.\d{1,3}){3})\s+(?P<mac>[0-9a-fA-F]{2}(?:-[0-9a-fA-F]{2}){5})\s+"
    r"(?P<kind>dynamic|static)\s*$"
)
_UNIX_ARP_RE = re.compile(
    r"\(?(?P<ip>\d{1,3}(?:\.\d{1,3}){3})\)?\s+.*?\bat\s+"
    r"(?P<mac>[0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5})\b(?P<rest>.*)$"
)
_ARP_INTERFACE_RE = re.compile(r"^Interface:\s*(?P<ip>\d{1,3}(?:\.\d{1,3}){3})")
_MULTICAST_PREFIXES = ("224.", "239.", "255.")


def parse_arp(text: str) -> list[ArpEntry]:
    """Parse Windows ``arp -a``, Linux ``arp -an`` or BSD ``arp -an`` output."""
    entries: list[ArpEntry] = []
    interface = ""
    for raw in (text or "").splitlines():
        line = raw.rstrip()
        if not line.strip():
            continue
        match_interface = _ARP_INTERFACE_RE.match(line.strip())
        if match_interface:
            interface = match_interface.group("ip")
            continue
        match = _WINDOWS_ARP_RE.match(line)
        if match:
            ip, mac = match.group("ip"), match.group("mac")
        else:
            unix_match = _UNIX_ARP_RE.search(line.strip())
            if not unix_match:
                continue
            ip, mac = unix_match.group("ip"), unix_match.group("mac")
            rest = unix_match.group("rest")
            if " on " in rest:
                interface = rest.split(" on ", 1)[1].strip().split()[0]
        if ip.startswith(_MULTICAST_PREFIXES) or ip.endswith(".255"):
            continue
        normalized = normalize_mac(mac)
        if not normalized:
            continue
        entries.append(ArpEntry(ip=ip, mac=normalized, interface=interface))
    return entries


def read_arp() -> list[ArpEntry]:
    """The OS ARP table. A missing ``arp`` binary means "no entries", never a crash."""
    for command in (["arp", "-a"], ["arp", "-an"], ["/usr/sbin/arp", "-an"]):
        result = _run(command, timeout=6.0)
        if result is not None and result.stdout.strip():
            return parse_arp(result.stdout)
    return []


# ── subprocess helper ────────────────────────────────────────────────────


def _run(command: list[str], timeout: float) -> subprocess.CompletedProcess[str] | None:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        return subprocess.run(  # noqa: S603 - fixed, operator-local commands only
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout,
            errors="replace",
            creationflags=flags,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


# ── local addresses and subnets ──────────────────────────────────────────


def primary_local_ip() -> str:
    """The address this machine uses to reach the LAN (no packets are sent)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        return str(sock.getsockname()[0])
    except OSError:
        try:
            return socket.gethostbyname(socket.gethostname())
        except OSError:
            return ""
    finally:
        sock.close()


_LINUX_ADDR_RE = re.compile(r"^\d+:\s+(?P<name>[^\s@]+)\S*\s+inet\s+(?P<cidr>\S+)")
#: Interfaces that are not a home network: containers, VMs, VPNs, loopback.
_VIRTUAL_INTERFACES = ("lo", "docker", "br-", "veth", "virbr", "tailscale", "wg", "tun", "tap",
                       "zt", "lxc", "cni", "flannel", "podman")


def parse_ip_addr(text: str) -> list[tuple[str, str]]:
    """``ip -4 -o addr`` output → ``[(interface, "a.b.c.d/n")]``."""
    rows = []
    for line in (text or "").splitlines():
        match = _LINUX_ADDR_RE.match(line.strip())
        if match and "/" in match.group("cidr"):
            rows.append((match.group("name"), match.group("cidr")))
    return rows


def linux_interfaces() -> list[tuple[str, str]]:
    """Every IPv4 interface address on Linux; empty elsewhere."""
    if not sys.platform.startswith("linux"):
        return []
    for command in (["ip", "-4", "-o", "addr"], ["/usr/sbin/ip", "-4", "-o", "addr"]):
        result = _run(command, timeout=5.0)
        if result is not None and result.returncode == 0:
            return parse_ip_addr(result.stdout)
    return []


def local_ipv4_addresses() -> list[str]:
    found: set[str] = {cidr.split("/")[0] for _name, cidr in linux_interfaces()}
    primary = primary_local_ip()
    if primary:
        found.add(primary)
    try:
        for address in socket.gethostbyname_ex(socket.gethostname())[2]:
            found.add(address)
    except OSError:
        pass
    return sorted(
        ip for ip in found
        if ip and not ip.startswith(("127.", "169.254.", "0."))
    )


def default_subnet() -> str:
    """The /24 around the primary interface, or "" when there is no route."""
    primary = primary_local_ip()
    if not primary:
        return ""
    try:
        return str(ipaddress.ip_network(f"{primary}/24", strict=False))
    except ValueError:
        return ""


def local_subnets() -> list[str]:
    """Every home-sized network this machine has an address on.

    On Linux the interface list is known, so container bridges, VPNs and point-to-point
    links are left out. Elsewhere every address counts as a /24.
    """
    subnets: list[str] = []
    interfaces = linux_interfaces()
    for name, cidr in interfaces:
        if name.startswith(_VIRTUAL_INTERFACES):
            continue
        try:
            network = ipaddress.ip_interface(cidr).network
        except ValueError:
            continue
        if network.is_private and 22 <= network.prefixlen <= 29 and str(network) not in subnets:
            subnets.append(str(network))
    if interfaces:
        return subnets
    for address in local_ipv4_addresses():
        try:
            cidr = str(ipaddress.ip_network(f"{address}/24", strict=False))
        except ValueError:
            continue
        if cidr not in subnets:
            subnets.append(cidr)
    return subnets


def source_for(scope: Iterable[str]) -> str:
    """The local address inside a scanned range, when it is not the default one.

    Multicast leaves by the default route unless told otherwise, so a second network (the
    guest Wi-Fi) has to be named by the address this machine has on it.
    """
    wanted = set(scope)
    primary = primary_local_ip()
    if primary in wanted:
        return ""
    return next((ip for ip in local_ipv4_addresses() if ip in wanted), "")


def _multicast_from(sock: socket.socket, source: str) -> None:
    if source:
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(source))


def parse_subnet(spec: str) -> list[str]:
    """Addresses to probe for ``a.b.c.d/n`` (or a single address).

    A wider-than-/20 scan is refused rather than silently taking minutes: the caller
    asked for a LAN sweep, not a network crawl.
    """
    text = (spec or "").strip()
    if not text:
        text = default_subnet()
    if not text:
        raise DiscoveryError(
            "could not determine this machine's subnet",
            "pass one explicitly: navig home scan --subnet 192.168.1.0/24",
        )
    if "/" not in text:
        try:
            return [str(ipaddress.ip_address(text))]
        except ValueError as exc:
            raise DiscoveryError(f"{spec!r} is not an IP address or CIDR subnet",
                                 "e.g. --subnet 192.168.1.0/24") from exc
    try:
        network = ipaddress.ip_network(text, strict=False)
    except ValueError as exc:
        raise DiscoveryError(f"{spec!r} is not a valid CIDR subnet",
                             "e.g. --subnet 192.168.1.0/24") from exc
    if network.version != 4:
        raise DiscoveryError("only IPv4 LANs are scanned", "e.g. --subnet 192.168.1.0/24")
    if network.prefixlen < 20:
        raise DiscoveryError(
            f"{network} is too large to sweep ({network.num_addresses} addresses)",
            "narrow it to the LAN, e.g. --subnet 192.168.1.0/24",
        )
    hosts = [str(host) for host in network.hosts()]
    if not hosts:  # a /32 or /31
        hosts = [str(network.network_address)]
    if len(hosts) > MAX_SWEEP_HOSTS:
        raise DiscoveryError(
            f"{network} needs {len(hosts)} probes (limit {MAX_SWEEP_HOSTS})",
            "scan the /24 your devices are on instead",
        )
    return hosts


# ── ICMP + TCP probes ────────────────────────────────────────────────────


def ping(ip: str, timeout_ms: int = DEFAULT_PING_TIMEOUT_MS) -> bool:
    """One ICMP echo. Windows and POSIX flags differ; both are handled."""
    if os.name == "nt":
        command = ["ping", "-n", "1", "-w", str(int(timeout_ms)), ip]
    else:
        command = ["ping", "-c", "1", "-W", str(max(1, round(timeout_ms / 1000))), ip]
    result = _run(command, timeout=(timeout_ms / 1000) + 3.0)
    if result is None:
        return False
    return result.returncode == 0


def ping_sweep(hosts: Iterable[str], timeout_ms: int = DEFAULT_PING_TIMEOUT_MS,
               workers: int = 64) -> list[str]:
    """Ping every address concurrently; return the ones that answered."""
    candidates = [ip for ip in hosts if ip]
    if not candidates:
        return []
    workers = max(1, min(workers, len(candidates)))
    alive: list[str] = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(ping, ip, timeout_ms): ip for ip in candidates}
        for future in as_completed(futures):
            try:
                if future.result():
                    alive.append(futures[future])
            except OSError:
                continue
    return alive


def tcp_open(ip: str, port: int, timeout: float = DEFAULT_TCP_TIMEOUT) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        return sock.connect_ex((ip, int(port))) == 0
    except OSError:
        return False
    finally:
        sock.close()


def probe_ports(ip: str, ports: Iterable[int],
                timeout: float = DEFAULT_TCP_TIMEOUT) -> list[int]:
    wanted = [int(port) for port in ports]
    if not wanted:
        return []
    open_ports: list[int] = []
    with ThreadPoolExecutor(max_workers=min(16, len(wanted))) as pool:
        futures = {pool.submit(tcp_open, ip, port, timeout): port for port in wanted}
        for future in as_completed(futures):
            try:
                if future.result():
                    open_ports.append(futures[future])
            except OSError:
                continue
    return sorted(open_ports)


# ── SSDP ─────────────────────────────────────────────────────────────────


def build_ssdp_request(target: str = "ssdp:all", mx: int = 2) -> bytes:
    lines = [
        "M-SEARCH * HTTP/1.1",
        f"HOST: {SSDP_ADDRESS}:{SSDP_PORT}",
        'MAN: "ssdp:discover"',
        f"MX: {mx}",
        f"ST: {target}",
        "",
        "",
    ]
    return "\r\n".join(lines).encode("ascii")


def parse_ssdp_response(data: bytes) -> dict[str, Any]:
    """One datagram → ``{status, headers, st, usn, server, location}``."""
    text = data.decode("utf-8", "replace").strip("\x00\r\n ")
    if not text:
        raise DiscoveryError("empty SSDP datagram", "the device sent no headers")
    head = text.split("\r\n\r\n", 1)[0]
    lines = [line for line in head.splitlines() if line.strip()]
    if not lines or " " not in lines[0]:
        raise DiscoveryError("not an SSDP response", "expected an HTTP/1.1 status line")
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" not in line:
            continue
        name, _, value = line.partition(":")
        headers[name.strip().lower()] = value.strip()
    return {
        "status": lines[0].strip(),
        "headers": headers,
        "st": headers.get("st", ""),
        "usn": headers.get("usn", ""),
        "server": headers.get("server", ""),
        "location": headers.get("location", ""),
    }


def classify_ssdp(response: dict[str, Any]) -> tuple[str, str, str]:
    """SSDP headers → ``(kind, provider, detail)``."""
    haystack = " ".join(str(response.get(key, "")) for key in ("st", "usn", "server", "location"))
    lowered = haystack.lower()
    if "internetgatewaydevice" in lowered or "router" in lowered:
        return "other", "", "router (UPnP)"
    if "mediarenderer" in lowered or "dial-multiscreen" in lowered or "cast" in lowered:
        return "media", "", "media renderer (UPnP/DIAL)"
    if "sagemcom" in lowered or "livebox" in lowered:
        return "other", "", "router / gateway"
    if "printer" in lowered:
        return "other", "", "network printer"
    return "other", "", "UPnP device"


def ssdp_scan(timeout: float = 1.5, target: str = "ssdp:all",
              source: str = "") -> list[dict[str, Any]]:
    """Send one M-SEARCH and collect unicast replies for ``timeout`` seconds."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    found: dict[str, dict[str, Any]] = {}
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.settimeout(0.25)
        try:
            _multicast_from(sock, source)
        except OSError:
            return []
        request = build_ssdp_request(target)
        for _ in range(2):
            try:
                sock.sendto(request, (SSDP_ADDRESS, SSDP_PORT))
            except OSError:
                return []
        deadline = time.monotonic() + max(0.1, timeout)
        while time.monotonic() < deadline:
            try:
                data, address = sock.recvfrom(8192)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                parsed = parse_ssdp_response(data)
            except DiscoveryError:
                continue
            parsed["ip"] = address[0]
            found.setdefault(address[0], parsed)
        return list(found.values())
    finally:
        sock.close()


# ── mDNS ─────────────────────────────────────────────────────────────────


def encode_dns_name(name: str) -> bytes:
    encoded = b""
    for label in (name or "").rstrip(".").split("."):
        if not label:
            continue
        raw = label.encode("ascii", "replace")
        if len(raw) > 63:
            raise DiscoveryError(f"mDNS label too long: {label!r}", "keep it under 64 bytes")
        encoded += bytes([len(raw)]) + raw
    return encoded + b"\x00"


def build_mdns_query(names: Iterable[str]) -> bytes:
    """A single mDNS packet with one PTR question per name (id 0 = one-shot mDNS)."""
    wanted = [name for name in names if name]
    header = struct.pack("!HHHHHH", 0, 0, len(wanted), 0, 0, 0)
    body = b"".join(encode_dns_name(name) + struct.pack("!HH", 12, 1) for name in wanted)
    return header + body


def parse_dns_name(data: bytes, offset: int) -> tuple[str, int]:
    """Decode a (possibly compressed) DNS name → ``(name, offset_after_it)``."""
    labels: list[str] = []
    seen: set[int] = set()
    resume = offset
    jumped = False
    while True:
        if offset >= len(data):
            raise DiscoveryError("truncated DNS name", "the response ended mid-name")
        length = data[offset]
        if length == 0:
            offset += 1
            if not jumped:
                resume = offset
            break
        if length & 0xC0 == 0xC0:
            if offset + 1 >= len(data):
                raise DiscoveryError("truncated DNS pointer", "the response ended mid-pointer")
            pointer = ((length & 0x3F) << 8) | data[offset + 1]
            if not jumped:
                resume = offset + 2
            if pointer in seen or pointer >= len(data):
                raise DiscoveryError("invalid DNS compression pointer", "drop this packet")
            seen.add(pointer)
            offset = pointer
            jumped = True
            continue
        raw = data[offset + 1:offset + 1 + length]
        if len(raw) != length:
            raise DiscoveryError("truncated DNS label", "the response ended mid-label")
        labels.append(raw.decode("ascii", "replace"))
        offset += 1 + length
        if not jumped:
            resume = offset
    return ".".join(labels), resume


def _parse_txt(rdata: bytes) -> list[str]:
    values: list[str] = []
    offset = 0
    while offset < len(rdata):
        length = rdata[offset]
        offset += 1
        if length == 0:
            continue
        chunk = rdata[offset:offset + length]
        offset += length
        if chunk:
            values.append(chunk.decode("utf-8", "replace"))
    return values


def parse_mdns_response(data: bytes) -> list[dict[str, Any]]:
    """Parse an mDNS response into records: A, PTR, SRV, TXT (others skipped)."""
    if len(data) < 12:
        raise DiscoveryError("truncated mDNS header", "drop this packet")
    _ident, _flags, questions, answers, authority, additional = struct.unpack("!HHHHHH", data[:12])
    offset = 12
    for _ in range(questions):
        _name, offset = parse_dns_name(data, offset)
        offset += 4
        if offset > len(data):
            raise DiscoveryError("truncated mDNS question", "drop this packet")
    records: list[dict[str, Any]] = []
    for _ in range(answers + authority + additional):
        try:
            name, offset = parse_dns_name(data, offset)
            record_type, _record_class, _ttl, rdlength = struct.unpack(
                "!HHIH", data[offset:offset + 10])
        except struct.error as exc:
            raise DiscoveryError("truncated mDNS record", "drop this packet") from exc
        offset += 10
        rdata_offset = offset
        rdata_end = offset + rdlength
        if rdata_end > len(data):
            raise DiscoveryError("truncated mDNS rdata", "drop this packet")
        record: dict[str, Any] = {"name": name, "type": record_type}
        try:
            if record_type == 1 and rdlength == 4:
                record["ip"] = socket.inet_ntoa(data[rdata_offset:rdata_end])
            elif record_type == 12:
                target, _ = parse_dns_name(data, rdata_offset)
                record["target"] = target
            elif record_type == 33 and rdlength >= 7:
                priority, weight, port = struct.unpack("!HHH", data[rdata_offset:rdata_offset + 6])
                target, _ = parse_dns_name(data, rdata_offset + 6)
                record.update(priority=priority, weight=weight, port=port, target=target)
            elif record_type == 16:
                record["txt"] = _parse_txt(data[rdata_offset:rdata_end])
            else:
                offset = rdata_end
                continue
        except (DiscoveryError, struct.error):
            offset = rdata_end
            continue
        records.append(record)
        offset = rdata_end
    return records


def mdns_host_map(records: Iterable[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Associate mDNS services with IPs: ``ip → [{service, name, port, txt}]``."""
    records = list(records)
    name_to_ip: dict[str, str] = {}
    for record in records:
        if record.get("type") == 1 and record.get("ip"):
            name_to_ip[record["name"].lower()] = record["ip"]
    services: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        if record.get("type") != 33 or not record.get("target"):
            continue
        target = str(record["target"]).lower()
        ip = name_to_ip.get(target)
        if not ip:
            continue
        instance = str(record["name"])
        service_name = _instance_type(instance)
        txt = [
            item for item in records
            if item.get("type") == 16 and str(item.get("name", "")).lower() == instance.lower()
        ]
        services.setdefault(ip, []).append({
            "service": service_name,
            "instance": _instance_label(instance),
            "port": int(record.get("port") or 0),
            "txt": txt[0].get("txt", []) if txt else [],
        })
    return services


def _instance_type(instance: str) -> str:
    parts = instance.split(".")
    for index, part in enumerate(parts):
        if part.startswith("_") and index + 1 < len(parts):
            return ".".join(parts[index:index + 2]).lower()
    return instance.lower()


def _instance_label(instance: str) -> str:
    for index, part in enumerate(instance.split(".")):
        if part.startswith("_"):
            return ".".join(instance.split(".")[:index]) or instance
    return instance


def classify_mdns(services: Iterable[dict[str, Any]]) -> tuple[str, str, str]:
    """mDNS services → ``(kind, provider, detail)`` using the first matching signature."""
    for service in services:
        haystack = str(service.get("service", "")).lower()
        for prefix, signal in MDNS_SIGNALS:
            if prefix in haystack:
                return signal
    return "", "", ""


def mdns_scan(timeout: float = 1.5, queries: Iterable[str] = _MDNS_QUERIES,
              source: str = "") -> list[dict[str, Any]]:
    """Ask mDNS for the service types home devices advertise; return parsed records.

    The question is sent from port 5353: devices answer any other port directly, on a
    socket nobody reads (and that a firewall would close).
    """
    receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    records: list[dict[str, Any]] = []
    try:
        receiver.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            receiver.bind(("", MDNS_PORT))
        except OSError:
            return []  # another mDNS responder owns 5353 — degrade, don't fail
        try:
            local = source or primary_local_ip()
            membership = struct.pack("4s4s",
                                     socket.inet_aton(MDNS_ADDRESS),
                                     socket.inet_aton(local or "0.0.0.0"))
            receiver.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, membership)
            _multicast_from(receiver, local)
        except OSError:
            pass  # binding 5353 is often enough; never abort the scan for a multicast opt
        receiver.settimeout(0.25)
        packet = build_mdns_query(queries)
        try:
            receiver.sendto(packet, (MDNS_ADDRESS, MDNS_PORT))
        except OSError:
            return []
        deadline = time.monotonic() + max(0.1, timeout)
        while time.monotonic() < deadline:
            try:
                data, _address = receiver.recvfrom(9000)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                records.extend(parse_mdns_response(data))
            except DiscoveryError:
                continue
        return records
    finally:
        receiver.close()


# ── Govee LAN datagram ───────────────────────────────────────────────────


def govee_probe(timeout: float = 1.0, source: str = "") -> list[dict[str, Any]]:
    """The Govee LAN discovery exchange (multicast 4001, replies on 4002).

    Devices only answer when *LAN Control* is enabled per device in the Govee Home app —
    an empty result is expected on a LAN without it, and is reported as such.
    """
    return govee_provider.lan_scan(timeout=timeout, source=source)


# ── WiZ lamps ────────────────────────────────────────────────────────────


def parse_wiz(data: bytes) -> dict[str, str] | None:
    """A WiZ ``getSystemConfig`` answer → ``{mac, model}``; None for anything else."""
    try:
        result = json.loads(data.decode("utf-8", "replace")).get("result")
    except (ValueError, AttributeError):
        return None
    if not isinstance(result, dict) or not result.get("mac"):
        return None
    return {"mac": normalize_mac(str(result["mac"])), "model": str(result.get("moduleName") or "")}


def wiz_probe(hosts: Iterable[str], timeout: float = 1.0) -> dict[str, dict[str, str]]:
    """Ask each host the read-only WiZ question; ``{ip: {mac, model}}`` for the lamps."""
    question = json.dumps({"method": "getSystemConfig", "params": {}}).encode()
    found: dict[str, dict[str, str]] = {}
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.settimeout(0.25)
        for ip in hosts:
            try:
                sock.sendto(question, (ip, WIZ_PORT))
            except OSError:
                continue
        deadline = time.monotonic() + max(0.1, timeout)
        while time.monotonic() < deadline:
            try:
                data, address = sock.recvfrom(4096)
            except OSError:  # a timeout, or a closed port on some other host
                continue
            lamp = parse_wiz(data)
            if lamp:
                found[address[0]] = lamp
    finally:
        sock.close()
    return found


# ── Tuya announcements ───────────────────────────────────────────────────


def parse_tuya(data: bytes) -> dict[str, str]:
    """A Tuya announcement → ``{dev_id, version}``; empty values when it cannot be read.

    Old firmware announces in the clear. Newer firmware needs ``tinytuya`` to read it; the
    sender is a Tuya device either way.
    """
    try:
        import tinytuya  # noqa: PLC0415 - optional extra

        text = str(tinytuya.decrypt_udp(data))
    except Exception:  # noqa: BLE001 - not installed, or its own error types
        text = data[20:-8].decode("utf-8", "replace")
    try:
        payload = json.loads(text[text.index("{"):text.rindex("}") + 1])
    except ValueError:
        payload = {}
    return {"dev_id": str(payload.get("gwId") or ""), "version": str(payload.get("version") or "")}


def tuya_listen(timeout: float = 7.0) -> dict[str, dict[str, str]]:
    """Listen for the announcements Tuya devices broadcast; ``{ip: {dev_id, version}}``."""
    found: dict[str, dict[str, str]] = {}
    sockets: list[socket.socket] = []
    try:
        for port in TUYA_PORTS:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sockets.append(sock)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind(("", port))
            except OSError:
                sockets.remove(sock)
                sock.close()
        deadline = time.monotonic() + max(0.1, timeout)
        while sockets and time.monotonic() < deadline:
            ready, _, _ = select.select(sockets, [], [], 0.25)
            for sock in ready:
                try:
                    data, address = sock.recvfrom(4096)
                except OSError:
                    continue
                parsed = parse_tuya(data)
                if parsed["dev_id"] or address[0] not in found:
                    found[address[0]] = parsed
    finally:
        for sock in sockets:
            sock.close()
    return found


# ── classification + scan orchestration ──────────────────────────────────


def _host_for(hosts: dict[str, Host], ip: str) -> Host:
    host = hosts.get(ip)
    if host is None:
        host = Host(ip=ip)
        hosts[ip] = host
    return host


def add_service(host: Host, service: Service) -> None:
    for existing in host.services:
        if existing.name == service.name and existing.protocol == service.protocol:
            return
    host.services.append(service)


def lg_appliance_kind(hostname: str) -> str:
    """The LG appliance kind a hostname names, or "" when it does not say."""
    text = str(hostname or "").lower()
    if not text:
        return ""
    if "dish" in text:
        return "dishwasher"
    if "dryer" in text:
        return "dryer"
    if any(word in text for word in ("laundry", "washer", "washcombo", "washtower")):
        return "washer"
    return ""


def classify_host(host: Host) -> Host:
    """Pick the most specific kind/provider guess from every piece of evidence."""
    for service in host.services:
        if service.protocol in ("govee", "wiz"):
            host.kind, host.protocol = "light", service.protocol
            return host
        if service.protocol == "tuya":
            host.kind, host.protocol = "other", "tuya"  # any product can carry a Tuya module
            return host
    lg_kind = lg_appliance_kind(host.hostname)
    if "lg innotek" in str(host.vendor or "").lower() or lg_kind:
        if lg_kind:
            host.kind, host.protocol = lg_kind, "lg"
            detail = f"LG {lg_kind} — ThinQ cloud only (no LAN control)"
        else:
            detail = ("LG appliance — ThinQ cloud only; the hostname identifies the "
                      "washer/dryer/dishwasher")
        if detail not in host.evidence:
            host.evidence.append(detail)
        return host
    dynamic = [s for s in host.services if s.protocol in ("mdns", "ssdp")]
    for service in dynamic:
        kind, provider, detail = (
            classify_mdns([{"service": service.name}]) if service.protocol == "mdns"
            else classify_ssdp({"st": service.name, "server": service.detail})
        )
        if not kind:
            continue
        host.kind = kind
        host.protocol = provider
        if detail and detail not in host.evidence:
            host.evidence.append(detail)
        return host
    for service in host.services:
        signal = PORT_SIGNALS.get(service.port)
        if signal:
            host.kind, host.protocol, detail = signal
            if detail not in host.evidence:
                host.evidence.append(detail)
            return host
    return host


def summarize(hosts: list[Host]) -> dict[str, Any]:
    kinds: dict[str, int] = {}
    protocols: dict[str, int] = {}
    for host in hosts:
        kinds[host.kind] = kinds.get(host.kind, 0) + 1
        if host.protocol:
            protocols[host.protocol] = protocols.get(host.protocol, 0) + 1
    return {
        "hosts": len(hosts),
        "iot_candidates": sum(1 for host in hosts if host.protocol),
        "kinds": dict(sorted(kinds.items())),
        "protocols": dict(sorted(protocols.items())),
    }


def _reverse_dns(ip: str) -> str:
    try:
        return socket.gethostbyaddr(ip)[0]
    except OSError:
        return ""


def _merge_ssdp(hosts: dict[str, Host], replies: Iterable[dict[str, Any]],
                scope: set[str]) -> None:
    for reply in replies:
        ip = str(reply.get("ip") or "")
        if not ip or ip not in scope:
            continue
        host = _host_for(hosts, ip)
        host.online = True
        kind, _provider, detail = classify_ssdp(reply)
        add_service(host, Service(name="ssdp", protocol="ssdp", detail=str(reply.get("st", ""))))
        label = str(reply.get("server") or detail or "UPnP").strip()
        if label and label not in host.evidence:
            host.evidence.append(f"SSDP: {label[:80]}")
        if kind and host.kind == "other":
            host.kind = kind


def _merge_mdns(hosts: dict[str, Host], records: Iterable[dict[str, Any]],
                scope: set[str]) -> None:
    services_by_ip = mdns_host_map(records)
    for ip, services in services_by_ip.items():
        if ip not in scope:
            continue
        host = _host_for(hosts, ip)
        host.online = True
        for service in services:
            add_service(host, Service(
                name=str(service.get("service") or "mdns"),
                port=int(service.get("port") or 0),
                protocol="mdns",
                detail=str(service.get("instance") or ""),
            ))
            label = str(service.get("instance") or "").strip()
            if label and f"mDNS: {label}" not in host.evidence:
                host.evidence.append(f"mDNS: {label[:60]}")


def scan(
    subnet: str = "",
    *,
    deep: bool = False,
    ping_timeout_ms: int = DEFAULT_PING_TIMEOUT_MS,
    tcp_timeout: float = DEFAULT_TCP_TIMEOUT,
    ssdp_timeout: float = 1.5,
    mdns_timeout: float = 1.5,
    govee_timeout: float = 1.0,
    sweep: bool = True,
    tuya: dict[str, dict[str, str]] | None = None,
) -> list[Host]:
    """Scan one subnet, read-only. Returns one :class:`Host` per address that answered.

    Any individual probe may fail (blocked port, no multicast route, no ``ping``): the
    scan records what it could see and returns. It never raises for a silent network —
    only for a subnet it cannot parse.
    """
    addresses = parse_subnet(subnet)
    scope = set(addresses)
    hosts: dict[str, Host] = {}
    arp_entries = read_arp()
    arp_by_ip = {entry.ip: entry for entry in arp_entries}

    own = set(local_ipv4_addresses())
    for ip in own:
        if ip in scope:
            host = _host_for(hosts, ip)
            host.online = True
            host.evidence.append("this machine")
    for entry in arp_entries:
        if entry.ip not in scope:
            continue
        host = _host_for(hosts, entry.ip)
        host.mac = entry.mac
        host.online = True

    if sweep and addresses:
        try:
            alive = ping_sweep(addresses, timeout_ms=ping_timeout_ms)
        except OSError:
            alive = []
        for ip in alive:
            host = _host_for(hosts, ip)
            host.online = True
        for entry in read_arp():
            if entry.ip in scope and entry.ip not in arp_by_ip:
                host = _host_for(hosts, entry.ip)
                host.mac = entry.mac
                host.online = True

    # Only probe hosts we have a reason to believe exist.
    for ip, host in hosts.items():
        if not host.online:
            continue
        try:
            ports = probe_ports(ip, DEEP_PORTS if deep else BASE_PORTS, timeout=tcp_timeout)
        except OSError:
            ports = []
        for port in ports:
            add_service(host, Service(
                name=SERVICE_NAMES.get(port, "tcp"),
                port=port,
                protocol="tcp",
                detail=PORT_SIGNALS.get(port, ("", "", ""))[2],
            ))
        if deep:
            hostname = _reverse_dns(ip)
            if hostname:
                host.hostname = hostname

    source = source_for(scope)
    try:
        ssdp_replies = ssdp_scan(timeout=2.5 if deep else ssdp_timeout, source=source)
    except OSError:
        ssdp_replies = []
    _merge_ssdp(hosts, ssdp_replies, scope)
    try:
        mdns_records = mdns_scan(timeout=2.5 if deep else mdns_timeout, source=source)
    except OSError:
        mdns_records = []
    _merge_mdns(hosts, mdns_records, scope)
    try:
        govee_replies = govee_probe(timeout=1.5 if deep else govee_timeout, source=source)
    except OSError:
        govee_replies = []
    for reply in govee_replies:
        ip = str(reply.get("ip") or "")
        if not ip or ip not in scope:
            continue
        host = _host_for(hosts, ip)
        host.online = True
        label = str(reply.get("name") or reply.get("sku") or "Govee")
        add_service(host, Service(name="govee", protocol="govee", detail=label))
        if f"Govee LAN: {label}" not in host.evidence:
            host.evidence.append(f"Govee LAN: {label}")
        host.details.update(sku=str(reply.get("sku") or ""), dev_id=str(reply.get("device") or ""))
    for ip, lamp in wiz_probe([ip for ip, host in hosts.items() if host.online]).items():
        if ip in hosts:
            hosts[ip].mac = hosts[ip].mac or lamp["mac"]
            hosts[ip].details["model"] = lamp["model"]
            add_service(hosts[ip], Service(name="wiz", port=WIZ_PORT, protocol="wiz",
                                           detail=lamp["model"]))
    if tuya is None:
        tuya = tuya_listen() if deep else {}
    for ip, heard in tuya.items():
        if ip in scope:
            host = _host_for(hosts, ip)
            host.online = True
            host.details.update(heard)
            add_service(host, Service(name="tuya", protocol="tuya", detail=heard["version"]))

    table = load_oui()
    for host in hosts.values():
        if not host.vendor:
            host.vendor = vendor_for(host.mac, table)
        classify_host(host)

    def sort_key(host: Host) -> tuple[int, int]:
        try:
            address = ipaddress.ip_address(host.ip)
        except ValueError:
            return (1, 0)
        return (0, int(address))

    return sorted(hosts.values(), key=sort_key)


def scan_dicts(**kwargs: Any) -> list[dict[str, Any]]:
    """``scan()`` as JSON-ready dicts, plus the summary the CLI prints."""
    hosts = scan(**kwargs)
    return [host.as_dict() for host in hosts]


def scan_many(subnets: Iterable[str], **kwargs: Any) -> list[Host]:
    """Scan several subnets (private LAN + the router's guest/IoT LAN) and merge them."""
    by_ip: dict[str, Host] = {}
    if kwargs.get("deep"):  # announcements reach every interface: listen once for all
        kwargs.setdefault("tuya", tuya_listen())
    for subnet in subnets:
        if not str(subnet or "").strip():
            continue
        for host in scan(subnet, **kwargs):
            by_ip[host.ip] = host

    def sort_key(host: Host) -> tuple[int, int]:
        try:
            address = ipaddress.ip_address(host.ip)
        except ValueError:
            return (1, 0)
        return (0, int(address))

    return sorted(by_ip.values(), key=sort_key)
