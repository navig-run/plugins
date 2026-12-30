---
name: exif-ops
description: Scan and strip metadata that leaks place, device or identity from photos and documents before sharing or publishing. Use when the user asks "what does this photo reveal", wants GPS/EXIF removed, needs a PDF or Word file scrubbed of author/company before sending, or asks to make files share-safe.
activation_keywords: [exif, metadata, gps, "strip metadata", "remove exif", "share-safe", "scrub metadata"]
metadata:
  version: 1.0.0
  toolsAllowed:
    - bash_exec
---

# Exif Operations

Provided by the **navig-exif** plugin — a clean-room CLI for the Exif Pilot
(view/edit/copy/export) and ExifEraser (selective erase) jobs. Local-only: nothing
is uploaded and the destructive verbs default to writing a cleaned copy.

- Full viewer: `navig exif read <path…>` — every tag; `--group gps`, `--json`.
- Risk report: `navig exif scan <path…>` — GPS, device, serials, author, company, dates.
- Edit: `navig exif set <path> TAG=VALUE …` (`--out` writes a copy instead).
- Copy tags: `navig exif copy <src> <dst>`.
- Export catalogue: `navig exif export <path> -o tags.json`.
- Selective erase (ExifEraser): `navig exif erase <path…> --group gps|author|dates|exif|xmp|all`.
- Clean (safe copy): `navig exif strip <path…> --out <dir>`; in place with `--in-place`.
- Batch a folder (dry run by default): `navig exif fix <dir>` then `--apply`.
- Policy presets: `navig exif rules` (`share`, `publish`, `archive`).
- Backend check: `navig exif status` — ExifTool when installed, else the
  Pillow/pypdf/OOXML fallback.

Rules of engagement:
- Always `scan`/`read` and show the user the findings before editing or `--in-place`.
- Prefer `--out` (non-destructive) unless the user asked to overwrite.
- `--keep-dates` only works on the ExifTool backend; the fallback drops all EXIF.
- JPEG fallback stripping re-encodes at quality 95 — mention the quality trade-off.
- Never upload a file to a third-party "metadata checker"; the scan is local.

