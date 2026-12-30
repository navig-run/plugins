"""The public Store pages: what a buyer sees, read without any credential.

Three endpoints the Store's own clients use: the catalog (listing text, images, videos),
the storefront product (price per market) and the storefront search (who else answers a
search term). All are plain GETs, paced, and nothing is changed anywhere.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

_CATALOG = "https://displaycatalog.mp.microsoft.com/v7.0/products/{pid}?market={market}&languages={lang}&deviceFamily=Windows.Desktop"
_PRODUCT = "https://storeedgefd.dsx.mp.microsoft.com/v9.0/products/{pid}?market={market}&locale={locale}&deviceFamily=Windows.Desktop"
_SEARCH = "https://storeedgefd.dsx.mp.microsoft.com/v9.0/search?query={query}&market={market}&locale={locale}&deviceFamily=Windows.Desktop"

#: Seconds between two requests in a loop.
PAUSE_S = 0.4
TIMEOUT_S = 25


class StorePageError(RuntimeError):
    """A public Store page could not be read. ``status`` is 404 for a product that is not there."""

    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


def get_bytes(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "navig-msstore"})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        raise StorePageError(f"HTTP {exc.code}", exc.code) from None
    except OSError as exc:
        raise StorePageError(str(getattr(exc, "reason", exc))) from None


def _get_json(url: str) -> dict[str, Any]:
    try:
        data = json.loads(get_bytes(url).decode("utf-8"))
    except ValueError as exc:
        raise StorePageError(f"not JSON: {exc}") from None
    return data if isinstance(data, dict) else {}


def pause() -> None:
    time.sleep(PAUSE_S)


def default_locale(market: str) -> str:
    return {"DE": "de-DE", "FR": "fr-FR", "CH": "fr-CH", "GB": "en-GB", "CA": "en-CA"}.get(market, f"en-{market}")


def catalog_product(pid: str, market: str = "US", lang: str = "en-us") -> dict[str, Any]:
    product = _get_json(_CATALOG.format(pid=urllib.parse.quote(pid), market=market, lang=lang)).get("Product")
    if not product:
        raise StorePageError("not in the Store", 404)
    return product


def storefront_product(pid: str, market: str = "US") -> dict[str, Any]:
    url = _PRODUCT.format(pid=urllib.parse.quote(pid), market=market, locale=default_locale(market))
    return _get_json(url).get("Payload") or {}


def search(query: str, market: str = "US") -> list[dict[str, Any]]:
    url = _SEARCH.format(query=urllib.parse.quote(query), market=market, locale=default_locale(market))
    return (_get_json(url).get("Payload") or {}).get("SearchResults") or []


def known_products(*, apps: bool) -> list[tuple[str, str]]:
    """``(store id, name)`` of the account's apps (or add-ons) from the sales ledger."""
    from navig_msstore.funnel import load_ledger

    products = load_ledger()["products"].values()
    return sorted(
        {
            (p["external_id"], p["name"])
            for p in products
            if (p["type"] == "app") == apps and len(str(p["external_id"] or "")) == 12
        },
        key=lambda item: item[1].lower(),
    )
