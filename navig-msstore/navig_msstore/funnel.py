"""Store funnel — installs → paid → conversion → money, per app and per add-on.

`navig mstore sales` answers *what was bought*. This module answers the commercial
question behind it: **which app has demand it cannot convert, and how much money is
sitting in that gap?**

The data already exists on disk. The Partner-Center sync writes a read-only ledger
(`<data dir>/store/bizops.db`: tables ``project_products`` + ``product_revenue``) with,
per product per month, the units and the gross/net cents. Apps are free (units =
installs), add-ons are paid (units = sales), and an add-on points at its app through
``parent_external_id``. Nothing here writes, fetches or guesses: one read-only query,
one pure calculation, one table.

Why the ledger and not the sales history: the history file only covers windows the
daemon has actually polled (it is empty on a fresh install), while the ledger carries
eleven months of every product. The ledger is optional — a missing file is a clear
message, never a crash and never a zero row pretending to be data.

The math, stated once:

* ``conversion = paid units / installs`` — of everyone who installed the app, the share
  that bought an upgrade.
* ``revenue per 1,000 installs`` — the app's true unit economics, the number that makes
  two apps comparable regardless of size.
* ``headroom`` — installs × the gap between this app's conversion and the best
  converting app's, × a reference price. It is the money an app is leaving on the
  table *if* the best funnel can be replicated. It is a ranking device, not a forecast:
  an app with the best conversion has zero headroom by definition.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Any

#: Conversion needs a denominator worth dividing by; below this an app's rate is noise.
MIN_INSTALLS = 50
#: Reference price when an app has no paid unit of its own to average.
FALLBACK_PRICE_USD = 5.0


class LedgerUnavailable(RuntimeError):
    """The store ledger is not where it should be (or cannot be read)."""


def _norm_name(name: str) -> str:
    """App names collide across punctuation/case ("Gaze Ink" vs "gazeink"): compare
    the letters and digits only, so a duplicate listing is reported as one."""
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def ledger_path(explicit: Path | None = None) -> Path:
    """Where the Partner-Center ledger lives.

    Explicit argument first, then ``NAVIG_MSSTORE_LEDGER`` (tests and other machines),
    then the canonical data-dir location.
    """
    if explicit is not None:
        return Path(explicit)
    env = os.environ.get("NAVIG_MSSTORE_LEDGER")
    if env:
        return Path(env)
    from navig_sdk.host import data_dir

    return data_dir() / "store" / "bizops.db"


def load_ledger(path: Path | None = None) -> dict[str, Any]:
    """Read products + revenue rows from the ledger, read-only.

    Returns ``{"path": str, "products": {id: product}, "rows": [row, ...]}``.
    Raises :class:`LedgerUnavailable` when the file is missing or unreadable — a read
    failure must be visible, never an empty result that looks like "no sales".
    """
    target = ledger_path(path)
    if not target.exists():
        raise LedgerUnavailable(
            f"no store ledger at {target} — run the Partner Center sync "
            "(`navig mstore sales` / the store plugin) or pass --ledger <path>"
        )
    uri = f"file:{target.as_posix()}?mode=ro"
    try:
        con = sqlite3.connect(uri, uri=True)
        con.row_factory = sqlite3.Row
        # The store sync writes this ledger; wait out its write lock instead of failing.
        con.execute("PRAGMA busy_timeout=5000")
        try:
            products = {
                str(r["id"]): {
                    "id": str(r["id"]),
                    "external_id": r["external_id"],
                    "parent_external_id": r["parent_external_id"],
                    "name": r["name"],
                    "type": r["type"],
                }
                for r in con.execute(
                    "select id, external_id, parent_external_id, name, type from project_products"
                )
            }
            rows = [
                {
                    "product_id": str(r["product_id"]),
                    "period": str(r["period"]),
                    "units": int(r["units"] or 0),
                    "gross": round(float(r["gross_cents"] or 0) / 100.0, 4),
                    "net": round(float(r["net_cents"] or 0) / 100.0, 4),
                }
                for r in con.execute(
                    "select product_id, period, units, gross_cents, net_cents from product_revenue"
                )
            ]
        finally:
            con.close()
    except sqlite3.Error as exc:  # locked, corrupt, not a database
        raise LedgerUnavailable(f"cannot read the store ledger at {target}: {exc}") from exc
    return {"path": str(target), "products": products, "rows": rows}


def _month_range(days: int, today: dt.date) -> list[str]:
    """The ``YYYY-MM`` periods in the window, oldest first (today's month included)."""
    start = today - dt.timedelta(days=max(days, 1) - 1)
    months: list[str] = []
    year, month = start.year, start.month
    while (year, month) <= (today.year, today.month):
        months.append(f"{year:04d}-{month:02d}")
        month += 1
        if month == 13:
            year, month = year + 1, 1
    return months


def build_funnel(
    products: dict[str, dict[str, Any]],
    rows: list[dict[str, Any]],
    *,
    days: int = 365,
    today: dt.date | None = None,
    min_installs: int = MIN_INSTALLS,
) -> dict[str, Any]:
    """Pure calculation: ledger rows in, ranked funnel out. No I/O."""
    today = today or dt.date.today()
    months = _month_range(days, today)
    in_window = set(months)
    half = len(months) // 2 or 1
    first_half = set(months[:half])

    ext2id = {p["external_id"]: pid for pid, p in products.items() if p.get("external_id")}
    parent_of: dict[str, str | None] = {}
    for pid, p in products.items():
        ext = p.get("parent_external_id")
        parent_of[pid] = ext2id.get(ext) if ext else None

    apps: dict[str, dict[str, Any]] = {}
    for pid, p in products.items():
        if p["type"] == "app":
            apps[pid] = {
                "id": pid,
                "external_id": p.get("external_id"),
                "app": p["name"],
                "installs": 0,
                "installs_h1": 0,
                "installs_h2": 0,
                "paid": 0,
                "paid_h1": 0,
                "paid_h2": 0,
                "gross": 0.0,
                "net": 0.0,
                "addons": [],
            }

    orphans: list[str] = []
    addons: dict[str, dict[str, Any]] = {}
    for row in rows:
        pid = row["product_id"]
        if row["period"] not in in_window:
            continue
        product = products.get(pid)
        if product is None:
            continue
        if product["type"] == "app":
            app = apps.get(pid)
            if app is None:  # a paid app still has no add-on: its own units are sales
                continue
            app["installs"] += row["units"]
            app["installs_h1" if row["period"] in first_half else "installs_h2"] += row["units"]
            if row["gross"] > 0:  # a paid app: the same units are also sales
                app["paid"] += row["units"]
                app["gross"] += row["gross"]
                app["net"] += row["net"]
            continue
        parent = parent_of.get(pid)
        addon = addons.setdefault(
            pid,
            {
                "id": pid,
                "product": product["name"],
                "app_id": parent,
                "units": 0,
                "gross": 0.0,
                "net": 0.0,
                "first_period": row["period"],
                "last_period": row["period"],
            },
        )
        addon["units"] += row["units"]
        addon["gross"] = round(addon["gross"] + row["gross"], 4)
        addon["net"] = round(addon["net"] + row["net"], 4)
        addon["first_period"] = min(addon["first_period"], row["period"])
        addon["last_period"] = max(addon["last_period"], row["period"])
        app = apps.get(parent) if parent else None
        if app is None:
            if product["name"] not in orphans:
                orphans.append(product["name"])
            continue
        app["paid"] += row["units"]
        app["paid_h1" if row["period"] in first_half else "paid_h2"] += row["units"]
        app["gross"] = round(app["gross"] + row["gross"], 4)
        app["net"] = round(app["net"] + row["net"], 4)
        app["addons"].append(product["name"])

    # reference price: the blended price of everything that sold, so headroom is in USD
    total_paid = sum(a["paid"] for a in apps.values())
    total_gross = sum(a["gross"] for a in apps.values())
    ref_price = round(total_gross / total_paid, 2) if total_paid else FALLBACK_PRICE_USD

    ranked: list[dict[str, Any]] = []
    for app in apps.values():
        installs, paid = app["installs"], app["paid"]
        conv = (paid / installs * 100.0) if installs else 0.0
        ranked.append(
            {
                **{k: app[k] for k in ("id", "external_id", "app", "installs", "paid", "gross", "net")},
                "conversion_pct": round(conv, 2),
                "usd_per_1k_installs": round(app["gross"] / installs * 1000.0, 2) if installs else 0.0,
                "avg_price_usd": round(app["gross"] / paid, 2) if paid else 0.0,
                "conv_h1_pct": round(app["paid_h1"] / app["installs_h1"] * 100.0, 2) if app["installs_h1"] else 0.0,
                "conv_h2_pct": round(app["paid_h2"] / app["installs_h2"] * 100.0, 2) if app["installs_h2"] else 0.0,
                "installs_h1": app["installs_h1"],
                "installs_h2": app["installs_h2"],
                "addons": sorted(app["addons"]),
            }
        )

    eligible = [a for a in ranked if a["installs"] >= min_installs] or ranked
    best = max(eligible, key=lambda a: a["conversion_pct"], default={"app": None, "conversion_pct": 0.0})
    best_conv = float(best["conversion_pct"])
    for app in ranked:
        if app["installs"] >= min_installs and app["conversion_pct"] < best_conv:
            price = app["avg_price_usd"] or ref_price
            app["headroom_usd"] = round((best_conv - app["conversion_pct"]) / 100.0 * app["installs"] * price, 2)
        else:
            app["headroom_usd"] = 0.0

    ranked.sort(key=lambda a: (-a["gross"], -a["installs"]))
    addon_rows = sorted(addons.values(), key=lambda a: (-a["gross"], -a["units"]))

    total_installs = sum(a["installs"] for a in ranked)
    total_units = sum(a["paid"] for a in ranked)
    total_net = round(sum(a["net"] for a in ranked), 2)
    top_share = round(addon_rows[0]["gross"] / total_gross * 100.0, 1) if addon_rows and total_gross else 0.0

    # data hygiene that would otherwise quietly distort every number above. Both checks
    # run over the PRODUCT LIST, not over the revenue rows: a duplicate listing that has
    # sold nothing yet is exactly the one that will split a funnel invisibly.
    duplicates: list[str] = []
    product_names: dict[str, int] = {}
    for p in products.values():
        if p["type"] == "durable":
            product_names[p["name"]] = product_names.get(p["name"], 0) + 1
    duplicates.extend(f"{name} x{n}" for name, n in product_names.items() if n > 1)
    name_seen: dict[str, int] = {}
    for app in ranked:
        name_seen[_norm_name(app["app"])] = name_seen.get(_norm_name(app["app"]), 0) + 1
    duplicates.extend(f"{name} x{n} (apps)" for name, n in name_seen.items() if n > 1)
    unresolved = [
        p["name"]
        for p in products.values()
        if p["type"] != "app" and p.get("parent_external_id") and p["parent_external_id"] not in ext2id
    ]
    for name in unresolved:
        if name not in orphans:
            orphans.append(name)
    unpublished = [a["app"] for a in ranked if a["installs"] == 0]

    return {
        "window": {"days": days, "from": months[0], "to": months[-1]},
        "path": None,
        "totals": {
            "apps": len(ranked),
            "installs": total_installs,
            "paid_units": total_units,
            "conversion_pct": round(total_units / total_installs * 100.0, 2) if total_installs else 0.0,
            "gross_usd": round(total_gross, 2),
            "net_usd": total_net,
            "usd_per_1k_installs": round(total_gross / total_installs * 1000.0, 2) if total_installs else 0.0,
            "reference_price_usd": ref_price,
            "top_sku_share_pct": top_share,
        },
        "best_conversion": {"app": best["app"], "conversion_pct": best_conv},
        "apps": ranked,
        "addons": addon_rows,
        "orphan_addons": orphans,
        "duplicates": duplicates,
        "unpublished_apps": unpublished,
    }


def monthly(
    products: dict[str, dict[str, Any]],
    rows: list[dict[str, Any]],
    *,
    days: int = 365,
    today: dt.date | None = None,
    app_ids: list[str] | None = None,
    top: int = 12,
) -> dict[str, Any]:
    """Installs, paid units, conversion and price per unit, month by month.

    Apps are the ones named, else the *top* by gross over the window. Each month is the same
    calculation as the funnel, so a product that has left the ledger is simply not counted.
    """
    today = today or dt.date.today()
    whole = build_funnel(products, rows, days=days, today=today)
    if app_ids:
        chosen = [a for a in whole["apps"] if a["external_id"] in app_ids]
        missing = sorted(set(app_ids) - {a["external_id"] for a in chosen})
    else:
        chosen, missing = whole["apps"][:top], []
    months = _month_range(days, today)
    series: dict[str, list[dict[str, Any]]] = {a["id"]: [] for a in chosen}
    for month in months:
        report = build_funnel(products, [r for r in rows if r["period"] == month], days=days, today=today)
        for app in report["apps"]:
            if app["id"] in series:
                series[app["id"]].append(
                    {"month": month, **{k: app[k] for k in ("installs", "paid", "conversion_pct", "gross", "avg_price_usd")}}
                )
    return {
        "months": months,
        "apps": [{"external_id": a["external_id"], "app": a["app"], "series": series[a["id"]]} for a in chosen],
        "unknown_app_ids": missing,
    }


def _print_monthly(report: dict[str, Any]) -> None:
    from rich.console import Console
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("App", max_width=32)
    table.add_column("Month", no_wrap=True)
    table.add_column("Installs", justify="right", no_wrap=True)
    table.add_column("Paid", justify="right", no_wrap=True)
    table.add_column("Conv", justify="right", no_wrap=True)
    table.add_column("$/paid", justify="right", no_wrap=True)
    for app in report["apps"]:
        shown = [m for m in app["series"] if m["installs"] or m["paid"]]
        for index, m in enumerate(shown):
            table.add_row(
                app["app"] if index == 0 else "",
                m["month"],
                f"{m['installs']:,}",
                f"{m['paid']:,}",
                f"{m['conversion_pct']:.2f} %" if m["installs"] else "—",
                _money(m["avg_price_usd"]) if m["avg_price_usd"] else "—",
            )
        if not shown:
            table.add_row(app["app"], "[dim]no installs or sales[/dim]", "", "", "", "")
    Console().print(table)


# ── live source: Partner Center, no ledger needed ────────────────────────────


def rows_from_sales(sales: list[Any]) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Turn :class:`navig_msstore.sales.Sale` rows into the ledger shape.

    The ledger is a *snapshot*; a live read is what tells you whether this week's change
    moved anything. Same math either way: apps become ``type="app"`` products, add-ons
    become ``durable`` products pointing at their app, and rows aggregate into months.
    Partner Center reports gross only, so ``net`` is the Store-cut estimate (85 %).
    """
    products: dict[str, dict[str, Any]] = {}
    buckets: dict[tuple[str, str], dict[str, Any]] = {}
    for sale in sales:
        app_id = str(getattr(sale, "app_id", "") or "")
        product_id = str(getattr(sale, "product_id", "") or app_id)
        period = str(getattr(sale, "date", "") or "")[:7]
        if not app_id or len(period) != 7:
            continue  # unusable row: no app or no month to aggregate into
        products.setdefault(
            app_id,
            {
                "id": app_id,
                "external_id": app_id,
                "parent_external_id": None,
                "name": getattr(sale, "app_name", app_id) or app_id,
                "type": "app",
            },
        )
        if product_id != app_id:
            products.setdefault(
                product_id,
                {
                    "id": product_id,
                    "external_id": product_id,
                    "parent_external_id": app_id,
                    "name": getattr(sale, "product_name", product_id) or product_id,
                    "type": "durable",
                },
            )
        period = str(getattr(sale, "date", "") or "")[:7]
        if len(period) != 7:
            continue
        key = (product_id, period)
        row = buckets.setdefault(
            key,
            {"product_id": product_id, "period": period, "units": 0, "gross": 0.0, "net": 0.0},
        )
        row["units"] += int(getattr(sale, "quantity", 0) or 0)
        row["gross"] = round(row["gross"] + float(getattr(sale, "usd", 0.0) or 0.0), 4)
        row["net"] = round(row["gross"] * 0.85, 4)
    return products, list(buckets.values())


def load_live(days: int = 365) -> dict[str, Any]:
    """Read the same funnel straight from Partner Center (no ledger, no sync wait).

    Costs one paced API sweep over every app (~2 s per app). Read-only; nothing is
    stored. Raises :class:`LedgerUnavailable` when credentials do not resolve, so the
    caller can fall back to the ledger with a clear message instead of a traceback.
    """
    try:
        from navig_msstore.addons import _client
        from navig_msstore.sales import fetch_sales, list_apps
    except Exception as exc:  # noqa: BLE001 — the module is our own; a broken import is a message
        raise LedgerUnavailable(f"Partner Center reader unavailable: {exc}") from exc
    try:
        token = _client(None)
        apps = list_apps(token)
        sales = fetch_sales(token, apps, days=days, include_free=True)
    except Exception as exc:  # noqa: BLE001 — credentials/network: report, do not crash
        raise LedgerUnavailable(f"could not read Partner Center: {exc}") from exc
    products, rows = rows_from_sales(sales)
    return {"path": f"live Partner Center ({len(apps)} apps)", "products": products, "rows": rows}


# ── CLI: `navig mstore funnel` ───────────────────────────────────────────────


def _money(value: float) -> str:
    return f"${value:,.2f}"


def funnel_cmd(
    *,
    ledger: Path | None = None,
    days: int = 365,
    as_json: bool = False,
    top: int = 12,
    live: bool = False,
    by_month: bool = False,
    app_ids: list[str] | None = None,
) -> None:
    """Print the install→paid funnel per app, ranked by money and by headroom."""
    import typer

    if live:
        typer.echo(f"Reading Partner Center ({days} days, paced ~2 s per app)…", err=True)
        try:
            data = load_live(days=days)
        except LedgerUnavailable as exc:
            typer.secho(str(exc), fg=typer.colors.RED, err=True)
            raise typer.Exit(1)
    else:
        try:
            data = load_ledger(ledger)
        except LedgerUnavailable as exc:
            typer.secho(str(exc), fg=typer.colors.RED, err=True)
            raise typer.Exit(1)
    if by_month:
        report = monthly(data["products"], data["rows"], days=days, app_ids=app_ids, top=top)
        report["source"] = "live Partner Center (gross includes tax)" if live else "ledger (gross ex-tax)"
        if as_json:
            typer.echo(json.dumps(report))
        else:
            _print_monthly(report)
        if report["unknown_app_ids"]:
            typer.secho(
                "not among the account's apps: " + ", ".join(report["unknown_app_ids"]),
                fg=typer.colors.RED,
                err=True,
            )
            raise typer.Exit(1)
        return
    if app_ids:
        typer.secho("--app works with --monthly", fg=typer.colors.RED, err=True)
        raise typer.Exit(2)
    report = build_funnel(data["products"], data["rows"], days=days)
    report["path"] = data["path"]
    # Two sources, two money bases: Partner Center's acquisition rows report gross
    # *including* tax, the ledger reports credited revenue *excluding* it. Conversion is
    # identical on both; dollars are not — so the source travels with the report.
    report["source"] = "live-partner-center (gross includes tax)" if live else "ledger (gross ex-tax)"

    if as_json:
        typer.echo(json.dumps(report, indent=2))
        return

    totals = report["totals"]
    typer.echo(
        f"{totals['apps']} apps · {totals['installs']:,} installs · {totals['paid_units']:,} paid "
        f"({totals['conversion_pct']:.2f} %) · {_money(totals['gross_usd'])} gross "
        f"({_money(totals['usd_per_1k_installs'])} per 1k installs) · top SKU "
        f"{totals['top_sku_share_pct']:.1f} % of revenue"
    )

    try:
        from rich.console import Console
        from rich.table import Table
    except ImportError:  # plain output without rich
        for app in report["apps"][:top]:
            typer.echo(
                f"  {app['app']:<32} {app['installs']:>6} inst  {app['paid']:>4} paid  "
                f"{app['conversion_pct']:>5.2f}%  ${app['gross']:>8.2f}  headroom ${app['headroom_usd']:>9.2f}"
            )
        return

    console = Console()
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("App", no_wrap=True)
    table.add_column("Installs", justify="right", no_wrap=True)
    table.add_column("Paid", justify="right", no_wrap=True)
    table.add_column("Conv", justify="right", no_wrap=True)
    table.add_column("Gross", justify="right", no_wrap=True)
    table.add_column("$/1k inst", justify="right", no_wrap=True)
    table.add_column("Headroom", justify="right", no_wrap=True)
    for app in report["apps"][:top]:
        table.add_row(
            app["app"][:40],
            f"{app['installs']:,}",
            f"{app['paid']:,}",
            f"{app['conversion_pct']:.2f} %",
            _money(app["gross"]),
            _money(app["usd_per_1k_installs"]),
            _money(app["headroom_usd"]) if app["headroom_usd"] else "[dim]—[/dim]",
        )
    console.print(table)

    best = report["best_conversion"]
    winners = sorted((a for a in report["apps"] if a["headroom_usd"] > 0), key=lambda a: -a["headroom_usd"])[:3]
    typer.echo(
        f"Best conversion: {best['app'] or '—'} at {best['conversion_pct']:.2f} % "
        f"(reference price {_money(totals['reference_price_usd'])}/paid unit)."
    )
    if winners:
        typer.echo("Headroom ranked (money locked behind a conversion gap):")
        for app in winners:
            typer.echo(f"  {app['app'][:40]:<40} {_money(app['headroom_usd'])} over {app['installs']:,} installs")
    problems = report["orphan_addons"] + report["duplicates"]
    if problems:
        typer.echo("Data quality: " + ", ".join(problems) + " — fix before trusting per-SKU numbers.")
    if report["unpublished_apps"]:
        shown = ", ".join(report["unpublished_apps"][:6])
        more = "" if len(report["unpublished_apps"]) <= 6 else f" (+{len(report['unpublished_apps']) - 6} more)"
        typer.echo(f"No installs in the window: {shown}{more} — distribution problem, not a conversion one.")
    typer.echo(
        "Next: pick the app with the largest headroom and fix its listing/upsell first "
        "(navig mstore funnel --json for the full numbers)."
    )
    if live:
        typer.echo(
            "Source: Partner Center, gross INCLUDES tax; the ledger reports gross ex-tax. "
            "Compare conversion across sources, not dollars."
        )

