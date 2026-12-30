"""A v1 tasks.db keeps every row and gains campaigns/task campaign columns."""

from __future__ import annotations

import sqlite3

from navig_tasks import campaign as CP
from navig_tasks import engine
from navig_tasks.store import TasksStore

#: The tasks table as shipped in SCHEMA_VERSION = 1 (no campaign_id/phase).
_V1 = """
CREATE TABLE projects (
    id         TEXT PRIMARY KEY,
    title      TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE tasks (
    id           TEXT PRIMARY KEY,
    project_id   TEXT NOT NULL,
    title        TEXT NOT NULL,
    notes        TEXT NOT NULL DEFAULT '',
    due_at       TEXT,
    recurrence   TEXT NOT NULL DEFAULT 'once',
    status       TEXT NOT NULL DEFAULT 'open',
    priority     INTEGER NOT NULL DEFAULT 2,
    owner        TEXT NOT NULL DEFAULT 'me',
    tags         TEXT NOT NULL DEFAULT '[]',
    links        TEXT NOT NULL DEFAULT '[]',
    snooze_until TEXT,
    done_at      TEXT,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    source       TEXT NOT NULL DEFAULT 'cli'
);
CREATE TABLE schema_version (version INTEGER PRIMARY KEY);
INSERT INTO schema_version (version) VALUES (1);
INSERT INTO projects (id, title, created_at)
    VALUES ('navig', 'NAVIG', '2026-01-01T00:00:00.000000Z');
INSERT INTO tasks (id, project_id, title, status, created_at, updated_at)
    VALUES ('t-old', 'navig', 'Keep me', 'open',
            '2026-01-01T00:00:00.000000Z', '2026-01-01T00:00:00.000000Z');
"""


def _columns(store: TasksStore, table: str) -> set[str]:
    rows = store._read_all(f"PRAGMA table_info({table})")
    return {str(row[1]) for row in rows}


def test_an_existing_v1_database_is_migrated_without_losing_rows(tmp_path):
    db_path = tmp_path / "tasks.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(_V1)
    conn.commit()
    conn.close()

    store = TasksStore(db_path)
    # Migration rule: assert equality with SCHEMA_VERSION, never a literal.
    assert store.get_schema_version() == TasksStore.SCHEMA_VERSION
    assert {"campaign_id", "phase"} <= _columns(store, "tasks")
    assert "campaign_id" in _columns(store, "events")
    assert "campaigns" in {
        str(row[0])
        for row in store._read_all("SELECT name FROM sqlite_master WHERE type = 'table'")
    }

    old = store.get_task("t-old")
    assert old is not None
    assert old["title"] == "Keep me"
    assert old["campaign_id"] is None and old["phase"] is None

    campaign = CP.create_campaign(
        store,
        project="NAVIG",
        title="Migrated campaign",
        phases="build,ship",
        start=True,
    )
    attached = engine.update_task(
        store, "t-old", campaign=campaign["id"], phase="build"
    )
    assert attached["campaign_id"] == campaign["id"]
    assert CP.campaign_progress(store, store.get_campaign(campaign["id"]))["overall"][
        "total"
    ] == 1

    # The event ledger now carries the campaign id too.
    store.add_event(
        "campaign.checkpoint",
        "ok",
        {"round": 1},
        project_id="navig",
        campaign_id=campaign["id"],
    )
    assert store.list_events(campaign_id=campaign["id"])[0]["campaign_id"] == campaign["id"]


def test_reopening_a_migrated_database_is_idempotent(tmp_path):
    db_path = tmp_path / "tasks.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(_V1)
    conn.commit()
    conn.close()

    first = TasksStore(db_path)
    first.close()
    second = TasksStore(db_path)
    assert second.get_schema_version() == TasksStore.SCHEMA_VERSION
    assert second.get_task("t-old")["title"] == "Keep me"
    second.close()


def test_a_legacy_db_without_a_version_row_still_gains_the_columns(tmp_path):
    """CREATE TABLE IF NOT EXISTS cannot add columns; the schema step must."""
    legacy = _V1.replace(
        "CREATE TABLE schema_version (version INTEGER PRIMARY KEY);\n"
        "INSERT INTO schema_version (version) VALUES (1);\n",
        "",
    )
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(legacy)
    conn.commit()
    conn.close()

    store = TasksStore(db_path)
    assert store.get_schema_version() == TasksStore.SCHEMA_VERSION
    assert {"campaign_id", "phase"} <= _columns(store, "tasks")
    assert store.get_task("t-old")["title"] == "Keep me"

