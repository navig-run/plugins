# Changelog

## 0.4.0 — 2026-12-29

### Added
- **`navig paperwork declarations`** shows what to declare to URSSAF, France Travail and
  CAF, and by when. It reads your bank exports (Crédit Mutuel and Revolut CSV), counts
  income by the day it arrived, and compares it with what you already declared. A month
  is only "ready" when every bank covers it and every payment is explained. `--month`
  lists one month's payments, `--send` notifies you only when something needs you.
- **`navig paperwork declared`** records what you declared. Neither command signs in
  anywhere or submits anything.
- **`navig paperwork unpaid`** lists the invoices not recorded as paid, oldest first, counted from
  today, and names filed invoices that are missing from the register. It changes nothing.
- **`navig paperwork spend`** adds up supplier invoices by vendor and year, quarter or month. A total is
  taken only next to its label; files without one are listed with the reason instead of being counted as
  zero. Credit notes are listed too, and never counted as spending. Currencies are never added together. It writes nothing unless you give `--out`.

### Changed
- **One client name left the built-in list.** Its documents are now named from their own
  "Bill To" line, like any client the list does not know.

## 0.3.6 — 2026-12-23

### Changed
- **The machine lock's limit is stated:** it does not protect a stolen disk, because the computer's id it is derived from is on that disk. The README and the first-use notice point to `navig cabinet passphrase set`.

## 0.3.5 — 2026-12-22

### Fixed
- **The PDF readers every scan gates on are declared dependencies.**

## 0.3.4 — 2026-12-13

### Added
- **Deadlines and "filed" receipts are NAVIG messages.** On a core with the Feed,
  `paperwork echeances --send` and the filed-paperwork notice are recorded in NAVIG OS
  first and go to Telegram only while their switch is on (`deadlines`,
  `paperwork_filed`). An older core gets the same Telegram message as before.

## 0.3.3 — 2026-12-12

Thirty fixes made after 0.3.2 never reached PyPI: the source changed while the
version stayed 0.3.2, so every install got the October code. This release ships them.

### Security and privacy
- Decrypted copies opened from the cabinet are created owner-only (0600 in a 0700
  directory), and a copy opened from the deck is swept once its TTL passes.
- Vault backup and restore decrypt without recording a credential use.
- Reminder state stores keyed digests, owner-only, pruned when the index is written.

### Reliability
- `verify` reports a damaged stream header as a bad item and keeps checking.
- A disabled reminder tick no longer deletes the reminder index; a cabinet without one
  gets it backfilled; a reminder counts as sent only when a channel delivered it.
- Vault backup names the rows the store listing skipped as unreadable.
- `show` of a trashed item points at `undelete`, not `open`.

### Paperwork
- A source that changed since the scan is left in place, and handoff refuses it; a rerun
  quarantines a source left behind after filing; a handoff never overwrites an occupied
  hash-suffixed name; a POSIX absolute source is quarantined under the paperwork trash.
- `paperwork scan` refuses when navig's document reader is absent; paperwork is filed in
  the space that exists.
- The index leaves an unreadable invoice register untouched, clears the register when no
  invoice remains, never indexes the generated register, and regenerates (not appends)
  the also-filed-as note.
- Invoices: the payable total wins over the pre-tax total, an amount label after an
  ordinary word is read, rows collapse only on a real INV series number, and paid revenue
  is shown per year of payment.
- Slugs compose Unicode before transliterating Cyrillic; a personal scan adds images to
  the paper filter instead of lifting it; a TD1 expiry is read only from its MRZ row.

## 0.3.1 — 2026-10-17
- **`navig cabinet backup --with-vault`: one passphrase-sealed file for everything
  personal.** The vault's own storage only opens on the machine that made it and it has
  no export, so a dead disk lost every API key. The backup now carries every vault
  secret too. `restore` puts them back re-sealed under the new machine's key, keeping
  their ids and never overwriting a secret already there (`--skip-vault` to leave the
  vault alone). Unreadable vault items are named, not silently dropped.
- `restore` now exits 1 when any item or secret failed to restore (it reported the
  errors but exited 0).
## 0.3.2 — 2026-10-18

### Added
- **`navig_cabinet.search.search(query, limit)`** — a library search for the rest of NAVIG
  (the agent's `search_all`). Same rules as the deck routes: metadata and a snippet only,
  never the full text; a passphrase cabinet is searched only while unlocked. Returns
  `{"status": "ok" | "locked" | "missing", "items": [...]}` so callers can say why nothing
  came back.

## 0.3.0 — 2026-09-28

### Added
- **Runs on its own.** `pip install navig-cabinet` now gives a `navig-cabinet` command with no
  navig installed — `navig cabinet` and `navig paperwork` in one (`navig-cabinet paperwork …`).
  It no longer depends on navig; the encryption key stays in the shared vault through the
  standalone `navig-vault` package. Without navig, text files and Word documents are still read
  so the cabinet can be searched by what they say; PDFs, scans (OCR) and recordings are read by
  navig's extractor and, on their own, are stored and searchable by title and tags (the note
  says so). Hints name the command that exists where you are.

