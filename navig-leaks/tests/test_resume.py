"""Crash and resume: no lost occurrence, no duplicated occurrence.

The property under test is the one that matters after a 41 GB import dies at hour six:
re-running must produce exactly the corpus the uninterrupted run would have produced.
"""

from __future__ import annotations

from pathlib import Path

from navig_leaks import ingest, writer
from navig_leaks.container import Container


def _make_big_file(path: Path, lines: int) -> None:
    with path.open("w", encoding="utf-8") as fh:
        for index in range(lines):
            fh.write(f"user{index:05d}@example.com:pass{index:05d}\n")


def test_checkpoint_is_written_in_the_same_transaction_as_the_batch(tmp_path: Path,
                                                                   passphrase: str, isolated_home):
    path = tmp_path / "l.csdb"
    container = Container.create(path, passphrase)
    try:
        job_id = writer.create_job(container, path="x", source_id=None)
        container.con.execute("BEGIN IMMEDIATE")
        writer.write_checkpoint(container, job_id=job_id, offset=4096, line_number=100,
                                records_committed=100, digest=None, commit=False)
        # Roll the whole transaction back: the checkpoint must vanish with the batch,
        # because a checkpoint that survives without its data claims work that was lost.
        container.con.execute("ROLLBACK")
        assert writer.latest_checkpoint(container, job_id) is None
    finally:
        container.close()


def test_partial_import_resumes_without_loss_or_duplication(tmp_path: Path, passphrase: str,
                                                            isolated_home):
    source = tmp_path / "big.txt"
    total = 4000
    _make_big_file(source, total)
    path = tmp_path / "l.csdb"
    container = Container.create(path, passphrase)
    try:
        # Stop after ~1 KB: a partial run that leaves a verified checkpoint behind.
        first = ingest.run_ingest(
            container, [source],
            ingest.IngestOptions(batch_size=100, limit_bytes=1024),
        )
        assert first.accepted > 0
        assert first.accepted < total, "the limit must actually stop the run"
        partial_records = container.counts()["records"]

        second = ingest.run_ingest(
            container, [source],
            ingest.IngestOptions(batch_size=100, resume=True),
        )
        counts = container.counts()
    finally:
        container.close()

    assert second.accepted > 0, "resume must continue, not skip the source"
    assert counts["records"] == total, (
        f"expected one record per line ({total}); got {counts['records']} "
        f"after partial run of {partial_records}"
    )
    assert counts["occurrences"] == total, "no occurrence may be lost or duplicated"


def test_resume_of_a_completed_job_is_a_no_op(tmp_path: Path, passphrase: str, isolated_home):
    source = tmp_path / "small.txt"
    _make_big_file(source, 50)
    path = tmp_path / "l.csdb"
    container = Container.create(path, passphrase)
    try:
        ingest.run_ingest(container, [source], ingest.IngestOptions(batch_size=10))
        before = container.counts()
        again = ingest.run_ingest(container, [source], ingest.IngestOptions(batch_size=10, resume=True))
        after = container.counts()
    finally:
        container.close()
    assert again.skipped >= 1
    assert before == after


def test_worker_count_does_not_change_the_result(tmp_path: Path, passphrase: str, isolated_home):
    """A parallel parse stage must produce byte-identical counts to a serial one."""
    source = tmp_path / "w.txt"
    _make_big_file(source, 3000)
    results = {}
    for workers in (1, 4):
        path = tmp_path / f"w{workers}.csdb"
        container = Container.create(path, passphrase)
        try:
            report = ingest.run_ingest(
                container, [source],
                ingest.IngestOptions(batch_size=500, workers=workers),
            )
            results[workers] = (report.accepted, report.duplicates, report.rejected,
                                container.counts()["records"])
        finally:
            container.close()
    assert results[1] == results[4], results


def test_an_interrupted_actor_leaves_the_index_usable(tmp_path: Path, passphrase: str,
                                                      isolated_home, monkeypatch):
    """A writer that dies mid-batch must leave the container openable and consistent."""
    source = tmp_path / "mid.txt"
    _make_big_file(source, 500)
    path = tmp_path / "l.csdb"
    container = Container.create(path, passphrase)

    class Boom(RuntimeError):
        pass

    original = ingest._write_batch
    calls = {"n": 0}

    def exploding(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise Boom("simulated crash")
        return original(*args, **kwargs)

    monkeypatch.setattr(ingest, "_write_batch", exploding)
    try:
        # workers=1 so every batch is a separate write call — with a parse pool the whole
        # 500-line file arrives as one chunk and there is no second call to crash on.
        report = ingest.run_ingest(
            container, [source], ingest.IngestOptions(batch_size=50, workers=1)
        )
    finally:
        # close(clean=True) also runs a checkpoint; the file must still be a valid container
        container.close()

    assert report.failed >= 1, "the simulated crash must be recorded as a failed source"
    reopened = Container.open(path, passphrase)
    try:
        report_integrity = reopened.integrity_report()
        assert report_integrity["ok"] is True, report_integrity
        orphans = reopened.con.execute(
            "SELECT COUNT(*) FROM records r WHERE NOT EXISTS"
            " (SELECT 1 FROM occurrences o WHERE o.record_id=r.id)"
        ).fetchone()[0]
        assert orphans == 0
    finally:
        reopened.close()
