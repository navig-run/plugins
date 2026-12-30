"""navig home — one control plane for the whole home.

Discovery is read-only. Control is explicit: only devices in the inventory are ever
touched, and every provider's missing piece is reported as the exact next step.
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, NoReturn

import typer
from navig_sdk import console as ch
from rich.markup import escape as _esc

from navig_home import control, discovery, inventory, paths, persona as persona_mod
from navig_home import providers as provider_registry
from navig_home import router as router_module
from navig_home import scenes as scenes_mod
from navig_home import speech, watch
from navig_home.commands.census import census_cmd, why_cmd
from navig_home.commands.connect import connect_cmd
from navig_home.commands.find import find_cmd
from navig_home.commands.guest import guest_app
from navig_home.commands.lg import lg_app
from navig_home.commands.projector import projector_cmd
from navig_home.commands.router import router_app
from navig_home.commands.somneo import somneo_cmd
from navig_home.commands.wake import wake_app
from navig_home.commands.wifi import wifi_app
from navig_home.errors import HomeError, InventoryError, NotConfigured, UsageError
from navig_home.inventory import Device
from navig_home.providers import base as provider_base
from navig_home.providers import govee as govee_provider
from navig_home.providers import ha as ha_provider

CMD = "navig home"
app = typer.Typer(
    name="home",
    help="One control plane for the whole home: discover, inventory, and drive lights, "
         "switches, vacuum, climate, humidifier, scenes and speech.",
    no_args_is_help=True,
    add_completion=False,
)
scene_app = typer.Typer(
    name="scene",
    help="Named multi-device scenes from ~/.navig/home/scenes.yaml.",
    no_args_is_help=True,
    add_completion=False,
)
app.add_typer(scene_app, name="scene")
app.add_typer(router_app, name="router")
app.add_typer(wake_app, name="wake")
wifi_app.add_typer(guest_app, name="guest")
app.add_typer(wifi_app, name="wifi")
app.add_typer(lg_app, name="lg")
app.command("projector")(projector_cmd)
app.command("somneo")(somneo_cmd)
app.command("census")(census_cmd)
app.command("why")(why_cmd)
app.command("find")(find_cmd)
app.command("connect")(connect_cmd)


# ── shared output helpers ─────────────────────────────────────────────────


def _fail(exc: HomeError) -> NoReturn:
    ch.error(_esc(str(exc)))
    if exc.hint:
        ch.dim(_esc(exc.hint))
    raise typer.Exit(exc.exit_code)


def _json_out(data: Any, *, indent: int | None = 2) -> None:
    ch.emit_json(data, indent=indent)


def _load_devices() -> list[Device]:
    try:
        return inventory.load()
    except HomeError as exc:
        _fail(exc)


def _mapping(items: list[str] | None, label: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for item in items or []:
        key, separator, value = str(item).partition("=")
        if not separator or not key.strip() or not value.strip():
            raise UsageError(f"--{label} expects key=value, got {item!r}",
                             f"e.g. --{label} brightness=2")
        result[key.strip()] = value.strip()
    return result


def _int_mapping(items: list[str] | None, label: str) -> dict[str, int]:
    result: dict[str, int] = {}
    for key, value in _mapping(items, label).items():
        try:
            result[key] = int(value)
        except ValueError as exc:
            raise UsageError(f"--{label} {key} must be a whole number, got {value!r}",
                             f"e.g. --{label} brightness=10") from exc
    return result


def _readiness_line() -> str:
    cells: list[str] = []
    for state in provider_registry.readiness():
        mark = "[green]●[/green]" if state.ready else "[dim]○[/dim]"
        cells.append(f"{mark} {state.provider}")
    return "  ".join(cells)


def _finish(message: str, *, json_data: Any = None, json_out: bool = False,
            hint: str = "") -> None:
    if json_out:
        _json_out(json_data if json_data is not None else {"ok": True})
        return
    ch.success(_esc(message))
    if hint:
        ch.dim(_esc(hint))


# ── inventory views ──────────────────────────────────────────────────────


def _address_cell(device: Device) -> str:
    if device.entity_id:
        return device.entity_id
    if device.address:
        return device.address
    if device.dev_id:
        return device.dev_id
    return "—"


def _device_table(devices: list[Device]) -> None:
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("ID", style="bold", no_wrap=True)
    table.add_column("Name")
    table.add_column("Room", no_wrap=True)
    table.add_column("Kind", no_wrap=True)
    table.add_column("Provider", no_wrap=True)
    table.add_column("Address / entity", no_wrap=True)
    table.add_column("Capabilities")
    for device in devices:
        table.add_row(
            _esc(device.id),
            _esc(device.name),
            _esc(device.room) or "[dim]—[/dim]",
            _esc(device.kind),
            _esc(device.provider),
            _esc(_address_cell(device)),
            _esc(", ".join(device.capabilities)) or "[dim]—[/dim]",
        )
    ch.console.print(table)


def _reach_cell(row: dict[str, Any]) -> str:
    if row.get("ok"):
        return "[green]● reachable[/green]"
    if not row.get("ready"):
        return "[dim]○ not configured[/dim]"
    return "[red]✗ unreachable[/red]"


def _state_cell(row: dict[str, Any]) -> str:
    if not row.get("ok"):
        return "[dim]—[/dim]"
    attributes = (row.get("state") or {}).get("attributes") or {}
    parts: list[str] = []
    power = str(row.get("power") or "unknown")
    parts.append({"on": "[green]on[/green]", "off": "[dim]off[/dim]",
                  "unknown": "[dim]?[/dim]"}.get(power, _esc(power)))
    for key, suffix in (("brightness_pct", "%"), ("color_temp_kelvin", "K"),
                        ("target_temp", "°"), ("current_temp", "°"),
                        ("humidity", "%"), ("battery", "%"), ("volume", "")):
        if key in attributes and attributes[key] is not None:
            value = attributes[key]
            if key == "volume":
                value = f"{round(float(value) * 100)}%"
            elif isinstance(value, float):
                value = round(value, 1)
            parts.append(f"{_esc(value)}{suffix}")
    for key in ("mode", "fan", "status"):
        if attributes.get(key) not in (None, ""):
            parts.append(_esc(attributes[key]))
    if str(row.get("kind")) in ("washer", "dryer", "dishwasher"):
        if attributes.get("label"):
            parts.append(_esc(attributes["label"]))
        if attributes.get("remaining") not in (None, "", "—"):
            parts.append(f"left {_esc(attributes['remaining'])}")
        if attributes.get("course"):
            parts.append(_esc(attributes["course"]))
    return " · ".join(parts)


def _next_cell(row: dict[str, Any]) -> str:
    if not row.get("ready"):
        return "[yellow]configure provider[/yellow]"
    if not row.get("ok"):
        return "[cyan]check[/cyan]"
    if row.get("provider") == "manual":
        return "[cyan]add provider[/cyan]"
    return "[cyan]set[/cyan]"


def _status_table(rows: list[dict[str, Any]]) -> None:
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Device", style="bold")
    table.add_column("Room", no_wrap=True)
    table.add_column("Kind", no_wrap=True)
    table.add_column("Provider", no_wrap=True)
    table.add_column("Reach", no_wrap=True)
    table.add_column("State")
    table.add_column("Next step", no_wrap=True)
    for row in rows:
        table.add_row(_esc(row.get("device", "")), _esc(row.get("room", "")) or "[dim]—[/dim]",
                      _esc(row.get("kind", "")), _esc(row.get("provider", "")),
                      _reach_cell(row), _state_cell(row), _next_cell(row))
    ch.console.print(table)


def _snapshots(devices: list[Device]) -> list[dict[str, Any]]:
    """Read every device concurrently — one slow provider must not serialise the table."""
    if not devices:
        return []
    workers = max(1, min(8, len(devices)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(control.snapshot, devices))


def _provider_footer() -> None:
    ch.console.print(f"[dim]providers[/dim]  {_readiness_line()}")
    if not all(state.ready for state in provider_registry.readiness()):
        ch.dim("next: navig home providers  (shows exactly what each one needs)")


# ── scan ─────────────────────────────────────────────────────────────────


@app.command("scan")
def scan(
    subnet: list[str] = typer.Option(None, "--subnet", "-s",
                                     help="CIDR to sweep; repeatable."),
    all_subnets: bool = typer.Option(
        True, "--all-subnets/--no-all-subnets",
        help="Also scan every subnet the Livebox serves (its guest/IoT network)."),
    deep: bool = typer.Option(False, "--deep",
                              help="Longer waits, more ports, reverse DNS."),
    timeout: float = typer.Option(1.5, "--timeout", help="Seconds to wait for SSDP/mDNS."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Discover every reachable LAN, read-only: never writes the inventory.

    The Livebox can serve a second subnet for the guest/IoT network: the owner's smart
    devices live there, and a scan of this PC's own /24 never sees them. With the router
    password stored, both subnets are scanned by default.
    """
    explicit = [str(item).strip() for item in (subnet or []) if str(item).strip()]
    router_info: dict[str, Any] = {"available": False}
    if explicit:
        targets = list(explicit)
    else:
        targets = [cidr for cidr in [discovery.default_subnet()] if cidr]
        if all_subnets:
            router_info = router_module.detect_networks()
            for cidr in router_info.get("subnets") or []:
                if cidr not in targets:
                    targets.append(cidr)
    targets = list(dict.fromkeys(targets))
    if not targets:
        _fail(discovery.DiscoveryError(
            "could not determine a subnet to scan",
            "pass one explicitly: navig home scan --subnet 192.168.1.0/24"))
    try:
        hosts = discovery.scan_many(targets, deep=deep, ssdp_timeout=timeout,
                                    mdns_timeout=timeout)
    except HomeError as exc:
        _fail(exc)
    summary = discovery.summarize(hosts)
    networks = list(router_info.get("networks") or [])
    guest_networks = [network for network in networks if network.is_guest]
    if json_out:
        _json_out({"ok": True, "subnets": targets,
                   "subnet": targets[0] if targets else "",
                   "router": bool(router_info.get("available")),
                   "router_networks": [network.as_dict() for network in networks],
                   **summary, "hosts": [host.as_dict() for host in hosts]})
        return
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("IP", no_wrap=True)
    table.add_column("Host", no_wrap=True)
    table.add_column("Kind", no_wrap=True)
    show_provider = any(host.protocol for host in hosts)
    if show_provider:
        table.add_column("Provider", no_wrap=True)
    table.add_column("Seen")
    for host in hosts:
        row = [_esc(host.ip), _host_label(host), _esc(host.kind)]
        if show_provider:
            row.append(_esc(host.protocol) or "[dim]—[/dim]")
        row.append(_esc(", ".join(host.service_names())) or
                   ("this machine" if "this machine" in host.evidence else "[dim]—[/dim]"))
        table.add_row(*row)
    ch.console.print(table)
    ch.console.print(
        f"[dim]{', '.join(targets)}[/dim] · {summary['hosts']} host(s) · "
        f"{summary['iot_candidates']} smart-home candidate(s)"
    )
    for network in guest_networks:
        ch.console.print(
            f"[cyan]guest/IoT network detected[/cyan]  {_esc(network.subnet)}"
            f"  (SSID {_esc(network.ssid)})")
    if guest_networks:
        ch.dim("the smart devices live there — `navig home wifi join <ssid>` reaches them, "
               "then `navig home scan --all-subnets` sees them directly")
    elif all_subnets and not router_info.get("available"):
        reason = str(router_info.get("reason") or "no stored Livebox password")
        ch.dim(f"router networks unavailable ({reason[:100]}) — scanned local subnets only")
    if networks:
        ch.dim("networks: " + " · ".join(
            f"{network.kind} {network.ssid} {network.subnet}" for network in networks))
    lg_hosts = [host for host in hosts
                if host.protocol == "lg" or "lg innotek" in str(host.vendor or "").lower()]
    if lg_hosts:
        ch.dim("LG appliances are cloud-only: `navig home lg login --country FR`, then "
               "`navig home lg devices` and `navig home add \"Washer\" --provider lg "
               "--kind washer --dev-id <id>` (control needs NAVIG_LG_PAT)")
    if not summary["iot_candidates"]:
        ch.warning("no smart-home endpoint answered on the scanned LANs")
        ch.dim("Govee: turn LAN Control on per device; newer Govee SKUs are Matter — "
               "commission them via Home Assistant (`--provider ha`)")
        ch.dim("Home Assistant: install it (port 8123) — it becomes the universal bridge")
        ch.dim("Tuya/miIO: local devices need their key/token before they answer usefully")
        ch.dim("Alexa speakers do not expose a LAN API — route them through Home Assistant")
        ch.dim('add a device by hand: navig home add "Desk lamp" --provider govee --address <ip>')


