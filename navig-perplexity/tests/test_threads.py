"""The persistent thread registry: identity, conservative matching, leases, restart safety."""

from __future__ import annotations

import time

import pytest

from navig_perplexity.threads import (
    SCHEMA_VERSION,
    Registry,
    ThreadError,
    remote_id_from_url,
    thread_url,
)


@pytest.fixture()
def reg(tmp_path):
    return Registry(tmp_path / "threads.db")


def test_schema_version_is_recorded(reg):
    import sqlite3

    with sqlite3.connect(reg.path) as conn:
        value = conn.execute("SELECT value FROM meta WHERE key='schema'").fetchone()[0]
    assert int(value) == SCHEMA_VERSION


def test_create_generates_a_unique_alias(reg):
    first = reg.create(topic="anchor branding", project="navig")
    second = reg.create(topic="anchor branding", project="navig")
    assert first.alias == "anchor-branding"
    assert second.alias == "anchor-branding-2"


def test_an_explicit_alias_is_kept(reg):
    thread = reg.create(alias="my-thread", project="navig")
    assert thread.alias == "my-thread"
    assert reg.get("my-thread").id == thread.id


def test_get_unknown_names_candidates(reg):
    reg.create(alias="known", project="navig")
    with pytest.raises(ThreadError) as excinfo:
        reg.get("unknown")
    assert excinfo.value.candidates[0]["alias"] == "known"


def test_update_records_what_the_app_confirmed(reg):
    reg.create(alias="t", project="navig")
    updated = reg.update("t", remote_id="abc-123", model="Kimi K3 Thinking", turns=1,
                         reasoning="on", mode="search")
    assert updated.remote_id == "abc-123"
    assert updated.model == "Kimi K3 Thinking"
    assert updated.turns == 1
    assert updated.last_used_at >= updated.created_at


def test_update_ignores_unknown_fields(reg):
    reg.create(alias="t", project="navig")
    updated = reg.update("t", nonsense="x", model="Grok 4.7")
    assert updated.model == "Grok 4.7"


def test_topic_matching_is_exact_within_the_project(reg):
    reg.create(alias="a", project="navig", topic="anchor-branding")
    found = reg.resolve(topic="Anchor Branding", project="navig")
    assert found is not None and found.alias == "a"
    # A different project with the same topic is a different conversation.
    assert reg.resolve(topic="anchor-branding", project="schema") is None


def test_ambiguous_topics_return_candidates_instead_of_guessing(reg):
    reg.create(alias="a1", project="navig", topic="launch")
    reg.create(alias="a2", project="navig", topic="Launch")
    with pytest.raises(ThreadError) as excinfo:
        reg.resolve(topic="launch", project="navig")
    assert {c["alias"] for c in excinfo.value.candidates} == {"a1", "a2"}


def test_auto_reuses_only_the_single_recent_thread_for_the_project_task(reg):
    reg.create(alias="solo", project="navig", task="article")
    found = reg.resolve(project="navig", task="article", allow_auto=True)
    assert found is not None and found.alias == "solo"

    reg.create(alias="second", project="navig", task="article")
    assert reg.resolve(project="navig", task="article", allow_auto=True) is None


def test_auto_does_not_reuse_a_stale_thread(reg):
    reg.create(alias="old", project="navig", task="article")
    import sqlite3

    with sqlite3.connect(reg.path) as conn:
        conn.execute("UPDATE threads SET last_used_at=? WHERE alias='old'", (time.time() - 48 * 3600,))
    assert reg.resolve(project="navig", task="article", allow_auto=True) is None


def test_archive_hides_from_auto_but_keeps_the_row(reg):
    reg.create(alias="gone", project="navig", task="article")
    reg.archive("gone")
    assert reg.resolve(project="navig", task="article", allow_auto=True) is None
    assert reg.get("gone").status == "archived"
    assert [row["alias"] for row in reg.list(include_archived=True)] == ["gone"]
    assert reg.list() == []


def test_resume_brings_an_archived_thread_back(reg):
    reg.create(alias="back", project="navig")
    reg.archive("back")
    assert reg.resume("back").status == "active"


def test_list_filters_by_project_and_orders_by_use(reg):
    reg.create(alias="p1", project="one")
    later = reg.create(alias="p2", project="two")
    reg.update("p1", model="Grok 4.7")  # bumps last_used_at
    rows = reg.list()
    assert rows[0]["alias"] == "p1"
    assert [r["alias"] for r in reg.list(project="two")] == [later.alias]


# ── leases ───────────────────────────────────────────────────────────────


def test_a_lease_blocks_a_second_agent_then_frees(reg):
    reg.create(alias="busy", project="navig")
    owner = reg.acquire("busy", "agent-a")
    with pytest.raises(ThreadError) as excinfo:
        reg.acquire("busy", "agent-b")
    assert "agent-a" in str(excinfo.value)
    reg.release("busy", owner)
    assert reg.acquire("busy", "agent-b") == "agent-b"


def test_a_stale_lease_is_taken_over(reg):
    reg.create(alias="stale", project="navig")
    reg.acquire("stale", "dead-agent")
    import sqlite3

    with sqlite3.connect(reg.path) as conn:
        conn.execute("UPDATE threads SET locked_at=? WHERE alias='stale'", (time.time() - 3600,))
    assert reg.acquire("stale", "fresh-agent") == "fresh-agent"


def test_release_only_by_the_holder(reg):
    reg.create(alias="held", project="navig")
    reg.acquire("held", "owner")
    reg.release("held", "someone-else")
    with pytest.raises(ThreadError):
        reg.acquire("held", "third")


def test_the_lease_context_manager_always_releases(reg):
    reg.create(alias="ctx", project="navig")
    with reg.leased("ctx", "agent"):
        pass
    assert reg.acquire("ctx", "next") == "next"


# ── identity helpers ─────────────────────────────────────────────────────


def test_thread_ids_round_trip():
    rid = "9fc99ac9-4a41-4684-8e14-64e82542bcc3"
    assert thread_url(rid) == f"http://perplexity.localhost/search/{rid}"
    assert remote_id_from_url(thread_url(rid)) == rid


def test_the_home_route_is_not_a_thread():
    assert remote_id_from_url("http://perplexity.localhost/") == ""


def test_registry_survives_a_new_process(tmp_path):
    path = tmp_path / "threads.db"
    Registry(path).create(alias="durable", project="navig", remote_id="abc-123")
    reopened = Registry(path)
    assert reopened.get("durable").remote_id == "abc-123"
