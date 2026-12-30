"""Group every text file of an extracted game by language and build a language index.

``collect(game)`` walks ``data/`` (the raw extracted tree) and ``extract/text`` (engine dumps),
detects the language of each text file from its path, copies it into
``extract/loc/<lang>/<source>/<relative path>`` and writes ``extract/loc/_index.json``.
Copies are byte-for-byte (no transcoding); nothing is ever moved or deleted.

Detection is deliberately conservative — a wrong ``und`` only files a file generically, a wrong
language would corrupt the index, so two-letter codes are accepted only as a directory name,
inside brackets/parens, or as an uppercase delimited tag (``_RUS_``). Full language words
(``russian``, ``english``…) are always accepted.

When the path says nothing, ``detect_lang_content`` sniffs the first 4 KB — but only
UNAMBIGUOUS scripts earn a tag (Cyrillic→``ru`` [shared with Ukrainian — documented
trade-off], Kana→``ja``, Hangul→``ko``, Han-only→``zh``, Arabic/Thai/Greek→their code).
Latin-only content stays ``und`` on purpose: English/French/German/… are indistinguishable
in code/config text and a wrong tag would corrupt the index, while a wrong ``und`` only
files a file generically. ``refile_und`` retro-fits files already parked in ``und/`` by
MOVING them (never copying) and rebuilds ``_index.json`` from the tree on disk.
"""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Callable, Optional

from navig_mobile.unpack.pipeline import TEXT_EXT

Log = Callable[[str], None]

# Full language words → ISO 639-1 (matched as whole tokens, any case, incl. Cyrillic names).
WORDS = {
    "russian": "ru", "русск": "ru", "рус": "ru", "английск": "en", "english": "en",
    "german": "de", "немецк": "de", "french": "fr", "французск": "fr",
    "spanish": "es", "испанск": "es", "italian": "it", "польск": "pl", "polish": "pl",
    "portuguese": "pt", "brazilian": "pt", "chinese": "zh", "китайск": "zh",
    "japanese": "ja", "japan": "ja", "korean": "ko", "turkish": "tr", "dutch": "nl",
    "hungarian": "hu", "czech": "cs", "swedish": "sv", "danish": "da", "norwegian": "no",
    "finnish": "fi", "romanian": "ro", "bulgarian": "bg", "serbian": "sr", "croatian": "hr",
    "ukrainian": "uk", "arabic": "ar", "thai": "th", "vietnamese": "vi", "greek": "el",
}
# Two/three-letter codes accepted in brackets, parens or as an uppercase delimited tag.
CODES = {"ru", "en", "de", "fr", "es", "it", "pl", "pt", "br", "cn", "jp", "kr", "tr",
         "nl", "hu", "cs", "sk", "sv", "da", "no", "fi", "ro", "bg", "sr", "hr", "uk",
         "ar", "th", "vi", "el", "rus", "eng", "ger", "fra", "spa", "ita", "pol", "por",
         "chi", "jpn", "kor"}
_BRACKET = re.compile(r"[(\[][ ._-]*([A-Za-z]{2,3})[ ._-]*[)\]]")
_UPPER_TAG = re.compile(r"(?:^|[^A-Za-z])([A-Z]{2,3})(?=[^A-Za-z]|$)")
# Three-letter tags collapse onto the two-letter bucket the index uses.
NORM = {"rus": "ru", "eng": "en", "ger": "de", "fra": "fr", "spa": "es", "ita": "it",
        "pol": "pl", "por": "pt", "chi": "zh", "jpn": "ja", "kor": "ko", "dut": "nl",
        "hun": "hu", "cze": "cs", "swe": "sv", "dan": "da", "nor": "no", "fin": "fi",
        "rom": "ro", "bul": "bg", "srb": "sr", "hrv": "hr", "ukr": "uk", "ara": "ar",
        "tha": "th", "vie": "vi", "ell": "el", "gre": "el"}


