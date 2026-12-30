"""Connecting a brand: its account details go to the NAVIG vault, its devices to the inventory.

Each brand is one row in :data:`BRANDS` with the few fields it needs. ``connect()`` proves
the details work before keeping them, then adds every device the account has. The finder calls
``fetch()`` again when it sees a new device of a brand that is already connected.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from navig_home import discovery, inventory
from navig_home.errors import HomeError, NotConfigured, UsageError
from navig_home.providers import alexa, base, lg, tuya, tv, vesync


@dataclass(frozen=True)
class Field:
    name: str
    label: str
    secret: bool = False
    default: str = ""
    choices: tuple[str, ...] = ()


@dataclass(frozen=True)
class Brand:
    id: str
    title: str
    steps: str  # what the owner does, in one or two sentences
    fields: tuple[Field, ...] = ()
    link: str = ""
    #: The provider module that reports whether this brand can work here.
    module: Any = None


BRANDS: dict[str, Brand] = {brand.id: brand for brand in (
    Brand("govee", "Govee lights",
          "In the Govee Home app open each light, then its settings, and switch on LAN "
          "Control. NAVIG adds the light by itself."),
    Brand("tv", "Fire TV and Android TV",
          "On the TV: Settings, My Fire TV, Developer Options, ADB Debugging on. NAVIG adds "
          "the TV by itself; accept the question the TV shows the first time.", module=tv),
    Brand("alexa", "Amazon Alexa",
          "Sign in on Amazon's own page. If Amazon asks for a code, use an authenticator app.",
          module=alexa),
    Brand("tuya", "Smart Life and Tuya",
          "Create a free cloud project on platform.tuya.com, link your Smart Life app to it "
          "with the QR code, then copy its Access ID and Access Secret here.",
          (Field("key", "Access ID"), Field("secret", "Access Secret", secret=True),
           Field("region", "Data centre", default="eu", choices=tuya.REGIONS)),
          "https://platform.tuya.com", tuya),
    Brand("vesync", "Levoit and VeSync",
          "Use the account of the VeSync app. Two-step verification must be off in that app.",
          (Field("username", "Email"), Field("password", "Password", secret=True),
           Field("country", "Country code", default="US")), module=vesync),
    Brand("lg", "LG ThinQ",
          "Create a Personal Access Token on LG's page with your ThinQ account, and paste it "
          "here.",
          (Field("token", "Token", secret=True),
           Field("country", "Country code", default=lg.DEFAULT_COUNTRY)),
          lg.PAT_URL, lg),
)}


@dataclass
class Added:
    """What one brand brought."""

    brand: str
    added: list[inventory.Device] = field(default_factory=list)
    updated: list[inventory.Device] = field(default_factory=list)
    #: In the account but not on a network this machine sees.
    away: list[str] = field(default_factory=list)
    #: Devices of the account NAVIG leaves alone.
    others: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"brand": self.brand, "added": [d.as_dict() for d in self.added],
                "updated": [d.as_dict() for d in self.updated], "away": self.away,
                "others": self.others}


def brand(name: str) -> Brand:
    found = BRANDS.get(str(name or "").strip().lower())
    if found is None:
        raise UsageError(f"unknown brand {name!r}", f"one of: {', '.join(BRANDS)}")
    return found


def _label(brand_id: str, field_name: str) -> str:
    return f"home/{brand_id}/{field_name}"


def connected(brand_id: str) -> bool:
    if brand_id == "alexa":
        return alexa.signed_in()
    if brand_id == "lg":
        return bool(lg.pat_token())
    if brand_id == "vesync":
        try:
            return all(vesync.credentials())
        except NotConfigured:
            return False
    return brand_id == "tuya" and bool(base.vault_secret(_label("tuya", "secret")))


# ── what each account holds, in the inventory's words ────────────────────


def _tuya_rows() -> list[dict[str, Any]]:
    values = [base.vault_secret(_label("tuya", name)) for name in ("key", "secret", "region")]
    rows = []
    for item in tuya.cloud_devices(values[0], values[1], values[2] or "eu"):
        if item.get("key"):
            base.store_secret(f"home/tuya/{item['id']}", str(item["key"]))
        rows.append({"dev_id": str(item["id"]), "name": str(item.get("name") or "Smart Life device"),
                     "mac": str(item.get("mac") or ""), "model": str(item.get("model") or ""),
                     "local": True,
                     **tuya.read_map(str(item.get("category") or ""), item.get("mapping") or {})})
    return rows


def _lg_rows() -> list[dict[str, Any]]:
    return [{"dev_id": row["id"], "name": row["name"], "kind": row["kind"],
             "model": row.get("model", "")} for row in lg.list_thinq_devices()]


def _alexa_rows() -> list[dict[str, Any]]:
    echos, others = alexa.account_devices()
    return ([{**row, "capabilities": ["volume", "media"]} for row in echos]
            + [{**row, "capabilities": ["power", "vacuum"] if row["kind"] == "vacuum"
                else ["power"]} for row in others])


_FETCH: dict[str, Callable[[], list[dict[str, Any]]]] = {
    "tuya": _tuya_rows, "vesync": lambda: vesync.account_devices(), "lg": _lg_rows,
    "alexa": _alexa_rows,
}


def overview() -> list[dict[str, Any]]:
    """Every brand, whether it is connected, and what to do for it. Never a secret."""
    return [{"brand": item.id, "title": item.title, "connected": connected(item.id),
             "local": item.id in ("govee", "tv"), "steps": item.steps, "link": item.link,
             "fields": [{"name": f.name, "label": f.label, "secret": f.secret,
                         "default": f.default, "choices": list(f.choices)}
                        for f in item.fields]}
            for item in BRANDS.values()]


def fetch(brand_id: str) -> list[dict[str, Any]]:
    """Every device of a connected account."""
    return _FETCH[brand_id]() if brand_id in _FETCH else []


# ── connecting ───────────────────────────────────────────────────────────


def connect(brand_id: str, values: dict[str, str]) -> Added:
    """Check the details against the real account, keep them, add its devices.

    Details that do not work are not kept: what was stored before is put back."""
    chosen = brand(brand_id)
    if chosen.module is not None and not chosen.fields:
        state = chosen.module.ready()
        if not state.ready:
            raise NotConfigured(state.detail, state.hint)
    given = {}
    for item in chosen.fields:
        value = str(values.get(item.name) or item.default).strip()
        if not value:
            raise UsageError(f"{chosen.title} needs: {item.label}", chosen.steps)
        if item.choices and value not in item.choices:
            raise UsageError(f"{item.label} {value!r} is not one of: {', '.join(item.choices)}")
        given[item.name] = value
    before = {name: base.vault_secret(_label(chosen.id, name)) for name in given}
    try:
        for name, value in given.items():
            base.store_secret(_label(chosen.id, name), value)
        rows = fetch(chosen.id)
    except HomeError:
        for name, value in before.items():
            if value:
                base.store_secret(_label(chosen.id, name), value)
            else:
                base.forget_secret(_label(chosen.id, name))
        raise
    return add(chosen.id, rows)


def disconnect(brand_id: str) -> list[str]:
    """Forget a brand's account details. Its devices stay in the inventory."""
    chosen = brand(brand_id)
    if chosen.id == "alexa":
        raise UsageError("remove NAVIG in your Amazon account's device list to end its access",
                         "Amazon: Your Account → Content and Devices → Devices")
    return [item.label for item in chosen.fields
            if base.forget_secret(_label(chosen.id, item.name))]


