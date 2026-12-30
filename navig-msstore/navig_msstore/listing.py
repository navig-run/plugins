"""Listing audit: which app loses the most money to a weak Store page?

Joins what the Store shows today (screenshots, captions, support and website links, trailer,
description) with the funnel from the sales ledger. ``stake`` is the funnel's headroom weighted
by how much of the listing is defective: a ranking device, not a forecast.

A screenshot that is almost entirely black reads as a broken or empty app in the Store grid,
so ``--check-shots`` (the published ones) and ``--screenshots`` (a local folder, before an
upload) measure the share of near-black pixels. Both need Pillow.
"""

from __future__ import annotations

import io
import json
import re
from pathlib import Path
from typing import Any

from navig_msstore import storepages

#: A pixel darker than this (0-255) counts as black.
BLACK_LEVEL = 12
#: An image with at least this share of black pixels is "near black".
DARK_LIMIT_PCT = 95.0
_FILE_NAME_CAPTION = re.compile(r"^[\w-]*\d[\w-]*(\.(png|jpe?g))?$", re.I)

#: finding -> weight in the defect score
WEIGHTS = {
    "no support link": 2,
    "no website link": 2,
    "screenshots without caption": 2,
    "captions look like file names": 1,
    "near-black screenshot": 2,
    "no trailer": 1,
    "fewer than 8 screenshots": 1,
    "short description under 40 characters": 1,
}


class PillowMissing(RuntimeError):
    pass


def darkness(image_bytes: bytes) -> dict[str, float]:
    """Mean brightness and the share of near-black pixels of one image."""
    try:
        from PIL import Image
    except ImportError as exc:
        raise PillowMissing("checking screenshots needs Pillow: pip install Pillow") from exc
    with Image.open(io.BytesIO(image_bytes)) as image:
        small = image.convert("L").resize((200, 112))
        histogram = small.histogram()
    count = sum(histogram) or 1
    return {
        "mean": round(sum(level * n for level, n in enumerate(histogram)) / count, 1),
        "black_pct": round(sum(histogram[:BLACK_LEVEL]) / count * 100.0, 1),
    }


def check_folder(folder: Path, *, dark_limit: float = DARK_LIMIT_PCT) -> list[dict[str, Any]]:
    """Every PNG/JPEG in *folder*. An unreadable image is reported, not skipped."""
    out: list[dict[str, Any]] = []
    for path in sorted(folder.iterdir()):
        if path.suffix.lower() not in (".png", ".jpg", ".jpeg"):
            continue
        try:
            measured: dict[str, Any] = darkness(path.read_bytes())
        except PillowMissing:
            raise
        except Exception as exc:  # noqa: BLE001 — a broken file is a finding
            out.append({"name": path.name, "error": str(exc), "near_black": False})
            continue
        out.append({"name": path.name, **measured, "near_black": measured["black_pct"] >= dark_limit})
    return out


def listing_signals(product: dict[str, Any]) -> dict[str, Any]:
    local = (product.get("LocalizedProperties") or [{}])[0]
    shots = [i for i in local.get("Images") or [] if str(i.get("ImagePurpose") or "").lower() == "screenshot"]
    captions = [str(i.get("Caption") or "").strip() for i in shots]
    return {
        "title": local.get("ProductTitle") or local.get("ShortTitle"),
        "screenshots": len(shots),
        "screenshot_urls": [
            "https:" + i["Uri"] if str(i.get("Uri", "")).startswith("//") else i.get("Uri")
            for i in shots
            if i.get("Uri")
        ],
        "empty_captions": sum(1 for c in captions if not c),
        "file_name_captions": sum(1 for c in captions if c and _FILE_NAME_CAPTION.match(c)),
        "description_chars": len(local.get("ProductDescription") or ""),
        "short_description_chars": len(local.get("ShortDescription") or ""),
        "has_trailer": bool(local.get("Videos") or local.get("CMSVideos") or product.get("CMSVideos")),
        "support_url": bool(str(local.get("SupportUri") or "").strip()),
        "website_url": bool(str(local.get("PublisherWebsiteUri") or "").strip()),
        "modified": product.get("LastModifiedDate"),
    }


def findings(signals: dict[str, Any], near_black: int = 0) -> list[str]:
    checks = {
        "no support link": not signals["support_url"],
        "no website link": not signals["website_url"],
        "screenshots without caption": signals["empty_captions"],
        "captions look like file names": signals["file_name_captions"],
        "near-black screenshot": near_black,
        "no trailer": not signals["has_trailer"],
        "fewer than 8 screenshots": signals["screenshots"] < 8,
        "short description under 40 characters": signals["short_description_chars"] < 40,
    }
    return [name for name, hit in checks.items() if hit]


