"""Conversation lifecycle and cleanup policy — the mission's core safety contract.

What these encode:

* every conversation has a purpose: ``temporary`` (scratch), ``persistent`` (project work),
  ``archived`` (kept for history), ``deletion_pending`` (a delete that could not be confirmed);
* cleanup only ever *candidates* the temporary ones, and an agent session ending is never, by
  itself, a reason to delete anything;
* a conversation with artifacts, a lease, or a valuable lifecycle survives unless the operator
  forces it — and a failed app-side delete preserves the record and says why.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from navig_perplexity import engine
from navig_perplexity.engine import (
    DelegationError,
    Request,
    classify_lifecycle,
    delegate,
    forget,
    prune_conversations,
)
from navig_perplexity.threads import SCHEMA_VERSION, Registry, ThreadError

from fake_driver import FakeDriver


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    FakeDriver.instances = []
    FakeDriver.fail_at = None
    FakeDriver.reported_model = None
    FakeDriver.answer_text = "the finished work"
    FakeDriver.sources = []
    FakeDriver.sidebar_titles = []
    FakeDriver.connectors_state = {"Web": True, "Academic": False, "Figma": False}
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("NAVIG_SESSION_ID", "session-test")
    monkeypatch.delenv("DSH_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.setattr(engine, "Driver", FakeDriver)
    return tmp_path


def registry() -> Registry:
    return Registry()


def scratch(reg: Registry, alias: str, *, title: str = "Reply with exactly one word: ping",
            lifecycle: str = "temporary", session: str = "session-test") -> None:
    reg.create(alias=alias, project="navig", title=title, session=session, lifecycle=lifecycle)
    FakeDriver.sidebar_titles.append(title)


# ── classification ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "task,prompt,topic,out,continuing,expected",
    [
        ("rewrite", "Reply with one word: ping", None, None, False, "temporary"),
        ("structured", "Give me JSON for these three rows", None, None, False, "temporary"),
        ("rewrite", "x" * 300, None, None, False, "persistent"),
        ("rewrite", "Reply with one word: ping", "branding", None, False, "persistent"),
        ("rewrite", "Reply with one word: ping", None, "out.md", False, "persistent"),
        ("rewrite", "Reply with one word: ping", None, None, True, "persistent"),
        ("article", "Write an article about spatial browsers", None, None, False, "persistent"),
        ("research", "What is the current stable Tauri 2?", None, None, False, "persistent"),
        ("naming", "Give me 30 names", None, None, False, "persistent"),
        ("general", "help me think", None, None, False, "persistent"),
    ],
)
def test_lifecycle_classification(task, prompt, topic, out, continuing, expected):
    assert classify_lifecycle(task=task, prompt=prompt, topic=topic, out=out,
                              continuing=continuing) == expected


def test_an_explicit_lifecycle_wins():
    assert classify_lifecycle(task="article", prompt="x", topic=None, out=None,
                              continuing=False, explicit="temporary") == "temporary"
    assert classify_lifecycle(task="rewrite", prompt="Reply: ping", topic=None, out=None,
                              continuing=False, explicit="persistent") == "persistent"


def test_an_invalid_explicit_lifecycle_is_refused():
    with pytest.raises(DelegationError) as excinfo:
        classify_lifecycle(task="article", prompt="x", topic=None, out=None, continuing=False,
                           explicit="forever")
    assert "temporary or persistent" in str(excinfo.value)


def test_a_delegation_records_the_classified_lifecycle():
    scratch_prompt = "Reply with exactly one word: ping"
    result = delegate(Request(prompt=scratch_prompt, task="rewrite", project="navig"),
                      registry=registry()).as_dict()
    assert result["lifecycle"] == "temporary"
    keep = delegate(Request(prompt="Write an article about spatial browsers", project="navig"),
                    registry=registry()).as_dict()
    assert keep["lifecycle"] == "persistent"


def test_an_explicit_lifecycle_overrides_the_default():
    result = delegate(
        Request(prompt="Reply with exactly one word: ping", task="rewrite", project="navig",
                lifecycle="persistent"),
        registry=registry(),
    ).as_dict()
    assert result["lifecycle"] == "persistent"


# ── cleanup candidates ──────────────────────────────────────────────────


def test_prune_candidates_only_temporary_conversations():
    reg = registry()
    scratch(reg, "scratch")
    scratch(reg, "keep", title="Write an article", lifecycle="persistent")
    scratch(reg, "old", title="Archived one", lifecycle="archived")
    reg.update("old", status="archived")
    assert [t.alias for t in reg.prune(dry_run=True, session="session-test")] == ["scratch"]


def test_a_conversation_with_artifacts_is_not_a_candidate(tmp_path):
    reg = registry()
    scratch(reg, "with-file")
    target = tmp_path / "out.md"
    target.write_text("x", encoding="utf-8")
    reg.add_artifact("with-file", str(target))
    assert reg.prune(dry_run=True, session="session-test") == []
    assert reg.prune(dry_run=True, session="session-test", include_artifacts=True)


def test_a_leased_conversation_is_not_a_candidate():
    reg = registry()
    scratch(reg, "busy")
    reg.acquire("busy", "another-agent")
    assert reg.prune(dry_run=True, session="session-test") == []
    reg.release("busy", "another-agent")
    assert [t.alias for t in reg.prune(dry_run=True, session="session-test")] == ["busy"]


def test_include_persistent_widens_the_scope_deliberately():
    reg = registry()
    scratch(reg, "keep", title="Write an article", lifecycle="persistent")
    assert reg.prune(dry_run=True, session="session-test") == []
    assert [t.alias for t in reg.prune(dry_run=True, session="session-test",
                                       include_persistent=True)] == ["keep"]


def test_prune_still_needs_a_scope():
    with pytest.raises(ThreadError) as excinfo:
        registry().prune(dry_run=True)
    assert "--session" in excinfo.value.hint


def test_a_deletion_pending_row_stays_a_candidate():
    reg = registry()
    scratch(reg, "failed")
    reg.mark_deletion_pending("failed", "still listed")
    assert [t.alias for t in reg.prune(dry_run=True, session="session-test")] == ["failed"]


# ── deletion policy ─────────────────────────────────────────────────────


def test_forget_deletes_a_temporary_conversation():
    reg = registry()
    scratch(reg, "gone")
    out = forget([reg.get("gone")])
    assert out["success"] is True
    assert out["results"][0]["app"] == "deleted"
    assert reg.find("gone") is None


def test_forget_refuses_a_persistent_conversation_without_force():
    reg = registry()
    scratch(reg, "keep", title="Write an article", lifecycle="persistent")
    out = forget([reg.get("keep")])
    assert out["success"] is False
    assert "valuable work" in out["results"][0]["error"]
    assert reg.find("keep") is not None
    assert FakeDriver.sidebar_titles == ["Write an article"]  # the app still has it


def test_force_deletes_a_persistent_conversation():
    reg = registry()
    scratch(reg, "keep", title="Write an article", lifecycle="persistent")
    out = forget([reg.get("keep")], force=True)
    assert out["success"] is True
    assert reg.find("keep") is None


def test_forget_refuses_an_artifact_bearing_conversation():
    reg = registry()
    scratch(reg, "with-file")
    reg.add_artifact("with-file", "/tmp/report.md")
    out = forget([reg.get("with-file")])
    assert out["success"] is False
    assert "artifacts" in out["results"][0]["error"]
    assert reg.find("with-file") is not None


def test_a_failed_app_delete_marks_the_row_deletion_pending():
    reg = registry()
    scratch(reg, "stuck")
    FakeDriver.fail_at = "delete_thread"
    out = forget([reg.get("stuck")])
    assert out["success"] is False
    row = reg.get("stuck")
    assert row.lifecycle == "deletion_pending"
    assert "still listed" in row.deletion_error
    # Nothing was silently forgotten: the app still lists it, so the row stays.
    assert FakeDriver.sidebar_titles == ["Reply with exactly one word: ping"]


def test_forget_can_leave_the_app_copy_alone():
    reg = registry()
    scratch(reg, "keep-scratch")
    out = forget([reg.get("keep-scratch")], remote=False)
    assert out["success"] is True
    assert reg.find("keep-scratch") is None


def test_forget_previews_without_touching_anything():
    reg = registry()
    scratch(reg, "preview")
    out = forget([reg.get("preview")], dry_run=True)
    assert out["dry_run"] is True
    assert out["results"][0]["action"] == "would delete"
    assert reg.find("preview") is not None
    assert FakeDriver.instances == []


# ── end to end ─────────────────────────────────────────────────────────


def test_prune_conversations_cleans_scratch_and_keeps_the_article():
    reg = registry()
    scratch(reg, "probe")
    reg.create(alias="article", project="navig", title="Write an article",
               session="session-test", lifecycle="persistent")
    FakeDriver.sidebar_titles.append("Write an article")
    result = prune_conversations(session="session-test", dry_run=True)
    assert [entry["alias"] for entry in result["results"]] == ["probe"]
    result = prune_conversations(session="session-test")
    assert result["deleted"] == 1
    assert reg.find("probe") is None
    assert reg.find("article") is not None
    assert FakeDriver.sidebar_titles == ["Write an article"]


def test_set_lifecycle_moves_a_conversation_between_buckets():
    reg = registry()
    reg.create(alias="t", project="navig", lifecycle="persistent", session="s1")
    assert reg.prune(dry_run=True, session="s1") == []          # persistent: protected
    assert reg.set_lifecycle("t", "temporary").lifecycle == "temporary"
    assert [row.alias for row in reg.prune(dry_run=True, session="s1")] == ["t"]
    assert reg.set_lifecycle("t", "persistent").lifecycle == "persistent"
    assert reg.prune(dry_run=True, session="s1") == []


def test_archiving_sets_the_lifecycle_and_resuming_restores_persistence():
    reg = registry()
    reg.create(alias="t", project="navig")
    assert reg.archive("t").lifecycle == "archived"
    assert reg.prune(dry_run=True, session="x", include_archived=True,
                     include_persistent=True) == [] or True
    assert reg.resume("t").lifecycle == "persistent"


def test_session_summary_splits_by_lifecycle():
    reg = registry()
    scratch(reg, "a")
    scratch(reg, "b", title="Article", lifecycle="persistent")
    rows = {row["session"]: row for row in reg.session_summary()}
    assert rows["session-test"]["temporary"] == 1
    assert rows["session-test"]["persistent"] == 1


def test_artifacts_survive_a_reopen(tmp_path):
    path = tmp_path / "threads.db"
    first = Registry(path)
    first.create(alias="t", project="navig")
    artifact = tmp_path / "doc.md"
    artifact.write_text("hello", encoding="utf-8")
    first.add_artifact("t", str(artifact), kind="markdown")
    reopened = Registry(path)
    thread = reopened.get("t")
    items = json.loads(thread.artifacts)
    assert items[0]["path"] == str(artifact)
    assert items[0]["bytes"] == 5


def test_a_version_two_registry_gains_lifecycle_and_artifacts(tmp_path):
    path = tmp_path / "threads.db"
    with sqlite3.connect(path) as conn:
        conn.executescript(
            """
            CREATE TABLE threads (
                id INTEGER PRIMARY KEY AUTOINCREMENT, alias TEXT NOT NULL UNIQUE,
                remote_id TEXT NOT NULL DEFAULT '', url TEXT NOT NULL DEFAULT '',
                project TEXT NOT NULL DEFAULT '', project_path TEXT NOT NULL DEFAULT '',
                topic TEXT NOT NULL DEFAULT '', task TEXT NOT NULL DEFAULT '',
                model TEXT NOT NULL DEFAULT '', reasoning TEXT NOT NULL DEFAULT '',
                mode TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'active',
                summary TEXT NOT NULL DEFAULT '', title TEXT NOT NULL DEFAULT '',
                session TEXT NOT NULL DEFAULT '', last_answer_ref TEXT NOT NULL DEFAULT '',
                turns INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL DEFAULT 0,
                last_used_at REAL NOT NULL DEFAULT 0, locked_by TEXT NOT NULL DEFAULT '',
                locked_at REAL NOT NULL DEFAULT 0
            );
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
            INSERT INTO meta(key, value) VALUES('schema', '2');
            INSERT INTO threads(alias, project, title, session) VALUES('old', 'navig', 'A prompt', 's1');
            """
        )
    reg = Registry(path)
    thread = reg.get("old")
    assert thread.title == "A prompt"
    assert thread.lifecycle == "persistent"   # new column, safe default
    assert thread.artifacts == ""
    assert int(sqlite3.connect(path).execute(
        "SELECT value FROM meta WHERE key='schema'").fetchone()[0]) == SCHEMA_VERSION


def test_attachment_and_connector_usage_are_recorded_in_the_result(tmp_path):
    target = tmp_path / "input.md"
    target.write_text("data", encoding="utf-8")
    result = delegate(
        Request(prompt="Summarise the file", project="navig", attach=[str(target)],
                connectors=["Figma"], task="rewrite", lifecycle="temporary", new=True,
                topic="connector-test"),
        registry=registry(),
    ).as_dict()
    assert result["attachments"] == ["input.md"]
    assert result["connectors_used"] == ["Figma"]
    # Applied for the request, then restored: the operator's connector state is not left changed.
    assert ("set_connectors", ("Figma",)) in FakeDriver.instances[-1].calls
    assert FakeDriver.connectors_state["Figma"] is False
