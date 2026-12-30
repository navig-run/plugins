"""The device inventory — one YAML file, validated, atomic, and secret-free.

Every device the operator lets NAVIG touch is declared here once. The file is the
permission boundary: nothing outside it is ever controlled, and nothing in it stores a
credential — only the *name of the environment variable* that holds one.

``~/.navig/home/devices.yaml`` (or ``$NAVIG_CONFIG_DIR/home/devices.yaml``)::

    version: 1
    devices:
      - id: desk-lamp
        name: Desk lamp
        room: office
        kind: light
        provider: govee
        address: 192.0.2.40
        model: H6159
        capabilities: [power, brightness, color, color_temp]

      - id: living-room-ac
        name: Living-room AC
        room: living room
        kind: climate
        provider: ha
        entity_id: climate.living_room

      - id: robot-vacuum
        name: Aspirateur
        room: living room
        kind: vacuum
        provider: miio
        address: 192.0.2.50
        token_env: NAVIG_VACUUM_TOKEN
        capabilities: [power, vacuum]

      - id: washer
        name: Washer
        room: laundry
        kind: washer
        provider: lg
        dev_id: LG-DEVICE-ID-FROM-LG-DEVICES

Kinds: light · switch · vacuum · climate · humidifier · purifier · media · washer ·
dryer · dishwasher · scene · sensor · other.
Providers: ha · govee · tuya · miio · broadlink · dreo · vesync · somneo · pjlink ·
lefant · lg · alexa · tv · manual.
"""

from __future__ import annotations

import os
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

import yaml

from navig_home import paths
from navig_home.errors import HomeError, InventoryError, NotFound

SCHEMA_VERSION = 1

#: Held from ``load()`` to ``save()``: in the daemon the finder, the Home app and the chat
#: tools change the same file.
EDITING = threading.RLock()

KINDS = ("light", "switch", "vacuum", "climate", "humidifier", "purifier", "media",
         "washer", "dryer", "dishwasher", "scene", "sensor", "other")
PROVIDERS = ("ha", "govee", "tuya", "miio", "broadlink", "dreo", "vesync", "somneo",
             "pjlink", "lefant", "lg", "alexa", "tv", "manual")
CAPABILITIES = (
    "power",
    "toggle",
    "brightness",
    "color",
    "color_temp",
    "target_temp",
    "mode",
    "fan",
    "humidity",
    "vacuum",
    "volume",
    "media",
    "ir",
    "dp",
    "sensor",
)

KIND_CAPABILITIES: dict[str, list[str]] = {
    "light": ["power", "toggle", "brightness", "color", "color_temp"],
    "switch": ["power", "toggle"],
    "vacuum": ["power", "vacuum"],
    "climate": ["power", "toggle", "target_temp", "mode", "fan"],
    "humidifier": ["power", "toggle", "humidity", "mode", "fan"],
    "purifier": ["power", "toggle", "mode", "fan", "sensor"],
    "washer": ["power", "sensor"],
    "dryer": ["power", "sensor"],
    "dishwasher": ["power", "sensor"],
    "media": ["power", "volume", "media"],
    "scene": ["power"],
    "sensor": ["sensor"],
    "other": ["power"],
}

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_ENV_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")
_KNOWN_FIELDS = (
    "id",
    "name",
    "room",
    "kind",
    "provider",
    "address",
    "entity_id",
    "dev_id",
    "token_env",
    "model",
    "version",
    "mac",
    "devtype",
    "alarm",
    "capabilities",
    "dps",
    "scale",
    "ir",
    "actions",
    "notes",
)
#: Datapoints that describe a device without being something to switch or set.
READ_ONLY_DPS = ("status", "battery", "work_mode")


