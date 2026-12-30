"""End-to-end ingestion of the golden corpus, with exact expected counts.

These numbers are the contract. If a parser improvement changes them, the test fails and
somebody decides whether the new number is correct — which is the only way to notice that
a change quietly dropped a whole format.
"""

from __future__ import annotations

from pathlib import Path

from navig_leaks import discover, ingest, search, sniff
from navig_leaks.container import Container
from navig_leaks.parse import iter_rows

EXPECTED_SOURCES = 13          # 10 flat files + 3 archive members (empty.txt is skipped)
EXPECTED_RECORDS = 27
EXPECTED_OCCURRENCES = 29
EXPECTED_SKIPPED = 1           # empty.txt


def test_golden_corpus_imports_with_exact_counts(ingested):
    report = ingested["report"]
    assert report.sources == EXPECTED_SOURCES, report.as_dict()
    assert report.completed == EXPECTED_SOURCES
    assert report.skipped == EXPECTED_SKIPPED
    assert report.new_records == EXPECTED_RECORDS
    assert report.accepted == EXPECTED_OCCURRENCES
    assert report.rejected > 0, "the malformed file must contribute rejected rows, not records"
    assert report.failed == 0


def test_counts_survive_reopen(ingested):
    container = Container.open(ingested["path"], ingested["passphrase"])
    try:
        counts = container.counts()
    finally:
        container.close()
    assert counts["sources"] == EXPECTED_SOURCES
    assert counts["records"] == EXPECTED_RECORDS
    assert counts["occurrences"] == EXPECTED_OCCURRENCES
    assert counts["domains"] >= 4


def test_occurrences_keep_cross_source_evidence(ingested):
    container = Container.open(ingested["path"], ingested["passphrase"])
    try:
        row = container.con.execute(
            "SELECT id, source_count FROM records WHERE normalized_value='alice@example.com'"
        ).fetchone()
        assert row is not None, "alice must be one deduplicated record"
        record_id, source_count = row
        rows = container.con.execute(
            "SELECT o.source_id, s.original_location FROM occurrences o"
            " JOIN sources s ON s.id = o.source_id WHERE o.record_id=?", (record_id,)
        ).fetchall()
    finally:
        container.close()
    locations = {location for _, location in rows}
    assert len(rows) == 3, "alice appears in the combolist, the CSV export and the archive"
    assert source_count == 3
    assert len(locations) == 3, locations


def test_every_record_has_an_occurrence(ingested):
    container = Container.open(ingested["path"], ingested["passphrase"])
    try:
        orphans = container.con.execute(
            "SELECT COUNT(*) FROM records r WHERE NOT EXISTS"
            " (SELECT 1 FROM occurrences o WHERE o.record_id = r.id)"
        ).fetchone()[0]
    finally:
        container.close()
    assert orphans == 0


def test_provenance_and_evidence_are_recorded(ingested):
    container = Container.open(ingested["path"], ingested["passphrase"])
    try:
        rows = container.con.execute(
            "SELECT source_type, classification_confidence, notes FROM sources"
        ).fetchall()
    finally:
        container.close()
    types = {row[0] for row in rows}
    assert "combolist" in types
    assert "sql_dump" in types
    assert "stealer_log" in types
    assert "hash_dump" in types
    assert all(0.0 <= float(row[1]) <= 1.0 for row in rows)
    assert any(row[2] for row in rows), "classification evidence must be stored on the source"


def test_cp1251_source_keeps_cyrillic_integrity(ingested):
    container = Container.open(ingested["path"], ingested["passphrase"])
    try:
        row = container.con.execute(
            "SELECT normalized_value FROM records WHERE identity_kind='email'"
            " AND normalized_value LIKE '%@example.ru' LIMIT 1"
        ).fetchone()
    finally:
        container.close()
    assert row is not None, "the CP1251 file must import, not be skipped as unreadable"
    assert "\ufffd" not in row[0]


