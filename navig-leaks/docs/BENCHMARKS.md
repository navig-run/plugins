# Measured, not asserted — and measured again after every fix

Reference machine: **Windows 11 (10.0.26200), CPython 3.13.15, 32 logical cores, NVMe SSD,
SQLCipher 4.19.0 (sqlcipher3 0.6.4)**, Windows Defender real-time scanning on. Data:
`scripts/gen_corpus.py` — synthetic combolists / CSV / JSONL / SQL dumps under reserved
`example.*` domains, no real credentials.

Reproduce:

```bash
python scripts/gen_corpus.py --rows 1000000 --out .dev/bench/corpus
python scripts/bench.py --rows 1000000 --workers 1
python scripts/bench.py --rows 100000  --layout jsonl    # or csv / sql
```

## Before / after — one optimisation pass, honestly scored

Same machine, same corpus. Left column is the first build; right column is after the
writer was rewritten to batch its SQL, the schema was compacted to v2, and the scans were
indexed.

| Metric (100k rows, combolist) | v0.1.0 | now | Δ |
|---|---|---|---|
| Ingest throughput | 7 657 rows/s | **12 645 rows/s** | **+65 %** |
| Statements per row | ~4 | ~5 per 20k-row batch | — |
| Bytes per record | 693 | **607** | **−12 %** |
| Peak RSS | 186 MB | 191 MB | — |
| `source:` metadata search | 112 ms | **87 ms** | −22 % |
| Domain aggregation | 21.6 ms | **20.7 ms** | −4 % |

At 1M rows:

| Metric | v0.1.0 | now | Δ |
|---|---|---|---|
| Ingest throughput | 5 654 rows/s | **8 540 rows/s** | **+51 %** |
| Wall clock for 1M rows | 176.9 s | **117.1 s** | −34 % |
| Bytes per record | 689 | **604** | **−12 %** |
| Container | 689 MB | **604 MB** | −12 % |
| Domain aggregation | 455 ms | **194 ms** | **−57 %** |
| `source:` metadata search | 1 305 ms | **1 042 ms** | −20 % |
| Peak RSS | 211 MB | 213 MB | — |

## Where the speed came from

**Batching the writes.** The v1 writer issued ~4 statements per row — 120 042 executes for
30 000 rows, 1.8 s of a 5.1 s import (cProfile). It now buffers a batch and commits it with
five `executemany` calls:

```
INSERT OR IGNORE records (batch) → SELECT id,digest WHERE digest IN (batch)
→ SELECT existing lines for (source,member) → INSERT OR IGNORE occurrences (batch)
→ INSERT OR IGNORE attributes (batch)
```

Duplicate detection became one indexed query per batch ("which of these lines already
exist?") because neither `rowcount` nor `total_changes` can count ignored rows once a
trigger fires on the same table.

A latent bug surfaced while measuring: the parallel parse path numbered every chunk from
line 1, so two chunks in the same file collided on the occurrence unique key and reported
1 000 phantom duplicates per 3 000 rows. `test_worker_count_does_not_change_the_result`
now pins it.

## Where the storage went

| Change | Effect |
|---|---|
| `occurrences` → `WITHOUT ROWID`, surrogate id and per-row JSON dropped | removed a duplicated primary key and a ~40-byte blob per occurrence |
| `records.evidence_digest` dropped | −32 B/record, a digest over a blob we already store |
| `idx_records_kind`, `idx_records_firstseen`, `idx_records_key` dropped | −~90 B/record of indexes no query can use |
| SQL evidence fixed to be the tuple, not the 4 KiB statement | 2 680 → 606 B/record on SQL dumps |
| Numeric pseudo-columns no longer stored as attributes | −350 B/record on SQL dumps |

Per record the container costs **~605 bytes, and that is a property of the index, not of
the input**: combolist 607, SQL dump 606, JSONL 630 — even though the source rows differ
(40 B / 50 B / 65 B).

## The worker curve (unchanged — still flat-to-worse)

| Rows | Workers | Seconds | Rows/s |
|---|---|---|---|
| 100k | 1 | 7.9 | **12 645** |
| 1M | 1 | 117.1 | **8 540** |
| 1M | 4 | 221.3 | 3 389 *(measured before the rewrite; the parse pool is unchanged)* |

Parsing is pure Python and holds the GIL, so threads add contention, not throughput.
`--workers` exists for slow/network volumes where overlapping `read()` pays; it defaults
to 1. `tests/test_resume.py::test_worker_count_does_not_change_the_result` pins that the
result is identical either way.

## Lookup latency (1M rows, warm cache)

| Query | 100k | 1M | Target |
|---|---|---|---|
| Raw indexed probe | 0.020 ms | **0.019 ms** | sub-10 ms ✅ |
| `check` end-to-end | 0.163 ms | 0.142 ms | — |
| Absent identity with Bloom | 0.164 ms | **0.050 ms** | — |
| Domain aggregation | 20.7 ms | 194 ms | — |
| `source:` search matching 250k records | 87 ms | 1 042 ms | — |

The exact probe does not degrade from 100k to 1M: it is a B-tree seek on the 32-byte keyed
digest. The two aggregate shapes are documented in [LIMITS.md](LIMITS.md) with their
trigger points.

## Measured and REJECTED

`CREATE INDEX idx_records_seen ON records(last_seen DESC, id DESC)` cut a broad `source:`
search from **1 042 ms to 712 ms** and cost **79 bytes per record** (+12 % container,
≈55 GB at 700M rows). Not worth it for one query shape; the measurement is recorded in
`schema.py` next to the code so nobody re-adds it without seeing the price.

## Resume and integrity

| Operation | Time |
|---|---|
| Re-run a completed 1M-row import with `--resume` | **0.016 s** (sources skipped, no read) |

`verify` on the 1M-row container: cipher integrity, `quick_check`, foreign keys, schema,
FTS `integrity-check`, orphan checks, sidecar check — all pass; one file at rest.

## Wide-row sample

Not produced by `gen_corpus.py`: 98 MB of multi-column text in archives, imported through
the same pipeline.

| Measure | Value |
|---|---|
| Sources | 10 (6 CSV members, 1 SQL dump, 1 colon-record dump, 1 NFO, 1 archive) |
| Records | **1 091 094** |
| Occurrences | 1 307 881 |
| Attributes | 3 854 853 (**3.53 per record**) |
| Container | 1.44 GiB → **1 419 bytes/record** |
| Throughput, wide vendor CSV (10 columns) | **4 062 rows/s** |
| Throughput, 12-field colon records | **3 770 rows/s** |
| Duplicates collapsed in the SQL re-dump | 322 926 |

Two honest corrections to the synthetic numbers:

1. **Throughput on wide rows is ~4 000 rows/s**, not 12 000. The synthetic combolist
   is two short fields; these rows carry 6–13 fields, so normalisation and attribute
   writes dominate.
2. **Bytes/record on this sample is 1 419, not 604** — because these rows carry 3.5
   attributes each, and every attribute is a row plus three indexes. The 604 figure is
   correct for a credential combolist and is a *lower bound*, not a typical value.

Corpus-to-container ratio on this sample: **15.8×** (98 MB → 1.44 GiB), which
matches the synthetic projection rather than contradicting it.

## Not measured (therefore not claimed)

A full 41 GB corpus; 10M+ rows; solid-7z extraction cost; behaviour under a third
antivirus product (Defender is on and included above, but it is one product on one
machine).
