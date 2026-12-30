"""Projects-hub link card: a project folder's Microsoft Store app and its recent sales.

A project is linked when it holds ``store/identity.json`` with a ``storeProductId``
(written by ``navig msstore configure``) — no guessing by name. The card reads the
local sales history only; it never calls Microsoft.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import time
from pathlib import Path
from typing import Any

_log = logging.getLogger(__name__)
_HISTORY_TTL = 30.0
_history_cache: tuple[float, dict[str, Any]] | None = None


def _history() -> dict[str, Any]:
    global _history_cache
    now = time.monotonic()
    if _history_cache and now - _history_cache[0] < _HISTORY_TTL:
        return _history_cache[1]
    from navig_msstore.sales import load_history

    try:
        data = load_history()
    except Exception:  # noqa: BLE001 — a locked history file just means no numbers this time
        data = {"rows": {}}
    _history_cache = (now, data)
    return data


def store_card(project_path: str, space_id: str) -> dict[str, Any] | None:
    ident_path = Path(project_path) / "store" / "identity.json"
    if not ident_path.is_file():
        return None
    try:
        ident = json.loads(ident_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    pid = str(ident.get("storeProductId") or "").strip()
    if not pid:
        return None
    rows = [
        r
        for r in (_history().get("rows") or {}).values()
        # Free installs are in the history now; they are demand, and this card's
        # "Sales (30d)" would otherwise report 40 downloads as 40 sales at $0.00.
        if r.get("app_id") == pid and r.get("paid") is not False
    ]
    since = (dt.date.today() - dt.timedelta(days=30)).isoformat()
    recent = [r for r in rows if str(r.get("date") or "") >= since]
    units_30 = sum(int(r.get("quantity") or 0) for r in recent)
    usd_30 = round(sum(float(r.get("usd") or 0) for r in recent), 2)
    usd_all = round(sum(float(r.get("usd") or 0) for r in rows), 2)
    name = next((r.get("app_name") for r in rows if r.get("app_name")), None) or ident.get("displayName") or pid
    return {
        "title": f"Microsoft Store · {name}",
        "summary": (f"{units_30} sale(s) · ${usd_30:,.2f} in 30 days" if rows
                    else "Linked — no sales recorded yet"),
        "metrics": [
            {"id": "sales_30d", "label": "Sales (30d)", "value": units_30},
            {"id": "revenue_30d", "label": "Revenue (30d)", "value": usd_30, "unit": "USD"},
            {"id": "revenue_total", "label": "Revenue (tracked)", "value": usd_all, "unit": "USD"},
        ],
        "store_product_id": pid,
        "href": "apps/sales",
        "match": "store",
    }


def signing_card(project_path: str, space_id: str) -> dict[str, Any] | None:
    """Projects-hub card: read-only Windows signing state for a project that has a policy.

    Only projects that carry a signing policy (packaging/signing/policy.json, signing/…,
    release/signing/…) produce a card — no guessing by name. Read-only: the shared signing
    module never signs, exports keys or touches a trust store.
    """
    from navig_msstore.signing import cached_status, find_policy

    if find_policy(project_path) is None:
        return None
    status = cached_status(project_path)
    identity = status.get("identity") or {}
    policy = status.get("policy") or {}
    readiness = status.get("readiness") or {}
    product = identity.get("product") or {}
    publisher = identity.get("publisher") or {}
    tauri = identity.get("tauri") or {}
    artifacts = status.get("artifacts") or []
    certificates = status.get("certificates") or []

    name = product.get("displayName") or tauri.get("productName") or Path(project_path).name
    state = str(readiness.get("state") or "UNKNOWN").replace("_", " ")
    publisher_name = publisher.get("displayName") or tauri.get("publisher") or "(publisher unknown)"

    if certificates:
        cert = certificates[0]
        remaining = cert.get("remainingDays")
        kind = "development" if cert.get("isDevelopment") else "production"
        cert_label = "expired" if cert.get("expired") else f"{kind}, {remaining} day(s) left"
    else:
        cert_label = "none enrolled"

    if artifacts:
        artifact = artifacts[0]
        package_label = f"{artifact.get('classification')} ({artifact.get('file')})"
    else:
        package_label = "no built package"

    store_label = identity.get("storeProductId") or "not reserved"
    enforcement = "enforced" if policy.get("enforced") else "certificate not enrolled"
    summary = f"{state} · {publisher_name} · {enforcement}"
    blockers = readiness.get("blockers") or []
    return {
        "title": f"Windows signing · {name}",
        "summary": summary if not blockers else f"{summary} — {blockers[0]}",
        "metrics": [
            {"id": "signing_status", "label": "Signing", "value": state},
            {"id": "publisher", "label": "Publisher", "value": publisher_name},
            {"id": "certificate", "label": "Certificate", "value": cert_label},
            {"id": "package", "label": "Latest package", "value": package_label},
            {"id": "store", "label": "Microsoft Store", "value": store_label},
        ],
        "match": "policy",
    }