### Fixed
- Without navig, `recurrent.yaml` and a space's declared profile were silently ignored (their
  reader was imported from navig inside a broad `except`); they are read on their own now.
- `paperwork --space /absolute/path` needed navig's space registry even for a path; only a
  space NAME needs it now.

## 0.2.0 — 2026-09-27

**`navig paperwork` is now part of this plugin.** One install gives both commands; the
separate `navig-paperwork` package (never published) is gone, and `navig[paperwork]` now
installs this plugin. Every `navig paperwork` verb, flag, file and path is unchanged.

- ID scans and medical records found by a paperwork scan are **encrypted into the
  cabinet** by `navig paperwork handoff` instead of being filed as plain files into a
  space. The document type decides, so a manifest written before this release cannot put
  a medical record back into a plaintext tree. Originals are left in place.
  `--to cabinet` selects just that half. Benefits and housing letters keep their space
  route.
- Paperwork's module now sits in a real catalog category (`tools`), not an unlabeled one.
- **Expiry reminders that arrive by themselves.** The navig daemon warns 90, 30 and 7
  days before a document expires, then once when it has expired. It sends each
  threshold once per document and date, through the notify router (deck + Telegram),
  daily after `cabinet.reminders.hour`. Messages name the category and id, never the
  title.
  - The daemon reads a machine-bound index of `(id, category, expires)`, so it never
    needs the passphrase.
  - A failed delivery is not marked sent and retries hourly.
  - `navig cabinet remind [--dry-run]` sends on demand.
  - `status` shows whether reminders are on.
- **Works with the navig on PyPI (3.25.0), as its floor says.** The few core helpers
  newer than that release (`resolve_user_path`, `coerce_int`, the Telegram notifier, the
  guarded LLM door) are imported through `navig_cabinet._core` with fallbacks. The pure
  helpers are copied exactly. On the older core, `paperwork --send` reports "not sent"
  and `paperwork reply` refuses with a clear message instead of raising ImportError.
  Verified by installing the built wheel next to PyPI's navig 3.25.0 in a clean venv and
  running add, search, expiring, remind, dates, backup, restore, export and verify.
- **Expiry dates read from the document itself.** On `add`, when no `--expires` is
  given, the cabinet reads the passport / ID-card machine-readable zone (ICAO check
  digit verified, so a misread is rejected) or a labelled expiry in FR/EN/DE/ES/IT. It
  never takes a bare date.
  - Detected dates are marked (`expires_detected`, shown as "read from the document").
  - `edit --expires` makes a date the operator's own.
  - `navig cabinet dates [--apply]` backfills documents already stored.
  - Items stored before the field existed load unchanged.
- **The Cabinet desktop app** (NAVIG OS → Apps → Security): search inside documents,
  category filter, expiring card, Add files, Open, and a passphrase unlock form.
  - Its `/api/deck/cabinet/*` routes answer only this computer: tunnel, Lighthouse and
    Mini App traffic gets a 403.
  - They return metadata only, never file content or OCR text.
  - Crypto, SQLite and OCR run off the gateway's event loop.

### Paperwork history (was navig-paperwork)

- The handoff manifest names the cabinet for ID and medical documents.
- 0.1.0: `navig paperwork scan | review | apply | undo | index`; content-based
  classification into eleven document classes with an ownership veto that runs before
  scoring; duplicate election; filename repair; copy-verify-quarantine execution with
  receipts, reversible via `undo`; local-only text extraction by default.

## 0.1.0 — 2026-09-26

First release.

- `navig cabinet add | list | search | show | open | close | export | edit | remove |
  undelete | expiring | backup | restore | import-paperwork | verify | status |
  passphrase set|clear`.
- Any file type and size: chunked AES-256-GCM streams (reorder/truncation/splice-proof),
  bounded memory for multi-GB videos, verified read-back before an item is cataloged.
- Everything descriptive is encrypted — title, filename, tags, expiry, notes and OCR text.
- Machine key by default (bound to the OS machine id); optional passphrase; a wrong
  passphrase never falls back to the machine key.
- Local-only text extraction (no cloud OCR, no plaintext cache); audio/video
  transcription opt-in via `--transcribe`.
- Portable passphrase backups (`.ncab`) restorable anywhere, plus a standalone
  recovery script that needs only `cryptography`.
- `import-paperwork` encrypts the ID/medical documents a `navig paperwork` scan set aside.
