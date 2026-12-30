"""CLI behaviour: envelope on stdout, Rich tables by default, honest exit codes."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from navig_youtube_music import commands
from navig_youtube_music.commands.music import music_app
from navig_youtube_music.errors import MusicError

runner = CliRunner()


class StubService:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def status(self):
        self.calls.append("status")
        return {"app": {"running": True, "exe": {"version": "1.8.4-rc.0", "path": "x"}},
                "api": {"port": 13091, "verified": True, "exposure": {"scope": "loopback"}},
                "cdp": {"port": 9331, "verified": True},
                "auth": {"present": True, "source": "vault"},
                "transports": [],
                "now": {}}

    def now(self, required=True):
        self.calls.append("now")
        return {"track": {"title": "Song", "artists": ["Artist"], "id": "aaa"},
                "state": {"playing": True, "progress_seconds": 1.0, "duration_seconds": 2.0}}

    def doctor(self):
        return {"ok": True, "checks": [{"check": "app", "ok": True, "warn": False,
                                        "detail": "fine", "next_step": ""}],
                "errors": [], "warnings": [], "next_steps": []}

    def capabilities(self):
        return {"app_version": "1.8.4", "summary": {"available": 1, "unsupported": 1},
                "transports": [], "capabilities": [], "all_available": False}

    def vibe(self, text="", **kwargs):
        self.calls.append(f"vibe:{text}:{kwargs}")
        return {"dry_run": kwargs.get("dry_run", False), "selection": {"intent": "cheer_up",
                "recipe": {"id": "cheer_up", "label": "Cheer up"}, "seed": "Daft Punk Get Lucky"},
                "why": ["matched: happier"], "playback": {}}

    def queue_clear(self, *, confirm=False):
        raise MusicError("DESTRUCTIVE_CONFIRMATION_REQUIRED", "needs --yes", "Re-run with --yes.")

    def watch(self, **kwargs):
        from navig_youtube_music.events import Event

        yield Event("track_changed", {"id": "aaa", "title": "Song"})


@pytest.fixture
def stub(monkeypatch):
    service = StubService()
    monkeypatch.setattr(commands.music, "_service", lambda **kwargs: service)
    return service


def invoke(*args):
    return runner.invoke(music_app, list(args))


def test_help_lists_the_commands():
    result = invoke("--help")
    assert result.exit_code == 0
    for command in ("status", "doctor", "play", "search", "queue", "export", "watch",
                    "download", "upload", "import", "speed", "skip", "radio", "autoplay",
                    "lyrics", "comments", "stats", "stats-for-nerds", "vibe",
                    "session-start", "session-status", "session-end"):
        assert command in result.stdout


def test_status_json_prints_the_versioned_envelope(stub):
    result = invoke("status", "--json")
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["schema_version"] == "1.0"
    assert payload["action"] == "status"
    assert payload["ok"] is True
    assert stub.calls == ["status"]


def test_status_without_json_prints_a_table(stub):
    result = invoke("status")
    assert result.exit_code == 0
    assert "YouTube Music" in result.stdout
    assert "now playing" in result.stdout.lower() or "app" in result.stdout.lower()


def test_now_json_carries_the_track(stub):
    result = invoke("now", "--json")
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["data"]["track"]["title"] == "Song"


def test_destructive_refusal_exits_non_zero_without_json(stub):
    result = invoke("queue", "--clear")
    assert result.exit_code == 2
    assert "DESTRUCTIVE_CONFIRMATION_REQUIRED" in result.stdout
    assert "needs --yes" in result.stdout


def test_destructive_refusal_json_envelope_carries_the_code(stub):
    result = invoke("queue", "--clear", "--json")
    assert result.exit_code == 2
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "DESTRUCTIVE_CONFIRMATION_REQUIRED"


def test_watch_json_emits_one_json_line_per_event(stub):
    result = invoke("watch", "--json")
    assert result.exit_code == 0
    lines = [line for line in result.stdout.splitlines() if line.strip().startswith("{")]
    assert lines
    payload = json.loads(lines[0])
    assert payload["type"] == "track_changed"
    assert payload["schema_version"] == "1.0"


def test_unexpected_exception_is_reported_honestly(monkeypatch):
    class Broken:
        def status(self):
            raise ValueError("kaboom")

    monkeypatch.setattr(commands.music, "_service", lambda **kwargs: Broken())
    result = invoke("status", "--json")
    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["error"]["code"] == "INTERNAL_ERROR"
    assert "kaboom" in payload["error"]["message"]


def test_usage_error_from_the_resolver_exits_two(monkeypatch):
    class Ambiguous:
        def play(self, *args, **kwargs):
            raise MusicError("AMBIGUOUS_QUERY", "several matches", "Pick one.")

    monkeypatch.setattr(commands.music, "_service", lambda **kwargs: Ambiguous())
    result = invoke("play", "one more time", "--json")
    assert result.exit_code == 2
    payload = json.loads(result.stdout)
    assert payload["error"]["code"] == "AMBIGUOUS_QUERY"


def test_version_does_not_need_the_app(monkeypatch):
    result = invoke("version", "--json")
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["data"]["plugin"]["version"]


def test_vibe_explain_is_read_only(stub):
    result = invoke("vibe", "make me happier", "--explain", "--json")
    assert result.exit_code == 0, result.output
    assert "vibe:make me happier:{'intent': '', 'seed': '', 'dry_run': True, 'working': False}" in stub.calls


def test_vibe_without_explain_plays(stub):
    result = invoke("vibe", "make me happier", "--json")
    assert result.exit_code == 0, result.output
    assert "dry_run': False" in stub.calls[-1]