@dataclass
class Device:
    """One controllable thing. ``provider`` says HOW; ``address``/``entity_id`` say WHERE."""

    id: str
    name: str
    room: str = ""
    kind: str = "other"
    provider: str = "manual"
    address: str = ""
    entity_id: str = ""
    dev_id: str = ""
    token_env: str = ""
    model: str = ""
    version: str = ""
    mac: str = ""
    devtype: str = ""
    alarm: str = ""
    capabilities: list[str] = field(default_factory=list)
    dps: dict[str, str] = field(default_factory=dict)
    scale: dict[str, int] = field(default_factory=dict)
    ir: dict[str, str] = field(default_factory=dict)
    #: What a vacuum's start/pause/dock are: Tuya values (``"1=true"``) or, through Alexa,
    #: the words to say (``"start the vacuum"``).
    actions: dict[str, str] = field(default_factory=dict)
    notes: str = ""

    def as_dict(self) -> dict[str, Any]:
        """The YAML form — always carrying identity, only carrying what is set."""
        data: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "provider": self.provider,
        }
        for key in ("room", "address", "entity_id", "dev_id", "token_env", "model", "version",
                    "mac", "devtype", "alarm", "notes"):
            value = getattr(self, key)
            if value:
                data[key] = value
        if self.capabilities:
            data["capabilities"] = list(self.capabilities)
        for key in ("dps", "scale", "ir", "actions"):
            value = getattr(self, key)
            if value:
                data[key] = dict(value)
        return data

    def label(self) -> str:
        return self.name if self.name == self.id else f"{self.name} ({self.id})"


@dataclass
class MergeResult:
    added: list[Device] = field(default_factory=list)
    updated: list[Device] = field(default_factory=list)
    skipped: list[Device] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "added": [d.as_dict() for d in self.added],
            "updated": [d.as_dict() for d in self.updated],
            "skipped": [d.as_dict() for d in self.skipped],
        }


# ── identity helpers ──────────────────────────────────────────────────────


def slugify(value: str, fallback: str = "device") -> str:
    """A stable, human-typed id: ``light.Desk Lamp`` → ``desk-lamp``."""
    text = re.sub(r"[^a-z0-9]+", "-", str(value or "").strip().lower())
    text = re.sub(r"-{2,}", "-", text).strip("-")
    return text[:64] or fallback


def unique_id(base: str, taken: Iterable[str]) -> str:
    taken_set = set(taken)
    if base not in taken_set:
        return base
    for index in range(2, 1000):
        candidate = f"{base}-{index}"
        if candidate not in taken_set:
            return candidate
    raise InventoryError(f"could not derive a unique id from {base!r}",
                         "set one explicitly with --id")


def infer_capabilities(kind: str) -> list[str]:
    return list(KIND_CAPABILITIES.get(kind, KIND_CAPABILITIES["other"]))


def mac_vendor_key(mac: str) -> str:
    """``58-1d-d8-5a-7c-20`` → ``581DD8`` (the OUI prefix used by lookup tables)."""
    hex_only = re.sub(r"[^0-9a-fA-F]", "", mac or "").upper()
    return hex_only[:6]


# ── validation ────────────────────────────────────────────────────────────


