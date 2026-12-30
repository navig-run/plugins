"""``--anon`` must reach every yt-dlp read, not only the browser fallback."""
from __future__ import annotations

import pytest
from typer.testing import CliRunner

from navig_download.commands import download as cmd
from navig_download.tiktok import engine, fetch

URL = "https://www.tiktok.com/@someone/video/123"


class _Seen(Exception):
    pass


@pytest.mark.parametrize(
    ("command", "module", "name"),
    [("info", engine, "info"), ("comments", fetch, "fetch_comments"), ("analyse", engine, "analyse")],
)
def test_anon_turns_the_saved_session_off(monkeypatch, command, module, name):
    seen: dict = {}

    def _capture(*args, **kwargs):
        seen.update(kwargs)
        raise SystemExit(0)

    monkeypatch.setattr(module, name, _capture)
    monkeypatch.setattr(engine, "is_photo_post", lambda *a, **k: False)
    monkeypatch.setattr(cmd, "_require_ytdlp", lambda: True)

    CliRunner().invoke(cmd.tiktok_app, [command, URL, "--anon"])

    assert seen.get("use_session") is False, seen
