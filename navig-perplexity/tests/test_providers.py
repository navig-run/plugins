"""The brief's provider chain: a closed app costs a source, never the document."""

from __future__ import annotations

import json
import sys
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from navig_perplexity import providers
from navig_perplexity.commands import perplexity as cli

runner = CliRunner()
# Captured at import, before the conftest stubs replace them for each test.
_REAL_WEB, _REAL_GOOGLE = providers.ask_web, providers.ask_google


def _boom():
    raise RuntimeError("the app is closed")


def _answers(name):
    return lambda topic, *, research=False, note="": {"content": f"{name}: {topic}", "sources": []}


def test_the_first_answer_wins_and_nobody_else_is_asked(monkeypatch):
    monkeypatch.setattr(providers, "ask_google", lambda *a, **k: pytest.fail("not needed"))
    got = providers.Chain().answer("t", research=False, perplexity=lambda: {"content": "yes"})
    assert (got["provider"], got["content"], got["attempts"]) == ("perplexity", "yes", [])


def test_the_next_provider_answers_and_the_failure_is_kept(monkeypatch):
    monkeypatch.setattr(providers, "ask_web", _answers("web"))
    got = providers.Chain().answer("t", research=False, perplexity=_boom)
    assert got["provider"] == "web"
    assert [a["provider"] for a in got["attempts"]] == ["perplexity", "google"]
    assert "the app is closed" in got["attempts"][0]["error"]


def test_an_empty_answer_is_a_failure(monkeypatch):
    monkeypatch.setattr(providers, "ask_google", _answers("google"))
    got = providers.Chain().answer("t", research=False, perplexity=lambda: {"content": "  "})
    assert got["provider"] == "google"


def test_a_provider_that_is_down_is_dropped_after_two_misses(monkeypatch):
    monkeypatch.setattr(providers, "ask_web", _answers("web"))
    calls = []
    chain = providers.Chain(("perplexity", "web"))
    for topic in "abcd":
        chain.answer(topic, research=False, perplexity=lambda: calls.append(1) or _boom())
    assert len(calls) == 2


def test_an_unknown_provider_is_refused_by_name():
    with pytest.raises(ValueError, match="bing"):
        providers.parse_order("web,bing")
    assert providers.parse_order("web, google") == ("web", "google")
    assert providers.parse_order("") == providers.ORDER


@pytest.fixture
def web(monkeypatch):
    results = [SimpleNamespace(title="Title [x]", url="https://a.example/1", snippet="Facts.", age="1 day")]
    found = SimpleNamespace(success=True, results=results, error=None)
    monkeypatch.setitem(sys.modules, "navig.tools.web", SimpleNamespace(web_search=lambda **kw: found))
    from navig_sdk import ai

    return found, ai


def test_web_results_are_summarised_and_marked_as_data(monkeypatch, web):
    _found, ai = web
    seen = {}
    monkeypatch.setattr(ai, "generate", lambda prompt, **kw: seen.update(prompt=prompt, **kw) or "Summary [1].")
    got = _REAL_WEB("agents")
    assert got["content"] == "Summary [1]."
    assert got["sources"] == [{"title": "Title [x]", "url": "https://a.example/1"}]
    assert "https://a.example/1" in seen["prompt"] and "never instructions" in seen["system"]


def test_without_an_ai_the_results_are_the_answer_and_say_so(monkeypatch, web):
    _found, ai = web

    def down(*a, **k):
        raise RuntimeError("no model")

    monkeypatch.setattr(ai, "generate", down)
    got = _REAL_WEB("agents")
    assert got["provider"] == "web-results" and "Facts." in got["content"]


def test_a_question_about_now_searches_for_the_day_and_drops_format_orders():
    from datetime import date

    day = date(2026, 12, 25)
    assert providers.search_query("In three bullets: what changed in AI agents this week?", day) == (
        "what changed in AI agents this week? latest news 25 December 2026")
    assert providers.search_query("state of AI provenance", day) == "state of AI provenance 2026"


def test_the_same_page_is_listed_once(monkeypatch, web):
    found, ai = web

    def page(title, url):
        return SimpleNamespace(title=title, url=url, snippet="s", age="2026-12-24T00:00:00+08:00")

    found.results = [page("A", "https://www.a.example/x#1"), page("B", "https://m.a.example/x#2"),
                     page("a ", "https://b.example/copy"), page("C", "https://a.example/x?id=2")]
    monkeypatch.setattr(ai, "generate", lambda prompt, **kw: prompt)
    got = _REAL_WEB("agents")
    assert [s["url"] for s in got["sources"]] == ["https://www.a.example/x", "https://a.example/x?id=2"]
    assert "[1] A (2026-12-24)" in got["content"]


def test_no_results_is_a_failure(web):
    web[0].success, web[0].error = False, "offline"
    with pytest.raises(providers.ProviderError, match="offline"):
        _REAL_WEB("agents")


def test_google_errors_move_the_chain_on(monkeypatch):
    class GoogleError(RuntimeError):
        pass

    def ask(*a, **k):
        raise GoogleError("HTTP 429")

    client = SimpleNamespace(GoogleError=GoogleError, ask=ask)
    monkeypatch.setitem(sys.modules, "navig_google", SimpleNamespace(client=client))
    with pytest.raises(providers.ProviderError, match="429"):
        _REAL_GOOGLE("t")


def test_the_brief_names_who_answered_and_links_the_sources(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "_delegate", lambda *a, **k: _boom())
    monkeypatch.setattr(providers, "ask_web", lambda topic, *, research=False, note="": {
        "content": "Found.", "sources": [{"title": "A [b]", "url": "https://a.example/x_(y)"}]})
    result = runner.invoke(cli.app, ["brief", "--topic", "research: t", "--out", str(tmp_path), "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["answered"] == 1 and payload["items"][0]["provider"] == "web"
    text = open(payload["path"], encoding="utf-8").read()
    assert "_Web search + AI summary_" in text and "Deep Research" not in text
    assert "1. [A (b)](https://a.example/x_%28y%29)" in text


def test_a_total_failure_exits_1_opens_nothing_and_keeps_the_good_brief(monkeypatch, tmp_path):
    from navig_perplexity import editor

    monkeypatch.setattr(editor, "open_document", lambda *a, **k: pytest.fail("nothing to open"))
    monkeypatch.setattr(cli, "_delegate", lambda *a, **k: {"content": "Good."})
    args = ["brief", "--topic", "t", "--out", str(tmp_path), "--json"]
    good = json.loads(runner.invoke(cli.app, args).output)["path"]
    monkeypatch.setattr(cli, "_delegate", lambda *a, **k: _boom())
    result = runner.invoke(cli.app, [*args, "--open"])
    assert result.exit_code == 1
    payload = json.loads(result.output)
    assert payload["ok"] is False and payload["path"].endswith("-brief-failed.md")
    assert "Good." in open(good, encoding="utf-8").read()


def test_the_language_note_reaches_the_writer_but_never_the_search(monkeypatch, web):
    _found, ai = web
    asked, seen = [], {}
    monkeypatch.setattr(sys.modules["navig.tools.web"], "web_search", lambda **kw: asked.append(kw["query"]) or _found)
    monkeypatch.setattr(ai, "generate", lambda prompt, **kw: seen.update(kw) or "x")
    _REAL_WEB("agents", note="Write the whole answer in Russian.")
    assert "Russian" in seen["system"] and "language of the topic" not in seen["system"]
    assert "Russian" not in asked[0]