def validate(device: Device) -> None:
    """Raise one InventoryError listing every problem, so ``add`` never half-writes."""
    problems: list[str] = []
    if not _ID_RE.match(device.id or ""):
        problems.append(
            f"id {device.id!r} must be lowercase letters/digits/-/_ and start alphanumeric"
        )
    if not (device.name or "").strip():
        problems.append("name is required")
    if device.kind not in KINDS:
        problems.append(f"kind {device.kind!r} is not one of: {', '.join(KINDS)}")
    if device.provider not in PROVIDERS:
        problems.append(f"provider {device.provider!r} is not one of: {', '.join(PROVIDERS)}")
    if device.token_env and not _ENV_RE.match(device.token_env):
        problems.append(
            f"token_env {device.token_env!r} is not an environment-variable name — store the "
            "NAME of the variable, never the secret itself"
        )
    if device.provider == "ha" and not device.entity_id:
        problems.append("provider ha needs an entity_id (e.g. light.desk_lamp)")
    if device.provider == "govee" and not (device.address or (device.dev_id and device.model)):
        problems.append(
            "provider govee needs an address (LAN) or dev_id + model (cloud developer API)"
        )
    if device.provider == "tuya":
        for field_name, value in (("dev_id", device.dev_id), ("address", device.address)):
            if not value:
                problems.append(f"provider tuya needs {field_name}")
    if device.provider == "miio":
        if not device.address:
            problems.append("provider miio needs address")
    if device.provider == "broadlink":
        for field_name, value in (("address", device.address), ("mac", device.mac),
                                  ("devtype", device.devtype)):
            if not value:
                problems.append(f"provider broadlink needs {field_name}")
    if device.provider == "lefant":
        for field_name, value in (("dev_id", device.dev_id), ("address", device.address)):
            if not value:
                problems.append(f"provider lefant needs {field_name} (it speaks Tuya)")
    if device.provider == "lg":
        if not device.dev_id:
            problems.append(
                "provider lg needs dev_id (the LG device id from `navig home lg devices`)")
        if device.kind not in ("washer", "dryer", "dishwasher"):
            problems.append(
                "provider lg needs kind washer, dryer or dishwasher (what the appliance is)")
    if device.provider == "alexa" and not (device.dev_id or device.entity_id):
        problems.append("provider alexa needs dev_id (an Echo's serial) or entity_id "
                        "(a device Alexa controls) — `navig home connect alexa` fills it in")
    if device.provider in ("somneo", "pjlink", "tv") and not device.address:
        problems.append(f"provider {device.provider} needs an address (the device's IP)")
    if device.alarm and not re.fullmatch(r"alarm\d{1,2}", device.alarm):
        problems.append(
            f"alarm slot {device.alarm!r} must look like alarm0…alarm15 (Somneo)")
    unknown = [c for c in device.capabilities if c not in CAPABILITIES]
    if unknown:
        problems.append(f"unknown capabilities: {', '.join(unknown)}")
    for capability, dp in device.dps.items():
        if capability not in CAPABILITIES + READ_ONLY_DPS:
            problems.append(f"dps maps unknown capability {capability!r}")
        if not re.fullmatch(r"\d+", str(dp)):
            problems.append(f"dps[{capability!r}] must be a Tuya datapoint number, got {dp!r}")
    for capability, scale in device.scale.items():
        if capability not in CAPABILITIES:
            problems.append(f"scale has unknown capability {capability!r}")
        try:
            if int(scale) < 1:
                raise ValueError
        except (TypeError, ValueError):
            problems.append(f"scale[{capability!r}] must be a positive integer, got {scale!r}")
    for key, code in device.ir.items():
        if not _HEX_RE.match(str(code)) or len(str(code)) % 2:
            problems.append(f"ir[{key!r}] must be an even-length hex IR packet, got {code!r}")
    if problems:
        raise InventoryError(
            f"device {device.id or device.name!r} is not usable: " + "; ".join(problems),
            "fix the fields above, then re-run the command",
        )


