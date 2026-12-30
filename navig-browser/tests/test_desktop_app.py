"""``cdp do`` hands a task to the desktop app through files, and reports what became of it."""

from __future__ import annotations

import json
import sys
import threading
import time

import pytest
from typer.testing import CliRunner

from navig_browser import desktop_app
from navig_browser.commands.cdp import cdp_app


@pytest.fixture
def app(tmp_path, monkeypatch):
    """The folder of an app that is there; what it is started with is kept, not run."""
    monkeypatch.setenv("NAVIG_BROWSER_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(desktop_app, "_POLL", 0.01)
    (tmp_path / "app.json").write_text(json.dumps({"exe": sys.executable, "version": "0"}), encoding="utf-8")
    started: list[list[str]] = []
    monkeypatch.setattr(desktop_app.subprocess, "Popen", lambda args, **_: started.append(args))
    return tmp_path, started


def _works(root, *reports):
    """Do as the app does: take the task, then write one report after another."""

    def run():
        tasks = root / "automation" / "tasks"
        for _ in range(500):
            if found := [p for p in tasks.glob("*.json") if ".status" not in p.name]:
                break
            time.sleep(0.01)
        found[0].unlink()
        for r in reports:
            (tasks / f"{found[0].stem}.status.json").write_text(json.dumps(r), encoding="utf-8")
            time.sleep(0.05)

    t = threading.Thread(target=run)
    t.start()
    return t


def test_the_task_is_a_file_and_only_its_name_is_on_the_command_line(app):
    root, started = app
    task = desktop_app.start("  Write to Ana  ", "mail.test")
    assert started == [[sys.executable, "--automation", f"--task={task}"]]
    left = json.loads((root / "automation" / "tasks" / f"{task}.json").read_text(encoding="utf-8"))
    assert left == {"goal": "Write to Ana", "url": "https://mail.test"}
    # What the app takes for a name.
    assert len(task) == 32 and set(task) <= set("0123456789abcdef")


@pytest.mark.parametrize("goal, url", [("  ", None), ("x" * 5000, None), ("read it", "file:///C:/x"), ("read it", "javascript://x")])
def test_what_cannot_be_done_starts_nothing(app, goal, url):
    root, started = app
    with pytest.raises(desktop_app.DesktopAppError):
        desktop_app.start(goal, url)
    assert not started and not (root / "automation").exists()


def test_it_is_followed_to_its_end(app, monkeypatch):
    log = [{"who": "you", "text": "Buy it"}, {"who": "did", "act": "open", "text": "https://a.test/"}]
    reports = [{"state": "waiting", "summary": "", "log": []}, {"state": "working", "summary": "", "log": log},
               {"state": "asking", "summary": "buy: Pay", "log": log}, {"state": "asking", "summary": "buy: Pay", "log": log},
               {"state": "done", "summary": "Bought.", "log": log}]
    monkeypatch.setattr(desktop_app, "status", lambda _task: reports.pop(0))
    r = CliRunner().invoke(cdp_app, ["do", "Buy it"])
    assert r.exit_code == 0, r.output
    # Each thing once, however often it is looked at.
    for words in ("Opened https://a.test/", "waits for you in its window: buy: Pay", "Bought."):
        assert r.output.count(words) == 1, r.output


@pytest.mark.parametrize("state", ["failed", "stopped"])
def test_what_was_not_done_is_not_a_success(app, state):
    root, _ = app
    t = _works(root, {"state": state, "summary": "", "log": []})
    r = CliRunner().invoke(cdp_app, ["do", "Read it", "--json"])
    t.join()
    said = json.loads(r.stdout)
    assert r.exit_code == 1 and said["ok"] is False and said["state"] == state


def test_an_app_that_does_not_answer_does_not_get_the_task_later(app, monkeypatch):
    root, _ = app
    monkeypatch.setattr(desktop_app, "STARTS_WITHIN", 0.05)
    r = CliRunner().invoke(cdp_app, ["do", "Read it"])
    assert r.exit_code == 1 and "did not take the task" in r.output
    assert not list((root / "automation" / "tasks").iterdir())


def test_without_the_app_it_says_how_to_get_on(tmp_path, monkeypatch):
    monkeypatch.setenv("NAVIG_BROWSER_DATA_DIR", str(tmp_path))
    r = CliRunner().invoke(cdp_app, ["do", "Read it", "--json"])
    assert r.exit_code == 1 and "Open it once" in json.loads(r.stdout)["error"]
