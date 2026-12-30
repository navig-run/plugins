"""Format detection — scored, with the evidence recorded.

The legacy detector's failure mode is written into its own bug history: every line that
contained a colon became `email:password`. A SQL dump, a `key: value` config, a JSON
blob and a Windows drive path all contain colons. Guessing from one character is not
detection.

Here every candidate format is scored against a sample on properties that only that
format has, the winner must clear a floor, and the evidence list travels with the source
row so a human can audit why a file was classified the way it was. A file that clears
nothing is `unknown` and is ingested line-by-line rather than force-fitted.
"""

from __future__ import annotations

import csv
import io
import json
import re
from dataclasses import dataclass, field

from .fields import is_header_row

SAMPLE_LINES = 400
MIN_CONFIDENCE = 0.45

_SQL_START = re.compile(
    r"(?i)^\s*(?:INSERT\s+INTO\b|COPY\s+\S+\s+(?:\([^)]*\)\s*)?FROM\s+stdin|"
    r"CREATE\s+TABLE\b|REPLACE\s+INTO\b|LOCK\s+TABLES\b|/\*!40)"
)
_SQL_VALUES = re.compile(r"(?i)\bVALUES\s*\(")
_HEX_TOKEN = re.compile(r"^[0-9a-fA-F]{16,128}$")
_URL_TOKEN = re.compile(r"(?i)^(?:https?|ftp)://|^www\.")
_KV_LINE = re.compile(r"^\s*[\w.\-\[\]()/ ]{1,64}\s*[=:]\s*\S")
_STEALER_MARKERS = (
    "SOFT:", "URL:", "LOGIN:", "PASS:", "PASSWORD:", "USERNAME:", "APPLICATION:",
    "HOST:", "HOSTURL:", "COOKIES:", "BROWSER:", "IP:", "CC:", "Screenshot:",
)
_SINGLE_COLON = re.compile(r"^[^:\s]+:[^:\s]+$")


@dataclass(slots=True)
class Detection:
    format: str
    confidence: float
    evidence: list[str] = field(default_factory=list)
    delimiter: str | None = None
    has_header: bool = False
    reason: str = ""

    @property
    def is_confident(self) -> bool:
        return self.confidence >= MIN_CONFIDENCE and self.format != "unknown"


def sample_lines(text: str, limit: int = SAMPLE_LINES) -> list[str]:
    lines: list[str] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        lines.append(line)
        if len(lines) >= limit:
            break
    return lines


def detect(text: str, *, filename: str = "") -> Detection:
    """Score every candidate format and return the winner with its evidence."""
    lines = sample_lines(text)
    if not lines:
        return Detection("unknown", 0.0, ["no non-empty sample lines"], reason="empty sample")

    scores: list[Detection] = []
    for scorer in (_score_jsonl, _score_sql, _score_stealer, _score_kv,
                   _score_colon_records, _score_colon_pairs, _score_hash_list,
                   _score_email_list, _score_delimited):
        try:
            result = scorer(lines)
        except Exception:  # noqa: S112
            # A scorer that raises on an unexpected shape must be skipped, not allowed
            # to take detection down with it. Its absence shows up as a lower score.
            continue
        if result is not None:
            scores.append(result)

    if not scores:
        return Detection("unknown", 0.0, ["no candidate cleared its own floor"],
                         reason="no format matched")

    scores.sort(key=lambda d: d.confidence, reverse=True)
    winner = scores[0]
    _apply_filename_hints(winner, filename)
    if winner.confidence < MIN_CONFIDENCE:
        return Detection(
            "unknown",
            winner.confidence,
            winner.evidence + [f"best candidate {winner.format} scored below {MIN_CONFIDENCE}"],
            reason="low confidence",
        )
    return winner


# ── individual scorers ──────────────────────────────────────────────────────


def _score_jsonl(lines: list[str]) -> Detection | None:
    parsed = 0
    dicts = 0
    for line in lines[:200]:
        stripped = line.strip().rstrip(",")
        if not stripped.startswith(("{", "[")):
            continue
        try:
            obj = json.loads(stripped)
        except (ValueError, TypeError):
            continue
        parsed += 1
        if isinstance(obj, dict):
            dicts += 1
    # A small file is not a weak signal: two JSON objects out of two lines is JSONL just
    # as certainly as two thousand. Requiring three would call a short export "unknown"
    # and send it to the shape-agnostic parser.
    nonempty = max(1, len([line for line in lines[:200] if line.strip()]))
    if parsed < min(3, nonempty):
        return None
    ratio = dicts / max(parsed, 1)
    if ratio < 0.8:
        return None
    return Detection(
        "jsonl",
        min(0.97, 0.55 + ratio * 0.4),
        [f"{parsed} lines parse as JSON, {dicts} are objects"],
    )


