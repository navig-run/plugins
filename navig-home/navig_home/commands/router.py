"""`navig home router` — the Orange Livebox DHCP truth tool.

Read-only toward the router: it authenticates with the owner-stored admin password and
lists what the box knows (leases, connected hosts). Nothing here changes the router's
configuration, and the password is never printed.
"""

from __future__ import annotations

import typer
from navig_sdk import console as ch

from navig_home import discovery, inventory, router
from navig_home.commands._common import esc, fail, json_out as _emit_json, load_devices
from navig_home.errors import HomeError, UsageError

router_app = typer.Typer(
    name="router",
    help="Orange Livebox: store the admin password once, then read every DHCP lease.",
    no_args_is_help=True,
    add_completion=False,
)

_URL = typer.Option(router.DEFAULT_URL, "--url", help="Router base URL.")
_POOL = typer.Option("all", "--pool",
                     help="all (default + guest — the guest pool is where IoT gear lives), "
                          "or one pool name.")
_ALL = typer.Option(False, "--all", help="Include inactive leases.")
_JSON = typer.Option(False, "--json")


@router_app.command("login")
def login_cmd(
    url: str = _URL,
    gui: bool = typer.Option(True, "--gui/--no-gui",
                             help="Show a password window (falls back to the terminal)."),
    json_out: bool = _JSON,
) -> None:
    """Verify the router admin password and store it owner-only."""
    try:
        payload = router.login(url=url, use_gui=gui)
    except HomeError as exc:
        fail(exc)
    if json_out:
        _emit_json(payload)
        return
    source = "the password window" if payload["source"] == "window" else payload["source"]
    ch.success(f"Livebox authenticated at {payload['router']} — password from {source}")
    ch.dim(f"stored owner-only at {payload['stored']} (never printed)")
    ch.dim("next: navig home router devices  (every lease + connected host)")


@router_app.command("devices")
def devices_cmd(
    url: str = _URL,
    pool: str = _POOL,
    all_leases: bool = _ALL,
    json_out: bool = _JSON,
) -> None:
    """List DHCP leases and connected hosts, with vendor and state."""
    try:
        snapshot = router.read_leases(url, pool=pool)
    except HomeError as exc:
        fail(exc)
    rows = snapshot.merged()
    if not all_leases:
        rows = [row for row in rows if row.active or row.reserved]
    hosts = {host.mac.upper(): host for host in snapshot.hosts}
    payload = snapshot.as_dict()
    payload["rows"] = [router.describe_lease(row, hosts.get(row.mac.upper()))
                       for row in rows]
    if json_out:
        _emit_json({"ok": True, **payload})
        return
    if not rows:
        ch.warning("the router reported no leases")
        ch.dim("check that the password is the admin one and the LAN pool is 'default'")
        return
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("IP", no_wrap=True)
    table.add_column("Host")
    table.add_column("MAC", no_wrap=True)
    table.add_column("Kind", no_wrap=True)
    table.add_column("Net", no_wrap=True)
    table.add_column("State", no_wrap=True)
    table.add_column("Lease", no_wrap=True)
    for row in rows:
        info = router.describe_lease(row, hosts.get(row.mac.upper()))
        state = ("[green]● active[/green]" if row.active
                 else "[dim]○ inactive[/dim]")
        if row.reserved:
            state += " [cyan]reserved[/cyan]"
        if info["randomised"]:
            state += " [dim]random MAC[/dim]"
        lease_cell = "—"
        if row.remaining_seconds and row.remaining_seconds > 0:
            lease_cell = f"{row.remaining_seconds // 3600}h" \
                         f"{(row.remaining_seconds % 3600) // 60:02d}m"
        net = row.pool or info["interface"] or "—"
        table.add_row(
            esc(row.ip),
            esc(info["host"]) or "[dim]—[/dim]",
            esc(row.mac) or "[dim]—[/dim]",
            esc(info["kind"]),
            esc(net),
            state,
            lease_cell,
        )
    ch.console.print(table)
    active = sum(1 for row in rows if row.active)
    pools = ", ".join(snapshot.pools) or pool
    ch.dim(f"{len(rows)} lease(s) · {active} active · pools {pools} · {snapshot.router}")
    if "guest" in (snapshot.pools or ()) and any(row.pool == "guest" for row in rows):
        ch.dim("guest-pool devices are on the IoT network (192.168.144.x) — NAVIG finds "
               "them through the router; `navig home scan --all-subnets` covers that LAN, "
               "and `navig home wifi join GuestIoT` reaches it when this PC is only on the "
               "private LAN")
    ch.dim("next: navig home router import --write  (map these to inventory candidates)")