def detect_lang(rel: Path) -> str:
    """Language code for one file path (relative), ``"und"`` when unknown, ``"multi"`` if torn."""
    dirs = [p for p in rel.parts[:-1]]
    stem = rel.stem
    tokens = set(re.split(r"[^0-9a-zа-яё]+", " ".join(dirs).lower())) | \
        set(re.split(r"[^0-9a-zа-яё]+", stem.lower()))

    # 1. A directory that IS the language (locale/, ru/, russian/) — strongest evidence.
    for d in reversed(dirs):
        key = d.lower()
        if key in WORDS:
            return WORDS[key]
        if key in CODES:
            return NORM.get(key, key)

    # 2. Full language words anywhere in the path.
    found = {WORDS[t] for t in tokens if t in WORDS}

    # 3. Bracketed/parens codes and uppercase delimited tags in file/dir names.
    for part in dirs + [stem]:
        for rx in (_BRACKET, _UPPER_TAG):
            for m in rx.finditer(part):
                tag = m.group(1).lower()
                if tag in CODES:
                    found.add("br" if tag == "br" else NORM.get(tag, tag))

    if len(found) == 1:
        return found.pop()
    if len(found) > 1:
        return "multi"
    return "und"


# ── content sniffing (only for files whose path said nothing) ────────────────

SNIFF_BYTES = 4096
MIN_LETTERS = 24          # below this a sample proves nothing
SCRIPT_RATIO = 0.60       # of LETTER characters in the sample must be one script
KANA_FLOOR = 8            # kana exists ONLY in Japanese — a floor beats any ratio
HANGUL_FLOOR = 8          # likewise Hangul exists only in Korean

_SCRIPT_RANGES = (
    ("cyrillic", 0x0400, 0x04FF),
    ("kana", 0x3040, 0x30FF),
    ("hangul", 0xAC00, 0xD7AF),
    ("hangul", 0x1100, 0x11FF),
    ("hangul", 0x3130, 0x318F),
    ("han", 0x4E00, 0x9FFF),
    ("han", 0x3400, 0x4DBF),
    ("arabic", 0x0600, 0x06FF),
    ("thai", 0x0E00, 0x0E7F),
    ("greek", 0x0370, 0x03FF),
    ("greek", 0x1F00, 0x1FFF),
)
_SCRIPT_LANG = {"cyrillic": "ru", "arabic": "ar", "thai": "th", "greek": "el"}


