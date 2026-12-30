"""Loose-file extraction from Unreal Engine ``.pak`` archives (via ``repak``).

Scoped deliberately: ship the *loose* payloads game dumps keep inside paks —
localization (``.loc``/``.locres``), configs, JSON/CSV data, plain text, and
standalone images/audio — into ``media/pak/<pak>/…``. Converting serialized
``.uasset``/``.uexp``/``.ubulk`` assets into PNG/OGG is ``ueassets.ue_pass``.

Safe by construction: one ``repak get`` subprocess per entry (never unpacks a
14 GB pak wholesale), ``..``-traversal entries rejected before they touch the
disk, encrypted paks recorded and skipped, and a ``.done`` marker per pak makes
the pass resumable.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Callable, Optional

from navig_sdk.host import decode_console_result

from navig_mobile.unpack import tools

Log = Callable[[str], None]

LOOSE_EXT = {".json", ".txt", ".csv", ".ini", ".xml", ".loc", ".locres", ".utxt",
             ".wav", ".ogg", ".png", ".jpg", ".jpeg"}
PER_PAK_CAP = 500


def find_paks(data: Path) -> list[Path]:
    return sorted(p for p in data.rglob("*.pak") if p.is_file())


def _run(cmd: list[str], timeout: int = 600, tail: Optional[int] = 2000) -> tuple[int, str]:
    """Run a tool; ``tail`` keeps only the last N chars (error text). ``None`` = everything."""
    try:
        p = decode_console_result(subprocess.run(cmd, capture_output=True, timeout=timeout))
        out = (p.stdout or "") + (p.stderr or "")
        return p.returncode, out if tail is None else out[-tail:]
    except subprocess.TimeoutExpired:
        return 124, "timeout"
    except OSError as exc:
        return 127, str(exc)


def list_entries(pak: Path, repak: str) -> tuple[list[str], str]:
    """Every path inside the pak (repak prints one path per line), plus the error tail."""
    # tail=None: a big pak lists 50k+ paths — truncating here once hid all but the last ~30.
    rc, out = _run([repak, "list", str(pak)], tail=None)
    if rc != 0:
        return [], out[-2000:]
    entries = [ln.strip() for ln in out.splitlines() if ln.strip()]
    return entries, ""


def select_loose(entries: list[str], cap: int) -> list[str]:
    """Loose, traversal-free entries up to ``cap``."""
    out: list[str] = []
    for e in entries:
        norm = e.replace("\\", "/")
        parts = norm.split("/")
        if ".." in parts or norm.startswith("/"):
            continue
        if Path(norm).suffix.lower() in LOOSE_EXT:
            out.append(e)
            if len(out) >= cap:
                break
    return out


def _safe_dest(out_dir: Path, entry: str) -> Optional[Path]:
    dest = (out_dir / entry.replace("\\", "/")).resolve()
    try:
        dest.relative_to(out_dir.resolve())
    except ValueError:
        return None
    return dest


def extract_loose(pak: Path, out_dir: Path, repak: str, entries: list[str]) -> tuple[int, int]:
    """``repak get`` per entry → bytes on stdout → one file. Returns (ok, failed)."""
    ok = failed = 0
    for e in entries:
        dest = _safe_dest(out_dir, e)
        if dest is None:
            failed += 1
            continue
        try:
            p = subprocess.run([repak, "get", str(pak), e], capture_output=True, timeout=300)
        except (OSError, subprocess.TimeoutExpired):
            failed += 1
            continue
        if p.returncode != 0 or not p.stdout:
            failed += 1
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(p.stdout)
        ok += 1
    return ok, failed


def _append_report(game_dir: Path, rows: list[list[str]]) -> None:
    report = game_dir / "REPORT.md"
    if not report.exists() or not rows:
        return
    text = report.read_text(encoding="utf-8")
    marker = "\n## Pak archives\n"
    if marker in text:
        text = text.split(marker, 1)[0].rstrip() + "\n"
    lines = ["\n## Pak archives", "", "| Pak | Entries | Loose extracted | Note |", "|---|---|---|---|"]
    lines += ["| " + " | ".join(r) + " |" for r in rows]
    report.write_text(text.rstrip() + "\n" + "\n".join(lines) + "\n", encoding="utf-8")


def pak_pass(game_dir: Path, *, log: Log = print, cap: int = PER_PAK_CAP,
             force: bool = False) -> dict:
    """Extract loose files from every pak under ``data/``; resumable via ``.done`` markers."""
    data = game_dir / "data"
    summary = {"paks": 0, "entries": 0, "extracted": 0, "failed": 0, "encrypted": 0,
               "skipped": 0}
    if not data.exists():
        return summary
    repak = tools.find("repak")
    if not repak:
        raise FileNotFoundError(
            "repak not found (list/extract Unreal .pak) — run `navig mobile unpack setup`.")
    rows: list[list[str]] = []
    used: set[str] = set()
    for pak in find_paks(data):
        summary["paks"] += 1
        stem = pak.stem
        n = 1
        while stem in used:
            n += 1
            stem = f"{pak.stem} ({n})"
        used.add(stem)
        out_root = game_dir / "media" / "pak" / stem
        if (out_root / ".done").exists() and not force:
            summary["skipped"] += 1
            rows.append([pak.name, "-", "-", "resumed (.done)"])
            continue
        entries, err = list_entries(pak, repak)
        if not entries:
            # repak's catch-all reads "unsupported OR encrypted" — trust the version
            # probes: when they ran and failed, the format is foreign (CEF/UE3/old),
            # not AES. Encryption is claimed only when no probe line exists.
            if "trying version" in err or "version unsupported" in err:
                note = "not a repak-readable UE pak (CEF/UE3/foreign format)"
            elif "aes" in err.lower() or "encrypt" in err.lower():
                note = "encrypted (needs aes key)"
                summary["encrypted"] += 1
            else:
                note = f"list failed: {err[:80].replace('|', '/')}"
            out_root.mkdir(parents=True, exist_ok=True)
            (out_root / ".done").write_text(note, encoding="utf-8")
            rows.append([pak.name, "0", "0", note])
            log(f"{game_dir.name}: {pak.name} — {note}")
            continue
        selected = select_loose(entries, cap)
        summary["entries"] += len(entries)
        out_root.mkdir(parents=True, exist_ok=True)
        ok, bad = extract_loose(pak, out_root, repak, selected) if selected else (0, 0)
        summary["extracted"] += ok
        summary["failed"] += bad
        note = f"{len(selected)} selected" + (" (cap hit)" if len(selected) >= cap else "")
        if bad:
            note += f", {bad} failed"
        (out_root / ".done").write_text(note, encoding="utf-8")
        rows.append([pak.name, str(len(entries)), str(ok), note])
        log(f"{game_dir.name}: {pak.name} — {len(entries)} entries, {ok} loose extracted")
    _append_report(game_dir, rows)
    return summary