def device_from_dict(data: dict[str, Any]) -> Device:
    if not isinstance(data, dict):
        raise InventoryError(f"device entry must be a mapping, got {type(data).__name__}")
    unknown = sorted(set(data) - set(_KNOWN_FIELDS))
    if unknown:
        raise InventoryError(
            f"device entry has unknown field(s): {', '.join(unknown)}",
            f"allowed fields: {', '.join(_KNOWN_FIELDS)}",
        )
    capabilities = data.get("capabilities") or []
    if isinstance(capabilities, str) or not isinstance(capabilities, (list, tuple)):
        raise InventoryError(
            f"device {data.get('id')!r}: `capabilities` must be a list",
            "e.g. capabilities: [power, brightness]",
        )
    for mapping_name in ("dps", "scale", "ir", "actions"):
        if data.get(mapping_name) is not None and not isinstance(data[mapping_name], dict):
            raise InventoryError(
                f"device {data.get('id')!r}: `{mapping_name}` must be a mapping",
                "e.g. dps: {power: '1', brightness: '2'}",
            )
    try:
        scale = {str(k): int(v) for k, v in (data.get("scale") or {}).items()}
    except (TypeError, ValueError) as exc:
        raise InventoryError(
            f"device {data.get('id')!r}: `scale` values must be integers",
            "e.g. scale: {brightness: 10}",
        ) from exc
    device = Device(
        id=str(data.get("id") or ""),
        name=str(data.get("name") or ""),
        room=str(data.get("room") or ""),
        kind=str(data.get("kind") or "other"),
        provider=str(data.get("provider") or "manual"),
        address=str(data.get("address") or ""),
        entity_id=str(data.get("entity_id") or ""),
        dev_id=str(data.get("dev_id") or ""),
        token_env=str(data.get("token_env") or ""),
        model=str(data.get("model") or ""),
        version=str(data.get("version") or ""),
        mac=str(data.get("mac") or ""),
        devtype=str(data.get("devtype") or ""),
        alarm=str(data.get("alarm") or ""),
        capabilities=[str(c) for c in (data.get("capabilities") or [])],
        dps={str(k): str(v) for k, v in (data.get("dps") or {}).items()},
        scale=scale,
        ir={str(k): str(v) for k, v in (data.get("ir") or {}).items()},
        actions={str(k): str(v) for k, v in (data.get("actions") or {}).items()},
        notes=str(data.get("notes") or ""),
    )
    if not device.capabilities:
        device.capabilities = infer_capabilities(device.kind)
    validate(device)
    return device


# ── load / save ───────────────────────────────────────────────────────────


def load(path: Path | None = None) -> list[Device]:
    """Read the inventory. A missing file means "nothing configured yet" — not an error."""
    target = Path(path) if path is not None else paths.devices_path()
    try:
        text = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise InventoryError(f"could not read the inventory at {target}: {exc}",
                             "check the file's permissions") from exc
    if not text.strip():
        return []
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise InventoryError(
            f"the inventory at {target} is not valid YAML: {str(exc)[:200]}",
            f"fix {target} by hand — nothing can be controlled until it parses",
        ) from exc
    if data is None:
        return []
    if not isinstance(data, dict):
        raise InventoryError(f"the inventory at {target} must be a mapping with a devices list")
    raw = data.get("devices")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise InventoryError(f"the inventory at {target}: `devices` must be a list")
    devices: list[Device] = []
    problems: list[str] = []
    seen: set[str] = set()
    for index, item in enumerate(raw, start=1):
        try:
            device = device_from_dict(item)
        except HomeError as exc:
            hint = f" — {exc.hint}" if exc.hint else ""
            problems.append(f"device #{index}: {exc}{hint}")
            continue
        if device.id in seen:
            problems.append(f"device #{index}: duplicate id {device.id!r}")
            continue
        seen.add(device.id)
        devices.append(device)
    if problems:
        raise InventoryError(
            f"the inventory at {target} has {len(problems)} problem(s): " + " | ".join(problems),
            f"fix {target} by hand, then retry",
        )
    return devices


def save(devices: list[Device], path: Path | None = None) -> Path:
    """Write the inventory atomically (temp file + replace) so a crash never truncates it."""
    target = Path(path) if path is not None else paths.devices_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": SCHEMA_VERSION, "devices": [d.as_dict() for d in devices]}
    text = yaml.safe_dump(payload, sort_keys=False, allow_unicode=True, default_flow_style=False)
    temporary = target.with_name(target.name + ".tmp")
    try:
        temporary.write_text(text, encoding="utf-8", newline="\n")
        os.replace(temporary, target)
    except OSError as exc:
        raise InventoryError(f"could not write the inventory at {target}: {exc}",
                             "check the directory's permissions") from exc
    finally:
        temporary.unlink(missing_ok=True)
    return target


def add(device: Device, *, replace: bool = False, path: Path | None = None) -> Device:
    validate(device)
    with EDITING:
        devices = load(path)
        for index, existing in enumerate(devices):
            if existing.id == device.id:
                if not replace:
                    raise InventoryError(
                        f"a device with id {device.id!r} already exists",
                        f"edit it with `navig home add ... --id {device.id} --replace`, "
                        f"or remove it with `navig home remove {device.id}`",
                    )
                devices[index] = device
                save(devices, path)
                return device
        devices.append(device)
        save(devices, path)
    return device


