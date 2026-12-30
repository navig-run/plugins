"""Schema: migrations, the tables the spec requires, FTS triggers, forward-version refusal."""

from __future__ import annotations

import pytest

from navig_leaks import schema
from navig_leaks.container import Container


def test_required_tables_exist(empty_container: Container):
    missing = schema.missing_tables(empty_container.con)
    assert missing == [], f"missing tables: {missing}"
    assert schema.schema_version(empty_container.con) == schema.SCHEMA_VERSION


def test_migration_is_idempotent(empty_container: Container):
    before = schema.schema_version(empty_container.con)
    again = schema.apply_migrations(empty_container.con, now="2026-01-01T00:00:00+00:00")
    assert again == before
    rows = empty_container.con.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0]
    assert rows == schema.SCHEMA_VERSION, "one row per applied migration"


def test_a_newer_schema_is_refused(empty_container: Container):
    empty_container.con.execute(
        "INSERT INTO schema_migrations(version, applied_at, description) VALUES (?,?,?)",
        (schema.SCHEMA_VERSION + 5, "2026-01-01", "from the future"),
    )
    empty_container.con.commit()
    with pytest.raises(schema.SchemaTooNew):
        schema.apply_migrations(empty_container.con, now="2026-01-01T00:00:00+00:00")


def test_fts_triggers_follow_insert_update_delete(empty_container: Container):
    con = empty_container.con
    con.execute(
        "INSERT INTO sources(content_digest, original_location, vendor, provenance, notes)"
        " VALUES (x'aa','D:/acme_combolist_2023.zip','ACME','acme.example','first note')"
    )
    source_id = con.execute("SELECT id FROM sources").fetchone()[0]
    con.commit()

    hits = con.execute(
        "SELECT rowid FROM sources_fts WHERE sources_fts MATCH 'acme'"
    ).fetchall()
    assert hits and hits[0][0] == source_id

    con.execute("UPDATE sources SET notes='rewritten note about orbit' WHERE id=?", (source_id,))
    con.commit()
    assert con.execute("SELECT rowid FROM sources_fts WHERE sources_fts MATCH 'orbit'").fetchall()
    assert not con.execute("SELECT rowid FROM sources_fts WHERE sources_fts MATCH 'first'").fetchall()

    con.execute("DELETE FROM sources WHERE id=?", (source_id,))
    con.commit()
    assert not con.execute("SELECT rowid FROM sources_fts WHERE sources_fts MATCH 'orbit'").fetchall()


def test_fts_does_not_index_credential_values(empty_container: Container):
    columns = [
        row[1]
        for row in empty_container.con.execute("PRAGMA table_info(sources_fts)").fetchall()
    ]
    assert "password" not in columns
    assert set(columns) == {"original_location", "vendor", "provenance", "notes"}


def test_meta_holds_the_search_key_and_format(empty_container: Container):
    assert empty_container.meta_get("search_key")
    assert b"sqlcipher" in (empty_container.meta_get("format") or b"")
    assert empty_container.meta_get("kdf")


def test_occurrence_counter_trigger_counts_distinct_sources(empty_container: Container):
    con = empty_container.con
    con.execute(
        "INSERT INTO records(identity_kind, identity_key, identity_digest, created_at)"
        " VALUES ('email', x'01', x'02', '2026-01-01')"
    )
    record_id = con.execute("SELECT id FROM records").fetchone()[0]
    con.execute("INSERT INTO sources(content_digest, original_location) VALUES (x'10','a')")
    con.execute("INSERT INTO sources(content_digest, original_location) VALUES (x'11','b')")
    first, second = [row[0] for row in con.execute("SELECT id FROM sources ORDER BY id").fetchall()]

    def occur(source_id: int, line: int) -> None:
        con.execute(
            "INSERT OR IGNORE INTO occurrences(record_id, source_id, member_path, line_or_row, observed_at)"
            " VALUES (?,?,'',?,'2024-05-01')",
            (record_id, source_id, line),
        )

    occur(first, 1)
    occur(first, 2)          # same source, second observation
    occur(second, 1)
    con.commit()

    count = con.execute("SELECT source_count, first_seen, last_seen FROM records").fetchone()
    assert count[0] == 2, "source_count counts distinct sources, not occurrences"
    assert count[1] == "2024-05-01"
    total = con.execute("SELECT COUNT(*) FROM occurrences").fetchone()[0]
    assert total == 3, "every observation is kept"


def test_occurrence_unique_key_makes_replay_idempotent(empty_container: Container):
    con = empty_container.con
    con.execute(
        "INSERT INTO records(identity_kind, identity_key, identity_digest, created_at)"
        " VALUES ('email', x'01', x'02', '2026-01-01')"
    )
    record_id = con.execute("SELECT id FROM records").fetchone()[0]
    con.execute("INSERT INTO sources(content_digest, original_location) VALUES (x'10','a')")
    source_id = con.execute("SELECT id FROM sources").fetchone()[0]
    for _ in range(3):
        con.execute(
            "INSERT OR IGNORE INTO occurrences(record_id, source_id, member_path, line_or_row, observed_at)"
            " VALUES (?,?,'inner/one.txt',7,'2024-05-01')",
            (record_id, source_id),
        )
    con.commit()
    assert con.execute("SELECT COUNT(*) FROM occurrences").fetchone()[0] == 1
    assert con.execute("SELECT source_count FROM records").fetchone()[0] == 1


# ── storage shape (schema v2) ──────────────────────────────────────────────


def test_occurrences_is_without_rowid_and_has_no_payload_blob(empty_container):
    ddl = empty_container.con.execute(
        "SELECT sql FROM sqlite_master WHERE name='occurrences'"
    ).fetchone()[0]
    assert "WITHOUT ROWID" in ddl
    assert "source_specific_metadata" not in ddl, "per-occurrence JSON was never read"


def test_dead_indexes_are_not_created(empty_container):
    names = {
        row[0]
        for row in empty_container.con.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    }
    assert "idx_records_kind" not in names
    assert "idx_records_firstseen" not in names
    assert "idx_records_key" not in names, "the digest unique index already answers lookups"
    assert "idx_records_norm" in names, "prefix search needs this one"
    assert "idx_source_tokens_token" in names


def test_records_have_no_evidence_digest_column(empty_container):
    columns = {row[1] for row in empty_container.con.execute("PRAGMA table_info(records)").fetchall()}
    assert "evidence_digest" not in columns
    assert "evidence" in columns


def test_migration_records_every_version(empty_container):
    versions = [
        row[0] for row in empty_container.con.execute(
            "SELECT version FROM schema_migrations ORDER BY version"
        ).fetchall()
    ]
    assert versions == list(range(1, schema.SCHEMA_VERSION + 1))