# ── the account's devices → the inventory ────────────────────────────────


def _same(device: inventory.Device, row: dict[str, Any], provider: str) -> bool:
    mine = "tuya" if device.provider == "lefant" else device.provider
    if mine == provider:
        for name in ("dev_id", "entity_id"):
            if row.get(name) and getattr(device, name) == row[name]:
                return True
    mac = discovery.normalize_mac(str(row.get("mac") or ""))
    return bool(mac and mac == discovery.normalize_mac(device.mac))


def _seen(row: dict[str, Any], provider: str, rows: list[dict[str, Any]],
          found: Iterable[Any]) -> Any:
    """The finder's record of this device: by its id or MAC, else the only one of its sort
    on both sides (LG gives neither)."""
    mac = discovery.normalize_mac(str(row.get("mac") or ""))
    found = [item for item in found if item.provider == provider]
    for item in found:
        if (mac and item.mac == mac) or (item.dev_id and item.dev_id == row.get("dev_id")):
            return item
    alike = [item for item in found if item.kind == row["kind"]]
    alone = len(alike) == 1 and sum(other["kind"] == row["kind"] for other in rows) == 1
    return alike[0] if alone and not mac else None


#: What describes how to drive a device. A mapping the owner wrote by hand is kept.
_DRIVING = ("dps", "scale", "actions", "capabilities")


