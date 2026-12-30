"""Lane vocabulary, board maths and the v3 store ledger (fresh + migrated)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from navig_agentctl.lanes import (
    DEFAULT_WIP_LIMIT,
    LANES,
    LanesMixin,
    LaneError,
    build_board,
    item_key,
    lane_for_group,
    normalize_lane,
    validate_lane,
)
from navig_agentctl.registry import AgentCtlStore


def _row(title: str, lane: str, position: int = 0) -> dict:
    return {"item_id": item_key(title=title), "title": title, "lane": lane, "position": position}


def test_lane_vocabulary_is_declared_left_to_right():
    assert LANES == ("building", "in_process", "review", "later")
    for index, lane in enumerate(LANES):
        assert lane_for_group(index) == lane
    assert lane_for_group(4) == ""


def test_normalize_lane_accepts_operator_spellings():
    assert normalize_lane("Building") == "building"
    assert normalize_lane("in-progress") == "in_process"
    assert normalize_lane("In Progress") == "in_process"
    assert normalize_lane("Later") == "later"
    assert normalize_lane("nonsense") == ""


def test_validate_lane_fails_closed():
    assert validate_lane("review") == "review"
    with pytest.raises(LaneError):
        validate_lane("done-ish")


def test_item_key_prefers_session_id_when_known():
    assert item_key("abc-123") == "session:abc-123"
    assert item_key(title="Navig Lens toolkits") == "tab:navig-lens-toolkits"
    assert item_key("", "") == "tab:untitled"


def test_build_board_counts_wip_and_next_action():
    items = [
        _row("a", "building"),
        _row("b", "building"),
        {**_row("c", "in_process"), "dispatched_at": "2026-10-20T21:00:00Z"},
    ]
    board = build_board(items, wip_limit=2)
    assert board["counts"] == {"building": 2, "in_process": 1, "review": 0, "later": 0}
    assert board["wip"] == {"limit": 2, "active": 1, "free": 1, "over_limit": False}
    assert board["next_action"].startswith("dispatch 1")


def test_build_board_waits_when_wip_is_full():
    items = [
        {**_row(f"x{i}", "in_process"), "dispatched_at": "2026-10-20T21:00:00Z"}
        for i in range(DEFAULT_WIP_LIMIT)
    ]
    items.append(_row("queued", "building"))
    board = build_board(items)
    assert board["wip"]["free"] == 0
    assert board["next_action"].startswith("observe")


def test_build_board_ignores_operator_only_in_process_cards():
    """The operator's In Process column can hold dormant tabs; only dispatches use slots."""
    items = [_row(f"parked{i}", "in_process") for i in range(9)]
    items.append(_row("queued", "building"))
    board = build_board(items, wip_limit=5)
    assert board["wip"]["active"] == 0
    assert board["wip"]["free"] == 5
    assert board["next_action"].startswith("dispatch 1")


def test_build_board_flags_over_limit_and_attaches_reviews():
    items = [
        {**_row(f"x{i}", "in_process"), "dispatched_at": "2026-10-20T21:00:00Z"}
        for i in range(DEFAULT_WIP_LIMIT + 1)
    ]
    items.append(_row("done", "review"))
    review = {"item_id": item_key(title="done"), "verdict": "safe_to_close", "statement": "ok"}
    board = build_board(items, reviews={review["item_id"]: review})
    assert board["wip"]["over_limit"] is True
    assert board["lanes"]["review"][0]["review"]["verdict"] == "safe_to_close"
    assert board["next_action"].startswith("observe")


def test_store_schema_is_current_with_lane_tables(tmp_path: Path):
    store = AgentCtlStore(db_path=tmp_path / "agentctl.db")
    assert AgentCtlStore.SCHEMA_VERSION == 4
    assert store.lanes() == []
    assert store.reviews() == {}
    row = store.upsert_lane({"title": "Session Goal", "lane": "building"})
    assert row == "tab:session-goal"
    assert store.lane(row)["lane"] == "building"