@router_app.command("import")
def import_cmd(
    url: str = _URL,
    pool: str = _POOL,
    write: bool = typer.Option(False, "--write",
                               help="Merge the candidates into the inventory."),
    dry_run: bool = typer.Option(False, "--dry-run",
                                 help="Preview only (the default; explicit for clarity)."),
    all_leases: bool = _ALL,
    json_out: bool = _JSON,
) -> None:
    """Map DHCP leases to inventory candidates — preview first, never silently add."""
    if write and dry_run:
        fail(UsageError("--write and --dry-run contradict each other",
                        "drop one: preview is the default"))
    try:
        snapshot = router.read_leases(url, pool=pool)
    except HomeError as exc:
        fail(exc)
    rows = [row for row in snapshot.merged() if row.active or row.reserved or all_leases]
    hosts = {host.mac.upper(): host for host in snapshot.hosts}
    self_ips = tuple(discovery.local_ipv4_addresses())
    candidates = router.leases_to_devices(
        rows, router_ip="192.168.1.1", self_ips=self_ips, host_map=hosts,
        only_active=not all_leases)
    randomised = router.randomised_leases(rows)
    existing = load_devices()
    merged, result = inventory.merge(existing, candidates)
    if write and result.added:
        # Write BEFORE any output branch: --json must not report a write it skipped.
        inventory.save(merged)
    payload = {
        "ok": True,
        "router": snapshot.router,
        "dry_run": not write,
        "candidates": [device.as_dict() for device in candidates],
        "added": [device.as_dict() for device in result.added],
        "skipped": [device.id for device in result.skipped],
        "skipped_randomised": [lease.ip for lease in randomised],
    }
    if json_out:
        _emit_json(payload)
        return
    if not candidates:
        ch.warning("no DHCP lease is importable")
        ch.dim("the router listed only itself, this machine, randomised phone MACs, "
               "or inactive leases (use --all to include inactive)")
        return
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("ID", style="bold", no_wrap=True)
    table.add_column("Name")
    table.add_column("IP", no_wrap=True)
    table.add_column("MAC", no_wrap=True)
    table.add_column("Kind", no_wrap=True)
    table.add_column("Provider", no_wrap=True)
    for device in candidates:
        table.add_row(esc(device.id), esc(device.name), esc(device.address),
                      esc(device.mac), esc(device.kind), esc(device.provider))
    ch.console.print(table)
    if not write:
        ch.dim(f"preview only — {len(candidates)} candidate(s); "
               f"{len(result.skipped)} already inventoried")
        if randomised:
            ch.dim(f"{len(randomised)} randomised phone MAC(s) skipped "
                   "(reservations on those go stale)")
        ch.dim("next: navig home router import --write  (then fill in a real provider)")
        return
    if not result.added:
        ch.info("nothing new to import — the inventory already has these devices")
        return
    ch.success(f"imported {len(result.added)} device(s) from the Livebox DHCP")
    ch.dim("they are `manual` candidates: replace the provider when the brand is known")
    ch.dim("next: navig home list  ·  navig home scan")


