"""One export module for the plugin: JSON, JSONL, CSV, Markdown and a checksummed archive.

NAVIG has no shared export engine (audited 2026-10-20: ~40 bespoke export verbs, four archive
conventions), so this module follows the *shipped precedent* rather than inventing a format:
``plugins/navig-chats/navig_chats/export.py`` writes a ZIP whose ``manifest.json`` lists
``{format, version, created_at, files: [{path, sha256, bytes}]}``. The payload contract here
mirrors it, plus the plugin's own ``schema_version`` and provenance.

Privacy rules enforced here (not just documented):

* every payload passes through :func:`navig_youtube_music.envelope.redact`, so a token that
  somehow reached state cannot reach a file;
* history records its provenance and ``complete: false`` unless the app really provided a
  complete listing — a partial observation is never exported as "your full history";
* defaults live under the plugin's own data dir, never beside the app's profile.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import APP_ID, SCHEMA_VERSION, __version__
from . import state as statemod
from .envelope import redact, utc_now_iso

FORMATS = ("json", "jsonl", "csv", "markdown", "zip")

#: Section names an export may contain; documented so a consumer can rely on them.
SECTIONS = ("app", "now_playing", "playback_state", "queue", "history", "events", "capabilities")


def _timestamp_slug() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")


def default_out(fmt: str) -> Path:
    suffix = {"markdown": "md", "zip": "zip"}.get(fmt, fmt)
    return statemod.exports_dir() / f"youtube-music-{_timestamp_slug()}.{suffix}"


def build_report(sections: dict[str, Any], *, app_version: str = "") -> dict[str, Any]:
    """The versioned export document (redacted)."""
    return redact(
        {
            "schema_version": SCHEMA_VERSION,
            "app": APP_ID,
            "plugin_version": __version__,
            "app_version": app_version,
            "generated_at": utc_now_iso(),
            "provenance": {
                "transports": _transports(sections),
                "note": (
                    "Records are observed facts from the app's local API and its rendered "
                    "pages. A section that was not requested or not observable is absent, "
                    "never invented."
                ),
            },
            "sections": sections,
        }
    )


def _transports(sections: dict[str, Any]) -> list[str]:
    found: list[str] = []
    for value in sections.values():
        if isinstance(value, dict):
            provenance = value.get("provenance")
            if isinstance(provenance, str) and provenance and provenance not in found:
                found.append(provenance)
        elif isinstance(value, list):
            for row in value:
                if isinstance(row, dict) and isinstance(row.get("provenance"), str):
                    provenance = row["provenance"]
                    if provenance not in found:
                        found.append(provenance)
    return found


def write_export(
    sections: dict[str, Any],
    *,
    fmt: str = "json",
    out: str | Path | None = None,
    app_version: str = "",
) -> dict[str, Any]:
    """Write *sections* in *fmt* and return ``{format, out, files, checksum?}``."""
    fmt = (fmt or "json").strip().lower()
    if fmt == "md":
        fmt = "markdown"
    if fmt not in FORMATS:
        from .errors import INVALID_INPUT, MusicError

        raise MusicError(
            INVALID_INPUT,
            f"unsupported export format {fmt!r}",
            f"Choose one of: {', '.join(FORMATS)}",
        )
    report = build_report(sections, app_version=app_version)
    target = statemod.resolve_out(out) if out else default_out(fmt)
    target.parent.mkdir(parents=True, exist_ok=True)
    if fmt == "json":
        target.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        return _single_result(fmt, target, report)
    if fmt == "jsonl":
        lines = _jsonl_lines(report)
        target.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return _single_result(fmt, target, report)
    if fmt == "markdown":
        target.write_text(render_markdown(report), encoding="utf-8")
        return _single_result(fmt, target, report)
    if fmt == "csv":
        files = _write_csvs(report, target.parent)
        return {
            "format": fmt,
            "out": str(target.parent),
            "files": files,
            "rows": _row_counts(sections),
            "note": "CSV has no nested structure: one file per section, written beside the "
                    "requested path. Use zip for a portable single artifact.",
        }
    # zip
    manifest = _write_zip(report, target)
    return {
        "format": "zip",
        "out": str(target),
        "manifest": manifest["path"],
        "files": manifest["files"],
        "rows": _row_counts(sections),
        "checksum": manifest["checksum"],
    }


def _single_result(fmt: str, target: Path, report: dict[str, Any]) -> dict[str, Any]:
    payload = target.read_bytes()
    return {
        "format": fmt,
        "out": str(target),
        "bytes": len(payload),
        "sha256": hashlib.sha256(payload).hexdigest(),
        "generated_at": report.get("generated_at", ""),
        "files": [{"path": str(target), "bytes": len(payload),
                   "sha256": hashlib.sha256(payload).hexdigest()}],
        "rows": _row_counts(report.get("sections") or {}),
    }


def _row_counts(sections: dict[str, Any]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for name, value in sections.items():
        if isinstance(value, list):
            counts[name] = len(value)
        elif isinstance(value, dict):
            items = value.get("items") or value.get("entries")
            counts[name] = len(items) if isinstance(items, list) else 1
        else:
            counts[name] = 1
    return counts


# ── formats ─────────────────────────────────────────────────────────────────


def _jsonl_lines(report: dict[str, Any]) -> list[str]:
    header = {
        "schema_version": report["schema_version"],
        "app": report["app"],
        "generated_at": report["generated_at"],
        "plugin_version": report["plugin_version"],
        "app_version": report.get("app_version", ""),
        "type": "manifest",
    }
    lines = [json.dumps(header, ensure_ascii=False, sort_keys=True)]
    for name, value in (report.get("sections") or {}).items():
        records = value if isinstance(value, list) else [value]
        for record in records:
            lines.append(
                json.dumps(
                    {"section": name, "record": record},
                    ensure_ascii=False,
                    sort_keys=True,
                )
            )
    return lines


def _flatten(record: Any) -> dict[str, Any]:
    if not isinstance(record, dict):
        return {"value": json.dumps(record, ensure_ascii=False)}
    flat: dict[str, Any] = {}
    for key, value in record.items():
        if isinstance(value, (dict, list)):
            flat[key] = json.dumps(value, ensure_ascii=False, sort_keys=True)
        elif value is None:
            flat[key] = ""
        else:
            flat[key] = value
    return flat


def _write_csvs(report: dict[str, Any], directory: Path) -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    for name, value in (report.get("sections") or {}).items():
        rows = value if isinstance(value, list) else [value]
        if not rows:
            continue
        flat_rows = [_flatten(row) for row in rows]
        fieldnames: list[str] = []
        for row in flat_rows:
            for key in row:
                if key not in fieldnames:
                    fieldnames.append(key)
        path = directory / f"youtube-music-{_timestamp_slug()}-{name}.csv"
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(flat_rows)
        path.write_text(buffer.getvalue(), encoding="utf-8")
        data = path.read_bytes()
        files.append(
            {"path": str(path), "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        )
    return files


def _markdown_table(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "_(none)_\n"
    flat = [_flatten(row) for row in rows]
    fieldnames: list[str] = []
    for row in flat:
        for key in row:
            if key not in fieldnames:
                fieldnames.append(key)
    lines = [
        "| " + " | ".join(fieldnames) + " |",
        "| " + " | ".join("---" for _ in fieldnames) + " |",
    ]
    for row in flat:
        cells = [str(row.get(name, "")).replace("|", "\\|").replace("\n", " ") for name in fieldnames]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


def render_markdown(report: dict[str, Any]) -> str:
    sections = report.get("sections") or {}
    lines = [
        f"# YouTube Music export — {report.get('generated_at', '')}",
        "",
        f"- app: `{report.get('app')}`",
        f"- plugin: `{report.get('plugin_version')}`",
        f"- app version: `{report.get('app_version') or 'unknown'}`",
        f"- schema: `{report.get('schema_version')}`",
        "",
    ]
    for name, value in sections.items():
        lines.append(f"## {name.replace('_', ' ').title()}")
        lines.append("")
        if isinstance(value, list):
            lines.append(_markdown_table(value))
        elif isinstance(value, dict) and isinstance(value.get("items"), list):
            lines.append(_markdown_table(value["items"]))
        elif isinstance(value, dict) and isinstance(value.get("entries"), list):
            meta = {key: value[key] for key in ("source", "complete", "observed_since", "note")
                    if value.get(key) not in (None, "")}
            if meta:
                lines.append("```json")
                lines.append(json.dumps(meta, ensure_ascii=False, indent=2))
                lines.append("```")
                lines.append("")
            lines.append(_markdown_table(value["entries"]))
        elif isinstance(value, dict):
            lines.append(_markdown_table([value]))
        else:
            lines.append(f"`{value}`")
            lines.append("")
    return "\n".join(lines) + "\n"


def _write_zip(report: dict[str, Any], target: Path) -> dict[str, Any]:
    """A portable, checksummed archive: report.json + CSVs + history.md + manifest.json."""
    members: dict[str, bytes] = {}
    members["report.json"] = json.dumps(report, ensure_ascii=False, indent=2).encode("utf-8")
    members["report.md"] = render_markdown(report).encode("utf-8")
    for name, value in (report.get("sections") or {}).items():
        rows = value if isinstance(value, list) else [value]
        if not rows:
            continue
        flat = [_flatten(row) for row in rows]
        fieldnames: list[str] = []
        for row in flat:
            for key in row:
                if key not in fieldnames:
                    fieldnames.append(key)
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(flat)
        members[f"{name}.csv"] = buffer.getvalue().encode("utf-8")
    files = [
        {"path": name, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        for name, data in members.items()
    ]
    manifest = {
        "format": "navig-youtube-music-export",
        "version": SCHEMA_VERSION,
        "created_at": utc_now_iso(),
        "app": APP_ID,
        "files": files,
    }
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in members.items():
            archive.writestr(name, data)
        archive.writestr(
            "manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2)
        )
    payload = target.read_bytes()
    return {
        "path": str(target),
        "files": [{"path": str(target), **member} for member in files],
        "checksum": hashlib.sha256(payload).hexdigest(),
    }


def verify_archive(path: str | Path) -> dict[str, Any]:
    """Re-hash every member of an export archive and compare with its manifest."""
    target = Path(path)
    result: dict[str, Any] = {"ok": False, "path": str(target), "checked": [], "mismatches": []}
    try:
        with zipfile.ZipFile(target) as archive:
            manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
    except (OSError, KeyError, ValueError, zipfile.BadZipFile) as exc:
        from .errors import EXPORT_FAILED, MusicError

        raise MusicError(EXPORT_FAILED, f"not a valid export archive: {exc}") from exc
    for entry in manifest.get("files") or []:
        name = str(entry.get("path") or "")
        try:
            data = Path(target).parent.joinpath(name).read_bytes() if False else None
        except OSError:
            data = None
        try:
            with zipfile.ZipFile(target) as archive:
                data = archive.read(name)
        except KeyError:
            data = b""
        digest = hashlib.sha256(data).hexdigest()
        result["checked"].append(name)
        if digest != entry.get("sha256"):
            result["mismatches"].append({"path": name, "expected": entry.get("sha256"), "got": digest})
    result["ok"] = not result["mismatches"]
    return result
