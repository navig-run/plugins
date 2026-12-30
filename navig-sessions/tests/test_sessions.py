"""navig-sessions: reading sessions, prompt composition, safety rules — with fake frames."""

from __future__ import annotations

import json

from typer.testing import CliRunner

from navig_sessions import cdp
from navig_sessions.commands.sessions import app

runner = CliRunner()


class FakeFrame:
    url = "vscode-webview://claude-code/frame.html"

    def __init__(self, text: str, *, composer: bool = True):
        self.text = text
        self.composer = composer
        self.focused = False

    def evaluate(self, script: str, arg=None):
        if "textarea" in script:
            if self.composer:
                self.focused = True
            return self.composer
        return self.text


class FakePage:
    """Mimics playwright's page: frames + keyboard."""

    def __init__(self, frames):
        self.frames = frames
        self.typed = ""
        self.pressed: list[str] = []

        class Keyboard:
            def __init__(self, page):
                self.page = page

            def insert_text(self, text):
                self.page.typed += text

            def press(self, key):
                self.page.pressed.append(key)

        self.keyboard = Keyboard(self)


def test_titles_are_read_before_the_transcript():
    assert cdp.title_from("Navig Lens toolkits Fri, Oct 16 You: # task") == "Navig Lens toolkits Fri, Oct 16"
    assert cdp.title_from("Ready for your input. Session Goal") == "Ready for your input. Session Goal"


def test_working_detection():
    assert cdp.is_working("Claude: thinking… esc to interrupt") is True
    assert cdp.is_working("Ready for your input. Session Goal") is False


def test_the_finish_prompt_is_self_contained():
    prompt = cdp.compose_prompt("Session A", "Stopped after tests.")
    assert "Session A" in prompt
    assert "Stopped after tests." in prompt
    assert "do not ask clarifying questions" in prompt.lower()


def test_a_session_with_no_composer_is_skipped(monkeypatch):
    frame = FakeFrame("t" * 400, composer=False)
    page = FakePage([frame])
    monkeypatch.setattr(cdp, "attach", lambda cdp_url="": (type("P", (), {"stop": lambda self: None})(), page))
    result = cdp.finish(dry_run=False)
    assert result["sessions"][0]["skipped"] == "no composer"
    assert page.typed == ""


def test_dry_run_sends_nothing(monkeypatch):
    frame = FakeFrame("Session A " + "x" * 400)
    page = FakePage([frame])
    monkeypatch.setattr(cdp, "attach", lambda cdp_url="": (type("P", (), {"stop": lambda self: None})(), page))
    result = cdp.finish(dry_run=True)
    assert result["dry_run"] is True
    assert result["finished"] == 1
    assert page.typed == ""
    assert result["sessions"][0]["prompt_chars"] > 100


def test_working_sessions_are_skipped(monkeypatch):
    idle = FakeFrame("Session A " + "x" * 400)
    busy = FakeFrame("Session B thinking " + "y" * 400)
    page = FakePage([busy, idle])
    monkeypatch.setattr(cdp, "attach", lambda cdp_url="": (type("P", (), {"stop": lambda self: None})(), page))
    result = cdp.finish(limit=1)
    assert result["sessions"][0]["skipped"] == "working"
    assert result["sessions"][0]["title"].startswith("Session B")
    assert result["finished"] == 1
    assert "Session A" in page.typed


def test_not_loaded_frames_are_skipped(monkeypatch):
    empty = FakeFrame("")
    page = FakePage([empty])
    monkeypatch.setattr(cdp, "attach", lambda cdp_url="": (type("P", (), {"stop": lambda self: None})(), page))
    result = cdp.finish()
    assert result["sessions"][0] == {"skipped": "not loaded"}


def test_the_limit_stops_the_run(monkeypatch):
    frames = [FakeFrame(f"Session {i} " + "z" * 400) for i in range(4)]
    page = FakePage(frames)
    monkeypatch.setattr(cdp, "attach", lambda cdp_url="": (type("P", (), {"stop": lambda self: None})(), page))
    result = cdp.finish(limit=2)
    sent = [s for s in result["sessions"] if s.get("sent")]
    assert len(sent) == 2
    assert page.pressed.count("Enter") == 2


def test_the_cli_writes_a_report(monkeypatch, tmp_path):
    monkeypatch.setattr(cdp, "finish", lambda **kwargs: {
        "ok": True, "dry_run": False, "finished": 1, "mounted": 1,
        "sessions": [{"title": "Session A", "sent": True, "answer_started": True}]})
    report = tmp_path / "report.json"
    result = runner.invoke(app, ["finish", "--json", "--report", str(report)])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["finished"] == 1
    assert json.loads(report.read_text(encoding="utf-8"))["finished"] == 1


def test_the_cli_reports_a_missing_editor(monkeypatch, tmp_path):
    monkeypatch.setattr(cdp, "finish", lambda **kwargs: (_ for _ in ()).throw(
        cdp.SessionError("could not attach to VS Code", "start it with --remote-debugging-port=9411")))
    result = runner.invoke(app, ["finish"])
    assert result.exit_code == 1
    assert "--remote-debugging-port=9411" in result.output