@router_app.command("networks")
def networks_cmd(
    url: str = _URL,
    json_out: bool = _JSON,
) -> None:
    """SSIDs, bands, security and subnets the Livebox serves — never a key."""
    try:
        networks = router.read_networks(url)
        pools = router.read_subnets(url)
    except HomeError as exc:
        fail(exc)
    if json_out:
        _emit_json({"ok": True, "networks": [network.as_dict() for network in networks],
                  "subnets": pools})
        return
    if not networks:
        ch.warning("the router reported no Wi-Fi networks")
        ch.dim("check that Wi-Fi is enabled on the Livebox")
        return
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Network", no_wrap=True)
    table.add_column("SSID", no_wrap=True)
    table.add_column("Bands", no_wrap=True)
    table.add_column("Security", no_wrap=True)
    table.add_column("State", no_wrap=True)
    table.add_column("Subnet", no_wrap=True)
    for network in networks:
        table.add_row(
            "[cyan]guest[/cyan]" if network.is_guest else "private",
            esc(network.ssid),
            esc(", ".join(network.bands)),
            esc(network.security),
            "[green]● up[/green]" if network.state == "up" else f"[dim]○ {esc(network.state)}[/dim]",
            esc(network.subnet),
        )
    ch.console.print(table)
    ch.dim("subnets served: " + " · ".join(esc(subnet) for subnet in pools))
    guest = [network for network in networks if network.is_guest]
    for network in guest:
        ch.dim(f"the IoT devices live on {network.ssid} ({network.subnet}) — "
               f"`navig home wifi join {network.ssid}` reaches them")
    if guest:
        ch.dim("next: navig home scan --all-subnets  (the scan covers both LANs)")
    else:
        ch.dim("no guest network is enabled — IoT devices would be on the private LAN")


@router_app.command("wifi-key")
def wifi_key_cmd(
    url: str = _URL,
    network: str = typer.Option("all", "--network", help="private, guest or all."),
    reveal: bool = typer.Option(False, "--reveal", help="Print the key itself."),
    json_out: bool = _JSON,
) -> None:
    """Your own router's Wi-Fi keys, masked unless --reveal."""
    if network not in ("private", "guest", "all"):
        fail(UsageError("--network must be private, guest or all"))
    try:
        networks = router.read_networks(url)
    except HomeError as exc:
        fail(exc)
    chosen = [item for item in networks if network in ("all", item.kind)]
    rows = [{"network": item.kind, "ssid": item.ssid,
             "key": (item.passphrase if reveal else f"•••• ({len(item.passphrase)} chars)")
             if item.has_key else ""}
            for item in chosen]
    found = any(row["key"] for row in rows)
    if json_out:
        _emit_json({"ok": found, "revealed": reveal, "networks": rows})
    elif found:
        from rich.table import Table

        table = Table(box=None, show_header=True, padding=(0, 2))
        table.add_column("Network", no_wrap=True)
        table.add_column("SSID", no_wrap=True)
        table.add_column("Key", overflow="fold")
        for row in rows:
            table.add_row(esc(row["network"]), esc(row["ssid"]), esc(row["key"] or "—"))
        ch.console.print(table)
        if not reveal:
            ch.dim("next: add --reveal to print the key")
    else:
        ch.error("the router returned no Wi-Fi key for that selection")
        ch.dim("this firmware may not expose it; the key is on the router's sticker")
    if not found:
        raise typer.Exit(1)


@router_app.command("status")
def status_cmd(url: str = _URL, json_out: bool = _JSON) -> None:
    """Router model, firmware, uptime and internet link."""
    try:
        summary = router.read_summary(url)
    except HomeError as exc:
        fail(exc)
    if not summary:
        ch.error("the router returned no status")
        raise typer.Exit(1)
    if json_out:
        _emit_json({"ok": True, **summary})
        return
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Field", no_wrap=True)
    table.add_column("Value")
    for key, value in summary.items():
        table.add_row(esc(key), esc(value))
    ch.console.print(table)
    ch.dim("next: navig home router devices")
