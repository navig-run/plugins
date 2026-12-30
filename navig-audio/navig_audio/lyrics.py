"""Draft lyrics for sung audio, and find which recording an orphaned lyric belongs to.

Speech-to-text invents words over music, so a draft says how far each line can be trusted.
With two engines (the local faster-whisper and, on request, the Whisper API) a line both
heard is marked ``✓``, one they heard differently ``≈``, and one only a single engine heard
``?``. With one engine every line is ``?``. Separating the vocal stem first (Demucs, when
installed) helps a lot.

A transcript a person may have edited is never overwritten or removed: a different result
goes to ``<name>.transcript.2.md``.
"""

from __future__ import annotations

import difflib
import hashlib
import importlib.util
import json
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from navig_audio.voice.words import transcribe_words

AUDIO_EXT = frozenset({".mp3", ".wav", ".m4a", ".flac", ".ogg", ".opus", ".aac"})
#: The default VAD threshold (0.5) is tuned for speech and drops sung lines.
SUNG_OPTIONS = {"vad_parameters": {"threshold": 0.25, "min_silence_duration_ms": 1000},
                "condition_on_previous_text": False, "beam_size": 5}
# Subtitle credits and sign-offs Whisper learned from film subtitles and emits over silence.
_INVENTIONS = re.compile(
    r"субтитр|dimatorzok|продолжение следует|спасибо за просмотр|редактор субтитров|корректор|"
    r"thanks for watching|like and subscribe|subtitles by|amara\.org|sous-titr", re.I)


class LyricsError(RuntimeError):
    """The request cannot be carried out (missing package, no audio)."""


def audio_files(targets: list[Path]) -> list[Path]:
    found: list[Path] = []
    for target in targets:
        if target.is_dir():
            found += sorted(p for p in target.rglob("*") if p.is_file() and p.suffix.lower() in AUDIO_EXT)
        elif target.is_file():
            found.append(target)
        else:
            raise LyricsError(f"no such file or folder: {target}")
    return found


def can_separate() -> bool:
    return importlib.util.find_spec("demucs") is not None


def separate_vocals(audio: Path, work: Path) -> Path:
    """The vocal stem, made locally by Demucs."""
    if not can_separate():
        raise LyricsError("separating vocals needs Demucs: pip install demucs (or use --no-separate)")
    done = subprocess.run(
        [sys.executable, "-m", "demucs", "--two-stems", "vocals", "-n", "htdemucs", "-o", str(work),
         "--filename", "{stem}.{ext}", str(audio)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    stem = work / "htdemucs" / "vocals.wav"
    if done.returncode != 0 or not stem.is_file():
        raise LyricsError(f"vocal separation failed: {done.stderr.strip()[-200:]}")
    return stem


def _key(audio: Path, *parts: str) -> str:
    stat = audio.stat()
    seed = "|".join([audio.name, str(stat.st_size), str(stat.st_mtime_ns), *parts])
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:20]


def hear(audio: Path, cache: Path, *, language: str | None, model: str, separate: bool,
         cloud: bool) -> dict[str, Any]:
    """``{"local": payload, "api": payload | None, "separated": bool}``, cached per file."""
    hit = cache / f"{_key(audio, language or '', model, str(separate), str(cloud))}.json"
    if hit.is_file():
        return json.loads(hit.read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory(prefix="navig-lyrics-") as work:
        source = separate_vocals(audio, Path(work)) if separate else audio
        options = dict(SUNG_OPTIONS)
        if language is None:
            options["multilingual"] = True  # a track may switch languages between verses
        local = transcribe_words(source, language=language, engine="whisper_local", model=model, options=options)
        api = None
        if cloud:
            upload = source
            if source.suffix.lower() == ".wav":  # the API takes 25 MB at most
                upload = Path(work) / "upload.mp3"
                subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y", "-i", str(source), "-ac", "1",
                                "-b:a", "96k", str(upload)], check=True)
            api = transcribe_words(upload, language=language, engine="whisper_api")
    heard = {"local": local, "api": api, "separated": separate}
    cache.mkdir(parents=True, exist_ok=True)
    hit.write_text(json.dumps(heard, ensure_ascii=False), encoding="utf-8")
    return heard


