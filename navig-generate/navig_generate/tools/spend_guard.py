"""A daily cap on paid image calls, and the ledger it is enforced from.

Every billed image request — generate, edit, a spent-default fallthrough, a script that
drives ``ImageGenerator`` directly — reserves its estimated price here BEFORE it is sent.
When the day's total would pass ``generate.daily_budget_usd`` the call is refused, so a
batch stops at the cap instead of draining the account.

Why it exists: on 2026-12-05 a Schema session's ``ensina_art.py`` painted every pose and
costume with Gemini Pro (two edits each, three in parallel, retrying rate limits) through
``ImageGenerator`` with ``save=False``. None of it reached the media library, nothing
reported a cost, and €31 went in one morning until the account answered 402.

Prices are list prices per image (USD, 2026-12) — an estimate, never a bill. A failed call
gives its reservation back. The ledger is one JSON line per call under the data dir, so it
is read by ``navig generate spend`` and survives restarts; the day is the local calendar day.
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from navig_sdk.host import data_dir

#: Estimated USD per image by provider id. 0 = not billed per image (local, a plan).
PRICES: dict[str, float] = {
    "gemini_pro": 0.14,  # gemini-3-pro-image, 1K/2K output (4K is 0.24)
    "gemini_flash": 0.04,  # gemini-2.5-flash-image
    "openai": 0.04,  # dall-e-3 standard
    "openai_gpt_image": 0.07,  # gpt-image, medium quality
    "recraft": 0.04,
    "stability": 0.04,
    "kontext": 0.04,  # flux-kontext-pro; max is priced from the model id below
    "local": 0.0,
    "elevenlabs": 0.0,
}
KONTEXT_MAX_PRICE = 0.08
DEFAULT_DAILY_BUDGET_USD = 10.0
BUDGET_KEY = "generate.daily_budget_usd"
BUDGET_ENV = "NAVIG_IMAGE_DAILY_BUDGET_USD"

_lock = threading.Lock()


class SpendCapError(RuntimeError):
    """The day's paid image calls would pass the configured cap."""


def ledger_path() -> Path:
    return data_dir() / "generate" / "image_spend.jsonl"


def price(provider: str, model: str | None = None) -> float:
    if provider == "kontext" and model and "kontext-max" in model:
        return KONTEXT_MAX_PRICE
    return PRICES.get(provider, 0.05)  # an unknown paid provider is never free


def daily_budget() -> float | None:
    """The cap in USD, or None when it is switched off (0 or a negative value)."""
    raw = os.environ.get(BUDGET_ENV)
    if raw is None:
        from navig_generate.tools.image_generation import _config_get  # noqa: PLC0415

        raw = _config_get(BUDGET_KEY)
    if raw is None or str(raw).strip() == "":
        return DEFAULT_DAILY_BUDGET_USD
    try:
        value = float(str(raw).strip())
    except ValueError:
        # A typo must not silently remove the cap: keep the default and say so.
        from navig_generate._compat import get_logger  # noqa: PLC0415

        get_logger(__name__).warning("%s=%r is not a number — using the default $%.2f cap",
                                     BUDGET_KEY, raw, DEFAULT_DAILY_BUDGET_USD)
        return DEFAULT_DAILY_BUDGET_USD
    return value if value > 0 else None


def _read(path: Path) -> list[dict[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    out = []
    for line in text.splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue  # a torn last line from a killed process
    return out


def entries(day: str | None = None) -> list[dict[str, Any]]:
    """Ledger rows, optionally only those of ``day`` (YYYY-MM-DD, local)."""
    rows = _read(ledger_path())
    return [r for r in rows if day is None or str(r.get("ts", "")).startswith(day)]


def spent_today() -> float:
    today = datetime.now().strftime("%Y-%m-%d")
    return round(sum(float(r.get("usd", 0)) for r in entries(today)), 4)


def _append(row: dict[str, Any]) -> None:
    path = ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def reserve(provider: str, count: int = 1, *, model: str | None = None,
            what: str = "generate") -> dict[str, Any] | None:
    """Book ``count`` images of ``provider`` against today's cap, or raise SpendCapError.

    Returns the booked row (hand it to :func:`refund` if the call fails), or None for a
    provider that is not billed per image."""
    usd = round(price(provider, model) * max(1, count), 4)
    if usd <= 0:
        return None
    with _lock:
        budget = daily_budget()
        already = spent_today()
        if budget is not None and already + usd > budget + 1e-9:
            raise SpendCapError(
                f"Daily image budget reached: about ${already:.2f} of ${budget:.2f} spent today, "
                f"and this {provider} {what} would add ${usd:.2f}. Nothing was sent.\n"
                f"  See where it went:  navig generate spend\n"
                f"  Raise the cap:      navig config set {BUDGET_KEY} <usd>   (0 = no cap)"
            )
        row = {"ts": datetime.now().isoformat(timespec="seconds"), "provider": provider,
               "model": model, "images": max(1, count), "usd": usd, "what": what,
               "pid": os.getpid(), "cwd": os.environ.get("NAVIG_INVOCATION_CWD") or os.getcwd()}
        _append(row)
    return row


def refund(row: dict[str, Any] | None) -> None:
    """Give a failed call's reservation back (a 402/429/400 is not billed)."""
    if not row:
        return
    with _lock:
        _append({**row, "ts": datetime.now().isoformat(timespec="seconds"),
                 "usd": -float(row["usd"]), "what": f"refund {row.get('what', '')}".strip()})
