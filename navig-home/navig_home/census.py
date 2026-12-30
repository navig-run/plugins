"""One merged view of the devices on the owner's own LAN.

Joins what the inventory declares, what the router leased, what this machine's ARP
cache holds and (optionally) who answers a ping on the local subnet, keeping each
source's facts apart so every row can be explained. Pure: callers collect the inputs.
"""

from __future__ import annotations

import ipaddress
import json
from pathlib import Path
from typing import Any, Iterable

from navig_home.errors import UsageError

_CURATED_FIELDS = ("identity", "vendor", "os", "mac", "access", "evidence", "notes")


def load_curated(path: Path) -> dict[str, dict[str, Any]]:
    """Hand-kept, evidence-graded records: ``{"subnets": [{"devices": [...],
    "arp_only": [...]}]}`` or a top-level ``devices`` list, each entry with an ``ip``."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise UsageError(f"could not read {path}: {exc}", "pass a JSON file") from exc
    if not isinstance(data, dict):
        raise UsageError(f"{path} is not a JSON object", "expected `subnets` or `devices`")
    blocks = data.get("subnets") or [data]
    out: dict[str, dict[str, Any]] = {}
    for key in ("devices", "arp_only"):  # full records win over ARP-only stubs
        for block in blocks:
            for item in block.get(key) or []:
                if item.get("ip") and item["ip"] not in out:
                    out[item["ip"]] = {k: item[k] for k in _CURATED_FIELDS if item.get(k)}
    return out


def is_noise(ip: str, mac: str = "") -> bool:
    """Broadcast, multicast, public or unparsable addresses are not devices."""
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return True
    if address.version != 4 or not address.is_private or address.is_multicast:
        return True
    if ip.rsplit(".", 1)[-1] in ("0", "255"):
        return True
    norm = mac.upper().replace("-", ":")
    return norm in ("FF:FF:FF:FF:FF:FF", "00:00:00:00:00:00") or norm.startswith(
        ("01:00:5E", "33:33"))


def build(
    *,
    inventory: Iterable[Any] = (),
    curated: dict[str, dict[str, Any]] | None = None,
    leases: Iterable[Any] = (),
    arp: Iterable[Any] = (),
    alive: Iterable[str] | None = None,
    swept: str = "",
) -> list[dict[str, Any]]:
    """Rows sorted by address. ``alive``/``swept`` describe a ping sweep: inside the
    swept subnet a row is ``live`` or ``silent``; outside it the sweep says nothing."""
    facts: dict[str, dict[str, dict[str, Any]]] = {}

    def note(ip: str, source: str, values: dict[str, Any]) -> None:
        if ip:
            facts.setdefault(ip, {})[source] = {
                k: v for k, v in values.items() if v not in (None, "")}

    for device in inventory:
        note(device.address, "inventory", {
            "id": device.id, "name": device.name, "kind": device.kind,
            "mac": device.mac, "notes": device.notes})
    for ip, record in (curated or {}).items():
        note(ip, "curated", record)
    for lease in leases:
        note(lease.ip, "lease", {
            "name": lease.hostname, "mac": lease.mac, "active": lease.active,
            "reserved": lease.reserved, "pool": lease.pool})
    for entry in arp:
        note(entry.ip, "arp", {"mac": entry.mac})
    for ip in alive or ():
        note(ip, "ping", {"answered": True})

    network = ipaddress.ip_network(swept, strict=False) if swept and alive is not None else None

    def first(sources: dict, key: str, order: tuple[str, ...]) -> str:
        for name in order:
            value = sources.get(name, {}).get(key)
            if value:
                return str(value)
        return ""

    rows = []
    for ip, sources in facts.items():
        mac = first(sources, "mac", ("lease", "arp", "inventory", "curated"))
        mac = mac.upper().replace("-", ":")
        if is_noise(ip, mac):
            continue
        state = "active" if sources.get("lease", {}).get("active") else ""
        if network is not None and ipaddress.ip_address(ip) in network:
            state = "live" if "ping" in sources else "silent"
        rows.append({
            "ip": ip,
            "name": (first(sources, "name", ("inventory",))
                     or first(sources, "identity", ("curated",))
                     or first(sources, "name", ("lease",))),
            "mac": mac,
            "kind": first(sources, "kind", ("inventory",)),
            "access": first(sources, "access", ("curated",)),
            "evidence": first(sources, "evidence", ("curated",)),
            "state": state,
            "new": "inventory" not in sources and "curated" not in sources,
            "sources": list(sources),
            "facts": sources,
        })
    return sorted(rows, key=lambda row: ipaddress.ip_address(row["ip"]))
