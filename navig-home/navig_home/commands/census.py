"""`navig home census` / `why` — the merged device view (read-only)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import typer
from navig_sdk import console as ch

from navig_home import census, discovery, router
from navig_home.commands._common import esc, fail, json_out as _emit_json, load_devices
from navig_home.errors import HomeError

_CURATED = typer.Option(None, "--curated", help="JSON file of hand-kept, graded records.")
_ROUTER = typer.Option(True, "--router/--no-router", help="Read DHCP leases from the Livebox.")


def _collect(curated: Path | None, use_router: bool, live: bool,
             url: str) -> tuple[list[dict[str, Any]], list[str]]:
    notes: list[str] = []
    devices = load_devices()
    try:
        records = census.load_curated(curated) if curated else {}
    except HomeError as exc:
        fail(exc)
    leases: list[Any] = []
    if use_router:
        try:
            leases = router.read_leases(url).merged()
        except HomeError as exc:
            notes.append(f"router leases skipped: {exc}")
    alive = None
    swept = ""
    if live:
        swept = discovery.default_subnet()  # this machine's own /24, nothing wider
        if swept and not census.is_noise(swept.split("/")[0].rsplit(".", 1)[0] + ".1"):
            alive = discovery.ping_sweep(discovery.parse_subnet(swept))
        else:
            notes.append("ping sweep skipped: no private local subnet")
    rows = census.build(inventory=devices, curated=records, leases=leases,
                        arp=discovery.read_arp(), alive=alive, swept=swept)
    return rows, notes


def census_cmd(
    curated: Path = _CURATED,
    use_router: bool = _ROUTER,
    live: bool = typer.Option(False, "--live", help="Ping this machine's own /24."),
    new_only: bool = typer.Option(False, "--new", help="Only addresses nothing declares."),
    url: str = typer.Option(router.DEFAULT_URL, "--url", help="Router base URL."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Every device: inventory, router leases and ARP merged into one table."""
    rows, notes = _collect(curated, use_router, live, url)
    if new_only:
        rows = [row for row in rows if row["new"]]
    if json_out:
        _emit_json({"ok": True, "count": len(rows), "notes": notes, "devices": rows})
        return
    for line in notes:
        ch.warning(esc(line))
    if not rows:
        ch.warning("no devices match")
        return
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    for column in ("IP", "Name", "MAC", "State", "Access", "Ev", "Sources"):
        table.add_column(column, no_wrap=column != "Name")
    for row in rows:
        state = " ".join(filter(None, [row["state"], "new" if row["new"] else ""]))
        table.add_row(esc(row["ip"]), esc(row["name"] or "—"), esc(row["mac"] or "—"),
                      esc(state or "—"), esc(row["access"] or "—"),
                      esc(row["evidence"] or "—"), esc("+".join(row["sources"])))
    ch.console.print(table)
    ch.dim(f"{len(rows)} address(es) · next: navig home why <ip>")


def why_cmd(
    ip: str = typer.Argument(..., help="An address from `navig home census`."),
    curated: Path = _CURATED,
    use_router: bool = _ROUTER,
    url: str = typer.Option(router.DEFAULT_URL, "--url", help="Router base URL."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """What each source says about one address."""
    rows, notes = _collect(curated, use_router, False, url)
    row = next((item for item in rows if item["ip"] == ip), None)
    if json_out:
        _emit_json({"ok": row is not None, "notes": notes, "device": row})
    else:
        for line in notes:
            ch.warning(esc(line))
    if row is None:
        if not json_out:
            ch.error(f"{esc(ip)}: no source knows this address")
        raise typer.Exit(1)
    if json_out:
        return
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Source", no_wrap=True)
    table.add_column("Field", no_wrap=True)
    table.add_column("Value")
    for source, values in row["facts"].items():
        for key, value in values.items():
            table.add_row(esc(source), esc(key), esc(value))
    ch.console.print(table)
