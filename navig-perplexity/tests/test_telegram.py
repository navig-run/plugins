"""Telegram delivery of the brief: summary message + the markdown document."""

from __future__ import annotations

import json

import pytest

from typer.testing import CliRunner

from navig_perplexity import telegram
from navig_perplexity.commands import perplexity as cli

runner = CliRunner()


# Captured at import, before the conftest stub replaces it for each test.
_REAL_SHARED_TOKEN = telegram._shared_token


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    for name in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(telegram, "_config_value", lambda key: "")
    return tmp_path


def test_no_token_is_actionable():
    with pytest.raises(telegram.TelegramError) as excinfo:
        telegram.post_brief(__import__("pathlib").Path("x.md"))
    assert "telegram.bot_token" in excinfo.value.hint


def test_a_vault_only_token_is_found(monkeypatch):
    """Env and config are empty; the token NAVIG core resolves (vault, .env) still counts."""
    monkeypatch.setattr(telegram, "_shared_token", lambda: "vault-token")
    assert telegram.token() == "vault-token"


def test_the_environment_still_wins_over_the_shared_token(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "env-token")
    monkeypatch.setattr(telegram, "_shared_token", lambda: "vault-token")
    assert telegram.token() == "env-token"


def test_a_broken_core_resolver_falls_back_to_config(monkeypatch):
    import sys
    import types

    broken = types.ModuleType("navig.messaging.secrets")

    def boom():
        raise RuntimeError("vault locked")

    broken.resolve_telegram_bot_token = boom
    monkeypatch.setitem(sys.modules, "navig.messaging.secrets", broken)
    monkeypatch.setattr(telegram, "_shared_token", _REAL_SHARED_TOKEN)  # undo the autouse stub
    monkeypatch.setattr(telegram, "_config_value", lambda key: "config-token")
    assert telegram.token() == "config-token"


def test_summary_keeps_the_title_topics_and_excerpts():
    markdown = """# Morning brief — 2026-10-21

_Generated from 2 topic(s)._

## 1. Topic one

Answer one, first sentence. Answer one, second sentence.

**Sources**
- https://a.example/1

## 2. Topic two

Answer two.
"""
    html = telegram.summary_html(markdown)
    assert "Morning brief — 2026-10-21" in html
    assert "Topic one" in html and "Topic two" in html
    assert "Answer one, first sentence." in html
    assert "<b>" in html


def test_the_summary_escapes_html():
    html = telegram.summary_html("# T\n\n## 1. A & B <tag>\n\ntext <b>not markup</b>\n")
    assert "&amp;" in html and "&lt;tag&gt;" in html
    assert "<b>not markup</b>" not in html


def test_post_brief_sends_a_message_and_a_document(monkeypatch, tmp_path):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "987654321")
    target = tmp_path / "brief.md"
    target.write_text("# Morning brief\n\n## 1. Topic\n\nAn answer.\n", encoding="utf-8")
    calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(telegram, "_post", lambda method, key, data, timeout=30.0:
                        calls.append((method, data)) or {"result": {"message_id": 11}})
    monkeypatch.setattr(telegram, "_post_file", lambda method, key, fields, *, file_field, path, timeout=60.0:
                        calls.append((method, fields)) or {"result": {"message_id": 12}})
    result = telegram.post_brief(target)
    assert result["ok"] is True
    assert result["chat"] == "987654321"
    methods = [method for method, _ in calls]
    assert methods == ["sendMessage", "sendDocument"]
    message_fields = calls[0][1]
    assert message_fields["parse_mode"] == "HTML"
    assert "Topic" in message_fields["text"]


def test_a_401_masks_the_token(monkeypatch):
    import urllib.error

    def boom(request, timeout=30):
        raise urllib.error.HTTPError("https://api.telegram.org", 401, "Unauthorized", {}, None)

    monkeypatch.setattr(telegram.urllib.request, "urlopen", boom)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:SECRETSECRETSECRET")
    with pytest.raises(telegram.TelegramError) as excinfo:
        telegram._post("sendMessage", "123456:SECRETSECRETSECRET", {"chat_id": "1", "text": "hi"})
    assert "SECRET" not in str(excinfo.value)
    assert "bot token" in str(excinfo.value)


