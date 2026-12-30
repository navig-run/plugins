"""`social status` must not call a YouTube connection "ready" when it cannot renew.

Found 2026-10-10: the vault held a YouTube access token but no refresh token,
status printed "connected · ready", and every scheduled upload would have
failed an hour after `connect`.
"""
from __future__ import annotations

from navig_social.social import oauth


def _vault(monkeypatch, secrets: dict[str, str]) -> None:
    monkeypatch.setattr(oauth, "read_secret", lambda path: secrets.get(path))


def _row(name: str) -> dict:
    return next(r for r in oauth.provider_status() if r["provider"] == name)


def test_youtube_without_refresh_token_is_flagged(monkeypatch):
    _vault(monkeypatch, {"youtube": "ya29.access", "youtube/client_id": "c",
                         "youtube/client_secret": "s"})
    row = _row("youtube")
    assert row["token"] is True
    assert row["refresh"] is False


def test_youtube_with_refresh_token_is_ready(monkeypatch):
    _vault(monkeypatch, {"youtube": "ya29.access", "youtube/refresh_token": "1//r",
                         "youtube/client_id": "c", "youtube/client_secret": "s"})
    assert _row("youtube")["refresh"] is True


def test_providers_without_refresh_tokens_are_not_judged(monkeypatch):
    _vault(monkeypatch, {"devto": "k"})
    assert _row("devto")["refresh"] is None


def test_status_table_says_reconnect(monkeypatch):
    from typer.testing import CliRunner
    from navig_social.commands.social import social_app as app

    _vault(monkeypatch, {"youtube": "ya29.access", "youtube/client_id": "c",
                         "youtube/client_secret": "s"})
    out = CliRunner().invoke(app, ["status"], env={"COLUMNS": "200"}).output
    line = next(ln for ln in out.splitlines() if "YouTube" in ln)
    assert "no refresh token" in line
    assert "ready" not in line


# ── --check renews an expired hour-long token instead of saying "reconnect" ─────
# Found 2026-10-16: YouTube read "✗ HTTP 401 · reconnect" while a refresh token sat in
# the vault; `navig social refresh youtube` fixed it in one call.

_YT = {"youtube": "ya29.old", "youtube/refresh_token": "1//r",
       "youtube/client_id": "c", "youtube/client_secret": "s"}


def _live(monkeypatch, secrets, *, refresh_ok=True):
    calls = []
    monkeypatch.setattr(oauth, "CONNECTORS", {"youtube": oauth.CONNECTORS["youtube"]})
    monkeypatch.setattr(oauth, "_probe",
                        lambda name, tok: "SCHEMA" if tok == "ya29.new" else "FAIL: HTTP 401")

    def _refresh(name, account=None):
        calls.append(name)
        if not refresh_ok:
            raise oauth.SocialOAuthError("invalid_grant")
        secrets["youtube"] = "ya29.new"
        return "refreshed (1 hour)"

    monkeypatch.setattr(oauth, "refresh_provider", _refresh)
    return calls


def test_check_renews_an_expired_token_once(monkeypatch):
    secrets = dict(_YT)
    _vault(monkeypatch, secrets)
    calls = _live(monkeypatch, secrets)
    row = oauth.provider_status(check=True)[0]
    assert calls == ["youtube"]
    assert row["live"] == "SCHEMA" and row["renewed"] is True


def test_check_reports_a_failed_renewal(monkeypatch):
    secrets = dict(_YT)
    _vault(monkeypatch, secrets)
    _live(monkeypatch, secrets, refresh_ok=False)
    row = oauth.provider_status(check=True)[0]
    assert row["live"].startswith("FAIL: refresh failed") and "invalid_grant" in row["live"]


def test_check_never_renews_without_a_refresh_token(monkeypatch):
    secrets = {k: v for k, v in _YT.items() if k != "youtube/refresh_token"}
    _vault(monkeypatch, secrets)
    calls = _live(monkeypatch, secrets)
    row = oauth.provider_status(check=True)[0]
    assert calls == [] and row["live"].startswith("FAIL")