def describe(device_id: str, *, name: str, room: str, path: Path | None = None) -> Device:
    """Give a device its name and room. Its id stays, so scenes keep working."""
    if not name.strip():
        raise InventoryError("a device needs a name")
    with EDITING:
        devices = load(path)
        device = find(device_id, devices)
        device.name, device.room = name.strip(), room.strip()
        validate(device)
        save(devices, path)
    return device


def remove(device_id: str, *, path: Path | None = None) -> Device:
    with EDITING:
        devices = load(path)
        for index, device in enumerate(devices):
            if device.id == device_id:
                removed = devices.pop(index)
                save(devices, path)
                return removed
    raise NotFound(f"no device with id {device_id!r}",
                   "list the ids with `navig home list`")


def find(device_id: str, devices: list[Device]) -> Device:
    for device in devices:
        if device.id == device_id:
            return device
    raise NotFound(f"no device with id {device_id!r}", "list the ids with `navig home list`")


def resolve(target: str, devices: list[Device]) -> Device:
    """Find one device by exact id, exact name, or a unique substring of either."""
    wanted = str(target or "").strip().lower()
    if not wanted:
        raise NotFound("name a device", "see the inventory with `navig home list`")
    if not devices:
        raise NotFound("the inventory is empty", "add a device with `navig home add <name> ...`")
    for device in devices:
        if device.id.lower() == wanted:
            return device
    exact = [d for d in devices if d.name.strip().lower() == wanted]
    if len(exact) == 1:
        return exact[0]
    matches = exact or [d for d in devices if wanted in d.id.lower() or wanted in d.name.lower()]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise NotFound(f"no device matches {target!r}",
                       "check the inventory with `navig home list`")
    names = ", ".join(f"{d.id} ({d.name})" for d in matches[:6])
    raise NotFound(f"{target!r} matches {len(matches)} devices: {names}",
                   "use the exact id")


def merge(devices: list[Device], imported: Iterable[Device], *,
          replace: bool = False) -> tuple[list[Device], MergeResult]:
    """Merge imported devices into the inventory, keeping existing order and never duplicating."""
    merged = list(devices)
    result = MergeResult()
    index_of = {d.id: i for i, d in enumerate(merged)}
    for device in imported:
        validate(device)
        if device.id in index_of:
            if replace:
                merged[index_of[device.id]] = device
                result.updated.append(device)
            else:
                result.skipped.append(device)
            continue
        index_of[device.id] = len(merged)
        merged.append(device)
        result.added.append(device)
    return merged, result


# ── adapters: turn another system's list into inventory devices ──────────

_HA_DOMAIN_KIND = {
    "light": "light",
    "switch": "switch",
    "fan": "switch",
    "vacuum": "vacuum",
    "climate": "climate",
    "humidifier": "humidifier",
    "media_player": "media",
    "scene": "scene",
    "cover": "other",
    "input_boolean": "switch",
}
HA_IMPORT_DOMAINS = tuple(_HA_DOMAIN_KIND)


def ha_domain(entity_id: str) -> str:
    return str(entity_id or "").split(".", 1)[0]


def kind_for_ha_entity(entity_id: str) -> str:
    """Best-guess inventory kind for a Home Assistant entity id."""
    return _HA_DOMAIN_KIND.get(ha_domain(entity_id), "other")


