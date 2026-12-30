"""Open generated documents in Typora — the reading surface for long text."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from navig_perplexity import editor, engine
from navig_perplexity.commands import perplexity as cli

from fake_driver import FakeDriver

runner = CliRunner()


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    FakeDriver.instances = []
    FakeDriver.fail_at = None
    FakeDriver.answer_text = "A long article body."
    FakeDriver.sources = []
    FakeDriver.media_urls = []
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("NAVIG_SESSION_ID", "session-test")
    monkeypatch.delenv("NAVIG_PERPLEXITY_EDITOR", raising=False)
    monkeypatch.delenv("NAVIG_PERPLEXITY_TYPORA", raising=False)
    monkeypatch.setattr(cli, "Driver", FakeDriver)
    monkeypatch.setattr(engine, "Driver", FakeDriver)
    return tmp_path


# ── editor resolution ──────────────────────────────────────────────────


def test_a_typora_env_override_is_used(tmp_path, monkeypatch):
    exe = tmp_path / "Typora.exe"
    exe.write_bytes(b"MZ")
    monkeypatch.setenv("NAVIG_PERPLEXITY_TYPORA", str(exe))
    kind, path = editor.resolve_editor("typora")
    assert kind == "typora"
    assert path == exe


def test_default_editor_is_available_without_typora(monkeypatch):
    monkeypatch.setenv("NAVIG_PERPLEXITY_TYPORA", "",)
    monkeypatch.setattr(editor, "typora_path", lambda: None)
    kind, path = editor.resolve_editor("")
    assert kind == "default"
    assert path is None


def test_an_explicit_editor_path_is_honoured(tmp_path):
    exe = tmp_path / "sub.exe"
    exe.write_bytes(b"MZ")
    kind, path = editor.resolve_editor(str(exe))
    assert kind == "path"
    assert path == exe


def test_an_unknown_typora_install_is_an_error(monkeypatch, tmp_path):
    monkeypatch.setattr(editor, "typora_path", lambda: None)
    with pytest.raises(editor.EditorError) as excinfo:
        editor.resolve_editor("typora")
    assert "NAVIG_PERPLEXITY_TYPORA" in excinfo.value.hint


def test_opening_typora_spawns_it_with_the_document(tmp_path, monkeypatch):
    exe = tmp_path / "Typora.exe"
    exe.write_bytes(b"MZ")
    doc = tmp_path / "article.md"
    doc.write_text("# hi", encoding="utf-8")
    monkeypatch.setenv("NAVIG_PERPLEXITY_TYPORA", str(exe))
    calls: list[list[str]] = []
    monkeypatch.setattr(editor, "_spawn_detached", lambda args: calls.append(args))
    state = editor.open_document(str(doc), editor="typora")
    assert state["ok"] is True
    assert state["editor"] == "typora"
    assert calls and calls[0][-1] == str(doc)


def test_opening_a_missing_document_is_a_clear_error(tmp_path):
    with pytest.raises(editor.EditorError) as excinfo:
        editor.open_document(str(tmp_path / "nope.md"))
    assert "document not found" in str(excinfo.value)


def test_describe_names_the_editor_and_path():
    line = editor.describe({"ok": True, "editor": "typora", "exe": "C:/Typora.exe", "path": "a.md"})
    assert "a.md" in line and "typora" in line


# ── CLI ────────────────────────────────────────────────────────────────


def test_the_open_command_reports_the_editor(monkeypatch):
    monkeypatch.setattr(editor, "open_document",
                        lambda path, editor="": {"ok": True, "editor": "typora",
                                                 "exe": "x", "path": path})
    result = runner.invoke(cli.app, ["open", "a.md"])
    assert result.exit_code == 0, result.output
    assert "a.md" in result.output


def test_the_open_command_reports_an_editor_error(monkeypatch):
    def boom(path, editor=""):
        raise editor_mod.EditorError("document not found: a.md", "write it first")

    editor_mod = __import__("navig_perplexity.editor", fromlist=["EditorError"])
    monkeypatch.setattr(editor_mod, "open_document", boom)
    result = runner.invoke(cli.app, ["open", "a.md"])
    assert result.exit_code == 1
    assert "document not found" in result.output


def test_write_with_open_sends_the_saved_document_to_the_editor(monkeypatch, tmp_path):
    target = tmp_path / "article.md"
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(editor, "open_document",
                        lambda path, editor="": sent.append((path, editor)) or
                        {"ok": True, "editor": "typora", "exe": "x", "path": path})
    monkeypatch.setattr(cli, "editor", editor, raising=False)
    result = runner.invoke(cli.app, ["write", "Write about provenance", "--task", "article",
                                     "--out", str(target), "--open", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["output_path"] == str(target)
    assert sent and sent[0][0] == str(target)
    assert payload["opened"]["ok"] is True
