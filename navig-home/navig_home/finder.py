"""The finder: look at every network this machine is on, and keep the house up to date.

One pass scans the local networks, recognises home devices, and then

* adds a device by itself when it needs no secret to be controlled,
* lists any other with the one thing it still needs from you,
* follows a device you already have when the router gives it a new address,
* tells you once about what is new.

``run()`` is one pass (``navig home find``). ``tick()`` is what the daemon calls every
minute; it does nothing until ``home.finder.enabled`` is on, because a machine should not
sweep a network unasked. The memory of what was seen is ``~/.navig/home/found.json``: a
device you removed from the inventory is remembered there and never added back.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from dataclasses import asdict, dataclass
from typing import Callable, Iterable

from navig_home import discovery, inventory, paths, router
from navig_home.errors import HomeError, InventoryError, NotConfigured
from navig_home.providers import lefant
from navig_home.providers.base import config_value

_log = logging.getLogger(__name__)

NOTIFY_TYPE = "home_device"
DEFAULT_MINUTES = 15
ASK_AGAIN = 86400  # seconds between two looks in an account for the same device
FORGET_AFTER = 30 * 86400  # seconds; phones change their address and never come back
SMART_LIFE = "link your Smart Life account"

READY = "ready"  # in the inventory
NEEDS_YOU = "needs_you"  # recognised; one thing is missing
NO_CONNECTOR = "no_connector"  # recognised; NAVIG cannot control it yet
UNKNOWN = "unknown"  # on the network, not recognised


@dataclass
class Found:
    """One device the finder knows about."""

    key: str
    ip: str
    label: str = ""  # what it is, in plain words: "LG washer"
    mac: str = ""
    name: str = ""
    vendor: str = ""
    kind: str = "other"
    provider: str = ""
    dev_id: str = ""
    model: str = ""
    version: str = ""
    state: str = UNKNOWN
    needs: str = ""
    device_id: str = ""  # its id in the inventory
    first_seen: float = 0.0
    last_seen: float = 0.0
    told: bool = False
    tried: float = 0.0  # when its brand's account was last asked about it

    def title(self) -> str:
        return self.name or self.label or self.ip


# ── recognising a device ─────────────────────────────────────────────────

#: Words in the name or maker → (label, kind, provider, what it still needs).
#: No provider means there is no connector. First match wins.
_BRANDS: tuple[tuple[tuple[str, ...], tuple[str, str, str, str]], ...] = (
    (("levoit", "vesync", "etekcity"),
     ("Levoit purifier", "purifier", "vesync", "sign in to VeSync")),
    (("dreo",), ("Dreo device", "humidifier", "dreo", "sign in to Dreo")),
    (("govee",), ("Govee light", "light", "govee",
                  "switch on LAN Control for it in the Govee Home app")),
    (("somneo",), ("Philips Somneo", "light", "somneo", "add it by its address")),
    (("broadlink",), ("Broadlink remote", "other", "broadlink", "add it with its device type")),
    (("xiaomi", "roborock", "dreame"),
     ("Xiaomi device", "other", "miio", "add it with its device token")),
    (("philips hue", "signify", "philips lighting"), ("Philips Hue", "light", "", "")),
    (("wiz",), ("WiZ lamp", "light", "", "")),
    (("sonos",), ("Sonos speaker", "media", "", "")),
    (("shelly",), ("Shelly switch", "switch", "", "")),
    (("tasmota",), ("Tasmota switch", "switch", "", "")),
    (("esphome",), ("ESPHome device", "switch", "", "")),
)


def _has(text: str, word: str) -> bool:
    """``word`` at the start of a word; a very short one must be the whole word
    (``wiz`` is a lamp, ``Wiznet`` makes network chips)."""
    end = "(?![a-z0-9])" if len(word) <= 3 else ""
    return re.search(rf"(?<![a-z0-9]){re.escape(word)}{end}", text) is not None


def recognise(host: discovery.Host) -> tuple[str, str, str, str] | None:
    """``(label, kind, provider, needs)`` for a home device; None for everything else."""
    seen_by = {service.protocol for service in host.services}
    ports = {service.port for service in host.services}
    names = " ".join(service.name for service in host.services).lower()
    text = f"{host.hostname} {host.vendor} {names}".lower()
    if "this machine" in host.evidence:
        return None
    if "govee" in seen_by:
        return "Govee light", "light", "govee", ""
    if "wiz" in seen_by:
        return "WiZ lamp", "light", "", ""
    if lefant.recognise(hostname=host.hostname, vendor=host.vendor):
        return "Robot vacuum", "vacuum", "tuya", SMART_LIFE
    if "tuya" in seen_by or 6668 in ports or _has(text, "tuya"):
        return "Smart Life device", "other", "tuya", SMART_LIFE
    lg_kind = discovery.lg_appliance_kind(host.hostname)
    if lg_kind or "lg innotek" in text:
        return f"LG {lg_kind or 'appliance'}", lg_kind or "other", "lg", "connect your LG account"
    if _has(text, "amazon") or _has(text, "echo") or "_amzn-wplay" in text:
        if 5555 in ports or 8009 in ports or _has(text, "fire") or "_androidtvremote2" in text:
            return "Fire TV", "media", "tv", "" if 5555 in ports else "switch on ADB debugging on it"
        return "Echo speaker", "media", "alexa", "sign in to Amazon"
    if "_androidtvremote2" in text or 5555 in ports:
        return "Android TV", "media", "tv", "" if 5555 in ports else "switch on ADB debugging on it"
    for words, brand in _BRANDS:
        if any(_has(text, word) for word in words):
            return brand
    if "_hue._tcp" in text:
        return "Philips Hue", "light", "", ""
    if "_googlecast" in text or 8009 in ports:
        return "Chromecast", "media", "", ""
    if 4352 in ports:
        return "Projector", "media", "pjlink", "add it by its address"
    return None


# ── the memory of what was seen ──────────────────────────────────────────


def _path():
    return paths.home_dir() / "found.json"


def load() -> dict[str, Found]:
    """Everything seen so far. An unreadable file is an error, never an empty house:
    starting again from nothing would add back what the owner removed."""
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
        fields = Found.__dataclass_fields__
        return {item["key"]: Found(**{k: v for k, v in item.items() if k in fields})
                for item in data["devices"]}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise InventoryError(f"could not read {_path()}: {exc}",
                             "fix or delete that file, then run `navig home find`") from exc


def save(found: dict[str, Found]) -> None:
    target = _path()
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".tmp")
    rows = {"version": 1, "devices": [asdict(item) for item in found.values()]}
    temporary.write_text(json.dumps(rows, indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, target)


# ── one pass ─────────────────────────────────────────────────────────────


def _names() -> dict[str, str]:
    """``{mac or ip: name}`` from the router, when its password is known."""
    try:
        leases = router.read_leases().merged()
    except HomeError as exc:
        _log.debug("navig-home finder: router names skipped (%s)", exc)
        return {}
    names = {}
    for lease in leases:
        if lease.hostname:
            names[lease.ip] = lease.hostname
            if lease.mac:
                names[discovery.normalize_mac(lease.mac)] = lease.hostname
    return names


def clean_name(hostname: str) -> str:
    """A name worth showing: no domain, and none of the names routers and chips make up."""
    name = str(hostname or "").split(".")[0].strip()
    made_up = re.fullmatch(r"(device|host|unknown|wlan|android|espressif|esp)[-_]?\d*([-_]\d+)?",
                           name, re.I)
    return "" if made_up else name


def _matches(device: inventory.Device, item: Found) -> bool:
    if item.mac and device.mac:
        return discovery.normalize_mac(device.mac) == item.mac
    if item.dev_id and device.dev_id:
        return device.dev_id == item.dev_id
    return bool(device.address) and device.address.split(":")[0] == item.ip


def _nameless(devices: list[inventory.Device], item: Found) -> inventory.Device | None:
    """The one device of this brand and kind whose account gave no network details (LG)."""
    if item.device_id or not item.mac:
        return None
    alike = [d for d in devices if d.provider == item.provider and d.kind == item.kind]
    return alike[0] if len(alike) == 1 and not (alike[0].mac or alike[0].address) else None


def settle(found: dict[str, Found]) -> None:
    """Mark what is in the inventory now as ready, after an account added devices."""
    devices = inventory.load()
    for item in found.values():
        mine = next((d for d in devices if _matches(d, item)), None)
        if mine is not None:
            item.device_id, item.state, item.needs = mine.id, READY, ""
    save(found)


def _ask_accounts(seen: list[Found], now: float) -> None:
    """A new device of a brand that is already connected: fetch it from that account."""
    from navig_home import accounts  # noqa: PLC0415 - that module uses this one too

    waiting = [item for item in seen if item.state == NEEDS_YOU and not item.device_id]
    for provider in sorted({item.provider for item in waiting}):
        if not accounts.connected(provider):
            continue
        mine = [item for item in waiting if item.provider == provider]
        if any(now - item.tried > ASK_AGAIN for item in mine):
            for item in mine:
                item.tried = now
            try:
                accounts.add(provider, accounts.fetch(provider), seen, only_new=True)
            except HomeError as exc:
                _log.warning("navig-home finder: %s account: %s", provider, exc)
        for item in mine:
            item.needs = "add it in the brand's own app first; NAVIG looks again every day"


def _reconcile(items: list[Found]) -> None:
    """Bring the inventory in line: new addresses, and devices that need nothing."""
    with inventory.EDITING:
        _reconcile_held(items)


def _reconcile_held(items: list[Found]) -> None:
    devices = inventory.load()
    changed = False
    for item in items:
        mine = (next((d for d in devices if _matches(d, item)), None)
                or _nameless(devices, item))
        if mine is not None:
            port = mine.address.partition(":")[2]
            address = f"{item.ip}:{port}" if port else item.ip
            if mine.address and mine.address != address:
                mine.address, changed = address, True
            if item.mac and not mine.mac:
                mine.mac, changed = item.mac, True
            item.device_id, item.state, item.needs = mine.id, READY, ""
            continue
        if item.device_id:  # it was in the inventory: the owner removed it, so leave it out
            item.state, item.needs = NEEDS_YOU, "add it again (you removed it)"
            continue
        if item.state != READY:
            continue
        device = inventory.Device(
            id=inventory.unique_id(inventory.slugify(item.name or item.label),
                                   [d.id for d in devices]),
            name=item.name or item.label, kind=item.kind, provider=item.provider,
            address=item.ip, mac=item.mac, dev_id=item.dev_id, model=item.model,
            capabilities=inventory.infer_capabilities(item.kind),
            notes="added by the finder",
        )
        inventory.validate(device)
        devices.append(device)
        item.device_id, changed = device.id, True
    if changed:
        inventory.save(devices)


def merge(found: dict[str, Found], hosts: Iterable[discovery.Host],
          names: dict[str, str], now: float) -> list[Found]:
    """Fold one scan into the memory; returns the devices that answered."""
    seen = []
    for host in hosts:
        if not host.online or "this machine" in host.evidence:
            continue
        mac = discovery.normalize_mac(host.mac)
        host.hostname = names.get(mac) or names.get(host.ip) or host.hostname
        match = recognise(host)
        key = mac or host.details.get("dev_id") or host.ip
        # Seen by address before its MAC was known: the same device, keep its history.
        if key not in found and host.ip in found:
            found[key] = found.pop(host.ip)
            found[key].key = key
        item = found.setdefault(key, Found(key=key, ip=host.ip, first_seen=now))
        item.ip, item.last_seen = host.ip, now
        item.mac = mac or item.mac
        item.name = clean_name(host.hostname) or item.name
        item.vendor = host.vendor or item.vendor
        item.dev_id = host.details.get("dev_id") or item.dev_id
        item.model = host.details.get("sku") or host.details.get("model") or item.model
        item.version = host.details.get("version") or item.version
        # A quiet pass (one lost packet) must not forget what a device is.
        if match and not (item.state == READY and match[3]):
            item.label, item.kind, item.provider, item.needs = match
            controllable = item.provider in inventory.PROVIDERS
            if not controllable:
                item.state = NO_CONNECTOR
            else:
                item.state = NEEDS_YOU if item.needs else READY
        seen.append(item)
    return seen


def summary(items: Iterable[Found]) -> tuple[str, str]:
    """Title and text of the message about new devices."""
    items = list(items)
    lines = []
    for item in items:
        what = item.title() if item.title() == item.label else f"{item.title()} ({item.label})"
        after = {READY: "ready to use", NO_CONNECTOR: "NAVIG cannot control it yet"}.get(
            item.state, f"to use it, {item.needs}")
        lines.append(f"{what}: {after}")
    count = len(items)
    return (f"Found {count} new devices at home" if count > 1 else "Found a new device at home",
            "\n".join(lines))


def tell(items: list[Found]) -> bool:
    """One Feed message for all of them. False when it was not recorded."""
    try:
        from navig.notify.publish import publish_sync  # noqa: PLC0415
    except ImportError:
        return False
    title, body = summary(items)
    result = publish_sync(NOTIFY_TYPE, title, body, source="home",
                          dedupe="home:" + ",".join(sorted(item.key for item in items)))
    return bool(result.get("feed_id"))


#: The Home app's "look now" and the background pass write the same memory: one at a time.
_PASS = threading.Lock()


def run(*, announce: Callable[[list[Found]], bool] | None = None,
        now: float | None = None) -> list[Found]:
    """Scan, remember, add what needs nothing. Returns every device known so far."""
    with _PASS:
        return _pass(announce, now)


def looking() -> bool:
    """Whether a pass is running in this process."""
    return _PASS.locked()


def _pass(announce: Callable[[list[Found]], bool] | None, now: float | None) -> list[Found]:
    found = load()  # first: an unreadable memory stops the pass before it changes anything
    now = time.time() if now is None else now
    hosts = discovery.scan_many(discovery.local_subnets(), deep=True)
    seen = merge(found, hosts, _names(), now)
    _reconcile(seen)
    _ask_accounts(seen, now)
    _reconcile(seen)
    for key in [k for k, item in found.items()
                if item.state == UNKNOWN and now - item.last_seen > FORGET_AFTER]:
        del found[key]
    save(found)
    new = [item for item in found.values() if item.label and not item.told]
    if announce and new and announce(new):
        for item in new:
            item.told = True
        save(found)
    return sorted(found.values(), key=lambda item: (item.state == UNKNOWN, item.title().lower()))


# ── the background half ──────────────────────────────────────────────────

_next_run = 0.0
_running = False


def enabled() -> bool:
    return config_value("home.finder.enabled").strip().lower() in ("1", "true", "yes", "on")


def switch(on: bool) -> None:
    """Keep looking in the background, or stop."""
    try:
        from navig.config import get_config_manager  # noqa: PLC0415
    except ImportError as exc:
        raise NotConfigured("the background finder needs NAVIG",
                            "run `navig home find` by hand") from exc
    get_config_manager().set_global("home.finder.enabled", on)


def interval() -> float:
    try:
        minutes = float(config_value("home.finder.minutes") or DEFAULT_MINUTES)
    except ValueError:
        minutes = DEFAULT_MINUTES
    return max(5.0, minutes) * 60


async def _background() -> None:
    import asyncio  # noqa: PLC0415

    global _running
    try:
        await asyncio.to_thread(run, announce=tell)
    except (HomeError, OSError) as exc:
        _log.warning("navig-home finder: %s", exc)
    finally:
        _running = False


async def tick() -> None:
    """Start a pass when one is due. A scan takes up to a minute, so it runs beside the
    caller's loop, never inside it, and never twice at once."""
    global _next_run, _running
    if _running or not enabled() or time.monotonic() < _next_run:
        return
    from navig.core.background import spawn  # noqa: PLC0415

    _running, _next_run = True, time.monotonic() + interval()
    spawn(_background(), name="navig-home-finder")
