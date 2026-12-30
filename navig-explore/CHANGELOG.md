# Changelog — navig-explore

## 0.2.7 — 2026-12-28

### Added
- **`integrity scan | repair`** finds damaged photos and videos by content (fast header pass or
  full decode, resumable, `--json`) and writes recovered copies elsewhere.
- **`images convert | optimize`, `pdf merge | split | compress | from-images` and `ocr`.** New
  files only; capture date, GPS and colour profile are kept.
- **`rename` map options `date_prefix` and `drop_words`**: date-first names and noise words removed.

### Fixed
- **`rename` no longer renames what programs look up by name**: dotfiles (`.gitignore` became
  `untitled.gitignore`), `.git`, `node_modules`, `README`, `Dockerfile` and tool config files.
  Explorer's ` - Copy` suffix is now removed.

## 0.2.6 — 2026-12-24

### Fixed
- A shared gallery page no longer contains the absolute path of the folder it was built from. The
  "files moved" warning works out the command from the page's own address when you open it from disk.

## 0.2.5 — 2026-12-23

### Fixed
- **An emptied or truncated image no longer hangs `photos dates`** — the decode error is
  treated as an unreadable file.
- **HEIC photos indexed without a decoder are picked up** by the next `photos index` once
  `pillow-heif` is installed.

## 0.2.4 — 2026-12-22

### Fixed
- **Views pruning removes only what a previous apply logged**, and is skipped after a partial apply.
- **Event detection, face passes and subject scoring** count each photo once and report honest totals.
- **`people merge` suggestions read each group's stored centroid** instead of re-averaging every face.

## 0.2.3 — 2026-12-22

### Fixed
- **HEIC photos are decoded.** They were listed as a photo format but never opened, so galleries,
  dates, people and duplicate detection skipped them.

## 0.2.2 — 2026-12-13

### Security
- **`gallery --serve` never follows a symlink or junction out of the served folder.**
- **The facet page escapes catalog strings** in both its data and its cards.

### Fixed
- **Galleries**: `--recursive` includes video-only folders and a split folder's own loose files,
  honours `--serve`/`--lan`/`--port`, writes its index at `--out`, and counts only renderable
  images; every section gets a unique id; the cap counts rendered tiles; thumbnails are cached
  per size so `--size` takes effect; a gallery on another drive links media by file URI; an
  uncreatable thumbnail cache links originals instead of dropping images; served URLs are
  percent-encoded; stale-page hints name the right command and quote paths with spaces.
- **Photos**: `organize --prune` removes only folders the run emptied; sidecars (`.aae`, `.xmp`,
  `.thm`) follow their media; Windows device names (`CON`, `NUL`, `COM1`…) are renamed instead of
  failing; `arrange` is idempotent and refuses a destination that routes back into the library;
  `places` recomputes stale geocodes; `dates` no longer crashes on an untrusted-mtime library;
  `autotrash` scopes multi-root duplicates to the organised root; known junk and staging folders
  never rank as curated keepers.
- **Classification**: camera EXIF is checked before a burned-in date labels a photo as webcam; a
  WebP is no longer proof of a screen capture; every declared phone and tablet resolution counts
  as a screen size; a person names an occasion only when in 30% of its photos.
- **Faces**: re-attaching noise faces applies the ambiguity margin; adoption never moves a locked
  person's centroid; group tightness is computed from vector sums, not an N×N matrix.
- **Duplicates**: identical-pixel copies are exact dupes (the digest covers alpha and every
  frame); cross-root copies are named with their real sizes; `--quarantine` keeps each member's root.
- **Telegram exports and notebooks**: `verify` re-classifies Favorites exports and probes every
  renamed path; an export without a manifest fails verification; `resume` rehashes before skipping
  a copy; exports from another chat are refused; OCR re-reads when `--langs` changes and covers
  images sent as files.
- **Rename and links**: references are rewritten only for moves that happened, in one pass, and
  case-only renames work on case-sensitive disks; `file://` URIs and fragments are handled.
- **Audio**: `audio-ingest --json --apply` prints one JSON document; undo deletes only outputs that
  still match their digest and drops their rows; an uncertain file goes to review.
- **Packaging**: numpy, the audio commands' runtime dependency, is declared.

## 0.2.1 — 2026-10-17
### Fixed
- **`rename` left case-only folder renames undone.** On a case-insensitive disk the lowercase
  target "already exists" — it is the old folder — so the files moved in and the folder kept
  its capitals (19 folders on the first real run). A dedicated pass renames them through a temp
  name; `undo` reverses it; `verify` now fails on a name in the wrong letter case.
- **An emptied old folder held open by Windows was dropped silently.** Removal is retried and
  anything still held (an open Explorer window, a media library) is reported as left behind.
- **The rename map rewrote itself.** The map describes the old names on purpose; `apply` no
  longer rewrites the map file it was given.

### Added
- **`explore rename plan | apply | verify | undo` — a whole tree to clean English/Latin names.**
  Folders from a map, files as transliterated slugs, text files tagged with language (and a
  year when the file states one); every reference to a moved path rewritten — including
  relative markdown links from files that themselves moved and JSON-escaped absolute paths —
  with a backup of each rewritten file, an MD5 manifest, a verify that fails on any leftover
  old path, and a full undo. Junctions are never followed.

## 0.2.0 — 2026-09-28

### Added
- **Runs on its own.** `pip install navig-explore` now gives a `navig-explore` command with no
  navig installed: the same app navig mounts as `navig explore`, every subcommand included. It
  no longer depends on navig; what it needed from navig's core (the JSON stores that refuse to
  overwrite what they could not read, the local web server that steps around Windows'
  reserved ports, the console) now comes from `navig-sdk`, which uses navig's own code when
  navig is present. Both doors share one cache: thumbnails made by `navig-explore` are reused
  by `navig explore`, and the reverse.

### Changed
- Advice such as "Run first: … probe" names the command that exists where you are:
  `navig-explore …` on its own, `navig explore …` inside navig.

## 0.1.1 — 2026-09-01

First changelog entry. This package existed before this file did, so earlier
history lives in the monorepo's git log rather than being reconstructed here —
an invented history would be worse than an honest starting point.

### Packaging
- Declares its dependency on `navig` (or deliberately does not, if it runs
  standalone) and ships the full licence text in the wheel.
