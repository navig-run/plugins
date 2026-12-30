"""First look at a list of public websites: what can be observed from one request each.

For each site: does it answer, over HTTPS, with a healthy certificate and the usual transport
headers, how fast, what it says it runs on, and whether its home page links a legal notice and
a privacy page. One GET per site (plus its redirects), every hop SSRF-checked. Nothing is
logged in, submitted or collected about people.

A signal is an observation about one page at one moment, not a security assessment.
"""

from __future__ import annotations

import asyncio
import csv
import re
import time
from pathlib import Path
from typing import Any

from navig_devnet.crawl import DEFAULT_USER_AGENT, _get_checked, _resolve_policy
from navig_devnet.lookups import ssl_inspect

SLOW_MS = 2500
CERT_SOON_DAYS = 45
_LEGAL = ("mentions légales", "mentions legales", "mentions-legales", "legal notice", "legal-notice", "impressum", "imprint")
_PRIVACY = ("privacy", "confidentialité", "confidentialite", "données personnelles", "datenschutz", "rgpd", "gdpr")


def read_targets(path: Path) -> list[dict[str, str]]:
    """A CSV with a ``url`` column (other columns are kept), or one URL per line."""
    text = path.read_text(encoding="utf-8-sig")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.startswith("#")]
    if lines and "url" in [c.strip().lower() for c in lines[0].split(",")]:
        rows = []
        for row in csv.DictReader(lines):
            clean = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
            if clean.get("url"):
                rows.append(clean)
        return rows
    return [{"url": ln} for ln in lines]


def signals(row: dict[str, Any]) -> list[str]:
    status = row.get("status")
    if status is None:
        return ["unreachable"]
    out = []
    if status >= 400:
        out.append(f"http-error-{status}")
    https = str(row.get("final_url", "")).startswith("https://")
    if not https:
        out.append("no-https")
    if row.get("tls_error"):
        out.append("tls-invalid")
    elif isinstance(row.get("tls_days_left"), int) and row["tls_days_left"] <= CERT_SOON_DAYS:
        out.append(f"tls-expires-{row['tls_days_left']}d")
    if https and not row.get("hsts"):
        out.append("no-hsts")
    if https and not row.get("csp"):
        out.append("no-csp")
    # An error page says nothing about what the site links.
    if status < 400:
        if not row.get("legal_notice"):
            out.append("no-legal-notice")
        if not row.get("privacy_page"):
            out.append("no-privacy-mention")
    if row.get("elapsed_ms", 0) > SLOW_MS:
        out.append(f"slow-{int(row['elapsed_ms'])}ms")
    if row.get("powered_by"):
        out.append(f"stack:{row['powered_by'][:40]}")
    return out


async def _probe(client, target: dict[str, str], policy, timeout: float) -> dict[str, Any]:
    url = target["url"] if "://" in target["url"] else f"https://{target['url']}"
    row: dict[str, Any] = {**target, "url": url, "status": None, "final_url": url}
    started = time.perf_counter()
    try:
        response = await _get_checked(client, url, policy, timeout)
    except Exception as exc:  # noqa: BLE001 — a site that fails is the finding
        row["error"] = f"{type(exc).__name__}: {exc}"[:200]
    else:
        body = response.text[:400_000]
        low = body.lower()
        title = re.search(r"<title[^>]*>(.*?)</title>", body, re.I | re.S)
        row.update(
            status=response.status_code,
            final_url=str(response.url),
            server=response.headers.get("server", ""),
            powered_by=response.headers.get("x-powered-by", ""),
            hsts="strict-transport-security" in response.headers,
            csp="content-security-policy" in response.headers,
            legal_notice=any(k in low for k in _LEGAL),
            privacy_page=any(k in low for k in _PRIVACY),
            title=" ".join(title.group(1).split())[:120] if title else "",
        )
    row["elapsed_ms"] = round((time.perf_counter() - started) * 1000)
    return row


async def _certificate(row: dict[str, Any], allow_private: bool) -> None:
    if row["status"] is None or not row["final_url"].startswith("https://"):
        return
    host = row["final_url"].split("://", 1)[1].split("/", 1)[0].rsplit("@", 1)[-1]
    name, _, port = host.partition(":")
    try:
        cert = await asyncio.to_thread(ssl_inspect, name, int(port or 443), allow_private=allow_private)
    except Exception as exc:  # noqa: BLE001 — could not check is not the same as healthy
        row["tls_unchecked"] = str(exc)[:200]
        return
    row["tls_days_left"] = cert["days_left"]
    if not cert.get("verified", True):
        row["tls_error"] = cert.get("verify_error") or "verification failed"


async def _run(targets, *, allow_private: bool, timeout: float, transport=None) -> list[dict[str, Any]]:
    import httpx

    policy = _resolve_policy(allow_private)
    rows = []
    async with httpx.AsyncClient(
        follow_redirects=False, headers={"user-agent": DEFAULT_USER_AGENT}, transport=transport
    ) as client:
        for target in targets:  # one at a time: these are other people's servers
            row = await _probe(client, target, policy, timeout)
            await _certificate(row, allow_private)
            row["signals"] = signals(row)
            row["score"] = len([s for s in row["signals"] if not s.startswith("stack:")])
            rows.append(row)
    return sorted(rows, key=lambda r: (-r["score"], r["url"]))


def qualify(
    targets: list[dict[str, str]], *, allow_private: bool = False, timeout: float = 12.0, transport=None
) -> list[dict[str, Any]]:
    """Probe every target; the site with the most observed gaps comes first."""
    return asyncio.run(_run(targets, allow_private=allow_private, timeout=timeout, transport=transport))
