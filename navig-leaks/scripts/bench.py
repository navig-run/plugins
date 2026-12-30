"""Benchmark harness. One configuration per process, so peak RSS means something.

    python scripts/bench.py --rows 100000 --workers 1 --workdir .dev/bench/w1
    python scripts/bench.py --rows 100000 --workers 4 --workdir .dev/bench/w4

Measured, never asserted:
  ingest throughput · peak RSS · container size vs corpus · exact lookup latency
  (present and absent) · domain aggregation · metadata FTS search · resume overhead.

The container is created fresh in --workdir each run and removed unless --keep.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from gen_corpus import write_corpus, write_csv, write_jsonl, write_sql  # noqa: E402

from navig_leaks import bloom, ingest, search  # noqa: E402
from navig_leaks.container import Container  # noqa: E402

PASSPHRASE = "benchmark-passphrase-not-a-secret"


def peak_rss_mb() -> float:
    """Peak working set of THIS process. Windows via psapi; POSIX via ru_maxrss.

    ctypes needs explicit prototypes here: the default `int` conversion truncates the
    process pseudo-handle to 32 bits and the call silently returns 0, which would publish
    "0.0 MB" as a measurement.
    """
    try:
        import ctypes
        from ctypes import wintypes

        class ProcessMemoryCounters(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        info = ProcessMemoryCounters()
        info.cb = ctypes.sizeof(ProcessMemoryCounters)
        function = kernel32.K32GetProcessMemoryInfo
        function.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessMemoryCounters),
                             wintypes.DWORD]
        function.restype = wintypes.BOOL
        if function(kernel32.GetCurrentProcess(), ctypes.byref(info), info.cb):
            return info.PeakWorkingSetSize / (1024 * 1024)
    except Exception:
        pass
    try:
        import resource

        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    except Exception:  # pragma: no cover
        return 0.0


def measure(fn, *, repeat: int = 5) -> dict[str, float]:
    samples: list[float] = []
    for _ in range(repeat):
        started = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - started) * 1000)
    samples.sort()
    return {
        "median_ms": round(statistics.median(samples), 3),
        "p95_ms": round(samples[max(0, int(len(samples) * 0.95) - 1)], 3),
        "min_ms": round(samples[0], 3),
    }


def _prepare_workdir(workdir: Path) -> Path:
    """A clean directory, or a suffixed one when a previous run left a locked file.

    Windows keeps a handle on a container whose process died mid-write, and `rmtree`
    then fails with WinError 5. The benchmark must not require the operator to hunt down
    a zombie process before measuring anything.
    """
    for attempt in range(20):
        candidate = workdir if attempt == 0 else Path(f"{workdir}-{attempt}")
        if candidate.exists():
            try:
                shutil.rmtree(candidate)
            except OSError:
                continue
        candidate.mkdir(parents=True)
        return candidate
    raise SystemExit(f"could not obtain a clean benchmark directory under {workdir}")


def run(rows: int, workers: int, workdir: Path, *, keep: bool,
        keep_evidence: bool = True, layout: str = "colon") -> dict[str, object]:
    workdir = _prepare_workdir(workdir)
    corpus = workdir / "corpus"
    if layout == "jsonl":
        files = [write_jsonl(corpus, rows)]
    elif layout == "sql":
        files = [write_sql(corpus, rows)]
    elif layout == "csv":
        files = [write_csv(corpus, rows)]
    else:
        files = write_corpus(corpus, rows)
    corpus_bytes = sum(path.stat().st_size for path in files)

    db = workdir / "leaks.csdb"
    container = Container.create(db, PASSPHRASE)
    try:
        started = time.perf_counter()
        report = ingest.run_ingest(
            container, [corpus],
            ingest.IngestOptions(workers=workers, batch_size=20_000,
                                 keep_evidence=keep_evidence),
        )
        elapsed = time.perf_counter() - started
        counts = container.counts()

        # Latency probes on a WARM cache: open a second container and touch it first.
        rebuilt = Container.open(db, PASSPHRASE)
        try:
            sample_present = "alice.0@example.com"
            sample_absent = "ghost.999999@example.com"
            _ = rebuilt.con.execute("SELECT COUNT(*) FROM records").fetchone()

            # A RAW index probe, separate from the end-to-end check: the difference is
            # the cost of the aggregation queries, not of the index.
            from navig_leaks import crypto  # noqa: PLC0415

            probe_present = crypto.identity_keys(rebuilt.search_key, "email", sample_present)
            probe_absent = crypto.identity_keys(rebuilt.search_key, "email", sample_absent)
            raw_present = measure(
                lambda: rebuilt.con.execute(
                    "SELECT id FROM records WHERE identity_key=? AND identity_digest=?",
                    probe_present,
                ).fetchone(),
                repeat=50,
            )
            raw_absent = measure(
                lambda: rebuilt.con.execute(
                    "SELECT id FROM records WHERE identity_key=? AND identity_digest=?",
                    probe_absent,
                ).fetchone(),
                repeat=50,
            )
            lookup_present = measure(lambda: search.check_identity(rebuilt, sample_present), repeat=20)
            lookup_absent = measure(lambda: search.check_identity(rebuilt, sample_absent), repeat=20)
            domain_agg = measure(
                lambda: search.domain_overview(rebuilt, "example.com"), repeat=10
            )
            metadata = measure(
                lambda: search.search(rebuilt, "source:combo_part00", limit=50), repeat=10
            )
            bloom.build(rebuilt)
            bloom_present = measure(lambda: search.check_identity(rebuilt, sample_present), repeat=20)
            bloom_absent = measure(lambda: search.check_identity(rebuilt, sample_absent), repeat=20)
            integrity = rebuilt.integrity_report()
        finally:
            rebuilt.close()

        # Resume: re-run the same corpus with `resume`, which must skip everything.
        resume_started = time.perf_counter()
        skips = ingest.run_ingest(
            container, [corpus], ingest.IngestOptions(workers=workers, resume=True)
        )
        resume_seconds = time.perf_counter() - resume_started
    finally:
        container.close()

    size = db.stat().st_size
    result = {
        "platform": platform.platform(),
        "python": platform.python_version(),
        "cpu_count": os.cpu_count(),
        "rows_requested": rows,
        "layout": layout,
        "workers": workers,
        "corpus_bytes": corpus_bytes,
        "corpus_files": len(files),
        "ingest": {
            "seconds": round(elapsed, 2),
            "accepted": report.accepted,
            "duplicates": report.duplicates,
            "rejected": report.rejected,
            "new_records": report.new_records,
            "rows_per_second": round(report.accepted / elapsed, 1) if elapsed else 0,
            "accept_rate": round(report.accepted / elapsed, 1) if elapsed else 0,
        },
        "memory": {"peak_rss_mb": round(peak_rss_mb(), 1)},
        "storage": {
            "container_bytes": size,
            "corpus_to_container_ratio": round(corpus_bytes / size, 2) if size else 0,
            "bytes_per_record": round(size / max(counts["records"], 1), 1),
        },
        "counts": counts,
        "latency": {
            "raw_index_probe_present": raw_present,
            "raw_index_probe_absent": raw_absent,
            "exact_present": lookup_present,
            "exact_absent": lookup_absent,
            "with_bloom_present": bloom_present,
            "with_bloom_absent": bloom_absent,
            "domain_aggregation": domain_agg,
            "metadata_search": metadata,
        },
        "resume": {
            "seconds": round(resume_seconds, 3),
            "skipped_sources": skips.skipped,
            "accepted_on_resume": skips.accepted,
        },
        "integrity_ok": integrity["ok"],
    }
    if not keep:
        shutil.rmtree(workdir, ignore_errors=True)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=100_000)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--workdir", type=Path, default=Path(".dev/bench/run"))
    parser.add_argument("--keep", action="store_true")
    parser.add_argument("--layout", choices=["colon", "csv", "jsonl", "sql"], default="colon",
                        help="Corpus shape. Bytes/record is roughly constant, so the "
                             "CORPUS:CONTAINER ratio depends heavily on it.")
    parser.add_argument("--no-evidence", action="store_true",
                        help="Do not store the raw line per record (smaller container).")
    parser.add_argument("--json-out", type=Path, default=None)
    args = parser.parse_args()

    result = run(args.rows, args.workers, args.workdir, keep=args.keep,
                 keep_evidence=not args.no_evidence, layout=args.layout)
    text = json.dumps(result, indent=2)
    print(text)
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