def test_status_table_marks_rejected_and_renewed(monkeypatch):
    from typer.testing import CliRunner
    from navig_social.commands.social import social_app as app

    rows = [
        {"provider": "youtube", "app_creds": "ok", "token": True, "refresh": True,
         "live": "SCHEMA", "renewed": True},
        {"provider": "devto", "app_creds": "—", "token": True, "refresh": None,
         "live": "FAIL: HTTP 403"},
    ]
    monkeypatch.setattr(oauth, "provider_status", lambda check=False: rows)
    import navig_social.social.accounts as acc
    monkeypatch.setattr(acc, "list_accounts", lambda provider: [{"id": "", "default": True}])
    out = CliRunner().invoke(app, ["status", "--check"], env={"COLUMNS": "200"}).output
    yt = next(ln for ln in out.splitlines() if "YouTube" in ln)
    dv = next(ln for ln in out.splitlines() if "Dev.to" in ln)
    assert "(renewed)" in yt and "ready" in yt
    assert "rejected" in dv and "connected" not in dv


# ── --page picks one of several Pages / channels without a prompt ─────────────

_PAGES = [
    {"id": "111", "name": "Cybesis Studios",
     "instagram_business_account": {"id": "1784", "username": "cybesis"}},
    {"id": "222", "name": "CXEMA", "instagram_business_account": {"id": "1785", "username": "cxemax"}},
]


def test_page_pick_matches_name_id_or_instagram_handle():
    assert oauth._choose("P", _PAGES, pick="cybesis studios")["id"] == "111"
    assert oauth._choose("P", _PAGES, pick="222")["id"] == "222"
    assert oauth._choose("P", _PAGES, pick="@cxemax")["id"] == "222"
    assert oauth._choose("P", _PAGES, pick="1784")["id"] == "111"


def test_page_pick_without_a_match_names_the_choices():
    import pytest

    with pytest.raises(oauth.SocialOAuthError, match="Cybesis Studios, CXEMA"):
        oauth._choose("P", _PAGES, pick="nope")


def test_page_pick_works_headless_and_the_error_names_the_flag():
    import pytest

    flow = oauth.HeadlessFlow()
    got = oauth.run_headless(flow, lambda: oauth._choose("P", _PAGES, pick="cxemax"))
    assert got["id"] == "222"
    with pytest.raises(oauth.SocialOAuthError, match="--page"):
        oauth.run_headless(flow, lambda: oauth._choose("P", _PAGES, provider="instagram"))


def test_page_flag_is_refused_for_networks_without_pages():
    from typer.testing import CliRunner
    from navig_social.commands.social import social_app as app

    res = CliRunner().invoke(app, ["connect", "linkedin", "--page", "x"], env={"COLUMNS": "200"})
    assert res.exit_code == 2 and "--page" in res.output


def test_footer_does_not_count_rejected_tokens(monkeypatch):
    from typer.testing import CliRunner
    from navig_social.commands.social import social_app as app

    rows = [{"provider": "youtube", "app_creds": "ok", "token": True, "refresh": True, "live": "S"},
            {"provider": "devto", "app_creds": "—", "token": True, "refresh": None,
             "live": "FAIL: HTTP 403"}]
    monkeypatch.setattr(oauth, "provider_status", lambda check=False: rows)
    import navig_social.social.accounts as acc
    monkeypatch.setattr(acc, "list_accounts", lambda provider: [{"id": "", "default": True}])
    out = CliRunner().invoke(app, ["status", "--check"], env={"COLUMNS": "200"}).output
    assert "1/2 connected" in out


def test_instagram_probe_verifies_the_business_account_not_the_fb_user(monkeypatch):
    import navig_social.social.accounts as acc

    seen = []
    monkeypatch.setattr(acc, "account_setting", lambda p, k, a=None: "1784" if k == "ig_user_id" else None)
    monkeypatch.setattr(oauth, "_get_json", lambda url, **kw: seen.append(url) or {"username": "cybesis"})
    assert oauth._probe("instagram", "EAAtok") == "@cybesis"
    assert "/1784?fields=username" in seen[0]
