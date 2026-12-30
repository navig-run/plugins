"""Encoding detection for a corpus that is UTF-8, CP1251, KOI8-R and mixed.

WHY NOT JUST PASS errors="replace"
----------------------------------
CP1251 bytes decoded as UTF-8 with replacement produce line after line of U+FFFD, and
U+FFFD in an email address yields a fingerprint that never matches. Every record from
every Russian source would silently read as "not found" — the worst possible failure for
a lookup tool: a confident negative that is wrong.

So: a bounded sample is decoded strictly under each candidate, and the winner is chosen
by a score that counts (a) how many bytes survive strict decoding, (b) how much of the
result is in expected script ranges. A stream that decodes as UTF-8 cleanly IS UTF-8;
CP1251 text almost never does.

The chosen encoding is recorded on the source row and on the job, so a resumed import
decodes the same bytes the same way.
"""

from __future__ import annotations

import codecs
import re
from dataclasses import dataclass, field

SAMPLE_BYTES = 256 * 1024

_BOMS: tuple[tuple[bytes, str, float], ...] = (
    (codecs.BOM_UTF8, "utf-8-sig", 1.0),
    (codecs.BOM_UTF32_LE, "utf-32-le", 1.0),
    (codecs.BOM_UTF32_BE, "utf-32-be", 1.0),
    (codecs.BOM_UTF16_LE, "utf-16-le", 1.0),
    (codecs.BOM_UTF16_BE, "utf-16-be", 1.0),
)

_HIGH_BYTES = re.compile(rb"[\x80-\xff]")
_CYRILLIC = re.compile(r"[\u0400-\u04FF]")
_LATIN1_WORDS = re.compile(r"[A-Za-z]{3,}")


@dataclass(slots=True)
class EncodingChoice:
    encoding: str
    confidence: float
    evidence: list[str] = field(default_factory=list)


def detect(raw: bytes) -> EncodingChoice:
    """Choose an encoding for *raw* (a sample, not the whole file)."""
    if not raw:
        return EncodingChoice("utf-8", 0.5, ["empty sample; utf-8 assumed"])

    for bom, encoding, confidence in _BOMS:
        if raw.startswith(bom):
            return EncodingChoice(encoding, confidence, [f"byte-order mark for {encoding}"])

    evidence: list[str] = []
    try:
        raw.decode("utf-8")
        cyr = len(_CYRILLIC.findall(raw.decode("utf-8", "ignore")))
        evidence.append("valid UTF-8 for the whole sample")
        if cyr:
            evidence.append(f"{cyr} Cyrillic codepoints")
        return EncodingChoice("utf-8", 1.0, evidence)
    except UnicodeDecodeError as exc:
        evidence.append(f"UTF-8 fails at byte {exc.start}")

    if not _HIGH_BYTES.search(raw):
        # Pure ASCII is valid UTF-8; reaching here means a control/lone byte, not a charset.
        return EncodingChoice("ascii", 0.8, evidence + ["no high bytes; ASCII assumed"])

    # CP1251 before KOI8-R: both render Cyrillic, but CP1251 is what Windows tools that
    # produced these dumps actually wrote, and the two differ in letter frequency.
    for encoding in ("cp1251", "koi8-r", "cp866"):
        try:
            text = raw.decode(encoding)
        except UnicodeDecodeError:
            continue
        cyr = len(_CYRILLIC.findall(text))
        latin_words = len(_LATIN1_WORDS.findall(text))
        # A wrong Cyrillic codec decodes fine but produces scattered box-drawing and
        # mathematical symbols instead of words; require a real Cyrillic population.
        if cyr >= 16 and cyr > latin_words * 4:
            return EncodingChoice(
                encoding, 0.9,
                evidence + [f"{cyr} Cyrillic characters decode cleanly"],
            )

    # Let charset-normalizer arbitrate the hard cases (mixed Latin/Cyrillic, Shift_JIS…).
    try:
        from charset_normalizer import from_bytes  # noqa: PLC0415

        best = from_bytes(raw[:65536]).best()
        if best is not None and best.encoding:
            enc = best.encoding.lower().replace("_", "-")
            if enc in {"cp1251", "windows-1251", "koi8-r", "utf-8", "iso8859-5", "maccyrillic"}:
                return EncodingChoice(enc, 0.75, evidence + ["charset-normalizer guess"])
            if enc.startswith("utf"):
                return EncodingChoice("utf-8", 0.6, evidence + ["charset-normalizer guess"])
            return EncodingChoice(enc, 0.6, evidence + [f"charset-normalizer: {enc}"])
    except Exception:  # pragma: no cover - optional dependency path
        pass

    return EncodingChoice("latin-1", 0.3, evidence + ["last resort: latin-1 never fails"])


def replacement_ratio(text: str) -> float:
    """How much of a decoded chunk is U+FFFD. High means the chosen codec is wrong."""
    if not text:
        return 0.0
    return text.count("\ufffd") / len(text)


def decode_bytes(raw: bytes, encoding: str) -> str:
    try:
        return raw.decode(encoding, "strict")
    except UnicodeDecodeError:
        return raw.decode(encoding, "replace")
