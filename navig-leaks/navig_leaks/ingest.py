"""Ingest orchestration: discover → inspect → sniff → decode → parse → normalize →
classify → fingerprint → dedupe → encrypted write → checkpoint.

THE THREADING MODEL, STATED PLAINLY
-----------------------------------
One `WriterActor` owns the SQLCipher connection for the whole run. Parse workers never
touch it; they post work and wait on a `Future`. That is the only arrangement that is
both correct (SQLite has one writer) and measurable (you can watch parse throughput and
write throughput separately, which is exactly what docs/BENCHMARKS.md reports).

WHY BATCHES AND NOT ROW-BY-ROW COMMITS
--------------------------------------
A commit per row is a `fsync` per row: on a spinning disk that is ~100 rows/s. A batched
commit of 20 000 rows is one `fsync` per batch. `synchronous=FULL` is kept — this is not
a benchmark mode; losing a committed batch to a power cut would break the guarantee that
a resume never repeats work that was reported as done.

RESUME, AND THE ONLY THING THAT MAKES IT SAFE
---------------------------------------------
The checkpoint row is inserted in the SAME transaction as the batch it describes, so the
recorded offset can never claim data that is not there, and can never lag data that is.
For a replayed member (compressed formats cannot seek), `occurrences` has a UNIQUE key
on (record, source, member, line), so the replay is idempotent rather than duplicating.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO

from . import archives, classify, decode, discover, paths, sniff, writer
from .errors import ArchiveError, LeaksError, LimitExceeded
from .streams import LineReader, count_bytes
from .writer import BatchWriter, WriteStats

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    from .container import Container
    from .parse import ParsedRow

SAMPLE_BYTES = 256 * 1024

_log = logging.getLogger(__name__)


# ── single writer thread ────────────────────────────────────────────────────


class WriterActor:
    """Runs every database call on one thread, in submission order, answering Futures."""

    _STOP = object()

    def __init__(self, container: Container) -> None:
        self._container = container
        self._queue: queue.Queue[object] = queue.Queue()
        self._thread = threading.Thread(target=self._run, name="navig-leaks-writer", daemon=True)
        self._error: BaseException | None = None
        self._thread.start()

    def call(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        future: Future[Any] = Future()
        self._queue.put((fn, args, kwargs, future))
        return future.result()

    def submit(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Future[Any]:
        future: Future[Any] = Future()
        self._queue.put((fn, args, kwargs, future))
        return future

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            if item is self._STOP:
                self._queue.task_done()
                return
            fn, args, kwargs, future = item  # type: ignore[misc]
            if not future.set_running_or_notify_cancel():
                self._queue.task_done()
                continue
            try:
                result = fn(*args, **kwargs)
            except BaseException as exc:  # noqa: BLE001 - forwarded to THIS caller only
                future.set_exception(exc)
            else:
                future.set_result(result)
            finally:
                self._queue.task_done()

    def close(self) -> None:
        self._queue.put(self._STOP)
        self._queue.join()
        self._thread.join(timeout=10)


# ── options / report ────────────────────────────────────────────────────────


@dataclass(slots=True)
class IngestOptions:
    workers: int = 1
    batch_size: int = 20_000
    checkpoint_every: int = 20_000
    keep_evidence: bool = True
    resume: bool = False
    force: bool = False
    limit_bytes: int | None = None
    max_depth: int = 2
    max_member_bytes: int = 2 * 1024**3
    max_archive_entries: int = 200_000
    max_compression_ratio: int = 200
    source_name: str | None = None
    source_type: str | None = None
    country: str | None = None
    language: str | None = None
    vendor: str | None = None
    date_leaked: str | None = None
    tags: list[str] = field(default_factory=list)
    # Never from argv: read from stdin or NAVIG_LEAKS_ARCHIVE_PASSWORD.
    archive_password: str | None = None

    def limits(self) -> archives.ArchiveLimits:
        return archives.ArchiveLimits(
            max_member_bytes=self.max_member_bytes,
            max_depth=self.max_depth,
            max_entries=self.max_archive_entries,
            max_compression_ratio=self.max_compression_ratio,
        )


@dataclass(slots=True)
class IngestReport:
    sources: int = 0
    completed: int = 0
    skipped: int = 0
    failed: int = 0
    accepted: int = 0
    duplicates: int = 0
    rejected: int = 0
    new_records: int = 0
    bytes_read: int = 0
    elapsed: float = 0.0
    failures: list[dict[str, str]] = field(default_factory=list)
    data_classes: set[str] = field(default_factory=set)

    @property
    def records_per_second(self) -> float:
        return self.accepted / self.elapsed if self.elapsed > 0 else 0.0

    def absorb(self, stats: WriteStats) -> None:
        self.accepted += stats.accepted
        self.duplicates += stats.duplicates
        self.rejected += stats.rejected
        self.new_records += stats.new_records
        self.data_classes |= stats.data_classes

    def as_dict(self) -> dict[str, Any]:
        return {
            "sources": self.sources,
            "completed": self.completed,
            "skipped": self.skipped,
            "failed": self.failed,
            "accepted": self.accepted,
            "duplicates": self.duplicates,
            "rejected": self.rejected,
            "new_records": self.new_records,
            "bytes_read": self.bytes_read,
            "elapsed_seconds": round(self.elapsed, 3),
            "records_per_second": round(self.records_per_second, 1),
            "data_classes": sorted(self.data_classes),
            "failures": self.failures[:50],
        }


ProgressFn = "Callable[[dict[str, Any]], None]"


# ── entry points ────────────────────────────────────────────────────────────


def run_ingest(
    container: Container,
    targets: Sequence[Path],
    options: IngestOptions,
    *,
    progress: Callable[[dict[str, Any]], None] | None = None,
) -> IngestReport:
    started = time.perf_counter()
    report = IngestReport()
    candidates = discover.expand(targets, exclude=[container.path, paths.kdf_sidecar(container.path)])
    rules = _load_rules(container)
    actor = WriterActor(container)
    try:
        for candidate in candidates:
            if candidate.skip_reason:
                report.skipped += 1
                _emit(progress, {"event": "skipped", "path": str(candidate.path),
                                 "reason": candidate.skip_reason})
                continue
            if options.limit_bytes is not None and report.bytes_read >= options.limit_bytes:
                break
            try:
                if candidate.kind == "archive":
                    _process_archive(actor, container, candidate, options, rules, report,
                                     progress, depth=0)
                else:
                    _process_file(actor, container, candidate.path, options, rules, report,
                                  progress, depth=0)
            except Exception as exc:  # noqa: BLE001 — per-source isolation, by design
                # A corrupt member can raise anything: UnicodeError, struct.error, a
                # decoder's AssertionError. The batch must survive it and the failure must
                # be visible, so this is deliberately broad — KeyboardInterrupt and
                # SystemExit are BaseException and still abort the run.
                report.failed += 1
                detail = f"{type(exc).__name__}: {exc}"
                report.failures.append({"path": str(candidate.path), "error": detail})
                _log.exception("source failed: %s", candidate.path)
                _emit(progress, {"event": "failed", "path": str(candidate.path), "error": detail})
                continue
    finally:
        actor.close()
    report.elapsed = time.perf_counter() - started
    return report


def dry_run(targets: Sequence[Path], options: IngestOptions) -> dict[str, Any]:
    """Report formats, volume, likely errors and disk growth. Writes nothing."""
    candidates = discover.expand(targets)
    estimate = discover.estimate_work(candidates)
    formats: dict[str, int] = {}
    encodings: dict[str, int] = {}
    hints: list[str] = []
    sampled = 0
    for candidate in candidates:
        if not candidate.ingestible or candidate.kind == "archive":
            continue
        if sampled >= 200:
            hints.append("format sampling stopped after 200 files")
            break
        try:
            with candidate.path.open("rb") as fh:
                raw = fh.read(SAMPLE_BYTES)
        except OSError as exc:
            hints.append(f"{candidate.path.name}: {exc}")
            continue
        detected = decode.detect(raw)
        encodings[detected.encoding] = encodings.get(detected.encoding, 0) + 1
        text = decode.decode_bytes(raw, detected.encoding)
        found = sniff.detect(text, filename=candidate.path.name)
        key = found.format
        formats[key] = formats.get(key, 0) + 1
        if not found.is_confident:
            hints.append(f"{candidate.path.name}: format unclear ({found.reason or 'low score'})")
        sampled += 1
    estimated_growth = int(int(estimate["bytes"]) * 0.45)
    return {
        **estimate,
        "formats": formats,
        "encodings": encodings,
        "sampled_files": sampled,
        "estimated_container_bytes": estimated_growth,
        "workers": options.workers,
        "hints": hints[:50],
    }


# ── one file ────────────────────────────────────────────────────────────────


def _process_file(
    actor: WriterActor,
    container: Container,
    path: Path,
    options: IngestOptions,
    rules: list[dict[str, object]],
    report: IngestReport,
    progress: Callable[[dict[str, Any]], None] | None,
    *,
    depth: int,
    logical_archive_id: int | None = None,
    member_path: str | None = None,
) -> None:
    stat = path.stat()
    if _already_done(actor, path, member_path, stat.st_size, options, container):
        report.skipped += 1
        _emit(progress, {"event": "already-imported", "path": str(path)})
        return
    report.sources += 1
    with path.open("rb") as stream:
        seekable = _is_seekable(stream)
        _consume_stream(
            actor, container, stream, options, rules, report, progress,
            name=path.name, location=str(path), seekable=seekable,
            size=stat.st_size, depth=depth, logical_archive_id=logical_archive_id,
            member_path=member_path, opener=lambda: path.open("rb"),
        )


def _process_archive(
    actor: WriterActor,
    container: Container,
    candidate: discover.Candidate,
    options: IngestOptions,
    rules: list[dict[str, object]],
    report: IngestReport,
    progress: Callable[[dict[str, Any]], None] | None,
    *,
    depth: int,
    logical_archive_id: int | None = None,
) -> None:
    limits = options.limits()
    path = candidate.path
    if depth >= limits.max_depth:
        report.skipped += 1
        _emit(progress, {"event": "skipped", "path": str(path),
                         "reason": f"archive nesting above {limits.max_depth}"})
        return
    try:
        with archives.open_archive(path, limits, depth, options.archive_password) as members:
            member_list = list(members)
    except (ArchiveError, LimitExceeded) as exc:
        report.failed += 1
        report.failures.append({"path": str(path), "error": str(exc)})
        _emit(progress, {"event": "failed", "path": str(path), "error": str(exc)})
        return

    for member in member_list:
        if options.limit_bytes is not None and report.bytes_read >= options.limit_bytes:
            return
        if member.reason:
            report.skipped += 1
            _emit(progress, {"event": "refused-member", "path": f"{path}!{member.name}",
                             "reason": member.reason})
            continue
        if archives.archive_kind(Path(member.name)) and depth + 1 < limits.max_depth:
            _process_nested_archive(actor, container, path, member, options, rules, report,
                                    progress, depth=depth + 1)
            continue
        report.sources += 1
        stream = None
        try:
            stream = member.open_stream()
            _consume_stream(
                actor, container, stream, options, rules, report, progress,
                name=member.name, location=f"{path}!{member.name}", seekable=False,
                size=member.size, depth=depth + 1, logical_archive_id=logical_archive_id,
                member_path=member.name, opener=member.open_stream,
            )
        except (ArchiveError, LeaksError, OSError) as exc:
            report.failed += 1
            report.failures.append({"path": f"{path}!{member.name}", "error": str(exc)})
            _emit(progress, {"event": "failed", "path": f"{path}!{member.name}",
                             "error": str(exc)})
        finally:
            if stream is not None:
                archives.release_temp(stream)
                try:
                    stream.close()
                except Exception:
                    pass


def _process_nested_archive(
    actor: WriterActor,
    container: Container,
    archive_path: Path,
    member: archives.Member,
    options: IngestOptions,
    rules: list[dict[str, object]],
    report: IngestReport,
    progress: Callable[[dict[str, Any]], None] | None,
    *,
    depth: int,
) -> None:
    """Nested archive: extract to an owner-only temp file beside the container, recurse."""
    import tempfile  # noqa: PLC0415

    temp_dir = Path(tempfile.mkdtemp(prefix="navig-leaks-nested-", dir=str(container.path.parent)))
    try:
        target = temp_dir / Path(member.name).name
        with member.open_stream() as src, target.open("wb") as dst:
            remaining = options.max_member_bytes
            while remaining > 0:
                block = src.read(min(1 << 20, remaining))
                if not block:
                    break
                dst.write(block)
                remaining -= len(block)
        _process_archive(actor, container, discover.Candidate(target, "archive", target.stat().st_size),
                         options, rules, report, progress, depth=depth, logical_archive_id=None)
    except Exception as exc:
        report.failed += 1
        report.failures.append({"path": f"{archive_path}!{member.name}", "error": str(exc)})
    finally:
        import shutil  # noqa: PLC0415

        shutil.rmtree(temp_dir, ignore_errors=True)


# ── the pipeline for one stream ─────────────────────────────────────────────


def _consume_stream(
    actor: WriterActor,
    container: Container,
    stream: BinaryIO,
    options: IngestOptions,
    rules: list[dict[str, object]],
    report: IngestReport,
    progress: Callable[[dict[str, Any]], None] | None,
    *,
    name: str,
    location: str,
    seekable: bool,
    size: int,
    depth: int,
    logical_archive_id: int | None,
    member_path: str | None,
    opener: Callable[[], BinaryIO],
) -> None:
    sample_raw = stream.read(SAMPLE_BYTES)
    encoding = decode.detect(sample_raw)
    sample_text = decode.decode_bytes(sample_raw, encoding.encoding)
    detection = sniff.detect(sample_text, filename=name)
    classification = classify.classify_source(
        filename=name, path_hint=location, detected_format=detection.format,
        sample_text=sample_text, rules=rules, has_header=detection.has_header,
    )
    # Operator-supplied metadata wins over inference, and says so.
    if options.country:
        classification.country_hint = options.country
        classification.evidence.append("country supplied on the command line")
    if options.language:
        classification.language = options.language
    if options.vendor:
        classification.vendor = options.vendor
        classification.evidence.append("vendor supplied on the command line")
    if options.date_leaked:
        classification.date_leaked = options.date_leaked
    if options.source_type:
        classification.leak_type = options.source_type

    if classification.confidence < 0.45:
        classification.evidence.append("low classifier confidence — review this source")

    try:
        if seekable:
            stream.seek(0)
            content_digest = _quick_digest(stream, size)
            stream.seek(0)
        else:
            # An archive member cannot rewind: the sample read above consumed it. Derive
            # the digest from what identifies the member (location + declared size) and
            # re-open for the real pass.
            content_digest = _synthetic_digest(location, size)
            try:
                stream.close()
            except Exception:
                pass
            stream = opener()
    except (OSError, ValueError):
        content_digest = _synthetic_digest(location, size)
        stream = opener()
        seekable = False

    source_id = actor.call(
        writer.upsert_source,
        container,
        content_digest=content_digest,
        original_location=location,
        member_path=member_path,
        size_raw=size,
        size_compressed=size if not seekable else None,
        classification=classification,
        logical_archive_id=logical_archive_id,
    )
    actor.call(_apply_tags, container, source_id, options.tags, classification)

    job_id = actor.call(writer.create_job, container, path=location, source_id=source_id,
                        args={"format": detection.format, "encoding": encoding.encoding,
                              "source_name": options.source_name, "depth": depth})

    resume_offset, resume_line = _resume_point(actor, container, job_id, options, seekable)
    if resume_offset and seekable:
        stream.seek(resume_offset)

    _emit(progress, {
        "event": "start", "path": location, "format": detection.format,
        "encoding": encoding.encoding, "confidence": round(detection.confidence, 2),
        "leak_type": classification.leak_type, "encoding_confidence": encoding.confidence,
        "evidence": detection.evidence,
    })

    reader = LineReader(stream, encoding.encoding, start_offset=resume_offset,
                        start_line=resume_line)
    totals = WriteStats()
    last_checkpoint = resume_offset
    started = time.perf_counter()
    status = "completed"
    error_reason: str | None = None

    def commit(rows: list[ParsedRow], offset: int, line_number: int) -> None:
        nonlocal last_checkpoint
        totals.merge(actor.call(
            _write_batch, container, rows, source_id, job_id, member_path,
            options, offset, line_number,
            resume_offset + totals.accepted + totals.duplicates + totals.rejected,
        ))
        last_checkpoint = offset

    try:
        for rows, offset, line_number in _iter_batches(reader, detection, options):
            if not rows:
                continue
            commit(rows, offset, line_number)
            _emit(progress, {
                "event": "progress", "path": location,
                "records": totals.accepted, "bytes": offset,
                "rate": _rate(totals.accepted, started),
            })
            if options.limit_bytes is not None and offset >= options.limit_bytes:
                status = "partial"
                break
    except (OSError, LeaksError) as exc:
        status = "failed"
        error_reason = str(exc)
        report.failed += 1
        report.failures.append({"path": location, "error": error_reason})

    actor.call(writer.finish_source, container, source_id, status=status,
               record_count=totals.accepted)
    actor.call(writer.update_job, container, job_id, byte_offset=last_checkpoint,
               line_number=reader.line_number, records_committed=totals.accepted,
               duplicates=totals.duplicates, rejected=totals.rejected,
               status="completed" if status == "completed" else "paused",
               error_reason=error_reason)

    report.absorb(totals)
    report.bytes_read += reader.offset
    if status == "completed":
        report.completed += 1
    _emit(progress, {
        "event": "done", "path": location, "records": totals.accepted,
        "duplicates": totals.duplicates, "rejected": totals.rejected,
        "rate": _rate(totals.accepted, started), "status": status,
    })


# Lines handed to one parse task. Small enough that a worker's result is not held for
# long, large enough that the per-task overhead disappears against a 20 000-row batch.
_PARSE_CHUNK_LINES = 2_000


def _iter_batches(
    reader: LineReader,
    detection: sniff.Detection,
    options: IngestOptions,
) -> Iterable[tuple[list[ParsedRow], int, int]]:
    """Yield (rows, offset_at_end_of_chunk, line_number_at_end_of_chunk).

    WHY A THREAD POOL AT ALL, AND WHY IT USUALLY DOES NOT HELP: parsing is pure-Python
    and holds the GIL, so N workers do not give N× throughput — the measured curve in
    docs/BENCHMARKS.md is flat from 1 to 8 workers. What the pool still buys is overlap:
    while the main thread blocks on `read()` (a 1 MiB chunk from a spinning disk or a
    network share), workers can be parsing the previous chunk. On an SSD the overlap is
    invisible; on a slow volume it is not.

    The WRITES never parallelize: every batch is committed by the single WriterActor, in
    submission order, through one connection. That is a SQLite constraint, not a choice.
    """
    from .parse import iter_rows  # noqa: PLC0415

    effective = detection
    if not detection.is_confident:
        effective = sniff.Detection(
            "unknown", detection.confidence,
            detection.evidence + ["below the confidence floor: shape-agnostic parser"],
        )

    workers = max(1, int(options.workers or 1))
    if workers == 1:
        buffer: list[ParsedRow] = []
        for row in iter_rows(reader.lines(), effective):
            buffer.append(row)
            if len(buffer) >= options.batch_size:
                yield buffer, reader.offset, reader.line_number
                buffer = []
        if buffer:
            yield buffer, reader.offset, reader.line_number
        return

    # Parallel parse, in-order commit. A reorder buffer keeps offsets meaningful: the
    # checkpoint is always the end of a chunk that has already been written, so a resume
    # can never claim bytes whose rows were not committed.
    from concurrent.futures import ThreadPoolExecutor  # noqa: PLC0415

    pending: list[tuple[Any, tuple[int, int]]] = []
    lines_iter = reader.lines()
    max_pending = workers * 2

    def parse_chunk(chunk: list[str], first_line: int) -> list[ParsedRow]:
        """Parse one chunk and rebase its line numbers onto the file.

        `iter_rows` numbers the lines it is given starting at 1. Without this rebase every
        parallel chunk claims lines 1..N, so the occurrence unique key collides across
        chunks and a 3 000-row import reports 1 000 duplicates that do not exist.
        """
        parsed = list(iter_rows(chunk, effective))
        delta = first_line - 1
        if delta:
            for row in parsed:
                row.line_no += delta
        return parsed

    def take_chunk() -> list[str] | None:
        chunk: list[str] = []
        for line in lines_iter:
            chunk.append(line)
            if len(chunk) >= _PARSE_CHUNK_LINES:
                break
        return chunk or None

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="navig-leaks-parse") as pool:
        while True:
            while len(pending) < max_pending:
                chunk = take_chunk()
                if chunk is None:
                    break
                # The reader has now consumed THIS chunk, so its counters describe it.
                position = (reader.offset, reader.line_number)
                first_line = reader.line_number - len(chunk) + 1
                future = pool.submit(parse_chunk, chunk, first_line)
                pending.append((future, position))
            if not pending:
                break
            future, position = pending.pop(0)
            yield future.result(), position[0], position[1]


def _write_batch(
    container: Container,
    rows: Sequence[ParsedRow],
    source_id: int,
    job_id: int,
    member_path: str | None,
    options: IngestOptions,
    offset: int,
    line_number: int,
    committed: int,
) -> WriteStats:
    """Executed on the writer thread: one transaction covering the batch AND its checkpoint."""
    batch = BatchWriter(
        container,
        source_id=source_id,
        job_id=job_id,
        member_path=member_path,
        batch_size=len(rows) + 1,
        keep_evidence=options.keep_evidence,
    )
    try:
        for row in rows:
            batch.add(row)
        writer.write_checkpoint(
            container, job_id=job_id, offset=offset, line_number=line_number,
            records_committed=committed, digest=None, commit=False,
        )
        return batch.finish()
    except Exception:
        batch.abort()
        raise


# ── helpers ─────────────────────────────────────────────────────────────────


def _emit(progress: Callable[[dict[str, Any]], None] | None, event: dict[str, Any]) -> None:
    if progress is None:
        return
    try:
        progress(event)
    except Exception:  # a broken progress renderer must never fail an import
        pass


def _rate(count: int, started: float) -> float:
    elapsed = max(time.perf_counter() - started, 1e-9)
    return round(count / elapsed, 1)


def _is_seekable(stream: BinaryIO) -> bool:
    try:
        return bool(stream.seekable())
    except Exception:
        return False


def _quick_digest(stream: BinaryIO, size: int) -> bytes:
    """Content fingerprint: SHA-256 of (first 1 MiB ‖ last 1 MiB ‖ size).

    WHY NOT THE WHOLE FILE: a corpus can be 41 GB. Hashing every byte before
    ingesting it doubles the read cost for a value that is only used to notice
    re-imports, which the (path, size, status) check in `_already_done` already catches
    in the common case. The head+tail+length digest is stable across renames and
    distinguishes two files that differ anywhere except the untouched middle. A full
    hash is available with `navig leaks verify --deep`.
    """
    import hashlib  # noqa: PLC0415

    h = hashlib.sha256()
    h.update(stream.read(1 << 20))
    if size > (1 << 21):
        try:
            stream.seek(max(size - (1 << 20), 0))
            h.update(stream.read(1 << 20))
        except OSError:
            pass
    h.update(size.to_bytes(8, "little", signed=False))
    return h.digest()


def _synthetic_digest(location: str, size: int) -> bytes:
    """Digest for a non-seekable member, from what is knowable without a rewind."""
    import hashlib  # noqa: PLC0415

    return hashlib.sha256(b"member\x1f" + location.encode("utf-8", "surrogatepass")
                          + size.to_bytes(8, "little", signed=False)).digest()


def _already_done(
    actor: WriterActor,
    path: Path,
    member_path: str | None,
    size: int,
    options: IngestOptions,
    container: Container | None = None,
) -> bool:
    if options.force:
        return False

    def check(con: Any) -> bool:
        row = con.execute(
            "SELECT ingest_status, size_raw FROM sources WHERE original_location=?"
            " AND COALESCE(member_path,'')=COALESCE(?,'') ORDER BY id DESC LIMIT 1",
            (str(path), member_path),
        ).fetchone()
        if not row:
            return False
        # Completed at the same size: nothing to do. Anything else (an interrupted run)
        # is resumable, so it must NOT be skipped.
        return row[0] == "completed" and int(row[1]) == size

    return bool(actor.call(check, container.con if container else None))


def _resume_point(
    actor: WriterActor, container: Container, job_id: int, options: IngestOptions, seekable: bool
) -> tuple[int, int]:
    if not options.resume or not seekable:
        return 0, 0

    def read(con: Any) -> tuple[int, int]:
        row = con.execute(
            "SELECT offset, line_number FROM checkpoints WHERE job_id=? ORDER BY offset DESC LIMIT 1",
            (job_id,),
        ).fetchone()
        return (int(row[0]), int(row[1])) if row else (0, 0)

    return actor.call(read, container.con)


def _apply_tags(
    container: Container,
    source_id: int,
    tags: Sequence[str],
    classification: classify.SourceClassification,
) -> None:
    from datetime import datetime, timezone  # noqa: PLC0415

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    auto = [classification.leak_type, classification.source_category,
            f"confidence:{classification.confidence:.1f}"]
    if classification.country_hint:
        auto.append(f"country:{classification.country_hint}")
    rows = [(source_id, tag, 0, now) for tag in dict.fromkeys([*auto, *tags]) if tag and tag != "unknown"]
    if rows:
        container.con.executemany(
            "INSERT OR IGNORE INTO tags(source_id, tag, manual, created_at) VALUES (?,?,?,?)",
            rows,
        )
        container.con.commit()


def _load_rules(container: Container) -> list[dict[str, object]]:
    rows = container.con.execute(
        "SELECT name, pattern, priority, extraction_rules, leak_type, source_category, evidence"
        " FROM classification_rules WHERE enabled=1 ORDER BY priority DESC"
    ).fetchall()
    return [
        {
            "name": row[0], "pattern": row[1], "priority": row[2],
            "extraction_rules": row[3], "leak_type": row[4],
            "source_category": row[5], "evidence": row[6],
        }
        for row in rows
    ]


def file_size(path: Path) -> int:
    return count_bytes(path.open("rb"))
