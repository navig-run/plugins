"""Threads sign-in: paste-back only when nothing can bring the answer home.

Found 2026-10-19: Meta refused the sign-in (error 1349168) because the redirect URI
was not whitelisted, and even after that the flow demanded the pasted URL. Our
Lighthouse edge now has `GET /oauth/callback`, which 302s the browser to this
machine's callback port — so the redirect is still https (what Threads requires) and
the answer still arrives here. The rule that decides which world we are in is
`auto_available()`, and it is the ONLY place that decides: the CLI and the flow both
ask it, so they can never disagree.
"""

from __future__ import annotations

import pytest

from navig_social.social import oauth

RELAY = oauth._THREADS_RELAY


def test_the_default_threads_redirect_is_our_relay():
    """The registered URI, the Worker's route and this default are one contract."""
    assert oauth._threads_redirect().rstrip("/") == RELAY.rstrip("/")
    assert RELAY.endswith("/oauth/callback")


def test_relay_redirect_can_finish_without_a_paste():
    assert oauth.auto_available("threads", RELAY) is True
    assert oauth.auto_available("threads", RELAY + "/") is True  # trailing slash is the same URI


def test_any_other_https_front_door_stays_paste_back():
    assert oauth.auto_available("threads", "https://example.com/oauth/callback") is False
    assert oauth.auto_available("threads", "http://localhost:8976/oauth/callback") is False


def test_threads_still_counts_as_manual_for_the_deck():
    """The deck's paste box keys off MANUAL_ONLY; only auto_available() relaxes it."""
    assert "threads" in oauth.MANUAL_ONLY
    assert oauth.auto_available("facebook") is True  # governed by the set, not the relay


def _fake_flow(monkeypatch, *, redirect: str = RELAY):
    """Record the `manual` decision connect_threads actually reaches _authorize with."""
    seen: dict[str, bool] = {}

    class _Stopped(Exception):
        pass

    def _require(*_paths):
        return ["app", "secret"]

    def _authorize(_base, _params, *, manual: bool, timeout: float):
        seen["manual"] = manual
        raise _Stopped()

    monkeypatch.setattr(oauth, "_require_creds", _require)
    monkeypatch.setattr(oauth, "_authorize", _authorize)
    monkeypatch.setattr(oauth, "_threads_redirect", lambda: redirect)
    return seen, _Stopped


def test_a_relay_sign_in_opens_the_browser_instead_of_pasting(monkeypatch):
    seen, stopped = _fake_flow(monkeypatch)
    with pytest.raises(stopped):
        oauth.connect_threads(manual=False, timeout=5)
    assert seen["manual"] is False


def test_a_foreign_redirect_never_hangs_waiting_for_a_callback_that_cannot_arrive(monkeypatch):
    seen, stopped = _fake_flow(monkeypatch, redirect="https://example.com/oauth/callback")
    with pytest.raises(stopped):
        oauth.connect_threads(manual=False, timeout=5)
    assert seen["manual"] is True


def test_explicit_manual_wins_over_the_relay(monkeypatch):
    seen, stopped = _fake_flow(monkeypatch)
    with pytest.raises(stopped):
        oauth.connect_threads(manual=True, timeout=5)
    assert seen["manual"] is True


def test_the_cli_asks_the_one_predicate_rather_than_the_set():
    """Wiring: `written · tested · never wired` — prove the command layer consults
    auto_available(), so a future edit to either side cannot silently re-split them."""
    import navig_social.commands.social as cli

    src = open(cli.__file__, encoding="utf-8").read()
    assert "auto_available(" in src
    assert "name in oauth.MANUAL_ONLY and not oauth.auto_available(name)" in src