def test_hash_dump_is_classified_not_stored_as_plaintext(ingested):
    container = Container.open(ingested["path"], ingested["passphrase"])
    try:
        rows = container.con.execute(
            "SELECT password_class FROM records WHERE password_class IS NOT NULL"
        ).fetchall()
    finally:
        container.close()
    classes = {row[0] for row in rows}
    assert "md5" in classes
    assert "plaintext" in classes


def test_reimport_is_idempotent(ingested):
    container = Container.open(ingested["path"], ingested["passphrase"])
    try:
        before = container.counts()
        report = ingest.run_ingest(container, [ingested["corpus"]], ingest.IngestOptions(batch_size=50))
        after = container.counts()
    finally:
        container.close()
    assert report.accepted == 0, "a completed source must be skipped, not re-imported"
    assert after["records"] == before["records"]
    assert after["occurrences"] == before["occurrences"]


def test_force_reimport_does_not_duplicate_occurrences(ingested):
    container = Container.open(ingested["path"], ingested["passphrase"])
    try:
        before = container.counts()
        report = ingest.run_ingest(
            container, [ingested["corpus"]], ingest.IngestOptions(batch_size=50, force=True)
        )
        after = container.counts()
    finally:
        container.close()
    assert report.duplicates > 0, "a forced replay must hit the occurrence unique key"
    assert after["records"] == before["records"]
    assert after["occurrences"] == before["occurrences"], "replay must not duplicate evidence"


def test_dry_run_writes_nothing(tmp_path: Path, corpus: Path, passphrase: str, isolated_home):
    path = tmp_path / "dry.csdb"
    container = Container.create(path, passphrase)
    try:
        before = container.counts()
        plan = ingest.dry_run([corpus], ingest.IngestOptions())
        after = container.counts()
    finally:
        container.close()
    assert after == before
    assert plan["files"] >= 10
    assert plan["formats"], "a dry run must report the formats it expects"
    assert any(item["reason"] == "empty file" for item in plan["refused"])


def test_source_tree_is_never_modified(corpus: Path, tmp_path: Path, passphrase: str, isolated_home):
    before = {p.relative_to(corpus): (p.stat().st_size, p.stat().st_mtime_ns)
              for p in corpus.rglob("*") if p.is_file()}
    path = tmp_path / "readonly.csdb"
    container = Container.create(path, passphrase)
    try:
        ingest.run_ingest(container, [corpus], ingest.IngestOptions(batch_size=100))
    finally:
        container.close()
    after = {p.relative_to(corpus): (p.stat().st_size, p.stat().st_mtime_ns)
             for p in corpus.rglob("*") if p.is_file()}
    assert before == after, "the corpus is evidence; ingest must not touch it"


def test_discovery_refuses_unsafe_entries(tmp_path: Path):
    (tmp_path / "ok.txt").write_text("a@example.com:pw\n", encoding="utf-8")
    (tmp_path / "empty.txt").write_text("", encoding="utf-8")
    candidates = list(discover.iter_candidates(tmp_path))
    reasons = {c.path.name: c.skip_reason for c in candidates}
    assert reasons["ok.txt"] == ""
    assert "empty" in reasons["empty.txt"]


def test_rejected_rows_are_counted_per_source(ingested):
    container = Container.open(ingested["path"], ingested["passphrase"])
    try:
        row = container.con.execute(
            "SELECT rejected FROM jobs WHERE path LIKE '%malformed.txt'"
        ).fetchone()
    finally:
        container.close()
    assert row is not None
    assert row[0] >= 3


def test_empty_file_is_skipped_not_failed(ingested):
    container = Container.open(ingested["path"], ingested["passphrase"])
    try:
        count = container.con.execute(
            "SELECT COUNT(*) FROM sources WHERE original_location LIKE '%empty.txt'"
        ).fetchone()[0]
    finally:
        container.close()
    assert count == 0


