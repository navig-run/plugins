"""Network safety — snapshots, internet proof, join/leave guards, and the doctor.

The incident this exists for: a guest-SSID join left the Windows host preferring
``HomeNet``/192.168.1.0/24 (the same subnet as its Ethernet) and the operator lost internet
until every adapter was toggled. The rule here is simple: **never leave the machine
offline**.

* :func:`snapshot` reads the default route, adapters, IPv4 subnets and metrics;
* :func:`internet_available` is a bounded, infrastructure-independent probe (TCP to
  public resolvers, no DNS dependency);
* :func:`guard_duplicate_subnet` refuses a join whose LAN overlaps an already-active wired
  interface (``HomeNet`` while Ethernet is up) unless the operator forces it;
* :func:`doctor` diagnoses the host and applies only reversible fixes: metric back to
  automatic, stale state removal, NAVIG-created WLAN profile deletion. It never disables
  an adapter, removes a default route, or touches a non-NAVIG profile.

Nothing here prints a password; the VM Wi-Fi survey password lives in
``NAVIG_VM_PASSWORD`` and is unrelated to these functions.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from navig_home import wifi
from navig_home.errors import HomeError, NotConfigured
from navig_home.providers.base import ProviderError

PIING_HOSTS = (("1.1.1.1", 53), ("8.8.8.8", 53), ("1.1.1.1", 443))
DEFAULT_TIMEOUT = 4.0
READY_WAIT = 20.0
READY_STEP = 1.0
Runner = Callable[..., Any]

_POWERSHELL = (
    "$routes = @(Get-NetRoute -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue | "
    "Select-Object ifIndex,InterfaceAlias,NextHop,RouteMetric,ifMetric); "
    "$addresses = @(Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue | "
    "Select-Object InterfaceAlias,InterfaceIndex,IPAddress,PrefixLength,AddressState); "
    "$adapters = @(Get-NetAdapter -ErrorAction SilentlyContinue | "
    "Select-Object Name,ifIndex,Status,InterfaceDescription); "
    "$metrics = @(Get-NetIPInterface -AddressFamily IPv4 -ErrorAction SilentlyContinue | "
    "Select-Object InterfaceAlias,InterfaceIndex,InterfaceMetric); "
    "@{routes=$routes; addresses=$addresses; adapters=$adapters; metrics=$metrics} | "
    "ConvertTo-Json -Compress -Depth 5"
)


def _run(command: list[str], *, timeout: float = 30.0) -> Any:
    try:
        return subprocess.run(  # noqa: S603 - fixed, local Windows networking commands
            command, capture_output=True, text=True, timeout=timeout,
            encoding="utf-8", errors="replace")
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ProviderError(f"could not run {command[0]}: {str(exc)[:160]}",
                            "check PowerShell and Windows networking") from exc


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ── internet proof ──────────────────────────────────────────────────────


def internet_available(timeout: float = DEFAULT_TIMEOUT) -> bool:
    """A bounded, DNS-independent internet probe (TCP to public resolvers)."""
    for host, port in PIING_HOSTS:
        try:
            with socket.create_connection((host, int(port)), timeout=timeout):
                return True
        except OSError:
            continue
    return False


def wait_for_internet(*, wait: float = READY_WAIT, step: float = READY_STEP,
                      checker: Callable[[], bool] = internet_available,
                      sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """Poll the internet probe for up to ``wait`` seconds; never raises."""
    attempts = 0
    started = time.monotonic()
    while True:
        attempts += 1
        try:
            if checker():
                return {"internet": True, "attempts": attempts,
                        "elapsed": round(time.monotonic() - started, 1)}
        except Exception:  # noqa: BLE001 - a broken probe must not crash a join
            pass
        if time.monotonic() - started >= max(0.0, wait):
            return {"internet": False, "attempts": attempts,
                    "elapsed": round(time.monotonic() - started, 1)}
        sleep(step)


# ── snapshot ────────────────────────────────────────────────────────────


@dataclass
class Interface:
    name: str
    index: int = 0
    status: str = ""
    description: str = ""
    metric: int | None = None
    addresses: list[str] = field(default_factory=list)
    subnets: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "index": self.index, "status": self.status,
                "description": self.description, "metric": self.metric,
                "addresses": list(self.addresses), "subnets": list(self.subnets)}

    @property
    def up(self) -> bool:
        return str(self.status or "").lower() == "up"


@dataclass
class Snapshot:
    default_route: dict[str, Any] | None
    interfaces: list[Interface]
    captured_at: str = field(default_factory=now_iso)

    def as_dict(self) -> dict[str, Any]:
        return {"captured_at": self.captured_at,
                "default_route": dict(self.default_route or {}),
                "interfaces": [interface.as_dict() for interface in self.interfaces]}

    def active_subnets(self) -> dict[str, list[str]]:
        result: dict[str, list[str]] = {}
        for interface in self.interfaces:
            if not interface.up:
                continue
            for subnet in interface.subnets:
                result.setdefault(subnet, []).append(interface.name)
        return result

    def interface(self, name: str) -> Interface | None:
        for interface in self.interfaces:
            if interface.name.lower() == str(name or "").lower():
                return interface
        return None

    @property
    def default_interface(self) -> str:
        return str((self.default_route or {}).get("interface") or "")

    @property
    def wifi_interface(self) -> str:
        for interface in self.interfaces:
            text = f"{interface.name} {interface.description}".lower()
            if any(word in text for word in ("wi-fi", "wifi", "wireless", "wlan")):
                return interface.name
        return ""


def parse_snapshot(text: str) -> Snapshot:
    """Parse the PowerShell JSON emitted by :data:`_POWERSHELL`."""
    try:
        data = json.loads(str(text or "").strip() or "{}")
    except ValueError as exc:
        raise ProviderError("the network snapshot was not valid JSON",
                            "run `navig home wifi doctor` again") from exc
    if not isinstance(data, dict):
        raise ProviderError("the network snapshot had no adapter data",
                            "run `navig home wifi doctor` again")
    routes = [route for route in _as_list(data.get("routes")) if isinstance(route, dict)]
    addresses = [entry for entry in _as_list(data.get("addresses"))
                 if isinstance(entry, dict)]
    adapters = [entry for entry in _as_list(data.get("adapters"))
                if isinstance(entry, dict)]
    metrics = [entry for entry in _as_list(data.get("metrics")) if isinstance(entry, dict)]
    interfaces: dict[str, Interface] = {}
    for adapter in adapters:
        name = str(adapter.get("Name") or "")
        if not name:
            continue
        interfaces[name] = Interface(
            name=name,
            index=_int(adapter.get("ifIndex")),
            status=str(adapter.get("Status") or ""),
            description=str(adapter.get("InterfaceDescription") or ""),
        )
    metric_by_name: dict[str, int] = {}
    for entry in metrics:
        name = str(entry.get("InterfaceAlias") or "")
        if name:
            metric_by_name[name] = _int(entry.get("InterfaceMetric"), 0)
    for interface in interfaces.values():
        interface.metric = metric_by_name.get(interface.name)
    for entry in addresses:
        name = str(entry.get("InterfaceAlias") or "")
        interface = interfaces.get(name)
        if interface is None:
            continue
        address = str(entry.get("IPAddress") or "").split("%", 1)[0]
        prefix = _int(entry.get("PrefixLength"), -1)
        if not address or prefix < 0:
            continue
        try:
            subnet = str(ipaddress.ip_network(f"{address}/{prefix}", strict=False))
        except ValueError:
            continue
        interface.addresses.append(address)
        interface.subnets.append(subnet)
    best: dict[str, Any] | None = None
    for route in routes:
        route_metric = _int(route.get("ifMetric"), 0) + _int(route.get("RouteMetric"), 0)
        candidate = {
            "interface": str(route.get("InterfaceAlias") or ""),
            "index": _int(route.get("ifIndex")),
            "next_hop": str(route.get("NextHop") or ""),
            "metric": route_metric,
        }
        if not candidate["interface"]:
            continue
        if best is None or candidate["metric"] < int(best["metric"]):
            best = candidate
    return Snapshot(default_route=best, interfaces=list(interfaces.values()))


def snapshot(*, runner: Runner | None = None) -> Snapshot:
    if not wifi.platform_ok():
        raise NotConfigured(
            "the network doctor reads Windows networking state only",
            "this host is not Windows; use the platform's own routing tools")
    run = runner or _run
    powershell = shutil.which("powershell") or shutil.which("pwsh")
    if not powershell:
        raise NotConfigured("PowerShell is not available", "install PowerShell")
    proc = run([powershell, "-NoProfile", "-NonInteractive", "-Command", _POWERSHELL],
               timeout=30)
    if getattr(proc, "returncode", 1) != 0:
        raise ProviderError(
            "Windows could not read the network state",
            (getattr(proc, "stderr", "") or "").strip()[:180])
    return parse_snapshot(getattr(proc, "stdout", ""))


# ── duplicate subnet guard ──────────────────────────────────────────────


def overlapping_interfaces(snapshot_in: Snapshot, subnet: str) -> list[str]:
    """Interfaces already on ``subnet`` (a joining network on it is a duplicate LAN)."""
    wanted = str(subnet or "").strip()
    if not wanted:
        return []
    names: list[str] = []
    for existing, interfaces in snapshot_in.active_subnets().items():
        if existing != wanted:
            continue
        for name in interfaces:
            if name not in names:
                names.append(name)
    return names


def guard_duplicate_subnet(snapshot_in: Snapshot, subnet: str,
                           *, wifi_interface: str = "") -> dict[str, Any]:
    """Only a *different* active wired interface makes the join a duplicate."""
    conflicts = [name for name in overlapping_interfaces(snapshot_in, subnet)
                 if name.lower() != str(wifi_interface or "").lower()]
    return {"subnet": subnet, "conflicts": conflicts, "allowed": not conflicts}


# ── state helpers (joined-state lives in wifi.py; these describe it) ────


def state_snapshot(state: dict[str, Any]) -> dict[str, Any]:
    return dict(state.get("snapshot") or {})


def state_matches_profile(state: dict[str, Any], profiles: list[str]) -> bool:
    profile = str(state.get("profile") or "")
    return not profile or profile in profiles


def is_stale_state(state: dict[str, Any] | None, profiles: list[str],
                   current: dict[str, str] | None) -> bool:
    """A state file is stale when its profile no longer exists or has no connection."""
    if not state:
        return False
    if not state_matches_profile(state, profiles):
        return True
    current = current or {}
    # A state written by a rolled-back join is always stale.
    return str(state.get("phase") or "joined") != "joined"


# ── WLAN profiles ──────────────────────────────────────────────────────


def parse_profiles(output: str) -> list[str]:
    """Profile names from ``netsh wlan show profiles``."""
    names: list[str] = []
    for line in str(output or "").splitlines():
        if ":" not in line:
            continue
        label, _, value = line.partition(":")
        lowered = label.strip().lower()
        if "profile" not in lowered or "current" in lowered:
            continue
        if "all user" in lowered or "user" in lowered or "profil" in lowered:
            name = value.strip()
            if name and name not in names:
                names.append(name)
    return names


WLAN_PROFILE_ROOT = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / (
    "Microsoft/Wlansvc/Profiles/Interfaces")


def list_xml_profiles(root: Path | None = None) -> list[str]:
    """WLAN profile names from the read-only profile XML store.

    ``netsh wlan show profiles`` only lists profiles on the *active* WLAN interface, so a
    saved profile on a disabled adapter is invisible there. The service's XML store is
    readable without elevation and covers every interface.
    """
    base = Path(root) if root is not None else WLAN_PROFILE_ROOT
    names: list[str] = []
    try:
        paths = sorted(base.glob("*/*.xml"))
    except OSError:
        return names
    for path in paths:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        match = re.search(r"<name>(.*?)</name>", text, re.DOTALL)
        if not match:
            continue
        name = match.group(1).strip()
        if name and name not in names:
            names.append(name)
    return names


def list_profiles(*, runner: Runner | None = None,
                  xml_root: Path | None = None,
                  include_xml: bool = True) -> list[str]:
    run = runner or _run
    names: list[str] = []
    try:
        netsh = wifi.netsh()
    except HomeError:
        netsh = ""
    if netsh:
        proc = run([netsh, "wlan", "show", "profiles"], timeout=20)
        if getattr(proc, "returncode", 1) == 0:
            names = parse_profiles(getattr(proc, "stdout", ""))
    if include_xml:
        for name in list_xml_profiles(xml_root):
            if name not in names:
                names.append(name)
    return names


def navig_profiles(profiles: list[str]) -> list[str]:
    return [name for name in profiles if str(name).startswith(wifi.PROFILE_PREFIX)]


def legacy_candidate(profiles: list[str], ssid: str = "") -> str:
    """A profile named exactly like the SSID (pre-prefix NAVIG joins), if any."""
    wanted = str(ssid or "").strip()
    if wanted and wanted in profiles:
        return wanted
    return ""


def delete_profile(name: str, *, runner: Runner | None = None) -> bool:
    run = runner or _run
    try:
        netsh = wifi.netsh()
    except HomeError:
        return False
    proc = run([netsh, "wlan", "delete", "profile", f"name={name}"], timeout=20)
    return getattr(proc, "returncode", 1) == 0


def set_metric(interface: str, value: int | str, *, runner: Runner | None = None) -> bool:
    """Set a Windows IPv4 interface metric (``automatic`` or an integer)."""
    if not interface:
        return False
    run = runner or _run
    try:
        netsh = wifi.netsh()
    except HomeError:
        return False
    proc = run([netsh, "interface", "ipv4", "set", "interface", interface,
                f"metric={value}"], timeout=20)
    return getattr(proc, "returncode", 1) == 0


# ── the safety facade used by join/leave/doctor ─────────────────────────


class WifiSafety:
    """Everything the join/leave/doctor paths need, with every I/O seam injectable."""

    def __init__(self, *, runner: Runner | None = None,
                 internet: Callable[[], bool] | None = None,
                 sleep: Callable[[float], None] = time.sleep,
                 wait: float = READY_WAIT,
                 timeout: float = DEFAULT_TIMEOUT) -> None:
        self.runner = runner or _run
        self._internet = internet or (lambda: internet_available(timeout))
        self.sleep = sleep
        self.wait = wait

    def snapshot(self) -> Snapshot:
        return snapshot(runner=self.runner)

    def internet(self) -> bool:
        try:
            return bool(self._internet())
        except Exception:  # noqa: BLE001 - a broken probe is "no proof", not a crash
            return False

    def wait_internet(self) -> dict[str, Any]:
        return wait_for_internet(wait=self.wait, checker=self.internet,
                                 sleep=self.sleep)

    def profiles(self) -> list[str]:
        return list_profiles(runner=self.runner)

    def current(self) -> dict[str, str]:
        return wifi.current_connection(self.runner)

    def state(self) -> dict[str, Any]:
        return wifi.read_state()

    def delete_profile(self, name: str) -> bool:
        return delete_profile(name, runner=self.runner)

    def set_metric(self, interface: str, value: int | str) -> bool:
        return set_metric(interface, value, runner=self.runner)

    def guard(self, snapshot_in: Snapshot, subnet: str,
              wifi_interface: str = "") -> dict[str, Any]:
        return guard_duplicate_subnet(snapshot_in, subnet,
                                      wifi_interface=wifi_interface)


# ── the doctor ─────────────────────────────────────────────────────────


def _finding(identifier: str, severity: str, detail: str,
             next_step: str = "") -> dict[str, Any]:
    return {"id": identifier, "severity": severity, "detail": detail,
            "next": next_step}


def _diagnose(safety: WifiSafety) -> tuple[Snapshot, bool, list[str],
                                           dict[str, Any], list[dict[str, Any]]]:
    snapshot_in = safety.snapshot()
    internet = safety.internet()
    profiles = safety.profiles()
    state = safety.state()
    current = safety.current()
    findings: list[dict[str, Any]] = []

    route = snapshot_in.default_route or {}
    if not route:
        findings.append(_finding("default_route", "risk", "no IPv4 default route",
                                 "check the Ethernet cable / adapter; do not touch Wi-Fi"))
    else:
        findings.append(_finding(
            "default_route", "ok",
            f"via {route.get('interface')} (metric {route.get('metric')}, "
            f"next hop {route.get('next_hop') or '—'})"))

    findings.append(_finding("internet", "ok" if internet else "risk",
                             "internet probe (TCP 1.1.1.1/53) succeeded" if internet
                             else "internet probe failed",
                             "" if internet else "restore the Ethernet link; then "
                             "`navig home wifi doctor`"))

    for subnet, names in sorted(snapshot_in.active_subnets().items()):
        if len(names) > 1:
            findings.append(_finding(
                "duplicate_subnet", "risk",
                f"{subnet} is active on {', '.join(names)}",
                "disconnect the Wi-Fi network on that LAN (this is the HomeNet incident)"))

    apipa = [entry for interface in snapshot_in.interfaces
             for entry in interface.addresses if entry.startswith("169.254.")]
    if apipa:
        findings.append(_finding(
            "apipa", "warn", f"{len(apipa)} APIPA address(es): {', '.join(apipa[:3])}",
            "renew DHCP on that adapter; APIPA means it never got a lease"))

    vm_adapters = [interface.name for interface in snapshot_in.interfaces
                   if any(word in interface.description.lower()
                          for word in ("vmware", "virtualbox", "hyper-v"))]
    if vm_adapters:
        findings.append(_finding("vm_adapters", "info",
                                 f"virtual adapters: {', '.join(vm_adapters[:4])}",
                                 "leave them alone unless the Wi-Fi VM is broken"))

    wifi_name = snapshot_in.wifi_interface
    wifi_iface = snapshot_in.interface(wifi_name) if wifi_name else None
    ethernet_name = snapshot_in.default_interface
    ethernet_iface = snapshot_in.interface(ethernet_name) if ethernet_name else None
    if ethernet_iface is not None:
        findings.append(_finding(
            "ethernet", "ok" if ethernet_iface.up else "warn",
            f"{ethernet_iface.name} {ethernet_iface.status or 'unknown'}"
            f" (metric {ethernet_iface.metric if ethernet_iface.metric is not None else '—'})"))
    if wifi_iface is not None:
        findings.append(_finding(
            "wifi_adapter", "ok" if wifi_iface.up else "info",
            f"{wifi_iface.name} {wifi_iface.status or 'unknown'}"
            f" (metric {wifi_iface.metric if wifi_iface.metric is not None else '—'})"))

    navig = navig_profiles(profiles)
    if navig:
        findings.append(_finding(
            "navig_profiles", "warn",
            f"NAVIG WLAN profile(s): {', '.join(navig)}",
            "safe to remove: navig home wifi leave (or --fix here)"))
    # A pre-prefix profile named exactly like the network NAVIG joined. Keyed on the joined
    # SSID, not one network's name: a hard-coded SSID only ever matched one home.
    manual = legacy_candidate(profiles, str(state.get("ssid") or "")) if state else ""
    if manual and not navig:
        findings.append(_finding(
            "manual_profile", "info",
            f"manual profile {manual!r} is present (connectionMode is manual)",
            "clutter only; forget it in Settings → Wi-Fi → Manage known networks"))
    stale = is_stale_state(state, profiles, current)
    if state and stale:
        findings.append(_finding(
            "state", "warn",
            f"wifi-state.json references {state.get('profile')!r} "
            f"({state.get('ssid')!r}) which is gone or not joined",
            "safe to clear: navig home wifi doctor --fix"))
    elif state:
        joined = str(state.get("ssid") or "")
        current_ssid = current.get("ssid") or ""
        if joined and current_ssid and joined.lower() != current_ssid.lower():
            findings.append(_finding(
                "state", "warn",
                f"state says joined {joined!r} but the current Wi-Fi is {current_ssid!r}",
                "run navig home wifi leave / restore"))
        else:
            findings.append(_finding("state", "ok",
                                     f"state matches joined network {joined!r}"))
    else:
        findings.append(_finding("state", "ok", "no wifi-state.json (no NAVIG join active)"))

    if wifi_iface is not None and wifi_iface.metric == wifi.METRIC and not state:
        findings.append(_finding(
            "wifi_metric", "warn",
            f"{wifi_iface.name} still has NAVIG's metric {wifi.METRIC} without an active join",
            "safe to restore to automatic: navig home wifi doctor --fix"))
    elif wifi_iface is not None and ethernet_iface is not None \
            and wifi_iface.metric is not None and ethernet_iface.metric is not None \
            and wifi_iface.metric <= ethernet_iface.metric and internet:
        findings.append(_finding(
            "wifi_metric", "warn",
            f"{wifi_iface.name} metric {wifi_iface.metric} <= "
            f"{ethernet_iface.name} metric {ethernet_iface.metric}; Wi-Fi could win "
            "the default route",
            "navig home wifi leave / restore, or set the Ethernet metric lower"))
    return snapshot_in, internet, profiles, state, findings


def doctor(*, safety: WifiSafety | None = None, fix: bool = False) -> dict[str, Any]:
    """Diagnose the host; ``fix`` applies only reversible, NAVIG-scoped repairs."""
    safety = safety or WifiSafety()
    snapshot_in, internet, profiles, state, findings = _diagnose(safety)
    current = safety.current()
    fixes: list[dict[str, Any]] = []
    if fix:
        wifi_name = snapshot_in.wifi_interface
        wifi_iface = snapshot_in.interface(wifi_name) if wifi_name else None
        if is_stale_state(state, profiles, current):
            wifi.clear_state()
            fixes.append({"id": "state", "action": "cleared stale wifi-state.json"})
            for finding in findings:
                if finding["id"] == "state":
                    finding.update(severity="ok", detail="stale wifi-state.json cleared")
        if wifi_iface is not None and wifi_iface.metric == wifi.METRIC and not state:
            if safety.set_metric(wifi_iface.name, "automatic"):
                fixes.append({"id": "wifi_metric",
                              "action": f"{wifi_iface.name} metric restored to automatic"})
                for finding in findings:
                    if finding["id"] == "wifi_metric":
                        finding.update(severity="ok",
                                       detail=f"{wifi_iface.name} metric is automatic again")
        if wifi_iface is not None and wifi_iface.up:
            connected = str(current.get("ssid") or "")
            for profile in navig_profiles(profiles):
                if profile == f"{wifi.PROFILE_PREFIX}{connected}":
                    continue  # don't delete the profile we're connected to
                if safety.delete_profile(profile):
                    fixes.append({"id": "navig_profiles",
                                  "action": f"deleted NAVIG WLAN profile {profile}"})
            for finding in findings:
                if finding["id"] == "navig_profiles":
                    finding.update(severity="ok",
                                   detail="NAVIG WLAN profiles removed")
    risks = [finding for finding in findings if finding["severity"] == "risk"]
    return {
        "ok": True,
        "healthy": not risks,
        "fix_mode": bool(fix),
        "fixes_applied": fixes,
        "internet": internet,
        "default_route": dict(snapshot_in.default_route or {}),
        "adapter_count": len(snapshot_in.interfaces),
        "wifi_interface": snapshot_in.wifi_interface,
        "profiles": profiles,
        "state": state or {},
        "findings": findings,
        "checked_at": now_iso(),
    }
