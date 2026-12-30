"""The Comet sidebar assistant: answer from the page the operator is looking at."""

from __future__ import annotations


import pytest
from typer.testing import CliRunner

from navig_perplexity import sidebar
from navig_perplexity.commands import perplexity as cli

from fake_driver import FakeDriver

runner = CliRunner()


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    FakeDriver.instances = []
    FakeDriver.fail_at = None
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("NAVIG_SESSION_ID", "session-test")
    monkeypatch.delenv("DSH_SESSION_ID", raising=False)
    monkeypatch.setattr(cli, "Driver", FakeDriver)
    return tmp_path


def test_the_answer_is_the_prose_block_not_the_question():
    payload = {"answer": "The page is about provenance.", "blocks": 2,
               "citations": ["https://a.example/x", "perplexity"], "body": ""}
    assert sidebar.answer_from_payload(payload) == "The page is about provenance."


def test_only_http_sources_are_kept():
    payload = {"citations": ["https://a.example/x", "perplexity", "http://b.example/y"]}
    assert sidebar.sources_from_payload(payload) == ["https://a.example/x", "http://b.example/y"]


def test_a_page_needle_matches_by_substring():
    urls = ["chrome://newtab/", "https://schema.cx/genesis", "https://example.com/x"]
    assert sidebar.pick_page(urls, "schema.cx") == 1
    assert sidebar.pick_page(urls, "SCHEMA") == 1
    assert sidebar.pick_page(urls, "nothing-here") is None
    assert sidebar.pick_page(urls, "") is None


def test_no_debug_port_is_an_actionable_error(monkeypatch):
    monkeypatch.setattr(sidebar, "find_comet_port", lambda ports=sidebar.DEFAULT_PORTS: None)
    result = sidebar.ask("summarise this page")
    assert result["ok"] is False
    assert "debug port" in result["error"]
    assert "--remote-debugging-port" in result["hint"]


def test_an_unmatched_page_needle_lists_the_open_tabs(monkeypatch):
    class Page:
        url = "https://www.perplexity.ai/sidecar?copilot=true"

    class Context:
        pages = [Page()]

        def new_page(self):
            raise AssertionError("a substring miss must not open a tab")

    class Browser:
        contexts = [Context()]

    class Chromium:
        @staticmethod
        def connect_over_cdp(url):
            return Browser()

    class FakePlaywright:
        chromium = Chromium()

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class SyncApi:
        @staticmethod
        def sync_playwright():
            return FakePlaywright()

    import types

    modules = __import__("sys").modules
    monkeypatch.setitem(modules, "playwright", types.SimpleNamespace(sync_api=SyncApi))
    monkeypatch.setitem(modules, "playwright.sync_api", SyncApi)
    monkeypatch.setattr(sidebar, "find_comet_port", lambda ports=sidebar.DEFAULT_PORTS: 9224)
    result = sidebar.ask("what is this?", page="no-such-tab")
    assert result["ok"] is False
    assert "no open tab matches" in result["error"]


def test_the_command_prints_the_answer(monkeypatch):
    monkeypatch.setattr(
        sidebar, "ask",
        lambda question, **kwargs: {"ok": True, "answer": "It is about provenance.",
                                    "sources": ["https://x"], "elapsed_s": 2.0, "page": "p"},
    )
    result = runner.invoke(cli.app, ["comet", "summarise the page"])
    assert result.exit_code == 0, result.output
    assert "It is about provenance." in result.output


def test_the_command_reports_an_error_with_its_hint(monkeypatch):
    monkeypatch.setattr(
        sidebar, "ask",
        lambda question, **kwargs: {"ok": False, "error": "Comet is not exposing a debug port",
                                    "hint": "start Comet with --remote-debugging-port=9224"},
    )
    result = runner.invoke(cli.app, ["comet", "summarise the page"])
    assert result.exit_code == 1
    assert "debug port" in result.output
    assert "--remote-debugging-port" in result.output
