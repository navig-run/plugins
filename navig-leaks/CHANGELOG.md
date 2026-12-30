# Changelog

All notable changes to `navig-leaks`. Format: Keep a Changelog; versioning: semver.

## [0.3.0] — 2026-10-23

Country separation, encrypted archives, and a parser fix for wide records.

### Added
- **Country separation.** `COUNTRY_NAMES` lexicon (55 countries + 4 regions) with
  filename inference (`belarus.7z`, `.south_africa.7z`, `italy base 2024.rar`);
  `exposure --country AU`, `report --country RU`, `stats` by country, and a per-country
  rollup in `exposure --scope corpus`.
- **Encrypted archives.** 7z (AES), ZIP and RAR accept a password from
  `NAVIG_LEAKS_ARCHIVE_PASSWORD` or `add --archive-password-stdin` (never argv), and
  refuse with the exact fix when none is supplied.
- **`colon_records` parser.** Multi-field colon dumps (`id:phone:first:last:city:…`) —
  the shape of most vendor exports.

### Fixed
- A 12-field colon dump was classified `kv` and **every line rejected**: a whole file of
  more than a million rows was dropped. After the fix it imports with **0 rejected**.
- `kv` detection required a single separator per line, so wide records no longer
  masquerade as config files.
- Encrypted archives failed with a bare `PasswordRequired`; they now fail fast with the
  key sources named.
- Numeric pseudo-columns: a SMALL integer is a row counter, a long one (12-digit
  subscriber id, 15-digit phone) is data and is kept.

## [0.2.0] — 2026-10-23

Performance, storage and the limits that were still open. Every change below is in
docs/BENCHMARKS.md with a before/after measurement.

### Changed
- **Writer rewritten to batch.** ~4 SQL statements per row → 5 per 20 000-row batch
  (`executemany` for records, occurrences and attributes; one indexed duplicate-check
  query per batch). Ingest **+65 % at 100k, +51 % at 1M**.
- **Schema v2** (migration, data-preserving): `occurrences` is `WITHOUT ROWID` with a
  natural primary key and no per-row JSON; `records.evidence_digest` removed; three
  indexes no query could use (`kind`, `first_seen`, `identity_key`) removed;
  `records(normalized_value)` and `(domain_id, last_seen)` added; `source_tokens` added.
  **693 → 604 bytes per record (−12 %).**