# ── agreement ──────────────────────────────────────────────────────────────────

def normalise(text: str) -> str:
    return re.sub(r"[^\w ]+", "", text.lower().replace("ё", "е")).strip()


def _best_run(text: str, words: list[dict], indexes: list[int]) -> tuple[float, list[int]]:
    """The contiguous run of words that best matches *text*; the whole window would drag in
    the neighbouring lines and score a real agreement as a mismatch."""
    target = normalise(text)
    length = max(1, len(target.split()))
    best: tuple[float, list[int]] = (0.0, [])
    for start in range(len(indexes)):
        for end in range(start + max(1, length - 3), min(len(indexes), start + length + 3) + 1):
            run = indexes[start:end]
            ratio = difflib.SequenceMatcher(None, target, normalise(" ".join(words[i]["word"] for i in run))).ratio()
            if ratio > best[0]:
                best = (ratio, run)
    return best


def align(api_lines: list[dict], local_words: list[dict]) -> list[dict]:
    """Lines marked ``ok`` / ``partial`` / ``api-only`` / ``local-only``, in time order."""
    used: set[int] = set()
    rows = []
    for line in api_lines:
        window = [i for i, w in enumerate(local_words)
                  if w["end"] > line["start"] - 2.0 and w["start"] < line["end"] + 2.0]
        ratio, run = _best_run(line["text"], local_words, window) if window else (0.0, [])
        mark = "ok" if ratio >= 0.75 else ("partial" if ratio >= 0.4 else "api-only")
        if mark != "api-only":
            used.update(run)
        other = " ".join(local_words[i]["word"] for i in run) if mark != "api-only" else ""
        rows.append({"start": line["start"], "end": line["end"], "text": line["text"], "other": other, "mark": mark})
    pending: list[dict] = []
    for i, word in enumerate([*local_words, None]):
        if word is not None and i not in used:
            pending.append(word)
            continue
        if pending:
            rows.append({"start": pending[0]["start"], "end": pending[-1]["end"],
                         "text": " ".join(w["word"] for w in pending), "other": "", "mark": "local-only"})
            pending = []
    return sorted(rows, key=lambda r: r["start"])


def rows_from(heard: dict) -> list[dict]:
    local, api = heard["local"], heard.get("api")
    if api is None:
        rows = [{"start": s["start"], "end": s["end"], "text": s["text"].strip(), "other": "", "mark": "local-only"}
                for s in local.get("segments", [])]
    else:
        api_lines = api.get("segments") or []
        if not api_lines:  # word timestamps only: group into short lines
            words = api.get("words", [])
            api_lines = [{"start": words[i]["start"], "end": words[min(i + 7, len(words) - 1)]["end"],
                          "text": " ".join(w["word"] for w in words[i:i + 8])} for i in range(0, len(words), 8)]
        rows = align(api_lines, local.get("words", []))
    return [r for r in rows if normalise(r["text"])
            and not (r["mark"] not in ("ok", "partial") and _INVENTIONS.search(r["text"]))]


def markdown(audio: Path, heard: dict, rows: list[dict]) -> str:
    engines = "local faster-whisper" + (" + Whisper API" if heard.get("api") else " only")
    agreed = sum(r["mark"] == "ok" for r in rows)
    body = [f"# {audio.stem} — transcript", "",
            "> **Machine transcription, not the author's text.** Check it by ear.",
            "> ✓ both engines heard the same · ≈ heard differently, both shown · ? one engine only.", "",
            f"- Audio: `{audio.name}`",
            f"- Engines: {engines}{' on the separated vocal' if heard.get('separated') else ''}",
            f"- Language: {heard['local'].get('language', 'unknown')} · lines: {len(rows)} · agreed: {agreed}", ""]
    if not rows:
        body.append("No words were heard. This may be an instrumental.")
    else:
        body += ["| Time | | Text |", "|---|---|---|"]
        for row in rows:
            sign = {"ok": "✓", "partial": "≈"}.get(row["mark"], "?")
            text = f"{row['other']} ⟷ _{row['text']}_" if row["mark"] == "partial" else row["text"]
            minutes, seconds = divmod(row["start"], 60)
            body.append(f"| {int(minutes)}:{seconds:04.1f} | {sign} | {text.replace('|', '/')} |")
    return "\n".join(body) + "\n"


