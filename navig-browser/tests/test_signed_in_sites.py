"""`navig vault login discover` — which sites look signed in, from cookie NAMES only.

Built against a real SQLite file in Chrome's layout (``<User Data>/<profile>/Network/
Cookies``, table ``cookies``). What must hold:

  * a site with an unexpired auth-named cookie is listed; analytics/ad cookies and
    known ad/analytics domains are not;
  * expired cookies do not count, session cookies (expires_utc = 0) do;
  * every profile is scanned, Default first, and a site is attributed to its profile;
  * sites already in the vault are flagged ``saved``;
  * cookie VALUES are never read — the encrypted column holds a sentinel that would
    surface if anything selected it.
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import pytest

from navig_browser.signed_in_sites import (
    _CHROME_EPOCH_OFFSET_S,
    discover_signed_in_sites,
    is_auth_cookie,
    profile_dirs,
)

SENTINEL = b"NEVER-READ-THIS-VALUE"


def _chrome_us(offset_s: float) -> int:
    return int((time.time() + offset_s + _CHROME_EPOCH_OFFSET_S) * 1_000_000)


def _make_profile(user_data: Path, profile: str, rows: list[tuple[str, str, int]]) -> None:
    net = user_data / profile / "Network"
    net.mkdir(parents=True)
    conn = sqlite3.connect(net / "Cookies")
    conn.execute(
        "CREATE TABLE cookies (host_key TEXT, name TEXT, value TEXT, "
        "encrypted_value BLOB, expires_utc INTEGER)"
    )
    conn.executemany(
        "INSERT INTO cookies VALUES (?, ?, '', ?, ?)",
        [(h, n, SENTINEL, exp) for h, n, exp in rows],
    )
    conn.commit()
    conn.close()


FUTURE = _chrome_us(30 * 86400)
PAST = _chrome_us(-86400)


@pytest.fixture
def user_data(tmp_path: Path) -> Path:
    root = tmp_path / "User Data"
    _make_profile(root, "Default", [
        (".github.com", "user_session", FUTURE),
        (".github.com", "logged_in", FUTURE),
        (".github.com", "_ga", FUTURE),                    # analytics — not auth
        (".notion.so", "token_v2", FUTURE),
        (".google-analytics.com", "session_id", FUTURE),   # noise domain
        (".expired.example", "sessionid", PAST),           # expired — must not count
        (".tab.example", "sessionid", 0),                  # session cookie — counts
        (".marketing.example", "_gid", FUTURE),            # analytics only — not a site
    ])
    _make_profile(root, "Profile 4", [
        ("www.linkedin.com", "li_at", FUTURE),
    ])
    (root / "Profile 9").mkdir()                          # no cookie DB — skipped
    return root


def test_lists_signed_in_sites_and_skips_noise(user_data: Path) -> None:
    sites = discover_signed_in_sites(user_data=user_data, saved=set())
    domains = {s.domain for s in sites}
    assert domains == {"github.com", "notion.so", "tab.example", "linkedin.com"}


def test_attributes_each_site_to_its_profile(user_data: Path) -> None:
    by = {s.domain: s for s in discover_signed_in_sites(user_data=user_data, saved=set())}
    assert by["github.com"].profile == "Default"
    assert by["linkedin.com"].profile == "Profile 4"
    assert by["github.com"].auth_cookie_names == ["logged_in", "user_session"]


def test_profile_filter_scans_only_that_profile(user_data: Path) -> None:
    sites = discover_signed_in_sites(user_data=user_data, profile="Profile 4", saved=set())
    assert [s.domain for s in sites] == ["linkedin.com"]


def test_saved_sites_are_flagged_and_sorted_last(user_data: Path) -> None:
    sites = discover_signed_in_sites(user_data=user_data, saved={"github.com"})
    assert sites[-1].domain == "github.com" and sites[-1].saved is True
    assert all(not s.saved for s in sites[:-1])


def test_cookie_values_are_never_read(user_data: Path) -> None:
    sites = discover_signed_in_sites(user_data=user_data, saved=set())
    blob = repr([vars(s) for s in sites])
    assert SENTINEL.decode() not in blob


def test_profile_dirs_orders_default_first_then_numeric(tmp_path: Path) -> None:
    root = tmp_path / "UD"
    for p in ("Profile 10", "Profile 2", "Default"):
        (root / p / "Network").mkdir(parents=True)
        (root / p / "Network" / "Cookies").write_bytes(b"")
    assert profile_dirs(root) == ["Default", "Profile 2", "Profile 10"]


def test_missing_browser_returns_nothing(tmp_path: Path) -> None:
    assert discover_signed_in_sites(user_data=tmp_path / "absent", saved=set()) == []


def test_a_corrupt_cookie_db_is_skipped_not_raised(tmp_path: Path) -> None:
    root = tmp_path / "UD"
    (root / "Default" / "Network").mkdir(parents=True)
    (root / "Default" / "Network" / "Cookies").write_bytes(b"not a sqlite file")
    assert discover_signed_in_sites(user_data=root, saved=set()) == []


@pytest.mark.parametrize(
    "name, expect",
    [
        ("user_session", True),
        ("sessionid", True),
        ("SID", True),
        ("li_at", True),
        ("auth_token", True),
        ("__Secure-next-auth.session-token", True),
        ("_ga", False),
        ("_gid", False),
        ("csrftoken", False),
        ("cookie_consent", False),
        ("NID", False),
        ("__Secure-3PSID", False),  # Google's ad-partitioned variant
        ("", False),
    ],
)
def test_is_auth_cookie(name: str, expect: bool) -> None:
    assert is_auth_cookie(name) is expect


def test_browser_found_tells_no_browser_apart_from_nothing_signed_in(
    user_data: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import navig_browser.signed_in_sites as mod

    monkeypatch.setattr(mod, "_user_data_root", lambda app: user_data)
    assert mod.browser_found("chrome") is True
    empty = tmp_path / "empty-user-data"
    empty.mkdir()
    monkeypatch.setattr(mod, "_user_data_root", lambda app: empty)
    assert mod.browser_found("chrome") is False  # root exists, no cookie DB
    monkeypatch.setattr(mod, "_user_data_root", lambda app: None)
    assert mod.browser_found("chrome") is False  # browser not installed