def _host_label(host: discovery.Host) -> str:
    """One-line host label for the scan table; --json carries the full vendor string."""
    label = host.hostname or host.vendor
    if not label:
        return "[dim]—[/dim]"
    label = label.split(" (", 1)[0]
    if label == "private":
        label = "private MAC"
    return _esc(label if len(label) <= 30 else f"{label[:29]}…")


# ── inventory: list / add / remove / import ──────────────────────────────


@app.command("list")
def list_cmd(
    room: str = typer.Option("", "--room", "-r", help="Only this room."),
    kind: str = typer.Option("", "--kind", "-k", help="Only this kind."),
    provider: str = typer.Option("", "--provider", "-p", help="Only this provider."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """The inventory: what NAVIG is allowed to control."""
    devices = _load_devices()
    if room:
        devices = [d for d in devices if d.room.strip().lower() == room.strip().lower()]
    if kind:
        devices = [d for d in devices if d.kind == kind.strip().lower()]
    if provider:
        devices = [d for d in devices if d.provider == provider.strip().lower()]
    if json_out:
        _json_out({"ok": True, "count": len(devices), "devices": [d.as_dict() for d in devices],
                   "paths": paths.describe()})
        return
    if not devices:
        ch.warning("no devices in the inventory")
        ch.dim("import what Home Assistant already knows: navig home import --from ha")
        ch.dim('or add one by hand: navig home add "Desk lamp" --provider govee --address <ip>')
        return
    _device_table(devices)
    ch.dim(f"{len(devices)} device(s) · {paths.devices_path()}")
    ch.dim("next: navig home status  (live state)  ·  navig home scan  (discovery)")


@app.command("add")
def add(
    name: str = typer.Argument(..., help="Human name, e.g. \"Desk lamp\"."),
    device_id: str = typer.Option("", "--id", help="Stable id (derived from the name)."),
    room: str = typer.Option("", "--room", "-r"),
    kind: str = typer.Option("", "--kind", "-k",
                             help=f"One of: {', '.join(inventory.KINDS)}."),
    provider: str = typer.Option("manual", "--provider", "-p",
                                 help=f"One of: {', '.join(inventory.PROVIDERS)}."),
    address: str = typer.Option("", "--address", "-a", help="IP or ip:port."),
    entity_id: str = typer.Option("", "--entity-id",
                                  help="Home Assistant entity, e.g. light.desk."),
    dev_id: str = typer.Option("", "--dev-id", help="Cloud/device id (Govee, Tuya, miIO)."),
    token_env: str = typer.Option(
        "", "--token-env",
        help="Env var NAME holding the token/local key (never the value)."),
    model: str = typer.Option("", "--model", help="Govee SKU / model."),
    version: str = typer.Option("", "--version", help="Tuya protocol version, e.g. 3.3."),
    mac: str = typer.Option("", "--mac", help="MAC address (Broadlink)."),
    devtype: str = typer.Option("", "--devtype", help="Broadlink device type, e.g. 0x2712."),
    alarm: str = typer.Option("", "--alarm", help="Device slot, e.g. the Somneo alarm0."),
    capability: list[str] = typer.Option(None, "--capability",
                                         help="Repeatable; defaults from the kind."),
    dp: list[str] = typer.Option(None, "--dp", help="Repeatable Tuya mapping, e.g. brightness=2."),
    scale: list[str] = typer.Option(None, "--scale",
                                    help="Repeatable Tuya integer scale, e.g. brightness=10."),
    ir: list[str] = typer.Option(None, "--ir", help="Repeatable learned IR code, e.g. on=2600…."),
    notes: str = typer.Option("", "--notes"),
    replace: bool = typer.Option(False, "--replace",
                                 help="Replace an existing device with this id."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Add (or replace) one device in the inventory."""
    try:
        chosen_kind = kind.strip().lower() or _infer_kind(provider, entity_id,
                                                          name=name, model=model)
        if chosen_kind not in inventory.KINDS:
            raise UsageError(f"kind {chosen_kind!r} is not one of: {', '.join(inventory.KINDS)}")
        chosen_provider = provider.strip().lower()
        if chosen_provider not in inventory.PROVIDERS:
            raise UsageError(
                f"provider {chosen_provider!r} is not one of: "
                f"{', '.join(inventory.PROVIDERS)}")
        existing = {d.id for d in inventory.load()}
        chosen_id = device_id.strip() or inventory.slugify(name)
        if not device_id.strip() and chosen_id in existing and not replace:
            chosen_id = inventory.unique_id(chosen_id, existing)
        capabilities = [c.strip().lower() for c in (capability or []) if c.strip()]
        device = Device(
            id=chosen_id,
            name=name.strip(),
            room=room.strip(),
            kind=chosen_kind,
            provider=chosen_provider,
            address=address.strip(),
            entity_id=entity_id.strip(),
            dev_id=dev_id.strip(),
            token_env=token_env.strip(),
            model=model.strip(),
            version=version.strip(),
            mac=mac.strip(),
            devtype=devtype.strip(),
            alarm=alarm.strip(),
            capabilities=capabilities or inventory.infer_capabilities(chosen_kind),
            dps=_mapping(dp, "dp"),
            scale=_int_mapping(scale, "scale"),
            ir=_mapping(ir, "ir"),
            notes=notes.strip(),
        )
        try:
            inventory.add(device, replace=replace)
        except InventoryError as exc:
            # Invalid input is a usage error (exit 2), not a failed operation.
            raise UsageError(str(exc), exc.hint) from exc
    except HomeError as exc:
        _fail(exc)
    hint = (f"next: navig home status {device.id}"
            if device.provider != "manual"
            else "no control path yet — replace it with a real provider when you know the "
                 "brand: navig home add ... --id %s --replace --provider <p>" % device.id)
    _finish(f"added {device.id} — {device.kind} via {device.provider}",
            json_data={"ok": True, "device": device.as_dict(), "path": str(paths.devices_path())},
            json_out=json_out, hint=hint)


def _infer_kind(provider: str, entity_id: str, *, name: str = "",
                model: str = "") -> str:
    provider = provider.strip().lower()
    if provider == "govee":
        return "light"
    if provider == "somneo":
        return "light"
    if provider == "pjlink":
        return "media"
    if provider == "dreo":
        return "humidifier"
    if provider == "vesync":
        return "purifier"
    if provider == "lefant":
        return "vacuum"
    if provider == "lg":
        text = f"{name} {model}".lower()
        if "dish" in text:
            return "dishwasher"
        if "dryer" in text:
            return "dryer"
        return "washer"
    if entity_id:
        return inventory.kind_for_ha_entity(entity_id)
    return "other"


@app.command("remove")
def remove_cmd(
    device: str = typer.Argument(..., help="Device id."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Do not ask."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Remove one device from the inventory."""
    try:
        devices = inventory.load()
        found = inventory.find(device.strip(), devices)
        if not yes:
            typer.confirm(f"Remove {found.id} ({found.name}) from the inventory?", abort=True)
        removed = inventory.remove(found.id)
    except HomeError as exc:
        _fail(exc)
    _finish(f"removed {removed.id}", json_data={"ok": True, "removed": removed.as_dict()},
            json_out=json_out, hint="the device itself was not touched")


@app.command("import")
def import_cmd(
    source: str = typer.Option("auto", "--from", "-f",
                               help="auto|ha|govee|scan|file."),
    file: str = typer.Option("", "--file", help="YAML file to merge (with --from file)."),
    room: str = typer.Option("", "--room", "-r", help="Room to assign to imported devices."),
    replace: bool = typer.Option(False, "--replace", help="Update devices with the same id."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview without writing."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Import devices from Home Assistant, Govee, a LAN scan, or a YAML file."""
    try:
        imported, resolved_source = _import_candidates(source, file, room)
        devices = inventory.load()
        merged, result = inventory.merge(devices, imported, replace=replace)
        if not dry_run:
            inventory.save(merged)
    except HomeError as exc:
        _fail(exc)
    payload = {
        "ok": True,
        "source": resolved_source,
        "dry_run": dry_run,
        "added": [d.as_dict() for d in result.added],
        "updated": [d.as_dict() for d in result.updated],
        "skipped": [d.id for d in result.skipped],
    }
    if json_out:
        _json_out(payload)
        return
    if not imported:
        ch.warning(f"{resolved_source} returned no importable devices")
        ch.dim("check the provider's setup with `navig home providers`, or add one by hand")
        return
    verb = "would import" if dry_run else "imported"
    ch.success(f"{verb} {len(result.added)} device(s) from {resolved_source}"
               + (f" · {len(result.updated)} updated" if result.updated else ""))
    if result.skipped:
        ch.dim(f"{len(result.skipped)} already in the inventory (use --replace to update)")
    ch.dim("next: navig home list  ·  navig home status")


def _import_candidates(source: str, file: str, room: str) -> tuple[list[Device], str]:
    wanted = str(source or "auto").strip().lower()
    key = provider_base.govee_key()
    if wanted == "file":
        if not file:
            raise UsageError("--from file needs --file <path>",
                             "e.g. navig home import --from file --file devices.yaml")
        return inventory.load(file), f"file:{file}"
    if wanted in ("auto", "ha"):
        if ha_provider.configured():
            return inventory.from_ha_states(ha_provider.entities(), room=room), "Home Assistant"
        if wanted == "ha":
            raise NotConfigured("Home Assistant is not configured",
                                "set HA_URL and HA_TOKEN — see `navig home providers`")
    if wanted in ("auto", "govee"):
        found = govee_provider.lan_scan()
        imported = inventory.from_govee_lan(found)
        if key:
            imported += inventory.from_govee_cloud(govee_provider.cloud_devices(key))
        if imported or wanted == "govee":
            return imported, "Govee (LAN + cloud)" if key else "Govee LAN"
        if wanted == "govee":
            raise NotConfigured(
                "no Govee devices answered the LAN scan",
                "enable LAN Control per device in the Govee Home app, or set GOVEE_API_KEY "
                "to import through the developer API")
    if wanted in ("auto", "scan"):
        hosts = discovery.scan()
        return inventory.from_scan_hosts(hosts), "LAN scan"
    raise UsageError(f"unknown import source {source!r}", "one of: auto, ha, govee, scan, file")


# ── status ───────────────────────────────────────────────────────────────


@app.command("status")
def status_cmd(
    device: str = typer.Argument(None, help="One device (id, name or unique fragment)."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Reachability and state, per device, with per-provider readiness."""
    devices = _load_devices()
    if device:
        try:
            chosen = inventory.resolve(device, devices)
        except HomeError as exc:
            _fail(exc)
        row = control.snapshot(chosen)
        if json_out:
            _json_out({"ok": True, "device": row, "providers": [
                state.as_dict() for state in provider_registry.readiness()]})
            return
        _device_detail(chosen, row)
        return
    rows = _snapshots(devices)
    if json_out:
        _json_out({"ok": True, "count": len(rows), "devices": rows,
                   "providers": [state.as_dict() for state in provider_registry.readiness()],
                   "paths": paths.describe()})
        return
    if not devices:
        ch.warning("no devices in the inventory")
        ch.dim("import what Home Assistant knows: navig home import --from ha")
        ch.dim('or add one: navig home add "Desk lamp" --provider govee --address <ip>')
        _provider_footer()
        return
    _status_table(rows)
    reachable = sum(1 for row in rows if row.get("ok"))
    unready = sum(1 for row in rows if not row.get("ready"))
    ch.dim(f"{reachable}/{len(rows)} reachable"
           + (f" · {unready} need provider setup" if unready else ""))
    failures = [row for row in rows if not row.get("ok")]
    for row in failures[:3]:
        detail = row.get("error") or "unknown error"
        ch.dim(_esc(f"  {row['device']}: {str(detail)[:120]}"))
    _provider_footer()


def _device_detail(chosen: Device, row: dict[str, Any]) -> None:
    from rich.table import Table

    table = Table(box=None, show_header=False, padding=(0, 2))
    table.add_column("Field", style="dim", no_wrap=True)
    table.add_column("Value")
    table.add_row("id", _esc(chosen.id))
    table.add_row("name", _esc(chosen.name))
    table.add_row("room", _esc(chosen.room) or "—")
    table.add_row("kind", _esc(chosen.kind))
    table.add_row("provider", _esc(chosen.provider))
    table.add_row("address / entity", _esc(_address_cell(chosen)))
    if chosen.model:
        table.add_row("model", _esc(chosen.model))
    table.add_row("capabilities", _esc(", ".join(chosen.capabilities)) or "—")
    table.add_row("reach", _reach_cell(row))
    if row.get("ok"):
        table.add_row("state", _state_cell(row))
        attributes = (row.get("state") or {}).get("attributes") or {}
        for key, value in sorted(attributes.items()):
            table.add_row(f"  {_esc(key)}", _esc(value))
    elif row.get("error"):
        table.add_row("problem", _esc(str(row["error"])[:200]))
    if chosen.notes:
        table.add_row("notes", _esc(chosen.notes))
    ch.console.print(table)
    if row.get("hint"):
        ch.dim(_esc(str(row["hint"])))
    ch.dim(f"next: navig home set {_esc(chosen.id)} <key>=<value>  ·  "
           f"navig home providers")


# ── control ──────────────────────────────────────────────────────────────


def _resolve_target(target: str) -> Device:
    devices = _load_devices()
    try:
        return inventory.resolve(target, devices)
    except HomeError as exc:
        _fail(exc)


def _power_command(target: str, on: bool, json_out: bool) -> None:
    chosen = _resolve_target(target)
    try:
        payload = control.power(chosen, on)
    except HomeError as exc:
        _fail(exc)
    _finish(f"{chosen.name} {'on' if on else 'off'} — via {chosen.provider}",
            json_data=payload, json_out=json_out,
            hint=f"navig home status {chosen.id}")


@app.command("on")
def on_cmd(
    device: str = typer.Argument(..., help="Device id, name or unique fragment."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Turn one device on."""
    _power_command(device, True, json_out)


@app.command("off")
def off_cmd(
    device: str = typer.Argument(..., help="Device id, name or unique fragment."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Turn one device off."""
    _power_command(device, False, json_out)


@app.command("toggle")
def toggle_cmd(
    device: str = typer.Argument(..., help="Device id, name or unique fragment."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Flip one device (only where the provider can read its state first)."""
    chosen = _resolve_target(device)
    try:
        payload = control.toggle(chosen)
    except HomeError as exc:
        _fail(exc)
    _finish(f"{chosen.name} toggled — via {chosen.provider}", json_data=payload,
            json_out=json_out, hint=f"navig home status {chosen.id}")


@app.command("set")
def set_cmd(
    device: str = typer.Argument(..., help="Device id, name or unique fragment."),
    assignments: list[str] = typer.Argument(..., help="key=value pairs, e.g. brightness=40."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Set attributes: brightness, color, temp (K), target_temp, mode, fan, humidity, dp.<n>."""
    chosen = _resolve_target(device)
    try:
        command = control.parse_assignments(assignments)
        payload = control.settings(chosen, command)
    except HomeError as exc:
        _fail(exc)
    keys = ", ".join(sorted(command))
    _finish(f"{chosen.name}: set {keys} — via {chosen.provider}", json_data=payload,
            json_out=json_out, hint=f"navig home status {chosen.id}")


@app.command("vacuum")
def vacuum_cmd(
    device: str = typer.Argument(..., help="Vacuum device id."),
    action: str = typer.Argument(..., help=f"One of: {', '.join(control.VACUUM_ACTIONS)}."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Drive one robot vacuum: start, pause, stop, dock, spot, locate."""
    chosen = _resolve_target(device)
    try:
        payload = control.vacuum(chosen, action)
    except HomeError as exc:
        _fail(exc)
    _finish(f"{chosen.name}: {action} — via {chosen.provider}", json_data=payload,
            json_out=json_out, hint=f"navig home status {chosen.id}")


@app.command("climate")
def climate_cmd(
    device: str = typer.Argument(..., help="Climate device id."),
    action: str = typer.Argument(..., help=f"One of: {', '.join(control.CLIMATE_ACTIONS)}."),
    value: str = typer.Argument(..., help="The value, e.g. 22 / cool / auto."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Set one climate field: temp <n>, mode <m>, fan <f>."""
    chosen = _resolve_target(device)
    try:
        payload = control.climate(chosen, action, value)
    except HomeError as exc:
        _fail(exc)
    _finish(f"{chosen.name}: {action}={value} — via {chosen.provider}", json_data=payload,
            json_out=json_out, hint=f"navig home status {chosen.id}")


# ── scenes ───────────────────────────────────────────────────────────────


@scene_app.command("list")
def scene_list(json_out: bool = typer.Option(False, "--json")) -> None:
    """Your scenes, and the ready-made ones for your devices."""
    try:
        scenes = scenes_mod.available(inventory.load())
    except HomeError as exc:
        _fail(exc)
    if json_out:
        _json_out({"ok": True, "count": len(scenes),
                   "scenes": [scene.as_dict() for scene in scenes],
                   "path": str(paths.scenes_path())})
        return
    if not scenes:
        ch.warning("no scenes yet: the ready-made ones need a light, a TV or a vacuum")
        ch.dim(f"create your own in {paths.scenes_path()} — a scene is a named list of steps")
        ch.dim('e.g. - name: movie  ·  steps: [{device: desk-lamp, set: {brightness: 20}}]')
        return
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Scene", style="bold", no_wrap=True)
    table.add_column("Label")
    table.add_column("Steps", no_wrap=True)
    table.add_column("What it does")
    table.add_column("Next step", no_wrap=True)
    for scene in scenes:
        table.add_row(_esc(scene.name), _esc(scene.label) or "[dim]—[/dim]",
                      str(len(scene.steps)), _esc(scene.description) or "[dim]—[/dim]",
                      f"[cyan]run {_esc(scene.name)}[/cyan]")
    ch.console.print(table)
    ch.dim(f"{len(scenes)} scene(s) · {paths.scenes_path()}")
    ch.dim("next: navig home scene run <name>  (add --dry-run to preview)")


@scene_app.command("run")
def scene_run(
    name: str = typer.Argument(..., help="Scene name (or a unique fragment)."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show the steps without running them."),
    keep_going: bool = typer.Option(False, "--keep-going", help="Do not stop at a failed step."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Run one scene, in order, across every provider."""
    try:
        devices = inventory.load()
        scenes = scenes_mod.available(devices)
        scene = scenes_mod.find(scenes, name)
        result = scenes_mod.run_scene(
            scene, devices, scenes=scenes, dry_run=dry_run, keep_going=keep_going)
    except HomeError as exc:
        _fail(exc)
    if json_out:
        _json_out(result.as_dict())
        return
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("#", no_wrap=True)
    table.add_column("Action", no_wrap=True)
    table.add_column("Target")
    table.add_column("Status", no_wrap=True)
    table.add_column("Detail")
    for step in result.steps:
        table.add_row(str(step.index), _esc(step.action), _esc(step.target),
                      "[green]✓[/green]" if step.ok else "[red]✗[/red]",
                      _esc(step.detail if step.ok else (step.error or "failed")))
    ch.console.print(table)
    prefix = "dry run — " if dry_run else ""
    if result.ok:
        ch.success(f"{prefix}{_esc(scene.name)}: {len(result.steps)} step(s) ok")
        ch.dim("next: navig home status")
        return
    ch.error(f"{prefix}{_esc(scene.name)}: {result.failures} step(s) failed")
    for step in result.steps:
        if not step.ok and step.hint:
            ch.dim(_esc(step.hint))
    raise typer.Exit(1)


# ── speech ───────────────────────────────────────────────────────────────


@app.command("speak")
def speak_cmd(
    text: str = typer.Argument(..., help="The sentence to speak."),
    room: str = typer.Option("", "--room", "-r", help="Only this room's speakers."),
    device: str = typer.Option("", "--device", "-d", help="One media player (id)."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show the routing without sending."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Speak a line through Home Assistant TTS, falling back to Telegram."""
    devices = _load_devices()
    try:
        payload = speech.speak(text, devices=devices, room=room, device_id=device,
                               dry_run=dry_run)
    except HomeError as exc:
        _fail(exc)
    if json_out:
        _json_out(payload)
        return
    if dry_run:
        plan = payload.get("would") or []
        ch.info(f"would speak {_esc(payload['text'])!r} through {len(plan)} channel(s)")
        for entry in plan:
            ch.dim(_esc(f"  {entry['channel']}  {entry['detail']}"))
        return
    delivered = payload.get("delivered") or []
    ch.success(f"spoke {_esc(payload['text'])!r} — {len(delivered)} channel(s)")
    for entry in delivered:
        ch.dim(_esc(f"  {entry['channel']}  {entry.get('detail', '')}"))
    for entry in payload.get("skipped") or []:
        ch.warning(_esc(f"{entry['channel']} skipped: {entry.get('error', '')}"))
    ch.dim("next: navig home watch --announce  (let the house speak for itself)")


# ── watch ────────────────────────────────────────────────────────────────


@app.command("watch")
def watch_cmd(
    interval: int = typer.Option(10, "--interval", "-i", min=1, max=3600,
                                 help="Seconds between polls."),
    announce: bool = typer.Option(False, "--announce",
                                  help="Speak each meaningful change (persona lines)."),
    once: bool = typer.Option(False, "--once", help="One snapshot, then exit."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Poll the house and announce meaningful changes. Ctrl+C stops it."""
    devices = _load_devices()
    watched = watch.watchable(devices)
    if not watched:
        ch.warning("nothing to watch — no light/switch/vacuum/climate/humidifier/media device")
        ch.dim("add devices with `navig home import --from ha` or `navig home add ...`")
        return
    voice = persona_mod.load()
    if announce:
        ready = [channel for channel in speech.channels(devices) if channel.ready]
        if not ready:
            _fail(NotConfigured(
                "--announce needs a speech channel, and none is ready",
                "Home Assistant TTS: navig config set homeassistant.tts_entity <tts.entity> · "
                "Telegram: set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID",
            ))
    rows = watch.snapshot(devices)
    if once:
        if json_out:
            _json_out({"ok": True, "once": True, "devices": watch.render_snapshot(rows)})
            return
        _status_table(list(rows.values()))
        ch.dim(f"{len(rows)} device(s) · baseline only — run without --once to watch changes")
        return
    if not json_out:
        ch.info(f"watching {len(rows)} device(s) every {interval}s — Ctrl+C stops")
    previous = rows
    tick = 0
    try:
        while True:
            time.sleep(interval)
            current = watch.snapshot(devices)
            events = watch.transitions(previous, current)
            announcements: list[dict[str, Any]] = []
            if events and announce:
                results = watch.announce(events, devices=devices, persona=voice)
                announcements = [result.as_dict() for result in results]
            if json_out:
                _json_out({
                    "ok": True,
                    "tick": tick,
                    "at": datetime.now().isoformat(timespec="seconds"),
                    "transitions": [event.as_dict() for event in events],
                    "announcements": announcements,
                }, indent=None)
            else:
                stamp = datetime.now().strftime("%H:%M:%S")
                for event in events:
                    ch.console.print(
                        f"[dim]{stamp}[/dim] [cyan]→[/cyan] {_esc(event.label())}")
                for result in announcements:
                    if result.get("error"):
                        ch.warning(_esc(f"could not speak that: {result['error']}"))
                    else:
                        ch.dim(_esc(f"  said: {result['line']}"))
            previous = current
            tick += 1
    except KeyboardInterrupt:
        if not json_out:
            ch.info("watch stopped")


# ── providers ────────────────────────────────────────────────────────────


@app.command("providers")
def providers_cmd(
    check: bool = typer.Option(False, "--check", help="Verify Home Assistant / Govee live."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Which providers can act, what each one needs, and the speech channels."""
    devices = _load_devices()
    states = provider_registry.readiness()
    if check:
        states = [_check_provider(state) for state in states]
    channels = speech.channels(devices)
    payload = {
        "ok": True,
        "providers": [state.as_dict() for state in states],
        "speech": [channel.as_dict() for channel in channels],
        "paths": paths.describe(),
    }
    if json_out:
        _json_out(payload)
        return
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Provider", style="bold", no_wrap=True)
    table.add_column("Status", no_wrap=True)
    table.add_column("Detail")
    table.add_column("Next step")
    for state in states:
        status = "[green]● ready[/green]" if state.ready else "[yellow]○ needs setup[/yellow]"
        table.add_row(_esc(state.provider), status, _esc(state.detail) or "—",
                      _esc(state.hint) or "[dim]—[/dim]")
    ch.console.print(table)
    speech_table = Table(box=None, show_header=True, padding=(0, 2))
    speech_table.add_column("Speech channel", style="bold", no_wrap=True)
    speech_table.add_column("Status", no_wrap=True)
    speech_table.add_column("Detail")
    speech_table.add_column("Next step")
    for channel in channels:
        status = "[green]● ready[/green]" if channel.ready else "[dim]○ —[/dim]"
        speech_table.add_row(_esc(channel.name), status, _esc(channel.detail) or "—",
                             _esc(channel.hint) or "[dim]—[/dim]")
    ch.console.print(speech_table)
    ch.dim("Govee: newer SKUs are Matter — commission them via Home Assistant "
           "(`--provider ha`); older lamps use LAN/Cloud (`navig lights`)")
    ch.dim(f"inventory  {paths.devices_path()}")
    ch.dim(f"scenes     {paths.scenes_path()}")
    ch.dim(f"persona    {paths.persona_path()}")


def _check_provider(state: provider_registry.Readiness) -> provider_registry.Readiness:
    """``providers --check``: one live call, reported honestly per provider."""
    if state.provider == "ha":
        if not ha_provider.configured():
            return state
        try:
            payload = ha_provider.check()
        except HomeError as exc:
            return provider_registry.Readiness("ha", False, f"unreachable: {exc}",
                                               exc.hint or "check HA_URL and HA_TOKEN")
        return provider_registry.Readiness(
            "ha", True, f"live: {payload.get('message', 'API running')}", "")
    if state.provider == "govee":
        key = provider_base.govee_key()
        if not key:
            return provider_registry.Readiness("govee", True, "LAN only (no cloud key)",
                                               "set GOVEE_API_KEY for state/scenes")
        try:
            devices = govee_provider.cloud_devices(key)
        except HomeError as exc:
            return provider_registry.Readiness("govee", False, f"cloud check failed: {exc}",
                                               "check GOVEE_API_KEY")
        return provider_registry.Readiness(
            "govee", True, f"LAN + cloud ({len(devices)} cloud device(s))", "")
    if state.provider in ("dreo", "vesync"):
        if not state.ready:
            return state
        from navig_home.providers import dreo as dreo_provider  # noqa: PLC0415
        from navig_home.providers import vesync as vesync_provider  # noqa: PLC0415

        module = dreo_provider if state.provider == "dreo" else vesync_provider
        try:
            payload = module.check()
        except HomeError as exc:
            return provider_registry.Readiness(
                state.provider, False, f"live check failed: {exc}",
                exc.hint or "check the account credentials")
        names = payload.get("names") or []
        detail = f"live: {payload.get('devices', 0)} device(s)"
        if names:
            detail += f" — {', '.join(names[:3])}"
        return provider_registry.Readiness(state.provider, True, detail, "")
    if state.provider in ("somneo", "pjlink"):
        if not state.ready:
            return state
        chosen = next((device for device in _load_devices()
                       if device.provider == state.provider), None)
        if chosen is None:
            return provider_registry.Readiness(
                state.provider, True,
                "ready — add a device to check it live",
                state.hint or f"navig home add ... --provider {state.provider}")
        from navig_home import providers as providers_module  # noqa: PLC0415

        try:
            live = providers_module.state(chosen)
        except HomeError as exc:
            return provider_registry.Readiness(
                state.provider, False, f"unreachable: {exc}",
                exc.hint or f"check {chosen.id}'s address")
        return provider_registry.Readiness(
            state.provider, True,
            f"live: {chosen.id} · {live.get('power', 'unknown')}", "")
    if state.provider == "lg":
        if not state.ready:
            return state
        from navig_home.providers import lg as lg_provider  # noqa: PLC0415

        try:
            payload = lg_provider.check()
        except HomeError as exc:
            return provider_registry.Readiness(
                "lg", False, f"live check failed: {exc}",
                exc.hint or "sign in with `navig home lg login` or set NAVIG_LG_PAT")
        return provider_registry.Readiness(
            "lg", True, f"live: {payload.get('message', 'signed in')}", "")
    return state


if __name__ == "__main__":  # pragma: no cover - convenience for `python -m`
    from navig_sdk.cli import run

    run(app, CMD)