def audit_app(
    pid: str,
    name: str,
    funnel_row: dict[str, Any] | None,
    *,
    market: str = "US",
    check_shots: bool = False,
    dark_limit: float = DARK_LIMIT_PCT,
) -> dict[str, Any]:
    row: dict[str, Any] = {"product_id": pid, "name": name}
    for key in ("installs", "paid", "conversion_pct", "headroom_usd"):
        row[key] = (funnel_row or {}).get(key, 0)
    try:
        product = storepages.catalog_product(pid, market)
    except storepages.StorePageError as exc:
        return {**row, "error": str(exc), "findings": [], "score": 0, "stake_usd": 0.0}
    signals = listing_signals(product)
    urls = signals.pop("screenshot_urls")
    near_black = 0
    if check_shots:
        shots = []
        for number, url in enumerate(urls, 1):
            try:
                measured: dict[str, Any] = darkness(storepages.get_bytes(url))
            except PillowMissing:
                raise
            except Exception as exc:  # noqa: BLE001 — one image must not stop the audit
                shots.append({"number": number, "error": str(exc)})
                continue
            shots.append({"number": number, **measured})
            near_black += measured["black_pct"] >= dark_limit
            storepages.pause()
        row["shots"] = shots
    found = findings(signals, near_black)
    score = sum(WEIGHTS[f] for f in found)
    total = sum(w for f, w in WEIGHTS.items() if check_shots or f != "near-black screenshot")
    row["name"] = name or signals["title"]
    row.update(
        signals,
        findings=found,
        score=score,
        stake_usd=round(row["headroom_usd"] * score / total, 2),
    )
    return row


def run_audit(
    app_ids: list[str],
    *,
    ledger: Path | None = None,
    days: int = 365,
    market: str = "US",
    check_shots: bool = False,
    dark_limit: float = DARK_LIMIT_PCT,
) -> list[dict[str, Any]]:
    """Audit the given store ids, or every app in the ledger, ranked by money at stake."""
    from navig_msstore.funnel import LedgerUnavailable, build_funnel, load_ledger

    rows_by_id: dict[str, dict[str, Any]] = {}
    names: dict[str, str] = {}
    try:
        data = load_ledger(ledger)
    except LedgerUnavailable:
        if not app_ids:
            raise
    else:
        report = build_funnel(data["products"], data["rows"], days=days)
        rows_by_id = {a["external_id"]: a for a in report["apps"] if a.get("external_id")}
        names = {pid: a["app"] for pid, a in rows_by_id.items()}
    targets = app_ids or [pid for pid in names if len(pid) == 12]
    out = []
    for pid in targets:
        out.append(
            audit_app(
                pid, names.get(pid, ""), rows_by_id.get(pid),
                market=market, check_shots=check_shots, dark_limit=dark_limit,
            )
        )
        storepages.pause()
    out.sort(key=lambda r: (-r["stake_usd"], -r["installs"], -r["score"]))
    return out


def render(rows: list[dict[str, Any]], *, as_json: bool) -> None:
    import typer
    from rich.console import Console
    from rich.markup import escape
    from rich.table import Table

    if as_json:
        typer.echo(json.dumps(rows))
        return
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("App", no_wrap=True, max_width=34)
    table.add_column("Score", justify="right", no_wrap=True)
    table.add_column("Installs", justify="right", no_wrap=True)
    table.add_column("Conv", justify="right", no_wrap=True)
    table.add_column("Stake", justify="right", no_wrap=True)
    table.add_column("To fix")
    for r in rows:
        table.add_row(
            escape(str(r["name"] or r["product_id"])),
            str(r["score"]),
            f"{r['installs']:,}",
            f"{r['conversion_pct']:.2f} %",
            f"${r['stake_usd']:,.2f}",
            escape(r.get("error") or ", ".join(r["findings"]) or "nothing"),
        )
    Console().print(table)
    typer.echo("Stake = funnel headroom weighted by the defect score: a ranking, not a forecast.")
    if len(rows) == 1 and "error" not in rows[0]:
        r = rows[0]
        typer.echo(
            f"{r['screenshots']} screenshots · description {r['description_chars']:,} characters · "
            f"short description {r['short_description_chars']} · last modified {str(r['modified'])[:10]}"
        )
    for r in rows:
        for shot in r.get("shots", []):
            if len(rows) == 1:
                detail = shot.get("error") or f"mean {shot['mean']}, {shot['black_pct']} % black"
                typer.echo(f"  screenshot {shot['number']}: {detail}")