def from_ha_states(states: list[dict[str, Any]], *, room: str = "") -> list[Device]:
    """Adapter: Home Assistant ``/api/states`` rows → inventory devices (controllable domains)."""
    devices: list[Device] = []
    taken: list[str] = []
    for state in states or []:
        if not isinstance(state, dict):
            continue
        entity_id = str(state.get("entity_id") or "")
        domain = ha_domain(entity_id)
        if domain not in _HA_DOMAIN_KIND:
            continue
        attributes = state.get("attributes") or {}
        friendly = str(attributes.get("friendly_name") or entity_id.split(".", 1)[-1])
        object_id = entity_id.split(".", 1)[-1]
        device_id = unique_id(slugify(object_id), taken)
        taken.append(device_id)
        kind = _HA_DOMAIN_KIND[domain]
        devices.append(Device(
            id=device_id,
            name=friendly,
            room=room,
            kind=kind,
            provider="ha",
            entity_id=entity_id,
            capabilities=infer_capabilities(kind),
            notes="imported from Home Assistant",
        ))
    return devices


def from_govee_lan(found: list[dict[str, Any]]) -> list[Device]:
    """Adapter: Govee LAN scan replies (``{ip, sku, device, name}``) → inventory devices."""
    devices: list[Device] = []
    taken: list[str] = []
    for item in found or []:
        ip = str(item.get("ip") or "").strip()
        if not ip:
            continue
        sku = str(item.get("sku") or "")
        name = str(item.get("name") or item.get("device") or sku or ip)
        device_id = unique_id(slugify(name if name != ip else f"govee-{ip}"), taken)
        taken.append(device_id)
        devices.append(Device(
            id=device_id,
            name=name,
            kind="light",
            provider="govee",
            address=ip,
            model=sku,
            dev_id=str(item.get("device") or ""),
            capabilities=infer_capabilities("light"),
            notes="found by the Govee LAN scan",
        ))
    return devices


def from_govee_cloud(items: list[dict[str, Any]]) -> list[Device]:
    """Adapter: Govee developer-API devices (``{device, model, name}``) → inventory devices."""
    devices: list[Device] = []
    taken: list[str] = []
    for item in items or []:
        cloud_id = str(item.get("device") or "").strip()
        model = str(item.get("model") or "")
        name = str(item.get("name") or cloud_id or model)
        if not (cloud_id and model):
            continue
        device_id = unique_id(slugify(name), taken)
        taken.append(device_id)
        devices.append(Device(
            id=device_id,
            name=name,
            kind="light",
            provider="govee",
            dev_id=cloud_id,
            model=model,
            capabilities=infer_capabilities("light"),
            notes="imported from the Govee developer API",
        ))
    return devices


def from_scan_hosts(hosts: Iterable[Any]) -> list[Device]:
    """Adapter: discovery hosts with a guessed protocol → reviewable inventory candidates."""
    from navig_home.providers import lefant as lefant_provider  # noqa: PLC0415

    devices: list[Device] = []
    taken: list[str] = []
    for host in hosts or []:
        protocol = str(getattr(host, "protocol", "") or "")
        ip = str(getattr(host, "ip", "") or "")
        if not ip:
            continue
        if protocol == "lg":
            # LG appliances are cloud-only: a scan sees the MAC/hostname, but the device
            # id lives in the LG account. Adding one without a dev_id would be a dead
            # inventory entry, so the scan hint tells the operator the exact commands.
            continue
        kind = str(getattr(host, "kind", "other") or "other")
        if kind not in KINDS:
            kind = "other"
        hostname = str(getattr(host, "hostname", "") or "")
        vendor = str(getattr(host, "vendor", "") or "")
        if lefant_provider.recognise(hostname=hostname, vendor=vendor):
            kind, provider = "vacuum", "tuya"
            notes = ("Lefant robot detected — Lefant models are usually Tuya-OEM; "
                     "add the Tuya local key (navig-home[tuya], --token-env)")
        elif protocol in PROVIDERS and protocol != "manual":
            provider = protocol
            notes = "discovered by `navig home scan` — confirm the protocol and credentials"
        else:
            continue
        device_id = unique_id(slugify(f"{provider}-{ip}"), taken)
        taken.append(device_id)
        devices.append(Device(
            id=device_id,
            name=hostname or f"{provider} {ip}",
            kind=kind,
            provider=provider,
            address=ip,
            capabilities=infer_capabilities(kind),
            notes=notes,
        ))
    return devices
