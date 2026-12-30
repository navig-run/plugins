"""Which sites is the user already signed into in their real browser?

``navig vault login discover`` answers that so the operator does not have to type each
site into ``navig vault login capture``. It reads the browser's cookie database — but only
the two PLAINTEXT columns, ``host_key`` and ``name``. Cookie VALUES are encrypted by Chrome
(App-Bound Encryption) and are never selected, decrypted or returned here; importing an
actual session is a separate, per-site, explicit step (``capture --from-chrome``, which
lets the real browser decrypt its own cookies for that ONE host).

The database is read from a byte-copy in a throwaway directory (the live file is held open
by the running browser and must never be locked or modified by us), opened read-only, and
the copy is deleted before returning — same discipline as
:func:`navig_browser.system_chrome.capture_existing_cookies`.

A site "looks signed in" when it holds an unexpired cookie whose NAME matches an
auth-session pattern (``session``, ``sid``, ``auth``, ``token``, ``logged_in``…) and is not
an analytics/ad cookie. That is a heuristic and is labelled as such everywhere it is shown
— a hint about where to look, never a claim that a login is valid.

Raw ``sqlite3`` is deliberate: this reads a THIRD-PARTY file format (Chrome's), not a navig
store, so ``storage/engine.py`` (navig's own stores) does not apply.
"""

from __future__ import annotations

import re
import shutil
import sqlite3
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from loguru import logger

from .origin_match import registrable_domain

__all__ = [
    "SignedInSite",
    "discover_signed_in_sites",
    "profile_dirs",
    "is_auth_cookie",
]

# Cookie names that carry an authenticated session on most sites. Matched on the
# lowercased name; deliberately broad, then narrowed by _NOT_AUTH below.
_AUTH_NAME = re.compile(
    r"(sess|^sid$|^sid[_-]|[_-]sid$|^ssid$|auth|token|jwt|logged[_-]?in|user[_-]?session|"
    r"remember|^li_at$|^c_user$|^xs$|^dotcom_user$|^identity|account|^__host-|^__secure-)"
)
# Analytics / ads / consent / CSRF-only names that the broad pattern would otherwise catch.
_NOT_AUTH = re.compile(
    r"(^_ga|^_gid|^_gat|^__utm|^_gcl|^_fbp|^_fbc|^ajs_|^amplitude|^mp_|^optimizely|^_hj|"
    r"^_clck|^_clsk|^_uet|^muid$|^anid$|^ide$|^nid$|csrf|xsrf|consent|^cookie_?consent|"
    r"^__secure-(?:3p|enid|yec|osid)|^__host-gaps$|analytics|tracking|^_pin_unauth$)"
)
# Domains that are infrastructure/ads/analytics, never a site worth capturing.
_NOISE_DOMAINS = frozenset({
    "doubleclick.net", "google-analytics.com", "googletagmanager.com", "googlesyndication.com",
    "googleadservices.com", "adnxs.com", "criteo.com", "criteo.net", "scorecardresearch.com",
    "hotjar.com", "clarity.ms", "bing.net", "adsrvr.org", "rubiconproject.com", "pubmatic.com",
    "taboola.com", "outbrain.com", "quantserve.com", "demdex.net", "everesttech.net",
    "casalemedia.com", "openx.net", "yieldmo.com", "amazon-adsystem.com", "branch.io",
    "segment.io", "segment.com", "mixpanel.com", "amplitude.com", "sentry.io", "newrelic.com",
    "nr-data.net", "cloudflareinsights.com", "gstatic.com", "googleusercontent.com",
})

# Chrome stores expires_utc as microseconds since 1601-01-01 (the Windows FILETIME epoch).
_CHROME_EPOCH_OFFSET_S = 11_644_473_600


def is_auth_cookie(name: str) -> bool:
    """True when a cookie NAME looks like it carries a signed-in session (heuristic)."""
    n = (name or "").strip().lower()
    return bool(n) and bool(_AUTH_NAME.search(n)) and not _NOT_AUTH.search(n)


@dataclass
class SignedInSite:
    """One site that looks signed in, aggregated across its subdomains."""

    domain: str  # registrable domain (eTLD+1)
    profile: str  # browser profile directory, e.g. "Default", "Profile 4"
    auth_cookie_names: list[str] = field(default_factory=list)  # names only — never values
    saved: bool = False  # already in the vault (login record or captured session)


def _user_data_root(app: str) -> Path | None:
    from .system_chrome import default_browser_profile  # noqa: PLC0415 — lazy

    return default_browser_profile(app)


def browser_found(app: str = "chrome") -> bool:
    """True when *app* has at least one profile with a cookie database on THIS machine.

    Lets a caller tell "nothing signed in" apart from "no such browser here" — on a
    headless brain host (the daemon's machine) discovery always finds nothing.
    """
    root = _user_data_root(app)
    return bool(root and profile_dirs(root))