def _score_sql(lines: list[str]) -> Detection | None:
    """SQL is decided by its STATEMENT HEADER, not by a sample of commas.

    A dump is often ONE statement spanning thousands of lines, so scanning "how many
    lines start with INSERT" finds one hit and loses to a CSV detector that merely sees
    consistent commas — which is exactly how a 100 000-row dump was classified as CSV and
    then parsed into the wrong columns.
    """
    statement_hits = 0
    value_hits = 0
    create_hits = 0
    for line in lines[:200]:
        stripped = line.lstrip()
        upper = stripped[:12].upper()
        if _SQL_START.match(line):
            statement_hits += 1
        if upper.startswith("INSERT INTO") or upper.startswith("REPLACE INTO"):
            statement_hits += 1
        if upper.startswith("CREATE TABLE") or upper.startswith("COPY "):
            create_hits += 1
        if "VALUES" in stripped.upper() or stripped.endswith(");"):
            value_hits += 1
    if statement_hits == 0 and create_hits == 0 and value_hits == 0:
        return None

    # The first non-empty line being a SQL statement is decisive: no other format opens
    # with INSERT INTO / CREATE TABLE / COPY.
    first = lines[0].lstrip().upper() if lines else ""
    decisive = first.startswith(("INSERT", "REPLACE", "CREATE TABLE", "COPY ", "/*!40", "--"))
    confidence = 0.80 if decisive else 0.62
    confidence = min(0.97, confidence + 0.05 * min(statement_hits, 2) + 0.02 * min(value_hits, 5))
    return Detection(
        "sql",
        confidence,
        [f"{statement_hits} SQL statement headers", f"{value_hits} rows with VALUES(...)",
         "first line is a SQL statement" if decisive else "SQL keywords inside the sample"],
    )


def _score_stealer(lines: list[str]) -> Detection | None:
    marker_hits = sum(
        1 for line in lines[:200] if any(line.strip().startswith(m) for m in _STEALER_MARKERS)
    )
    url_hits = sum(1 for line in lines[:200] if "URL:" in line or _URL_TOKEN.match(line.strip()))
    if marker_hits < 3 and not (marker_hits and url_hits):
        return None
    # A stealer log is *also* a set of key/value lines, so kv will match it too. The
    # markers are the distinguishing evidence, and they must outweigh the generic shape:
    # a real log carries 4+ named fields, so the score has to clear kv's 0.5+ratio*0.4.
    confidence = min(0.70 + marker_hits * 0.06 + url_hits * 0.01, 0.98)
    return Detection(
        "stealer_log",
        confidence,
        [f"{marker_hits} stealer field markers", f"{url_hits} URL lines"],
    )


def _score_kv(lines: list[str]) -> Detection | None:
    # A `key: value` line has ONE separator. A record with 13 colon-separated fields also
    # matches the naive pattern, which is how a 1.2M-row person dump was classified as a
    # config file and then rejected line by line.
    matches = sum(
        1 for line in lines[:200]
        if _KV_LINE.match(line) and (line.count("=") + line.count(":")) == 1
    )
    ratio = matches / max(len(lines[:200]), 1)
    if ratio < 0.5:
        return None
    return Detection(
        "kv",
        min(0.5 + ratio * 0.4, 0.9),
        [f"{matches} key/value lines ({ratio:.0%} of sample)"],
    )