def write_new(folder: Path, stem: str, content: str) -> tuple[Path, bool]:
    """``(path, written)``. An identical transcript is reused; a different one gets a new number."""
    folder.mkdir(parents=True, exist_ok=True)
    path, number = folder / f"{stem}.transcript.md", 2
    while path.exists():
        if path.read_text(encoding="utf-8", errors="replace") == content:
            return path, False
        path, number = folder / f"{stem}.transcript.{number}.md", number + 1
    with path.open("x", encoding="utf-8") as fh:
        fh.write(content)
    return path, True


def transcribe_all(files: list[Path], cache: Path, *, out_dir: Path | None = None, language: str | None = None,
                   model: str = "large-v3", separate: bool = False, cloud: bool = False, redo: bool = False,
                   progress: Callable[[Path], None] | None = None) -> list[dict]:
    results = []
    for audio in files:
        folder = out_dir or audio.parent
        existing = folder / f"{audio.stem}.transcript.md"
        if existing.exists() and not redo:
            results.append({"audio": str(audio), "status": "skipped", "transcript": str(existing),
                            "detail": "already has a transcript (--redo writes another)"})
            continue
        if progress:
            progress(audio)
        try:
            heard = hear(audio, cache, language=language, model=model, separate=separate, cloud=cloud)
            rows = rows_from(heard)
            path, written = write_new(folder, audio.stem, markdown(audio, heard, rows))
            results.append({"audio": str(audio), "status": "written" if written else "unchanged",
                            "transcript": str(path), "detail": f"{len(rows)} line(s)"})
        except Exception as exc:  # noqa: BLE001 - one bad track must not lose the rest of the batch
            results.append({"audio": str(audio), "status": "failed", "transcript": "",
                            "detail": f"{type(exc).__name__}: {exc}"[:200]})
    return results


# ── find ───────────────────────────────────────────────────────────────────────

def phrases(text: str) -> set[str]:
    words = [w for w in normalise(re.sub(r"[^\w\s]+", " ", text)).split() if len(w) > 3]
    return {" ".join(words[i:i + 3]) for i in range(len(words) - 2)}


def lyric_phrases(targets: list[Path]) -> dict[str, set[str]]:
    """Phrases per lyric file. A folder means every ``.md`` / ``.txt`` under it."""
    files: list[Path] = []
    for target in targets:
        if target.is_dir():
            files += sorted(p for p in target.rglob("*") if p.suffix.lower() in (".md", ".txt"))
        elif target.is_file():
            files.append(target)
        else:
            raise LyricsError(f"no such lyric: {target}")
    wanted = {}
    for path in files:
        # headings and "Key: value" header lines are not lyrics
        body = re.sub(r"^(#.*|\w[\w ]{0,20}:.*)$", "", path.read_text(encoding="utf-8", errors="replace"), flags=re.M)
        if found := phrases(body):
            wanted[str(path)] = found
    if not wanted:
        raise LyricsError("no lyric with a usable phrase (three words of four letters or more)")
    return wanted


def find(lyrics: list[Path], audio: list[Path], cache: Path, *, model: str = "large-v3", separate: bool = False,
         min_shared: int = 3, progress: Callable[[Path], None] | None = None) -> dict:
    """Which recordings share phrases with which lyric. Local only; transcripts are cached."""
    wanted = lyric_phrases(lyrics)
    matches, failed = [], []
    for path in audio:
        if progress:
            progress(path)
        try:
            heard = hear(path, cache, language=None, model=model, separate=separate, cloud=False)
        except Exception as exc:  # noqa: BLE001 - a broken file must not stop the search
            failed.append({"audio": str(path), "detail": f"{type(exc).__name__}: {exc}"[:200]})
            continue
        got = phrases(heard["local"].get("text", ""))
        for name, target in wanted.items():
            shared = sorted(target & got)
            if len(shared) >= min_shared:
                matches.append({"lyric": name, "audio": str(path), "shared": len(shared), "example": shared[:2]})
    matches.sort(key=lambda m: (-m["shared"], m["lyric"]))
    return {"audio": len(audio), "lyrics": len(wanted), "matches": matches, "failed": failed}
