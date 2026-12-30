"""App-side deletion mechanics: find the row, confirm it, verify it is gone.

The *policy* (what is eligible at all) lives in ``test_lifecycle.py``; this file proves the part
that touches the operator's window: the sidebar row is the handle, the confirmation dialog is
checked before anything is clicked, and "deleted" is only reported when the row count drops.
"""

from __future__ import annotations

import pytest

from navig_perplexity import engine
from navig_perplexity.engine import Request, delegate, forget
from navig_perplexity.threads import Registry

from fake_driver import FakeDriver

THREAD_ID = "11111111-2222-3333-4444-555555555555"
TITLE = "Reply with exactly one word: ping"


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    FakeDriver.instances = []
    FakeDriver.fail_at = None
    FakeDriver.reported_model = None
    FakeDriver.answer_text = "the finished work"
    FakeDriver.sources = []
    FakeDriver.sidebar_titles = []
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("NAVIG_SESSION_ID", "session-test")
    monkeypatch.delenv("DSH_SESSION_ID", raising=False)
    monkeypatch.setattr(engine, "Driver", FakeDriver)
    return tmp_path


def registry() -> Registry:
    return Registry()


def scratch(reg: Registry, alias: str, title: str = TITLE) -> None:
    reg.create(alias=alias, project="navig", title=title, session="session-test",
               lifecycle="temporary")
    FakeDriver.sidebar_titles.append(title)


def test_deleting_goes_through_the_row_menu_and_verifies_the_count():
    reg = registry()
    scratch(reg, "t")
    out = forget([reg.get("t")])
    assert out["success"] is True
    assert out["results"][0]["app"] == "deleted"
    assert out["results"][0]["title"] == TITLE
    assert FakeDriver.sidebar_titles == []


def test_two_conversations_with_the_same_title_are_deleted_one_at_a_time():
    reg = registry()
    scratch(reg, "a")
    scratch(reg, "b")
    FakeDriver.sidebar_titles = [TITLE, TITLE]
    out = forget([reg.get("a")])
    assert out["success"] is True
    assert FakeDriver.sidebar_titles == [TITLE]  # exactly one row gone, the other kept


def test_the_title_is_derived_from_the_open_conversation_when_missing():
    reg = registry()
    thread = reg.create(alias="legacy", project="navig", remote_id=THREAD_ID, title="",
                        lifecycle="temporary")
    FakeDriver.sidebar_titles = ["Some old prompt"]
    out = forget([thread])
    assert out["success"] is True
    assert out["results"][0]["title"] == "Some old prompt"
    assert reg.find("legacy") is None


def test_an_unresolvable_conversation_is_not_silently_forgotten():
    reg = registry()
    reg.create(alias="gone", project="navig", title="", lifecycle="temporary")  # no id, no title
    out = forget([reg.get("gone")])
    assert out["success"] is False
    assert reg.find("gone") is not None
    assert "no title" in out["results"][0]["error"]


def test_a_failed_delete_keeps_the_row_pending():
    reg = registry()
    scratch(reg, "stuck")
    FakeDriver.fail_at = "delete_thread"
    out = forget([reg.get("stuck")])
    assert out["success"] is False
    assert reg.get("stuck").lifecycle == "deletion_pending"


def test_a_second_agent_holding_the_thread_is_respected():
    reg = registry()
    scratch(reg, "busy")
    reg.acquire("busy", "another-agent")
    out = forget([reg.get("busy")])
    assert out["success"] is False
    assert "another agent" in out["results"][0]["error"]
    assert reg.find("busy") is not None


def test_the_engine_cleans_up_a_delegated_scratch_conversation():
    reg = registry()
    result = delegate(
        Request(prompt="Reply with exactly one word: ping", task="rewrite", project="navig"),
        registry=reg,
    ).as_dict()
    assert result["lifecycle"] == "temporary"
    FakeDriver.sidebar_titles = [TITLE]
    out = forget([reg.get(result["thread_alias"])])
    assert out["success"] is True
    assert reg.list(include_archived=True) == []
