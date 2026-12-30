"""The CLI contract: content on stdout, --json for the structured result, non-zero on failure."""

from __future__ import annotations

import json

import pytest
import typer
from typer.testing import CliRunner

from navig_perplexity import engine
from navig_perplexity.commands import perplexity as cli

from fake_driver import FakeDriver

runner = CliRunner()


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    FakeDriver.instances = []
    FakeDriver.fail_at = None
    FakeDriver.reported_model = None
    FakeDriver.answer_text = "the finished work"
    FakeDriver.sources = ["https://example.com/source"]
    FakeDriver.sidebar_titles = []
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "data"))
    # A stable session identity: the harness exports a real one, and a cleanup is scoped to it.
    monkeypatch.setenv("NAVIG_SESSION_ID", "session-test")
    monkeypatch.delenv("DSH_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.setattr(engine, "Driver", FakeDriver)
    # The model/thread commands talk to the driver directly; point them at the fake too.
    monkeypatch.setattr(cli, "Driver", FakeDriver)
    return tmp_path


def invoke(*args: str):
    return runner.invoke(cli.app, list(args))


# ── ask ──────────────────────────────────────────────────────────────────


def test_ask_prints_the_content_then_a_metadata_line():
    result = invoke("ask", "write an article about spatial browsers")
    assert result.exit_code == 0
    lines = result.output.strip().splitlines()
    assert lines[0] == "the finished work"
    assert "article" in result.output
    assert "reasoning" in result.output


def test_ask_quiet_prints_the_content_only():
    result = invoke("ask", "write an article", "--quiet")
    assert result.exit_code == 0
    assert result.output.strip() == "the finished work"


def test_ask_json_carries_the_structured_result():
    result = invoke("ask", "write an article", "--json")
    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["success"] is True
    assert payload["content"] == "the finished work"
    assert payload["sources"] == ["https://example.com/source"]
    assert payload["model_used"]
    assert payload["thread_alias"]
    assert payload["answer"] == payload["content"]  # old contract kept


def test_ask_passes_task_and_reasoning_through():
    result = json.loads(
        invoke("ask", "work out why the build fails", "--task", "investigate",
               "--reasoning", "on", "--json").output
    )
    assert result["task_type"] == "investigate"
    assert result["reasoning_used"] == "on"
    assert result["reasoning_requested"] == "on"


def test_ask_continue_reuses_the_conversation():
    first = json.loads(invoke("ask", "give me names", "--topic", "branding", "--json").output)
    second = json.loads(
        invoke("ask", "improve option seven", "--continue", first["thread_alias"], "--json").output
    )
    assert second["thread_alias"] == first["thread_alias"]


def test_ask_reads_a_prompt_file(tmp_path):
    brief = tmp_path / "brief.md"
    brief.write_text("write an article", encoding="utf-8")
    result = invoke("ask", f"@{brief}", "--json")
    assert result.exit_code == 0
    assert json.loads(result.output)["question"] == "write an article"


def test_a_relative_prompt_path_resolves_where_the_operator_stood(monkeypatch, tmp_path):
    brief = tmp_path / "brief.md"
    brief.write_text("research the bug classes", encoding="utf-8")
    monkeypatch.setenv("NAVIG_INVOCATION_CWD", str(tmp_path))
    assert cli._read_path("brief.md") == "research the bug classes"


def test_a_missing_prompt_file_exits_two(tmp_path):
    with pytest.raises(typer.Exit) as excinfo:
        cli._read_path(str(tmp_path / "nope.md"))
    assert excinfo.value.exit_code == 2


def test_a_routing_error_exits_non_zero_with_a_hint():
    result = invoke("ask", "write", "--model", "GPT-6 Astra Max")
    assert result.exit_code == 1
    assert "gated" in result.output


def test_a_failed_verification_exits_non_zero_with_the_reason():
    FakeDriver.fail_at = "verify_target"
    result = invoke("ask", "write an article")
    assert result.exit_code == 1
    assert "did not stick" in result.output


def test_ask_writes_the_result_to_a_file(tmp_path):
    target = tmp_path / "out.md"
    result = invoke("ask", "write an article", "--out", str(target), "--quiet")
    assert result.exit_code == 0
    assert target.read_text(encoding="utf-8") == "the finished work"


# ── write ────────────────────────────────────────────────────────────────


def test_write_defaults_to_the_article_task():
    payload = json.loads(invoke("write", "Write an article about spatial browsers", "--json").output)
    assert payload["task_type"] == "article"
    assert payload["success"] is True


def test_write_takes_a_marketing_task():
    payload = json.loads(
        invoke("write", "Launch copy for NAVIG Anchor", "--task", "marketing", "--json").output
    )
    assert payload["task_type"] == "marketing"


def test_write_full_writes_a_document(tmp_path):
    target = tmp_path / "piece.md"
    invoke("write", "write an article", "--out", str(target))
    assert "## Prompt" in target.read_text(encoding="utf-8")


# ── the registry commands ────────────────────────────────────────────────


def test_threads_list_shows_a_delegated_conversation():
    invoke("ask", "give me names", "--topic", "branding", "--quiet")
    result = invoke("threads", "list")
    assert result.exit_code == 0
    assert "branding" in result.output


def test_threads_list_json_is_stable():
    invoke("ask", "give me names", "--topic", "branding", "--quiet")
    payload = json.loads(invoke("threads", "list", "--json").output)
    assert payload["ok"] is True
    assert payload["threads"][0]["alias"] == "branding"


def test_threads_show_reports_identity_and_state():
    invoke("ask", "give me names", "--topic", "branding", "--quiet")
    payload = json.loads(invoke("threads", "show", "branding", "--json").output)
    thread = payload["thread"]
    assert thread["alias"] == "branding"
    assert thread["remote_id"]
    assert thread["turns"] == 1


def test_threads_archive_hides_it_from_the_list():
    invoke("ask", "give me names", "--topic", "branding", "--quiet")
    assert invoke("threads", "archive", "branding").exit_code == 0
    assert json.loads(invoke("threads", "list", "--json").output)["threads"] == []
    archived = json.loads(invoke("threads", "list", "--all", "--json").output)["threads"]
    assert archived[0]["alias"] == "branding"


def test_an_unknown_alias_is_a_clean_error():
    result = invoke("threads", "show", "nope")
    assert result.exit_code == 1
    assert "no conversation named" in result.output


# ── models ───────────────────────────────────────────────────────────────


def test_models_capabilities_show_the_routing_traits():
    result = invoke("models", "--capabilities")
    assert result.exit_code == 0
    assert "Kimi K3 Thinking" in result.output
    payload = json.loads(invoke("models", "--json").output)
    labels = {c["label"]: c for c in payload["capabilities"]}
    assert labels["Kimi K3 Thinking"]["thinking"] is True





# ── cleaning up after a session ──────────────────────────────────────────


def test_delete_previews_before_it_deletes():
    invoke("ask", "Write an article about spatial browsers", "--quiet")
    result = invoke("threads", "delete", "article")
    assert result.exit_code == 0
    assert "would be deleted" in result.output
    assert json.loads(invoke("threads", "list", "--json").output)["threads"]


def test_delete_with_yes_removes_a_scratch_conversation():
    invoke("ask", "ping", "--task", "rewrite", "--quiet")   # short disposable task -> temporary
    FakeDriver.sidebar_titles = ["ping"]
    result = invoke("threads", "delete", "rewrite", "--yes")
    assert result.exit_code == 0
    assert "deleted rewrite" in result.output
    assert FakeDriver.sidebar_titles == []
    assert json.loads(invoke("threads", "list", "--json").output)["threads"] == []


def test_deleting_a_persistent_conversation_needs_force():
    invoke("ask", "Write an article about spatial browsers", "--quiet")
    FakeDriver.sidebar_titles = ["Write an article about spatial browsers"]
    refused = invoke("threads", "delete", "article", "--yes")
    assert refused.exit_code == 1
    assert "valuable work" in refused.output
    assert json.loads(invoke("threads", "list", "--json").output)["threads"]
    forced = invoke("threads", "delete", "article", "--yes", "--force")
    assert forced.exit_code == 0
    assert json.loads(invoke("threads", "list", "--json").output)["threads"] == []


def test_a_failed_app_delete_keeps_the_row_and_exits_non_zero():
    invoke("ask", "ping", "--task", "rewrite", "--quiet")
    FakeDriver.sidebar_titles = ["ping"]
    FakeDriver.fail_at = "delete_thread"
    result = invoke("threads", "delete", "rewrite", "--yes")
    assert result.exit_code == 1
    assert "still listed" in result.output
    rows = json.loads(invoke("threads", "list", "--all", "--json").output)["threads"]
    assert rows and rows[0]["lifecycle"] == "deletion_pending"


def test_registry_only_skips_the_app():
    invoke("ask", "ping", "--task", "rewrite", "--quiet")
    result = invoke("threads", "delete", "rewrite", "--yes", "--registry-only")
    assert result.exit_code == 0
    assert json.loads(invoke("threads", "list", "--json").output)["threads"] == []


def test_prune_defaults_to_this_sessions_scratch_work():
    invoke("ask", "ping", "--task", "rewrite", "--quiet")
    invoke("ask", "Write an article about spatial browsers", "--quiet")
    result = invoke("threads", "prune")
    assert result.exit_code == 0
    assert "session=session-test" in result.output
    assert "would be deleted" in result.output
    assert "kept:" in result.output and "article" in result.output


def test_prune_previews_nothing_when_only_persistent_work_exists():
    invoke("ask", "Write an article about spatial browsers", "--quiet")
    result = invoke("threads", "prune")
    assert result.exit_code == 0
    assert "Nothing disposable" in result.output
    assert "article" in result.output  # it says what it kept


def test_prune_yes_deletes_only_scratch_and_keeps_the_article():
    invoke("ask", "ping", "--task", "rewrite", "--quiet")
    invoke("ask", "Write an article about spatial browsers", "--quiet")
    FakeDriver.sidebar_titles = ["ping", "Write an article about spatial browsers"]
    result = invoke("threads", "prune", "--yes")
    assert result.exit_code == 0
    remaining = [row["alias"] for row in json.loads(invoke("threads", "list", "--json").output)["threads"]]
    assert remaining == ["article"]
    assert FakeDriver.sidebar_titles == ["Write an article about spatial browsers"]


def test_prune_with_an_empty_scope_says_so():
    result = invoke("threads", "prune", "--session", "nothing-here")
    assert result.exit_code == 0
    assert "Nothing disposable" in result.output


def test_threads_set_lifecycle_is_a_command():
    invoke("ask", "Write an article about spatial browsers", "--quiet")
    assert invoke("threads", "set-lifecycle", "article", "temporary").exit_code == 0
    rows = json.loads(invoke("threads", "list", "--json").output)["threads"]
    assert rows[0]["lifecycle"] == "temporary"


def test_threads_list_shows_the_lifecycle():
    invoke("ask", "ping", "--task", "rewrite", "--quiet")
    invoke("ask", "Write an article about spatial browsers", "--quiet")
    result = invoke("threads", "list")
    assert "temporary" in result.output
    assert "persistent" in result.output


def test_sessions_lists_what_each_session_left():
    invoke("ask", "Write an article about spatial browsers", "--quiet")
    payload = json.loads(invoke("threads", "sessions", "--json").output)
    assert payload["current"] == "session-test"
    assert payload["sessions"][0]["session"] == "session-test"
    assert payload["sessions"][0]["threads"] == 1


@pytest.mark.parametrize("raw,seconds", [("7d", 604800), ("12h", 43200), ("30m", 1800), ("90", 90)])
def test_ages_parse(raw, seconds):
    assert cli._parse_age(raw) == seconds


def test_an_unparseable_age_is_a_usage_error():
    with pytest.raises(typer.BadParameter):
        cli._parse_age("soon")


@pytest.mark.parametrize("info,code", [
    ({"ok": False, "state": "not_running", "port": None}, 1),
    ({"ok": True, "state": "attached", "port": 9222}, 0),
])
def test_status_json_exits_non_zero_when_the_app_is_not_attachable(monkeypatch, info, code):
    monkeypatch.setattr(cli.appmod, "status", lambda: dict(info))
    result = invoke("status", "--json")
    assert result.exit_code == code, result.output
    assert json.loads(result.output)["state"] == info["state"]