def profile_dirs(user_data: Path) -> list[str]:
    """Profile directories under a User Data root that hold a cookie database.

    "Default" first, then "Profile N" in numeric order — the order capture tries them in.
    """
    found: list[str] = []
    try:
        entries = [p for p in user_data.iterdir() if p.is_dir()]
    except OSError:
        return []
    for p in entries:
        if (p / "Network" / "Cookies").is_file() or (p / "Cookies").is_file():
            found.append(p.name)

    def _key(name: str) -> tuple[int, int, str]:
        if name == "Default":
            return (0, 0, name)
        m = re.fullmatch(r"Profile (\d+)", name)
        return (1, int(m.group(1)), name) if m else (2, 0, name)

    return sorted(found, key=_key)


def _cookie_db(profile_dir: Path) -> Path | None:
    for rel in (Path("Network") / "Cookies", Path("Cookies")):
        f = profile_dir / rel
        if f.is_file():
            return f
    return None


def _read_host_names(db: Path) -> list[tuple[str, str]]:
    """(host_key, name) for every unexpired cookie, from a COPY of *db*. Never values."""
    from .system_chrome import _copy_locked  # noqa: PLC0415 — share-mode byte copy

    tmp = Path(tempfile.mkdtemp(prefix="navig_discover_"))
    try:
        copy = tmp / "Cookies"
        _copy_locked(db, copy)
        for side in ("-wal", "-shm"):  # recent cookies live in the WAL
            src = db.with_name(db.name + side)
            if src.is_file():
                try:
                    _copy_locked(src, tmp / f"Cookies{side}")
                except OSError:
                    pass
        now_chrome_us = int((time.time() + _CHROME_EPOCH_OFFSET_S) * 1_000_000)
        conn = sqlite3.connect(f"file:{copy.as_posix()}?mode=ro", uri=True)
        conn.execute("PRAGMA busy_timeout=5000")  # canonical default — never fail instantly on a lock
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(cookies)")}
            if not {"host_key", "name"} <= cols:
                return []
            if "expires_utc" in cols:
                # expires_utc == 0 → a session cookie (lives until the browser closes).
                rows = conn.execute(
                    "SELECT host_key, name FROM cookies WHERE expires_utc = 0 OR expires_utc > ?",
                    (now_chrome_us,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT host_key, name FROM cookies").fetchall()
        finally:
            conn.close()
        return [(str(h or ""), str(n or "")) for h, n in rows]
    except (OSError, sqlite3.Error) as exc:
        logger.info("[signed_in_sites] could not read {}: {}", db, exc)
        return []
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _saved_domains() -> set[str]:
    """Registrable domains that already have a vault login or captured session."""
    out: set[str] = set()
    try:
        from navig_vault.logins import list_logins  # noqa: PLC0415
        from navig_vault.sessions import list_sessions  # noqa: PLC0415

        for i in list_logins():
            out.add(registrable_domain(i.domain) or i.domain)
        for s in list_sessions():
            d = str(s.get("domain") or "")
            if d:
                out.add(registrable_domain(d) or d)
    except Exception as exc:  # noqa: BLE001 — "saved" is a hint; never fail discovery on it
        logger.info("[signed_in_sites] vault unavailable for the saved check: {}", exc)
    return out


def discover_signed_in_sites(
    app: str = "chrome",
    *,
    profile: str | None = None,
    user_data: Path | None = None,
    saved: set[str] | None = None,
) -> list[SignedInSite]:
    """Sites that look signed in, per profile, most auth signals first.

    *profile* limits to one profile directory; *user_data* / *saved* are seams for tests.
    """
    root = user_data if user_data is not None else _user_data_root(app)
    if root is None:
        return []
    names = [profile] if profile else profile_dirs(root)
    saved_set = _saved_domains() if saved is None else saved
    results: list[SignedInSite] = []
    for prof in names:
        db = _cookie_db(root / prof)
        if db is None:
            continue
        by_site: dict[str, set[str]] = {}
        for host, name in _read_host_names(db):
            if not is_auth_cookie(name):
                continue
            site = registrable_domain(host.lstrip("."))
            if not site or site in _NOISE_DOMAINS or "." not in site:
                continue
            by_site.setdefault(site, set()).add(name)
        for site, cookie_names in by_site.items():
            results.append(
                SignedInSite(
                    domain=site,
                    profile=prof,
                    auth_cookie_names=sorted(cookie_names),
                    saved=site in saved_set,
                )
            )
    results.sort(key=lambda s: (s.saved, -len(s.auth_cookie_names), s.domain))
    return results
