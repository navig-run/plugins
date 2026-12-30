"""`tiktok info --json` prints ONLY the JSON document, even through a fallback.

The login-gated / blocked / unreadable fallbacks narrated to stdout before the
JSON, so the command exited 0 with output `json.loads` could not parse.
"""
from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from navig_download.commands import download as dl
from navig_download.tiktok import engine

_URL = "https://www.tiktok.com/@u/video/7"
_META = {"id": "7", "description": "hi", "uploader": "u"}


@pytest.mark.parametrize("exc", [
    engine.TikTokLoginRequired("Log in for access"),
    engine.TikTokBlocked("HTTP Error 429"),
    RuntimeError("something else"),
])
def test_json_stdout_survives_the_browser_fallback(monkeypatch, exc):
    def _raise(*a, **kw):
        raise exc

    monkeypatch.setattr(engine, "is_photo_post", lambda u, **kw: False)
    monkeypatch.setattr(engine, "info", _raise)
    monkeypatch.setattr(dl, "_require_ytdlp", lambda: True)
    monkeypatch.setattr(dl, "_has_tiktok_session", lambda: True)  # would announce

    async def _fetch(*a, **kw):
        return {"meta": dict(_META)}

    monkeypatch.setattr("navig_download.tiktok.browser_fetch.fetch_post", _fetch)
    res = CliRunner().invoke(dl.tiktok_app, ["info", _URL, "--json"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout) == _META