def test_store_preserves_lifecycle_lane_and_session_id(tmp_path: Path):
    store = AgentCtlStore(db_path=tmp_path / "agentctl.db")
    key = store.upsert_lane({"title": "Build it", "lane": "building", "group_index": 0})
    store.upsert_lane({"item_id": key, "title": "Build it", "lane": "review", "group_index": 0})
    assert store.lane(key)["lane"] == "review"
    store.attach_session(key, "50192574-ed19-49db-b21e-d155480ffa7d", title="Build it")
    row = store.lane(key)
    assert row["session_id"] == "50192574-ed19-49db-b21e-d155480ffa7d"
    assert row["item_id"] == key  # title key stays stable


def test_store_dispatch_stamp_and_review_roundtrip(tmp_path: Path):
    store = AgentCtlStore(db_path=tmp_path / "agentctl.db")
    key = store.upsert_lane({"title": "Build it", "lane": "building"})
    assert store.mark_dispatched(key, "2026-10-20T21:00:00.000000Z")
    row = store.lane(key)
    assert row["lane"] == "in_process"
    assert row["dispatched_at"].startswith("2026-10-20T21:00")
    store.save_review(
        key,
        session_id="sid",
        verdict="safe_to_close",
        statement="SESSION CAN BE CLOSED SAFELY — ok",
        blockers=[],
        evidence={"checked": True},
    )
    review = store.review_for(key)
    assert review["verdict"] == "safe_to_close"
    assert review["evidence"] == {"checked": True}
    assert store.reviews()[key]["statement"].startswith("SESSION CAN BE CLOSED SAFELY")


def test_store_forget_lanes_keeps_review_history(tmp_path: Path):
    store = AgentCtlStore(db_path=tmp_path / "agentctl.db")
    keep = store.upsert_lane({"title": "keep", "lane": "building", "source": "vscode-groups"})
    gone = store.upsert_lane({"title": "gone", "lane": "review", "source": "vscode-groups"})
    store.save_review(
        gone, session_id="", verdict="blocked", statement="x", blockers=["Y"], evidence={}
    )
    removed = store.forget_lanes({keep})
    assert removed == 1
    assert store.lane(gone) is None
    assert store.review_for(gone) is not None  # history survives its card


def test_store_keeps_the_tab_key_when_the_session_is_resolved(tmp_path: Path):
    """A resolved session must not fork the card into a second `session:` row."""
    store = AgentCtlStore(db_path=tmp_path / "agentctl.db")
    key = store.upsert_lane({"title": "Build it", "lane": "building"})
    store.upsert_lane(
        {"item_id": key, "session_id": "sid-1", "title": "Build it", "lane": "building"}
    )
    assert [row["item_id"] for row in store.lanes()] == [key]
    assert store.lane(key)["session_id"] == "sid-1"
    # An alias from the old keying is removed; a reviewed alias survives as history.
    store.upsert_lane({"session_id": "sid-1", "title": "Build it", "lane": "review"})
    assert len(store.lanes()) == 2
    assert store.drop_session_aliases() == 1
    assert [row["item_id"] for row in store.lanes()] == [key]


def test_store_migrates_a_v2_database_to_v3(tmp_path: Path):
    db = tmp_path / "agentctl.db"
    AgentCtlStore(db_path=db)
    conn = sqlite3.connect(db)
    conn.execute("DROP TABLE session_lane")
    conn.execute("DROP TABLE session_review")
    conn.execute("UPDATE schema_version SET version = 2")
    conn.commit()
    conn.close()
    migrated = AgentCtlStore(db_path=db)
    version = sqlite3.connect(db).execute("SELECT version FROM schema_version").fetchone()[0]
    assert version == migrated.SCHEMA_VERSION
    assert migrated.upsert_lane({"title": "after migrate", "lane": "later"})


def test_mixin_is_the_ledger_owner():
    assert LanesMixin in AgentCtlStore.__mro__

def test_store_tracks_close_attempts(tmp_path: Path):
    store = AgentCtlStore(db_path=tmp_path / "agentctl.db")
    key = store.upsert_lane({"title": "Close me", "lane": "building"})
    assert store.attempts_for(key) == 0
    assert store.mark_dispatched(key, "2026-10-20T21:00:00.000000Z")
    assert store.attempts_for(key) == 1
    assert store.bump_attempt(key, "2026-10-20T21:05:00.000000Z") == 2
    assert store.lane(key)["attempts"] == 2
