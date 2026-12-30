"""The daily brief: topics in, one dated document out."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from navig_perplexity import brief, engine
from navig_perplexity.commands import perplexity as cli

from fake_driver import FakeDriver

runner = CliRunner()


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    FakeDriver.instances = []
    FakeDriver.fail_at = None
    FakeDriver.answer_text = "An answer."
    FakeDriver.sources = ["https://example.com/source"]
    FakeDriver.media_urls = []
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("NAVIG_SESSION_ID", "session-test")
    monkeypatch.delenv("DSH_SESSION_ID", raising=False)
    monkeypatch.setattr(engine, "Driver", FakeDriver)
    monkeypatch.setattr(cli, "Driver", FakeDriver)
    return tmp_path


def test_topics_are_read_from_a_markdown_list():
    topics = brief.parse_topics("- AI provenance in 2026\n* something else\n1. third topic\n")
    assert [item["topic"] for item in topics] == ["AI provenance in 2026", "something else", "third topic"]
    assert all(item["kind"] == "article" for item in topics)


def test_a_research_prefix_marks_the_topic():
    topics = brief.parse_topics("- research: the state of AI provenance\n- normal topic\n")
    assert topics[0]["kind"] == "research"
    assert topics[0]["topic"] == "the state of AI provenance"
    assert topics[1]["kind"] == "article"


def test_headings_and_plain_lines_are_ignored():
    topics = brief.parse_topics("# Brief topics\n\nsome prose\n- a real topic\n")
    assert [item["topic"] for item in topics] == ["a real topic"]


def test_the_brief_keeps_content_and_sources_per_section():
    text = brief.brief_markdown("2026-10-21", [
        {"topic": "topic one", "kind": "article", "content": "Answer one.",
         "sources": ["https://a.example/1"]},
        {"topic": "topic two", "kind": "research", "content": "Answer two.", "sources": []},
    ])
    assert "# Morning brief — 2026-10-21" in text
    assert "## 1. topic one" in text and "## 2. topic two" in text
    assert "Answer one." in text and "https://a.example/1" in text
    assert "_Deep Research_" in text


def test_the_command_writes_one_dated_document(monkeypatch, tmp_path):
    sent: list[str] = []

    def fake_delegate(prompt, **kwargs):
        sent.append(kwargs.get("mode"))
        return {"success": True, "content": f"Answer for {prompt}", "sources": ["https://s"]}

    monkeypatch.setattr(cli, "_delegate", fake_delegate)
    result = runner.invoke(cli.app, ["brief", "--topic", "topic one", "--topic",
                                     "research: topic two", "--out", str(tmp_path), "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["topics"] == 2
    target = payload["path"]
    text = open(target, encoding="utf-8").read()
    assert "topic one" in text and "topic two" in text
    assert sent == ["search", "research"]


def test_no_topics_is_an_actionable_error():
    result = runner.invoke(cli.app, ["brief"])
    assert result.exit_code == 1
    assert "no topics" in result.output


def test_a_failed_topic_is_reported_beside_the_answered_ones(monkeypatch, tmp_path):
    def fake_delegate(prompt, **kwargs):
        from navig_perplexity.engine import DelegationError

        if prompt == "topic one":
            raise DelegationError("boom")
        return {"content": "Answer two."}

    monkeypatch.setattr(cli, "_delegate", fake_delegate)
    result = runner.invoke(cli.app, ["brief", "--topic", "topic one", "--topic", "topic two",
                                     "--out", str(tmp_path), "--json"])
    assert result.exit_code == 0, result.output
    text = open(json.loads(result.output)["path"], encoding="utf-8").read()
    assert "failed: perplexity: boom" in text and "Answer two." in text


def test_the_brief_follows_the_operators_language_not_the_topics(monkeypatch, tmp_path):
    asked: list[str] = []

    def fake_delegate(prompt, **kwargs):
        asked.append(prompt)
        return {"content": "## Новости ИИ-агентов [1]\n\n- Вышла новая версия [1].", "sources": ["https://s.example/a"]}

    monkeypatch.setattr(cli, "_delegate", fake_delegate)
    monkeypatch.setattr(brief, "operator_language", lambda: "Russian")
    result = runner.invoke(cli.app, ["brief", "--topic", "what changed in AI agents", "--out", str(tmp_path), "--json"])
    assert result.exit_code == 0, result.output
    text = open(json.loads(result.output)["path"], encoding="utf-8").read()
    assert asked[0].startswith("what changed in AI agents\n\nWrite the whole answer in Russian")
    assert text.startswith("# Утренний обзор — ") and "**Источники**" in text and "_Поиск_" in text
    assert "## 1. Новости ИИ-агентов\n" in text and "what changed" not in text
    assert "topic(s)" not in text and "Sources" not in text


def test_the_language_option_beats_the_setting(monkeypatch, tmp_path):
    asked: list[str] = []
    monkeypatch.setattr(cli, "_delegate", lambda prompt, **k: asked.append(prompt) or {"content": "Bonjour."})
    monkeypatch.setattr(brief, "operator_language", lambda: "Russian")
    result = runner.invoke(cli.app, ["brief", "--topic", "news", "--language", "French", "--out", str(tmp_path), "--json"])
    text = open(json.loads(result.output)["path"], encoding="utf-8").read()
    assert "in French" in asked[0] and text.startswith("# Brief du matin")
    assert "## 1. news" in text and "Bonjour." in text  # no title came back: the topic stays


@pytest.mark.parametrize("content, expected", [
    ("## A title\n\nBody", ("A title", "Body")),
    ("**A title:**\nBody", ("A title", "Body")),
    ("Body only\nmore", ("", "Body only\nmore")),
    ("## A title", ("", "## A title")),
    ("## " + "x" * 130 + "\nBody", ("", "## " + "x" * 130 + "\nBody")),
], ids=["heading", "bold", "none", "nothing under it", "too long"])
def test_a_title_is_taken_only_when_it_is_one(content, expected):
    assert brief.split_title(content) == expected


def test_every_language_has_the_same_words():
    keys = {code: set(brief._words(code)) for code in ("en", "fr", "ru")}
    assert keys["en"] == keys["fr"] == keys["ru"]
    assert brief.words("Klingon") == brief.words(None) == brief._words("en")
