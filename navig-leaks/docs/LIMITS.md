# Where this design breaks first — after the optimisation pass

Numbers measured on the reference machine (Windows 11, CPython 3.13.15, 32 logical cores,
NVMe, SQLCipher 4.19.0). Full detail: [BENCHMARKS.md](BENCHMARKS.md). Extrapolations are
labelled as such.

Every item below was attacked once; what remains is what the design cannot remove without
becoming a different (worse) tool. The "resolved" notes say what changed and by how much.

## 1. Time — still the wall, but a smaller one

Measured **8 540 rows/s at 1M rows** on synthetic combolists (12 645 at 100k). On the
wide-row sample — vendor-style CSV rows with 6–13 fields — throughput is **~4 000 rows/s**. A 41 GB corpus is roughly
**700–800M rows**, so the import is **~23–26 hours** — down from ~30, still a multi-night
job, and still resumable at any point.

**Resolved as far as this design goes:** the writer went from ~4 SQL statements per row to
~5 per 20 000-row batch (+65 % at 100k, +51 % at 1M). What is left is Python's per-row
parse / normalise / fingerprint cost, which needs a compiled inner loop (Rust/Cython) to
move again — a different project, not a different tuning.

## 2. Size — 604 bytes per record, not 690, and the ratio depends on the corpus

| Corpus shape | Bytes/record | 41 GB corpus becomes |
|---|---|---|
| combolist (`email:password`, 40 B/row) | 607 | **~420 GB** |
| SQL dump (50 B/row) | 606 | **~420 GB** |
| JSONL records (65 B/row) | 630 | ~430 GB |
| **wide vendor-style CSV** (measured, 3.5 attributes/row) | **1 419** | **~650 GB** |

**Resolved:** 693 → 604 B/record (−12 %) by removing a duplicated primary key, a redundant
digest, three unusable indexes and two sources of attribute noise. Also found and fixed a
real bug: SQL evidence was storing the whole 4 KiB `INSERT` statement per row
(2 680 B/record → 606).

**Still true:** the container is ~15× a combolist and ~9× a JSONL export, because ~605
bytes/record is the price of the *index* (keyed digests, occurrences, FTS, SQLCipher page
HMACs), not of the payload. The 30–35 % compression target in the brief is not reachable
by anything that stays searchable.

**Not taken:** dropping the evidence blob saves 32 B/record (5 %) — not the lever it looks
like. `--no-evidence` is a policy choice, not an optimisation.

## 3. Two aggregate query shapes scan

| Query | 100k | 1M | What it does |
|---|---|---|---|
| `exposure --domain` | 20.7 ms | **194 ms** | five aggregates over the domain's records |
| `source:` matching 250k records | 87 ms | **1 042 ms** | index probe per candidate + ORDER BY sort |

**Resolved:** domain aggregation 455 → **194 ms** (−57 %) via the covering
`(domain_id, last_seen)` index and grouping password reuse on the indexed `password_key`.
`source:` 1 305 → 1 042 ms (−20 %) by replacing the LIKE over occurrences with a
`source_tokens` intersection.

**Not resolved, deliberately:** the `source:` number is dominated by sorting a 250 000-row
candidate set to return 50. An index on `(last_seen DESC, id DESC)` takes it to **712 ms**
and costs **79 bytes per record** (+12 % container, ≈55 GB at scale). That trade was made,
measured and rejected; the note lives in `schema.py`. If source-scoped browsing becomes a
hot path, the right fix is a materialised per-source listing, not a global index.

Exact lookups are unaffected: **0.019 ms** at 1M rows, flat from 100k.

## 4. Memory is bounded by policy, not by file size

Peak RSS **213 MB at 1M rows** (191 MB at 100k). Two hard caps do that: the record cache
(250 000 digests, then cleared) and the batch buffer, which flushes at 20 000 rows **or 96
MB of estimated payload**, whichever comes first — so a file of 10 KB lines cannot blow
past the budget the way a row count alone would allow.

`--workers 8` adds threads, not processes. A 500k `batch_size` is still possible and would
still cost ~2 GB; it is a CLI choice, not a default.

## 5. Archive formats: what streams and what cannot

| Format | Streams? | Resumable mid-member? | Cost |
|---|---|---|---|
| ZIP | yes | no | constant memory |
| TAR.GZ / TGZ / BZ2 / XZ | yes (`r|*`) | no | constant memory |
| **7z** | **no** | no | member extracted to an owner-only temp dir, then streamed and removed; a solid archive forces its folder out |
| **RAR** | via an external extractor | no | **resolved**: finds *any* of `unrar`, `unar`, `bsdtar`, `7z` and configures `rarfile` accordingly |

**Resolved:** RAR no longer fails by default with "install unrar". On this machine none of
the four is installed, so the message names all four and the exact fix; on a machine with
7-Zip (the common case on Windows) RAR works with no extra step. `doctor` reports which
backend was found.

7z streaming is a `py7zr` limitation, not a choice here: the library has no forward-only
member reader. A libarchive backend would stream it; `libarchive-c` needs a system
libarchive that this platform does not ship, and requiring one would break the wheel-only
install.

## 6. What is still not protected — and what now is

| Threat | Status |
|---|---|
| Key pages swapped to disk | **improved**: `VirtualLock`/`mlock` is attempted on the search key; `navig leaks status` prints whether it succeeded. Best-effort — the OS may refuse (working-set quota, `RLIMIT_MEMLOCK`) and the tool says so instead of pretending |
| Key readable in a crash dump or by a debugger | not protected; no application can fix this without OS support |
| The original source files | read-only to this tool, never encrypted by it — if the sources sit unencrypted on the same disk, the container is not the weak link |
| Backups | `backup` produces an encrypted, verified copy with the same key; whatever protects the backup inherits the exposure |
| An unlocked key source with the operator present | one command away from the data, by design |
| Container size reveals volume | not protected |

## 7. Classification is evidence, not truth — with better evidence now

**Resolved:** a header row is *declared* evidence. `email,password` headers add +0.20 and
set the leak type directly; `email` alone +0.10; `email,password_hash` → hash dump. A
single-statement SQL dump is recognised by its statement header instead of by counting
commas — which is what classified a 100 000-row dump as CSV.

**Still true:** a dump with no header and no filename hint lands in `unknown` and is parsed
shape-agnostically; a combolist renamed `backup.zip` stays `unknown`. `sources show` prints
the evidence behind every score, and low confidence is visible in `sources list`.

## 8. A negative result is a local-corpus result

Printed with every negative. Nothing here can tell you what a future breach will contain.