# ── regressions fixed after the first benchmark ────────────────────────────


def parse(text: str, filename: str = "x.txt"):
    return list(iter_rows(text.splitlines(), sniff.detect(text, filename=filename)))


def test_a_single_insert_statement_larger_than_500_lines_imports_every_tuple():
    """A 500-tuple INSERT is normal; the first parser DISCARDED statements over 500
    lines, so a 100 000-row dump imported zero rows."""
    tuples = ",\n".join(f"({i},'user{i}@example.com','pw{i}')" for i in range(1200))
    text = f"INSERT INTO users (id, email, password) VALUES\n{tuples};\n"
    rows = parse(text, "dump.sql")
    assert len(rows) == 1200
    assert rows[0].identity == "user0@example.com"
    assert rows[-1].identity == "user1199@example.com"


def test_sql_evidence_is_the_tuple_not_the_whole_statement():
    tuples = ",\n".join(f"({i},'u{i}@example.com','p{i}')" for i in range(50))
    text = f"INSERT INTO users (id, email, password) VALUES\n{tuples};\n"
    rows = parse(text, "dump.sql")
    assert all(len(row.raw or "") < 128 for row in rows), "evidence must be the row, not 4 KB"


def test_numeric_pseudo_columns_do_not_become_attributes():
    text = "INSERT INTO t (id, email, password) VALUES (7,'a@example.com','pw');\n"
    rows = parse(text, "dump.sql")
    assert rows[0].attrs == {}, rows[0].attrs


def test_source_search_uses_the_token_index_and_finds_a_filename_part(opened):
    result = search.search(opened, "source:bundle", reveal=True)
    assert result.total >= 1
    assert any("token index" in line for line in result.explain), result.explain


def test_header_evidence_drives_classification(corpus):
    from navig_leaks.classify import classify_source

    sample = "email,password\na@example.com,x\nb@example.com,y\n"
    result = classify_source(filename="x.csv", detected_format="csv", sample_text=sample,
                             has_header=True, rules=[])
    assert result.leak_type == "combolist"
    assert any("header" in item for item in result.evidence)


def test_rar_backend_configuration_reports_what_it_found():
    from navig_leaks.archives import configure_rar_backend

    backend = configure_rar_backend()
    assert isinstance(backend, str)   # "" when nothing is installed


def test_key_locking_reports_a_boolean(opened):
    assert isinstance(opened.key_locked, bool)

# ── colon-separated record dumps (the real vendor shape) ───────────────────


def test_multi_field_colon_records_are_parsed_not_rejected():
    """`id:phone:first:last:city:...` — the shape of most vendor dumps.

    The first detector called such a file `kv` and rejected every line; that silently
    dropped the whole file, more than a million rows.
    """
    text = (
        "15550100001:900000000000001:Alex:Sample:male:Springfield:Shelbyville, Nowhere::Acme Freight:::\n"
        "15550100002:900000000000002:Sam:Example:male:Riverside:::Logistics:::"
    )
    rows = parse(text, "members.txt")
    assert len(rows) == 2
    assert all(row.identity for row in rows), "no row may be rejected for lack of an identity"
    assert rows[0].attrs, "the remaining fields must be preserved"


def test_kv_requires_a_single_separator():
    narrow = "a:1\nb:2\nc:3\nd:4\n"
    assert sniff.detect(narrow, filename="x.conf").format in {"kv", "colon_pairs"}
    wide = "a:1:2:3:4:5\nb:1:2:3:4:5\nc:1:2:3:4:5\nd:1:2:3:4:5\n"
    assert sniff.detect(wide, filename="x.txt").format == "colon_records"


def test_colon_records_keep_every_field():
    text = "acct1:Bob:London:male:Builder:1990\n" * 4
    rows = parse(text, "x.txt")
    assert len(rows) == 4
    assert rows[0].identity == "acct1"
    assert len(rows[0].attrs) >= 3, rows[0].attrs