def test_the_cli_delivers_the_brief_to_telegram(monkeypatch, tmp_path):
    sent = {}

    def fake_delegate(prompt, **kwargs):
        return {"success": True, "content": "An answer.", "sources": ["https://s"]}

    monkeypatch.setattr(cli, "_delegate", fake_delegate)
    monkeypatch.setattr(telegram, "post_brief",
                        lambda path, chat="": sent.update(path=str(path), chat=chat) or {
                            "ok": True, "chat": "42", "file": str(path)})
    result = runner.invoke(cli.app, ["brief", "--topic", "t", "--out", str(tmp_path),
                                         "--telegram", "--telegram-chat", "42", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["telegram"]["ok"] is True
    assert sent["chat"] == "42"
    assert sent["path"].endswith("-brief.md")


def test_a_telegram_failure_does_not_lose_the_brief(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "_delegate", lambda prompt, **kw: {
        "success": True, "content": "An answer.", "sources": []})

    def boom(path, chat=""):
        raise telegram.TelegramError("chat not found", "press Start in Telegram")

    monkeypatch.setattr(telegram, "post_brief", boom)
    result = runner.invoke(cli.app, ["brief", "--topic", "t", "--out", str(tmp_path),
                                         "--send", "--telegram-chat", "42", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["telegram"]["ok"] is False
    assert payload["path"]


@pytest.fixture
def telegram_wire(monkeypatch):
    """Everything core would put on Telegram's wire, recorded instead of sent."""
    document = pytest.importorskip("navig.notify.document")
    wire = {"text": [], "files": [], "whole": True}
    monkeypatch.setattr("navig.messaging.notify_operator.resolve_operator_chat_id", lambda: "42")
    monkeypatch.setattr(document, "_send_text",
                        lambda target, title, body, **kw: wire["text"].append((target, title, body)) or (True, wire["whole"]))
    monkeypatch.setattr(document, "_send_file", lambda target, path, **kw: wire["files"].append(path.name))
    return wire


@pytest.fixture
def brief_file(tmp_path):
    target = tmp_path / "2026-12-25-brief.md"
    target.write_text("# Morning brief\n\n## 1. Topic\n\nAn **answer**.\n", encoding="utf-8")
    return target


@pytest.mark.parametrize("off", ["cell", "pause", "master"])
def test_the_brief_is_filed_but_not_posted_while_telegram_is_off(telegram_wire, brief_file, off):
    from navig.notify import feed, policy, prefs

    if off == "cell":
        prefs.set_cell("briefing", "telegram", False)
    elif off == "master":
        prefs.set_setting("master_enabled", False)
    else:
        policy.set_policy("briefing", {"paused_until": -1})

    result = telegram.deliver_brief(brief_file)

    assert telegram_wire["text"] == telegram_wire["files"] == []
    assert result["ok"] is True and result["sent"] is False and result["feed"] is True
    assert len(feed.list_items(limit=5, type_key="briefing")) == 1


@pytest.mark.parametrize("whole", [True, False], ids=["whole", "cut"])
def test_the_brief_goes_out_formatted_with_its_file_only_when_cut(telegram_wire, brief_file, whole):
    telegram_wire["whole"] = whole
    first = telegram.deliver_brief(brief_file)
    assert first["sent"] is True and first["feed"] is True
    assert telegram_wire["text"] == [("42", "Morning brief", "## 1. Topic\n\nAn **answer**.")]
    assert telegram_wire["files"] == ([] if whole else ["2026-12-25-brief.md"])
    again = telegram.deliver_brief(brief_file)
    assert "already" in again["reason"] and len(telegram_wire["text"]) == 1


@pytest.mark.parametrize("reason, posted", [("brain_not_upgraded", True), ("unreachable", True),
                                            ("timeout", False)])
def test_a_brain_that_cannot_take_it(monkeypatch, brief_file, reason, posted):
    """Posted from here only when the Brain certainly never got it: a timeout may have sent it."""
    document = pytest.importorskip("navig.notify.document")
    from navig.brain.client import BrainUnavailable

    def refuse(*a, **k):
        raise BrainUnavailable("no", reason=reason)

    calls = []
    monkeypatch.setattr(document, "deliver", refuse)
    monkeypatch.setattr(telegram, "post_brief", lambda path, chat="": calls.append(path) or {"ok": True})
    if posted:
        result = telegram.deliver_brief(brief_file)
        assert result["sent"] is True and result["feed"] is False
        assert "NAVIG OS" in result["reason"]
    else:
        with pytest.raises(telegram.TelegramError):
            telegram.deliver_brief(brief_file)
    assert len(calls) == int(posted)


def test_the_summary_leaves_the_sources_out_in_every_language():
    from navig_perplexity.telegram import summary_html

    text = summary_html("# Обзор\n\n## 1. Тема\n\n_Поиск_\n\nОтвет.\n\n**Источники**\n\n1. [a](https://a.example)\n")
    assert "Ответ." in text and "a.example" not in text