def _refresh(device: inventory.Device, row: dict[str, Any], provider: str, item: Any,
             address: str) -> None:
    changed = device.provider not in (provider, "lefant")
    if changed:  # its old mapping belongs to the way it was reached before
        device.provider = provider
        for name in _DRIVING:
            setattr(device, name, type(getattr(device, name))())
    device.dev_id = row.get("dev_id") or ("" if changed else device.dev_id)
    device.entity_id = row.get("entity_id", "")
    device.address = address or device.address
    device.mac = (discovery.normalize_mac(str(row.get("mac") or ""))
                  or (item.mac if item is not None else "") or device.mac)
    device.model = row.get("model") or device.model
    device.version = (item.version if item is not None else "") or device.version
    for name in _DRIVING:
        value = row.get(name)
        if value and not getattr(device, name):
            setattr(device, name, type(value)(value))
    device.capabilities = device.capabilities or inventory.infer_capabilities(device.kind)
    inventory.validate(device)


def add(provider: str, rows: list[dict[str, Any]], found: Iterable[Any] | None = None, *,
        only_new: bool = False) -> Added:
    """Put an account's devices in the inventory. A device already there keeps its name,
    room and id.

    ``only_new`` is the finder's own call: it adds a device only if it was just seen on the
    network and was never in the inventory, so one the owner removed stays out."""
    with inventory.EDITING:
        return _add(provider, rows, found, only_new)


def _add(provider: str, rows: list[dict[str, Any]], found: Iterable[Any] | None,
         only_new: bool) -> Added:
    from navig_home import finder  # noqa: PLC0415 - the finder uses this module too

    memory = finder.load() if found is None else None
    records = list(memory.values() if memory is not None else found or ())
    devices, result = inventory.load(), Added(provider)
    for row in rows:
        item = _seen(row, provider, rows, records)
        address = item.ip if item is not None and row.get("local") else ""
        mine = next((d for d in devices if _same(d, row, provider)), None)
        if mine is None and row["kind"] == "vacuum" and provider != "alexa" and address:
            # The same robot, known until now only through Alexa: control it directly.
            mine = next((d for d in devices
                         if d.kind == "vacuum" and d.provider == "alexa"), None)
        if mine is not None and mine.provider not in (provider, "lefant", "alexa", "manual"):
            result.others.append(row["name"])  # the owner drives it another way
            continue
        if mine is None:
            if not _wanted(provider, row, devices):
                result.others.append(row["name"])
                continue
            if only_new and (item is None or item.device_id):
                continue
            if row.get("local") and not address:
                result.away.append(row["name"])
                continue
            mine = inventory.Device(
                id=inventory.unique_id(inventory.slugify(row["name"]), [d.id for d in devices]),
                name=row["name"], kind=row["kind"], provider=provider,
                notes="added from your account")
            _refresh(mine, row, provider, item, address)
            devices.append(mine)
            result.added.append(mine)
        else:
            if row.get("local") and not (address or mine.address):
                result.away.append(row["name"])
                continue
            _refresh(mine, row, provider, item, address)
            result.updated.append(mine)
    if result.added or result.updated:
        inventory.save(devices)
        if memory is not None:
            finder.settle(memory)
    return result


def _wanted(provider: str, row: dict[str, Any], devices: list[inventory.Device]) -> bool:
    """Whether NAVIG should add this device by itself."""
    if provider == "lg":
        return row["kind"] in ("washer", "dryer", "dishwasher")
    if provider == "alexa" and row.get("entity_id"):
        # Alexa also lists lamps NAVIG drives directly. Only a vacuum is worth taking from
        # it, and only when no other way to a vacuum exists.
        return row["kind"] == "vacuum" and not any(d.kind == "vacuum" for d in devices)
    return True
