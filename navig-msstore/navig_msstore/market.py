"""Who else answers a search, and what the add-on costs in each market. Public pages only."""

from __future__ import annotations

import json
import re
from typing import Any

from navig_msstore import storepages

DEFAULT_MARKETS = "US,GB,DE,FR,CH,CA"


def card(item: dict[str, Any], query: str) -> dict[str, Any]:
    def number(value: Any, kind: type) -> Any:
        try:
            return kind(value)
        except (TypeError, ValueError):
            return None

    return {
        "product_id": item.get("ProductId"),
        "title": item.get("Title"),
        "publisher": item.get("PublisherName"),
        "rating": number(item.get("AverageRating"), float),
        "ratings": number(item.get("RatingsCount"), int),
        "price": item.get("DisplayPrice"),
        "released": str(item.get("ReleaseDate") or "")[:10] or None,
        "modified": str(item.get("LastModifiedDate") or "")[:10] or None,
        "query": query,
    }


def competitors(
    queries: list[str], *, market: str = "US", own: set[str] | None = None, match: str | None = None
) -> dict[str, Any]:
    """Every distinct product the queries return, most rated first. A failed query is listed."""
    seen: dict[str, dict[str, Any]] = {}
    failed: dict[str, str] = {}
    for query in queries:
        try:
            results = storepages.search(query, market)
        except storepages.StorePageError as exc:
            failed[query] = str(exc)
            continue
        for rank, item in enumerate(results, 1):
            row = card(item, query)
            if row["product_id"] and row["product_id"] not in seen:
                row["rank"] = rank
                row["ours"] = row["product_id"] in (own or set())
                seen[row["product_id"]] = row
        storepages.pause()
    rows = sorted(seen.values(), key=lambda r: -(r["ratings"] or 0))
    if match:
        rows = [r for r in rows if r["ours"] or re.search(match, str(r["title"]), re.I)]
    return {"market": market, "queries": queries, "failed": failed, "products": rows}


def price_matrix(products: list[tuple[str, str]], markets: list[str]) -> list[dict[str, Any]]:
    """``[{product_id, name, prices: {market: {display, value} | {error}}}]``."""
    out = []
    for pid, name in products:
        prices: dict[str, dict[str, Any]] = {}
        title = name
        for market in markets:
            try:
                payload = storepages.storefront_product(pid, market)
                if not payload.get("DisplayPrice"):
                    prices[market] = {"error": "no price shown"}
                else:
                    prices[market] = {"display": payload["DisplayPrice"], "value": payload.get("Price")}
                    title = title or payload.get("Title") or ""
            except storepages.StorePageError as exc:
                prices[market] = {"error": str(exc)}
            storepages.pause()
        out.append({"product_id": pid, "name": title, "prices": prices})
    return out


def render_competitors(report: dict[str, Any], *, limit: int, as_json: bool) -> None:
    import typer
    from rich.console import Console
    from rich.markup import escape
    from rich.table import Table

    if as_json:
        typer.echo(json.dumps(report))
        return
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("App", no_wrap=True, max_width=44)
    table.add_column("Ratings", justify="right", no_wrap=True)
    table.add_column("Stars", justify="right", no_wrap=True)
    table.add_column("Price", no_wrap=True)
    table.add_column("Released", no_wrap=True)
    table.add_column("Publisher")
    for r in report["products"][:limit]:
        title = escape(str(r["title"]))
        table.add_row(
            f"[green]● {title}[/green]" if r["ours"] else title,
            "—" if r["ratings"] is None else f"{r['ratings']:,}",
            "—" if not r["rating"] else f"{r['rating']:.1f}",
            r["price"] or "—",
            r["released"] or "—",
            escape(str(r["publisher"] or "—")),
        )
    Console().print(table)
    typer.echo(f"{len(report['products'])} distinct product(s) in {report['market']} · ● is yours")
    for query, why in report["failed"].items():
        typer.secho(f"search {query!r} failed: {why}", fg=typer.colors.RED, err=True)


def render_prices(rows: list[dict[str, Any]], markets: list[str], *, as_json: bool) -> None:
    import typer
    from rich.console import Console
    from rich.markup import escape
    from rich.table import Table

    if as_json:
        typer.echo(json.dumps(rows))
        return
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Product", max_width=36)
    for market in markets:
        table.add_column(market, justify="right", no_wrap=True)
    for r in rows:
        cells = [escape(str(r["prices"][m].get("display") or "—")) for m in markets]
        table.add_row(escape(str(r["name"] or r["product_id"])), *cells)
    Console().print(table)
    errors = [f"{r['product_id']} {m}: {p['error']}" for r in rows for m, p in r["prices"].items() if "error" in p]
    if errors:
        typer.echo(f"— means not read ({len(errors)}): " + "; ".join(errors[:5]))
