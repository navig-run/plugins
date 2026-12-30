"""A login-gated post must not claim a saved session that will not be used.

`tiktok info` and `tiktok analyse` printed "Reading via the stealth browser with
your saved session" on every age/private gate — even under `--anon` or with no
session vaulted, when the browser read is anonymous and the user needs the login
instruction instead.
"""
from __future__ import annotations

import pytest
from typer.testing import CliRunner

from navig_download.commands import download as dl
from navig_download.tiktok import engine

_URL = "https://www.tiktok.com/@u/video/7"


def _gate_info(monkeypatch, *, has_session: bool):
    def _raise(*a, **kw):
        raise engine.TikTokLoginRequired("Log in for access")

    monkeypatch.setattr(engine, "is_photo_post", lambda u, **kw: False)
    monkeypatch.setattr(engine, "info", _raise)
    monkeypatch.setattr(dl, "_require_ytdlp", lambda: True)
    monkeypatch.setattr(dl, "_has_tiktok_session", lambda: has_session)

    async def _fetch(*a, **kw):
        return {"meta": {"id": "7", "description": "hi"}}

    monkeypatch.setattr("navig_download.tiktok.browser_fetch.fetch_post", _fetch)


@pytest.mark.parametrize("args,has_session", [([], False), (["--anon"], True)])
def test_info_without_a_usable_session_gives_the_login_instruction(monkeypatch, args,
                                                                  has_session):
    _gate_info(monkeypatch, has_session=has_session)
    res = CliRunner().invoke(dl.tiktok_app, ["info", _URL, *args])
    assert res.exit_code == 0, res.output
    assert "saved session" not in res.output
    assert "login" in res.output


def test_info_with_a_saved_session_still_says_so(monkeypatch):
    _gate_info(monkeypatch, has_session=True)
    res = CliRunner().invoke(dl.tiktok_app, ["info", _URL])
    assert res.exit_code == 0, res.output
    assert "with your saved session" in res.output


def test_analyse_without_a_session_gives_the_login_instruction(monkeypatch):
    async def _raise(*a, **kw):
        raise engine.TikTokLoginRequired("Log in for access")

    monkeypatch.setattr(dl, "_require_ytdlp", lambda: True)
    monkeypatch.setattr(dl, "_has_tiktok_session", lambda: False)
    monkeypatch.setattr(engine, "analyse", _raise)
    monkeypatch.setattr(dl, "_brief_via_browser", lambda *a, **kw: None)
    res = CliRunner().invoke(dl.tiktok_app, ["analyse", _URL])
    assert res.exit_code == 0, res.output
    assert "saved session" not in res.output
    assert "No saved TikTok session" in res.output


def test_post_prints_captured_comments_when_only_metadata_is_empty(monkeypatch):
    """`fetch_post` captures comments independently of the SSR/detail read; an
    empty metadata read used to return before the comment table was printed."""
    monkeypatch.setattr(dl, "_has_tiktok_session", lambda: False)

    async def _fetch(*a, **kw):
        return {"meta": {"url": _URL},
                "comments": [{"author": "ann", "likes": 3, "text": "first comment"},
                             {"author": "bob", "likes": 1, "text": "second comment"}]}

    monkeypatch.setattr("navig_download.tiktok.browser_fetch.fetch_post", _fetch)
    res = CliRunner().invoke(dl.tiktok_app, ["post", _URL])
    assert res.exit_code == 0, res.output
    assert "first comment" in res.output
    assert "second comment" in res.output