- **`source:` search** resolves through the token index instead of a `LIKE` over every
  occurrence (1 305 → 1 042 ms at 1M; the remainder is an ORDER BY sort, see LIMITS #3).
- **Domain aggregation** 455 → 194 ms (−57 %).
- **Memory**: the batch flush is capped by bytes (96 MB) as well as rows, so long-line
  corpora cannot outgrow the budget.
- **Classification**: a header row is now declared evidence (`email,password` → combolist,
  `email` → email list, `email,password_hash` → hash dump); single-statement SQL dumps are
  recognised by their statement header, not by comma counting.
- **Key memory**: `VirtualLock`/`mlock` attempted on the search key; `status` and the API
  report whether it was granted.
- **RAR**: the plugin finds any of `unrar`, `unar`, `bsdtar`, `7z` instead of requiring
  `unrar`; `doctor` reports which backend it configured.
- Default `--workers` is 1 (measured: 4 workers is 40 % slower at 1M rows).

### Fixed
- A single `INSERT` statement larger than 500 lines was **discarded**, so a 100 000-row
  SQL dump imported zero rows.
- SQL evidence stored the whole 4 KiB statement per row instead of the row's own tuple
  (2 680 → 606 B/record).
- A single-statement SQL dump was detected as CSV and parsed into the wrong columns.
- Parallel parse chunks restarted line numbering at 1, colliding on the occurrence key and
  reporting phantom duplicates (`test_worker_count_does_not_change_the_result`).
- Numeric surrogate columns (`id`, `rownum`, …) and the `sql_statement` attribute were
  stored per record for no query.

### Measured and rejected
- `idx_records_seen (last_seen DESC, id DESC)`: −330 ms on broad `source:` searches, but
  **+79 bytes/record** (+12 % container, ≈55 GB at scale). Not taken; recorded in
  `schema.py` so nobody re-adds it blind.

## [0.1.0] — 2026-10-23

First implementation. Built by verifying the real NAVIG
plugin contract (`docs/plugin-spec.md`, `core/navig/cli/registration.py`) rather than
assuming it.

### Added

- **Container** — SQLCipher 4 (`sqlcipher3` 0.6.4, verified 4.19.0):
  `init`, `status`, `lock`, `unlock`, `verify`, `backup` (`VACUUM INTO` + verified
  reopen), `compact` (proof of equivalent row counts), `key rotate` (separate from lock),
  `rebuild-bloom`, `doctor`.
  - PBKDF2-HMAC-SHA512 at 256 000 rounds by default (salt inside the encrypted header →
    genuinely one file at rest); opt-in Argon2id (64 MiB / t=3 / p=4) via raw key with a
    `<db>.kdf` sidecar holding only salt and parameters.
  - Refuses plaintext SQLite files, non-container files, newer schemas, web-root and
    Windows device destinations.
- **Ingestion** — discover → archive inspection → scored format detection → charset
  detection → streaming parse → normalize → classify → keyed fingerprint → dedupe →
  encrypted write → checkpoint. ZIP/TAR.GZ/GZ/BZ2/XZ stream; 7z/RAR via optional extras.
  Archive traversal, absolute/drive paths, bombs, oversized members, entry counts and
  nesting depth are refused. `--dry-run`, `--resume`, `--force`, `--workers`,
  `--limit-bytes`, `--limit-depth`, `--no-evidence`.
- **Parsers** — delimited (CSV/TSV/pipe/semicolon), JSONL (nested flattening), SQL dumps
  (`INSERT … VALUES` spanning lines, `COPY … FROM stdin`, escaped quotes), key/value
  config, stealer-log blocks, `email:password` combolists, bare hash lists, bare email
  lists, and a shape-agnostic fallback.
- **Encodings** — UTF-8/UTF-16/UTF-32 (BOM), CP1251, KOI8-R, CP866 scoring, then
  `charset-normalizer`, then latin-1. Incremental decoding so a multi-byte character
  split across a read boundary is not corrupted.
- **Index and search** — keyed HMAC fingerprints (`key16` indexed + full digest for the
  equality check), domain index, FTS5 over *source metadata only*, encrypted Bloom
  shards with confirmation against the index. Query language with `email:` `username:`
  `domain:` `source:` `leak_type:` `country:` `vendor:` `tag:` `has:` `first_seen:`
  `last_seen:`, `AND`/`OR`/`NOT`, parentheses, quoted phrases; bounded depth, term count
  and length; every value a bound parameter; `--explain` prints the compiled SQL.
- **Intelligence** — `check` (email/username/domain/password/hash, defensive
  statistics), `exposure` (timeline, data classes, reuse measured on keyed digests,
  remediation order), `sources` (list/show/tag/classify with recorded evidence), `stats`,
  `report` (md/json/csv, redacted).
- **Audit** — keyed query fingerprint, action, timestamp, result count, actor. Never the
  query text, never a returned secret. Buffered (one fsync per 64 rows) so a lookup costs
  a millisecond rather than ten.
- **Integration** — `navig leaks` via the `navig.commands` entry point, `navig-leaks`
  console script, `navig.plugins` module registration, read-only data contract for NAVIG
  OS (`api.status/library/integrity/exposure_summary`), Vault/OS-keyring key storage,
  deprecated `navig credsearch` alias that shadows nothing.
- **Tests** — 150 tests: container, schema, detection, parsing, normalization,
  classification, ingestion with exact counts, resume after interruption, query safety,
  redaction, archive attacks, CLI exit codes.
- **Benchmarks** — `scripts/gen_corpus.py`, `scripts/bench.py`; measured numbers in
  `docs/BENCHMARKS.md` including the targets this design does **not** reach.

### Deliberately not built

- Bulk credential extraction, automated logins, credential-stuffing, or any network egress
  in the ingest/search/check path.
- A new dashboard, registry, or parallel secret store.
- Person-level identity linking: the corpus contains identities, not verified humans.
