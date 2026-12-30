# Changelog — navig-notes

## 0.2.0 — Unreleased

### Added
- **`navig notes share push|pull|status [--space <name|path>]`** — a Space shares notes as
  `.navig/notes/<id>.md` (frontmatter + verbatim body, ids preserved). Push writes atomically
  and skips unchanged files, reports orphan files and never deletes them; pull merges with the
  store's own revision rule (the same last-writer-wins the Dock sync uses); status shows which
  side is ahead. Reminders stay local; a pulled note's origin becomes `space`.
- Frontmatter round-trip (`frontmatter.py`, stdlib-only — navig-sdk has no YAML) and Space
  resolution (`_space.py`): `--space` → the active Space → the nearest `.navig` upward, never
  the global config dir (`~/.navig`).

## 0.1.0 — Unreleased

### Added
- **The notes store** (`notes.db`, schema v1): every note verbatim (unknown fields survive),
  searchable columns, an FTS5 index, a store-wide change counter for incremental pulls, and
  tombstones so deletions reach every copy.
- **`POST /api/deck/notes/sync`** — the NAVIG Dock's round trip: push edits and deletions, get
  back what changed here since the cursor. The higher revision wins; a stale writer is handed
  the stored copy. Plus list / search / status / get and `POST /api/deck/notes` for notes made
  by other surfaces. This computer only, behind the free `notes` module.
- **`navig notes`** — list, search, show, add, rm, export (JSON the Dock can import, or
  Markdown), status.