def _decode_sample(raw: bytes) -> Optional[str]:
    if raw.count(b"\x00") > len(raw) // 4:
        for enc in ("utf-16", "utf-16-le", "utf-16-be"):
            try:
                return raw.decode(enc)
            except UnicodeDecodeError:
                continue
    for enc in ("utf-8-sig", "utf-8"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    # Legacy single-byte Cyrillic (cp1251) is lossless enough for script counting.
    return raw.decode("cp1251", errors="ignore")


def detect_lang_content(path: Path) -> str:
    """Language from the bytes themselves — ``"und"`` unless the script is unambiguous."""
    try:
        with open(path, "rb") as fh:
            raw = fh.read(SNIFF_BYTES)
    except OSError:
        return "und"
    if not raw:
        return "und"
    text = _decode_sample(raw)
    if not text:
        return "und"
    import unicodedata

    counts: dict[str, int] = {}
    letters = 0
    for ch in text:
        if unicodedata.category(ch)[0] != "L":
            continue  # punctuation/digits/symbols must not dilute the ratio
        letters += 1
        o = ord(ch)
        if o < 0x80:
            continue  # Latin letters only ever inflate the denominator (never a tag)
        for name, lo, hi in _SCRIPT_RANGES:
            if lo <= o <= hi:
                counts[name] = counts.get(name, 0) + 1
                break
    if letters < MIN_LETTERS or not counts:
        return "und"
    if counts.get("kana", 0) >= KANA_FLOOR:  # kana exists ONLY in Japanese
        return "ja"
    if counts.get("hangul", 0) >= HANGUL_FLOOR:  # Hangul exists only in Korean
        return "ko"
    top_name, top = max(counts.items(), key=lambda kv: kv[1])
    if top / letters < SCRIPT_RATIO:
        return "und"
    if top_name == "han":
        return "zh"
    return _SCRIPT_LANG[top_name]


def _copy(src_root: Path, f: Path, out: Path, log_count: dict) -> str:
    lang = detect_lang(f.relative_to(src_root))
    if lang == "und":
        lang = detect_lang_content(f)
    dest = out / lang / src_root.name / f.relative_to(src_root)
    if not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(f, dest)
        log_count["files"] += 1
        log_count["bytes"] += f.stat().st_size
    return lang


def _rebuild_index(out: Path) -> dict:
    """Rebuild ``extract/loc/_index.json`` from the tree on disk (authoritative after moves)."""
    index: dict[str, dict] = {}
    total_files = total_bytes = 0
    if out.exists():
        for lang_dir in sorted(out.iterdir()):
            if not lang_dir.is_dir():
                continue
            n = b = 0
            for f in lang_dir.rglob("*"):
                if f.is_file():
                    n += 1
                    try:
                        b += f.stat().st_size
                    except OSError:
                        pass
            if n:
                index[lang_dir.name] = {"files": n, "bytes": b}
                total_files += n
                total_bytes += b
    out.mkdir(parents=True, exist_ok=True)
    (out / "_index.json").write_text(
        json.dumps({"langs": index, "total_files": total_files, "total_bytes": total_bytes},
                   indent=2, ensure_ascii=False), encoding="utf-8")
    return index


def refile_und(game: Path, log: Optional[Log] = None) -> dict:
    """Move ``extract/loc/und/**`` files whose content sniffs unambiguous into ``<lang>/**``.

    A MOVE, never a copy: no duplicates, idempotent, and files that stay ``und`` are
    untouched. Rewrites ``_index.json`` from the tree on disk afterwards.
    """
    out = game / "extract" / "loc"
    und_root = out / "und"
    moved = 0
    if und_root.exists():
        # materialize before moving anything — never mutate the tree under the walker
        for f in [p for p in sorted(und_root.rglob("*")) if p.is_file()]:
            lang = detect_lang_content(f)
            if lang == "und":
                continue
            parts = f.relative_to(out).parts  # ('und', <source>, …)
            dest = out.joinpath(lang, *parts[1:])
            if dest.exists():
                continue  # already filed elsewhere — never delete content
            dest.parent.mkdir(parents=True, exist_ok=True)
            try:
                f.replace(dest)
                moved += 1
            except OSError:
                continue
        for d in sorted((p for p in und_root.rglob("*") if p.is_dir()), reverse=True):
            try:
                d.rmdir()
            except OSError:
                pass
        try:
            und_root.rmdir()
        except OSError:
            pass
    index = _rebuild_index(out)
    if log and moved:
        log(f"localization: refiled {moved} und file(s); buckets = "
            + ", ".join(f"{k}:{v['files']}" for k, v in index.items()))
    return {"moved": moved, "langs": sorted(index)}


def collect(game: Path, log: Optional[Log] = None) -> dict:
    """Copy every text file into ``extract/loc/<lang>/`` and write ``extract/loc/_index.json``."""
    out = game / "extract" / "loc"
    counts: dict = {"files": 0, "bytes": 0}
    for name in ("data", "extract/text"):
        src = game / name
        if not src.exists():
            continue
        for f in src.rglob("*"):
            if not f.is_file() or f.suffix.lower() not in TEXT_EXT:
                continue
            _copy(src, f, out, counts)
    refiled = refile_und(game)  # no-op moves on a fresh game; always (re)builds the index
    if log:
        log(f"localization: {counts['files']} files across "
            f"{len(refiled['langs'])} language bucket(s)")
    return {"lang_files": counts["files"], "langs": refiled["langs"],
            "refiled": refiled["moved"]}
