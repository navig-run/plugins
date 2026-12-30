"""Thinking: the model menu's own switch is what makes an article argued, not one fast pass."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from navig_perplexity import engine, registry, tasks
from navig_perplexity.commands import perplexity as cli

from fake_driver import FakeDriver

runner = CliRunner()

MODELS = [
    {"label": "Claude Sonnet 5.5 Thinking", "detail": "Anthropic's fast model", "thinking": True},
    {"label": "Claude Sonnet 5.5", "detail": "Anthropic's fast model", "thinking": False},
    {"label": "Gemini 3.8 Flash", "detail": "Google's fast model", "thinking": False},
    {"label": "GPT-6.1 Sol", "detail": "OpenAI", "thinking": True},
    {"label": "Best", "detail": "selects the best available model", "thinking": False},
]


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    FakeDriver.instances = []
    FakeDriver.fail_at = None
    FakeDriver.answer_text = "a detailed answer"
    FakeDriver.sources = []
    FakeDriver.media_urls = []
    FakeDriver.sidebar_titles = []
    FakeDriver.thinking_on = False
    FakeDriver.thinking_supported = True
    FakeDriver.thinking_calls = []
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("NAVIG_SESSION_ID", "session-test")
    monkeypatch.delenv("DSH_SESSION_ID", raising=False)
    monkeypatch.setattr(engine, "Driver", FakeDriver)
    monkeypatch.setattr(cli, "Driver", FakeDriver)
    return tmp_path


def caps():
    return registry.build(MODELS)


def test_an_article_turns_reasoning_on_by_default():
    decision = tasks.route("Write a 1200-word article about provenance for AI changes",
                           task="article", models=caps())
    assert decision.task.name == "article"
    assert decision.reasoning == "on"


def test_a_report_keeps_reasoning_on_by_default():
    decision = tasks.route("Prepare a 2000-word report on AI provenance", task="report", models=caps())
    assert decision.task.name == "report"
    assert decision.reasoning == "on"


def test_social_stays_fast_by_default():
    decision = tasks.route("Three tweets about provenance", task="social", models=caps())
    assert decision.reasoning == "off"


def test_the_cli_flag_forces_thinking_on_for_any_task():
    result = runner.invoke(cli.app, ["ask", "Three tweets about provenance", "--task", "social",
                                     "--thinking", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["reasoning_used"] == "on"
    assert FakeDriver.thinking_calls == [True]


def test_the_cli_flag_forces_thinking_off_for_an_article():
    result = runner.invoke(cli.app, ["ask", "A 1200-word article about provenance",
                                     "--task", "article", "--no-thinking", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["reasoning_used"] == "off"
    assert FakeDriver.thinking_calls == [False]