def _score_colon_records(lines: list[str]) -> Detection | None:
    """Colon-separated RECORDS: 4+ fields, consistent width, no spaces around the colon.

    The shape of most real vendor dumps (`id:phone:first:last:city:...`) and of
    person registries alike. Without this, such a file is either `kv` (and rejected) or
    `colonial_pairs` (and truncated to its first two fields).
    """
    sample = [line.strip() for line in lines[:200] if line.strip()]
    if not sample:
        return None
    counts = [line.count(":") for line in sample]
    if not counts:
        return None
    median = sorted(counts)[len(counts) // 2]
    if median < 3:
        return None
    consistent = sum(1 for count in counts if count == median) / len(counts)
    if consistent < 0.7:
        return None
    no_space_around = sum(1 for line in sample if ": " not in line) / len(sample)
    if no_space_around < 0.8:
        return None
    return Detection(
        "colon_records",
        min(0.94, 0.62 + consistent * 0.3),
        [f"{median + 1} colon-separated fields on {consistent:.0%} of lines"],
    )


def _score_colon_pairs(lines: list[str]) -> Detection | None:
    matches = sum(1 for line in lines[:200] if _SINGLE_COLON.match(line.strip()))
    ratio = matches / max(len(lines[:200]), 1)
    if ratio < 0.6:
        return None
    # A `key: value` config also matches; kv scores higher on spaced colons, this does not.
    if any(": " in line for line in lines[:50]):
        return None
    return Detection(
        "colon_pairs",
        min(0.55 + ratio * 0.35, 0.92),
        [f"{matches} single-colon pair lines ({ratio:.0%} of sample)"],
    )


def _score_hash_list(lines: list[str]) -> Detection | None:
    tokens: list[str] = []
    for line in lines[:200]:
        parts = line.strip().split(":") if ":" in line else [line.strip()]
        tokens.append(parts[-1])
    hexish = sum(1 for t in tokens if _HEX_TOKEN.match(t.strip()))
    ratio = hexish / max(len(tokens), 1)
    if ratio < 0.6:
        return None
    return Detection(
        "hash_list",
        min(0.5 + ratio * 0.4, 0.9),
        [f"{hexish}/{len(tokens)} rows end in a hex hash"],
    )


def _score_email_list(lines: list[str]) -> Detection | None:
    from .normalize import normalize_email  # local: keeps import graph flat

    matches = sum(1 for line in lines[:200] if normalize_email(line.strip().strip(";,")))
    ratio = matches / max(len(lines[:200]), 1)
    if ratio < 0.8:
        return None
    return Detection(
        "email_list",
        min(0.6 + ratio * 0.35, 0.95),
        [f"{matches}/{len(lines[:200])} lines are bare email addresses"],
    )


def _score_delimited(lines: list[str]) -> Detection | None:
    sample = "\n".join(lines[:200])
    best: tuple[str, float, str] | None = None

    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
        delimiter = dialect.delimiter
        rows = list(csv.reader(io.StringIO(sample), dialect))
        evidence = f"csv.Sniffer chose {delimiter!r} over {len(rows)} rows"
        widths = {len(r) for r in rows if r}
        consistency = 1.0 if len(widths) == 1 else 0.6
        best = (delimiter, consistency, evidence)
    except (csv.Error, ValueError):
        pass

    if best is None:
        for delimiter in (",", "\t", ";", "|"):
            counts = [line.count(delimiter) for line in lines[:200] if line.strip()]
            nonzero = [c for c in counts if c > 0]
            if len(nonzero) < max(3, len(counts) * 0.5):
                continue
            widths = set(nonzero)
            consistency = 1.0 if len(widths) == 1 else 0.5
            best = (delimiter, consistency, f"delimiter {delimiter!r} appears in "
                                            f"{len(nonzero)}/{len(counts)} lines")
            if consistency == 1.0:
                break

    if best is None:
        return None

    delimiter, consistency, evidence = best
    first_cells = _first_row_cells(lines[0], delimiter)
    has_header = is_header_row(first_cells)
    confidence = 0.5 + consistency * 0.35 + (0.08 if has_header else 0.0)
    fmt = "tsv" if delimiter == "\t" else "csv"
    return Detection(
        fmt,
        min(confidence, 0.95),
        [evidence, "header row detected" if has_header else "no recognizable header row"],
        delimiter=delimiter,
        has_header=has_header,
    )


def _first_row_cells(line: str, delimiter: str) -> list[str]:
    try:
        return next(csv.reader([line], delimiter=delimiter))
    except (csv.Error, StopIteration):
        return line.split(delimiter)


# ── filename evidence ───────────────────────────────────────────────────────


def _apply_filename_hints(detection: Detection, filename: str) -> None:
    """A filename is evidence, never a verdict — it nudges, and it says that it did."""
    if not filename:
        return
    lower = filename.lower()
    if lower.endswith((".sql", ".sql.gz")) and detection.format in {"sql", "unknown"}:
        detection.confidence = max(detection.confidence, 0.8)
        detection.evidence.append("filename ends in .sql")
    if lower.endswith((".jsonl", ".ndjson")) and detection.format in {"jsonl", "unknown"}:
        detection.confidence = max(detection.confidence, 0.9)
        detection.evidence.append("filename ends in .jsonl/.ndjson")
    if lower.endswith((".csv", ".tsv")) and detection.format in {"csv", "tsv", "unknown"}:
        detection.confidence = max(detection.confidence, 0.8)
        detection.evidence.append("filename carries a delimited extension")
    if "@" in filename and detection.format == "unknown":
        detection.evidence.append("filename contains '@' (channel-style name)")


def choose_delimiter(line: str) -> str:
    """Best delimiter for a single line, for headerless parsers."""
    counts = {d: line.count(d) for d in (",", ";", "\t", "|")}
    return max(counts, key=lambda d: counts[d]) if any(counts.values()) else ","
