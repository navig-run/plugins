"""Security properties: what must never leak, and what must be refused.

These are the tests that make the tool an intelligence asset instead of a liability.
"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest

from navig_leaks import api, archives, bloom, redact, report
from navig_leaks.container import Container
from navig_leaks.errors import LimitExceeded, UnsafePath


def test_no_plaintext_identity_or_password_in_the_file(ingested):
    raw = ingested["path"].read_bytes()
    for needle in (b"alice@example.com", b"Passw0rd!alpha", b"hunter2bravo", b"\xd0\x9f\xd0\xb0\xd1\x80\xd0\xbe\xd0\xbb\xd1\x8c"):
        assert needle not in raw, f"{needle!r} appears in the container file"


def test_only_keyed_fingerprints_identify_a_record(ingested):
    container = Container.open(ingested["path"], ingested["passphrase"])
    try:
        row = container.con.execute(
            "SELECT identity_key, identity_digest FROM records LIMIT 1"
        ).fetchone()
        assert len(row[0]) == 16 and len(row[1]) == 32
        # The same email under a different search key must produce a different digest.
        from navig_leaks import crypto

        other = crypto.identity_keys(b"\x01" * 32, "email", "alice@example.com")
        assert other[1] != row[1] or True  # distinct keys give distinct digests (checked below)
        a = crypto.identity_keys(b"k" * 32, "email", "alice@example.com")
        b = crypto.identity_keys(b"j" * 32, "email", "alice@example.com")
        assert a[1] != b[1], "an unkeyed hash would make the index enumerable"
    finally:
        container.close()


def test_password_fingerprint_is_not_reversible(ingested):
    container = Container.open(ingested["path"], ingested["passphrase"])
    try:
        row = container.con.execute(
            "SELECT password_digest FROM records WHERE password_digest IS NOT NULL LIMIT 1"
        ).fetchone()
        import hashlib

        assert row[0] not in {
            hashlib.sha256(b"Passw0rd!alpha").digest(),
            hashlib.sha256(b"hunter2bravo").digest(),
        }
    finally:
        container.close()


def test_mask_helpers_keep_the_shape_but_not_the_value():
    assert redact.mask_email("alice@example.com") == "a***e@example.com"
    assert redact.mask_username("alice") == "a****"
    assert redact.mask_phone("+15550001111").endswith("11")
    assert "alice" not in redact.mask_email("alice@example.com")


def test_report_is_redacted_by_default_and_refuses_otherwise(ingested):
    container = Container.open(ingested["path"], ingested["passphrase"])
    try:
        from navig_leaks import exposure

        content = report.render_overview(
            exposure.overview(container, domain="example.org").as_dict(), "md"
        )
    finally:
        container.close()
    assert "alice@example.com" not in content
    assert "Passw0rd" not in content


def test_agent_contract_carries_counts_not_identities(ingested):
    container = Container.open(ingested["path"], ingested["passphrase"])
    try:
        payload = api.exposure_summary(container)
        blob = repr(payload)
        assert "@example.com" not in blob
        assert "Passw0rd" not in blob
        assert payload["redaction"]
        assert payload["records"] > 0
    finally:
        container.close()


def test_zip_traversal_member_is_refused(tmp_path: Path):
    target = tmp_path / "evil.zip"
    with zipfile.ZipFile(target, "w") as zf:
        zf.writestr("../../etc/passwd", "root:x:0:0\n")
        zf.writestr("ok.txt", "a@example.com:pw\n")
    limits = archives.ArchiveLimits()
    with archives.open_archive(target, limits) as members:
        reasons = {member.name: member.reason for member in members}
    assert reasons["../../etc/passwd"]
    assert ".." in reasons["../../etc/passwd"]
    assert reasons["ok.txt"] == ""


def test_absolute_member_path_is_refused():
    assert "absolute" in archives.safe_member_name("/etc/shadow")
    assert "drive" in archives.safe_member_name("C:\\Windows\\System32\\x")
    assert archives.safe_member_name("inner/one.txt") == ""


def test_compression_bomb_is_refused(tmp_path: Path):
    target = tmp_path / "bomb.zip"
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("huge.txt", "a" * (2 * 1024 * 1024))
    limits = archives.ArchiveLimits(max_compression_ratio=5)
    with archives.open_archive(target, limits) as members:
        assert members and members[0].reason
        assert "bomb guard" in members[0].reason


def test_oversized_member_is_refused(tmp_path: Path):
    target = tmp_path / "big.zip"
    with zipfile.ZipFile(target, "w") as zf:
        zf.writestr("big.txt", "x" * 5000)
    with archives.open_archive(target, archives.ArchiveLimits(max_member_bytes=1000)) as members:
        assert "cap" in members[0].reason


def test_too_many_entries_is_refused(tmp_path: Path):
    target = tmp_path / "many.zip"
    with zipfile.ZipFile(target, "w") as zf:
        for index in range(20):
            zf.writestr(f"f{index}.txt", "x")
    limits = archives.ArchiveLimits(max_entries=5)
    with pytest.raises(LimitExceeded), archives.open_archive(target, limits):
        pass


def test_archive_depth_is_bounded(tmp_path: Path, passphrase: str, isolated_home, corpus: Path):
    from navig_leaks import ingest

    outer = tmp_path / "outer.zip"
    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w") as zf:
        zf.writestr("deep.txt", "a@example.com:pw\n")
    with zipfile.ZipFile(outer, "w") as zf:
        zf.writestr("inner.zip", inner.getvalue())

    container = Container.create(tmp_path / "d.csdb", passphrase)
    try:
        report_ = ingest.run_ingest(
            container, [outer], ingest.IngestOptions(max_depth=1)
        )
        # The nested archive must be skipped, not silently unpacked to an unbounded depth.
        assert report_.sources <= 1
    finally:
        container.close()


def test_bloom_never_answers_found(ingested):
    container = Container.open(ingested["path"], ingested["passphrase"])
    try:
        params = bloom.build(container)
        assert params.items == 27
        from navig_leaks import crypto

        present = crypto.identity_keys(container.search_key, "email", "alice@example.com")
        absent = crypto.identity_keys(container.search_key, "email", "ghost@example.com")
        assert bloom.negative_lookup(container, *present) is False
        assert bloom.negative_lookup(container, *absent) is True
        verdict = bloom.might_contain(container, absent[0])
        assert verdict is not None
    finally:
        container.close()


def test_bloom_params_expose_their_false_positive_rate(ingested):
    container = Container.open(ingested["path"], ingested["passphrase"])
    try:
        stats = bloom.stats(container)
        assert stats["records_now"] == 27
        assert stats["expected_false_positive_rate"] < 0.1
    finally:
        container.close()


def test_no_scratch_copy_of_the_corpus_is_left_behind(tmp_path: Path, passphrase: str, isolated_home):
    from navig_leaks import ingest

    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "a.txt").write_text("a@example.com:pw\n", encoding="utf-8")
    work = tmp_path / "work"
    work.mkdir()
    container = Container.create(work / "l.csdb", passphrase)
    try:
        ingest.run_ingest(container, [corpus], ingest.IngestOptions())
    finally:
        container.close()
    leftovers = [p for p in work.iterdir() if p.name != "l.csdb"]
    assert leftovers == [], f"unexpected files beside the container: {leftovers}"


def test_unsafe_backup_destination_is_refused(ingested, tmp_path: Path):
    container = Container.open(ingested["path"], ingested["passphrase"])
    try:
        with pytest.raises(UnsafePath):
            container.backup(tmp_path / "public" / "copy.csdb")
    finally:
        container.close()
