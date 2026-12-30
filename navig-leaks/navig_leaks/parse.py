"""Streaming parsers. One row in, one `ParsedRow` out — never a list of a million.

THE MEMORY RULE
---------------
`iter_rows()` is a generator over an iterable of lines. Nothing in this module holds more
than one logical record (plus one SQL statement, which is capped). The legacy parser did
`credentials.push(...)` per row and returned the array — on a 1.1 GB CSV that is the
process dying at ~4 GB RSS, and it is why the old tool could never ingest the corpus it
was built for.

THE CORRECTNESS RULE
--------------------
A row is emitted only when there is something to key on. `some text: with colons` is not
a credential; it becomes a row with attributes and no identity, which the writer counts
as `rejected` rather than inventing an identity for it. Every parser therefore states
what it found, and the caller decides.
"""

from __future__ import annotations

import csv
import io
import json
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .fields import map_field
from .normalize import is_email, normalize_domain, normalize_phone, split_identity

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from .sniff import Detection

MAX_ROW_CHARS = 1 << 20        # 1 MiB — one record larger than this is garbage
MAX_JSON_DEPTH = 4
MAX_ATTRS = 32

_SQL_COLUMNS = re.compile(r"(?is)INSERT\s+(?:IGNORE\s+)?INTO\s+[`\"\[]?[\w.]+[`\"\]]?\s*\(([^)]*)\)")
_SQL_TABLE = re.compile(r"(?is)INSERT\s+(?:IGNORE\s+)?INTO\s+[`\"\[]?([\w.]+)")
_COPY_START = re.compile(r"(?i)^\s*COPY\s+\S+.*FROM\s+stdin")
_COPY_END = re.compile(r"^\\\.\s*$")

# A single INSERT statement is allowed to be enormous; these caps only stop a malformed
# file from buffering forever. Salvage happens at the cap, never discard.
_SQL_MAX_STATEMENT_LINES = 200_000
_SQL_MAX_STATEMENT_BYTES = 32 * 1024 * 1024


@dataclass(slots=True)
class ParsedRow:
    """One parsed line/record. `identity` is the raw value; normalization happens later."""

    line_no: int
    identity: str | None = None
    password: str | None = None
    password_hash: str | None = None
    domain: str | None = None
    attrs: dict[str, str] = field(default_factory=dict)
    raw: str | None = None
    reason: str = ""

    def identity_kind(self) -> str:
        if not self.identity:
            return "other"
        split = split_identity(self.identity)
        return split[0] if split else "other"

    def has_content(self) -> bool:
        return bool(self.identity or self.password or self.password_hash or self.domain)


# ── public entry point ──────────────────────────────────────────────────────


def iter_rows(lines: Iterable[str], detection: Detection) -> Iterator[ParsedRow]:
    """Dispatch to the parser the detector chose."""
    fmt = detection.format
    if fmt == "jsonl":
        yield from _iter_jsonl(lines)
    elif fmt == "sql":
        yield from _iter_sql(lines)
    elif fmt in {"csv", "tsv"}:
        yield from _iter_delimited(lines, detection)
    elif fmt == "stealer_log":
        yield from _iter_stealer(lines)
    elif fmt == "kv":
        yield from _iter_kv(lines)
    elif fmt == "colon_pairs":
        yield from _iter_colon_pairs(lines)
    elif fmt == "colon_records":
        yield from _iter_colon_records(lines)
    elif fmt == "hash_list":
        yield from _iter_hash_list(lines)
    elif fmt == "email_list":
        yield from _iter_email_list(lines)
    else:
        yield from _iter_unknown(lines)


# ── helpers ─────────────────────────────────────────────────────────────────


def _too_long(line: str) -> bool:
    return len(line) > MAX_ROW_CHARS


def _row_from_mapping(
    mapping: dict[str, str], line_no: int, raw: str | None
) -> ParsedRow:
    ident = (
        _pick(mapping, "email")
        or _pick(mapping, "username")
        or _pick(mapping, "phone")
        or _pick(mapping, "social_profile")
    )
    # An "identity" that cannot be normalized is not an identity. Without this check a
    # line of prose, a broken JSON fragment or a `key: value` pair reaches the writer as
    # a would-be record; the writer would reject it, but the parser's own counts would
    # then overstate how much of the corpus was understood.
    if ident is not None and split_identity(ident) is None:
        mapping.setdefault("field:unparsed_identity", ident[:200])
        ident = None
    row = ParsedRow(
        line_no=line_no,
        identity=ident,
        password=_pick(mapping, "password"),
        password_hash=_pick(mapping, "password_hash"),
        domain=_pick(mapping, "domain"),
        raw=raw,
    )
    for key, value in mapping.items():
        if (
            key in {"email", "username", "phone", "password", "password_hash", "domain",
                    "social_profile"}
            and ident is not None
            and value == ident
            and key in {"email", "username", "phone"}
        ):
            continue
        if len(row.attrs) >= MAX_ATTRS:
            break
        if not value:
            continue
        if key in {"email", "username"} and key != (
            "email" if ident and "@" in ident else "username"
        ):
            # A row can carry BOTH an address and a separate login (CSV with `email` and
            # `login` columns). Only one becomes the record identity; dropping the other
            # threw away a real searchable handle.
            row.attrs[f"field:{key}"] = value[:2048]
            continue
        if key == "domain":
            continue          # already a column; not a data class
        if key == "sql_statement":
            continue          # derivable from the source row; 40 bytes per record for free
        if key.startswith("field:"):
            label = key[6:].lower()
            # Row numbers and surrogate keys are not data classes. Storing them cost
            # ~350 bytes per record on a SQL dump (an attribute row plus three indexes)
            # for a value nobody will ever search.
            if label in {"id", "index", "idx", "row", "rownum", "seq", "no", "num"}:
                continue
            # A SMALL integer is a row counter; a long one (a 12-digit subscriber id, a
            # 15-digit phone) is data and must be kept.
            if value.isdigit() and len(value) <= 6:
                continue
        if key not in {"email", "username", "password", "password_hash"}:
            row.attrs[key] = value[:2048]
    return row


def _pick(mapping: dict[str, str], key: str) -> str | None:
    value = mapping.get(key)
    if value is None:
        return None
    text = value.strip().strip("\"'")
    return text or None


def _canonicalize(cells: list[str], headers: list[str] | None) -> dict[str, str]:
    """Pair cells with canonical field names, by header when present, else positionally."""
    mapping: dict[str, str] = {}
    if headers:
        for header, cell in zip(headers, cells, strict=False):
            canonical = map_field(header)
            if canonical and canonical not in mapping:
                mapping[canonical] = cell
            elif not canonical and header:
                mapping.setdefault(f"field:{header.strip()[:40]}", cell)
        return mapping
    return _positional(cells)


def _positional(cells: list[str]) -> dict[str, str]:
    """Headerless columns. A guess, and it is labelled as one.

    2 columns  -> identity, password          (the universal `user:pass` shape)
    3 columns  -> domain/site, identity, password when cell 0 looks like a site,
                  otherwise identity, password, extra
    """
    cells = [c.strip() for c in cells]
    mapping: dict[str, str] = {}
    if len(cells) == 2:
        first, second = cells
        mapping["email" if is_email(first) else "username"] = first
        if _looks_hashed(second):
            mapping["password_hash"] = second
        else:
            mapping["password"] = second
        return mapping
    if len(cells) >= 3:
        first, second, third = cells[0], cells[1], cells[2]
        site = normalize_domain(first) if ("." in first or "://" in first) else None
        if site and not is_email(first):
            mapping["domain"] = first
            mapping["email" if is_email(second) else "username"] = second
            mapping["password_hash" if _looks_hashed(third) else "password"] = third
        else:
            mapping["email" if is_email(first) else "username"] = first
            mapping["password_hash" if _looks_hashed(second) else "password"] = second
            for index, cell in enumerate(cells[2:], start=3):
                if cell:
                    mapping[f"field:col{index}"] = cell
        return mapping
    if cells:
        only = cells[0]
        split = split_identity(only)
        if split:
            mapping[split[0]] = only
        elif only:
            mapping["field:col1"] = only
    return mapping


def _looks_hashed(value: str) -> bool:
    from .classify import detect_hash_format  # local import: classify is heavier

    return detect_hash_format(value)[0] is not None


# ── delimited ──────────────────────────────────────────────────────────────


def _iter_delimited(lines: Iterable[str], detection: Detection) -> Iterator[ParsedRow]:
    delimiter = detection.delimiter or ","
    reader = csv.reader(lines, delimiter=delimiter, quotechar='"', doublequote=True)
    headers: list[str] | None = None
    enumerated = enumerate(reader, start=1)
    if detection.has_header:
        try:
            first_no, first_row = next(enumerated)
        except StopIteration:
            return
        headers = [c.strip() for c in first_row]
        start = first_no + 1
    else:
        start = 1

    for line_no, cells in enumerated if headers else _renumber(enumerated, start):
        if not cells or _too_long(",".join(cells)):
            continue
        mapping = _canonicalize(cells, headers)
        row = _row_from_mapping(mapping, line_no, delimiter.join(cells))
        if row.has_content():
            yield row
        else:
            yield ParsedRow(line_no=line_no, raw=",".join(cells), reason="no identity or secret")


def _renumber(pairs: Iterator[tuple[int, list[str]]], start: int) -> Iterator[tuple[int, list[str]]]:
    for index, (_old, row) in enumerate(pairs, start=start):
        yield index, row


# ── JSONL ──────────────────────────────────────────────────────────────────


def _iter_jsonl(lines: Iterable[str]) -> Iterator[ParsedRow]:
    for line_no, line in enumerate(lines, start=1):
        stripped = line.strip().rstrip(",")
        if not stripped:
            continue
        if _too_long(stripped):
            yield ParsedRow(line_no=line_no, reason="record exceeds 1 MiB")
            continue
        try:
            obj = json.loads(stripped)
        except (ValueError, TypeError):
            yield ParsedRow(line_no=line_no, raw=stripped[:4096], reason="invalid JSON")
            continue
        if not isinstance(obj, dict):
            yield ParsedRow(line_no=line_no, raw=stripped[:4096], reason="JSON is not an object")
            continue
        mapping = _flatten(obj)
        row = _row_from_mapping(mapping, line_no, stripped[:4096])
        if row.has_content():
            yield row
        else:
            yield ParsedRow(line_no=line_no, reason="JSON had no recognizable identity")


def _flatten(obj: dict[str, Any], prefix: str = "", depth: int = 0) -> dict[str, str]:
    flat: dict[str, str] = {}
    for key, value in obj.items():
        name = f"{prefix}{key}" if not prefix else f"{prefix}.{key}"
        if isinstance(value, dict) and depth < MAX_JSON_DEPTH:
            flat.update(_flatten(value, name, depth + 1))
        elif isinstance(value, list) and depth < MAX_JSON_DEPTH:
            flat.update(_flatten({str(i): v for i, v in enumerate(value)}, name, depth + 1))
        elif value is None:
            continue
        elif isinstance(value, (str, int, float, bool)):
            canonical = map_field(name) or map_field(str(key)) or f"field:{name[:60]}"
            if canonical not in flat:
                flat[canonical] = str(value)
    return flat


# ── SQL dumps ──────────────────────────────────────────────────────────────


def _iter_sql(lines: Iterable[str]) -> Iterator[ParsedRow]:
    """Accumulate one STATEMENT, not one line.

    A dump writes `INSERT INTO t (a,b) VALUES` on one line and the tuples on the next
    dozen. Flushing on the first line that merely CONTAINS the word VALUES discards every
    tuple that follows — the legacy parser's SQL support was exactly this broken, which is
    why a real dump imported as zero rows.
    """
    buffer: list[str] = []
    copy_mode = False
    copy_columns: list[str] | None = None
    line_no = 0

    for line_no, line in enumerate(lines, start=1):
        if copy_mode:
            if _COPY_END.match(line):
                copy_mode = False
                continue
            cells = line.rstrip("\n").split("\t")
            mapping = _canonicalize(cells, copy_columns)
            row = _row_from_mapping(mapping, line_no, line[:4096])
            if row.has_content():
                yield row
            continue

        if _COPY_START.match(line):
            copy_mode = True
            m = re.search(r"\(([^)]*)\)", line)
            copy_columns = [c.strip().strip('"') for c in m.group(1).split(",")] if m else None
            continue

        stripped = line.strip()
        if not stripped or stripped.startswith(("--", "/*", "#")):
            continue

        buffer.append(line)

        # A statement ends at `;` — not at the first line containing VALUES, and not at
        # a line ending in `,` (that is one tuple of many).
        starts_statement = stripped.upper().startswith(("INSERT", "REPLACE", "CREATE"))
        buffer_has_statement = any(
            b.lstrip().upper().startswith(("INSERT", "REPLACE")) for b in buffer[:-1]
        )
        if starts_statement and buffer_has_statement:
            yield from _rows_from_insert("\n".join(buffer[:-1]), line_no)
            buffer = [line]

        if stripped.endswith(";"):
            yield from _rows_from_insert("\n".join(buffer), line_no)
            buffer = []
        elif len(buffer) >= _SQL_MAX_STATEMENT_LINES or sum(len(b) for b in buffer) > _SQL_MAX_STATEMENT_BYTES:
            # ONE INSERT can legitimately carry tens of thousands of tuples, and a
            # statement has no upper bound in the format. The old cap (500 lines) silently
            # DISCARDED such a statement, so a 100 000-row dump imported zero rows.
            # Salvage what has been read instead of dropping it: the tuples are complete
            # even when the statement is not.
            yield from _rows_from_insert("\n".join(buffer), line_no)
            buffer = []

    if buffer:
        yield from _rows_from_insert("\n".join(buffer), line_no)


def _rows_from_insert(text: str, line_no: int) -> Iterator[ParsedRow]:
    upper = text.upper()
    if "INSERT" not in upper and "REPLACE" not in upper:
        return
    table_match = _SQL_TABLE.search(text)
    columns_match = _SQL_COLUMNS.search(text)
    headers = None
    if columns_match:
        headers = [c.strip().strip('`"[]') for c in columns_match.group(1).split(",")]
    elif table_match:
        headers = None

    values_index = upper.find("VALUES")
    if values_index == -1:
        return
    body = text[values_index + len("VALUES"):]

    for tuple_index, cells in enumerate(_extract_tuples(body)):
        mapping = _canonicalize(cells, headers)
        # The evidence for a row is ITS tuple, not the whole statement. Passing the
        # statement made every record carry up to 4 KiB of unrelated rows — 2.7 KB per
        # record on a 500-tuple INSERT, and a provenance trail pointing at the wrong line.
        row = _row_from_mapping(mapping, line_no, ",".join(cells)[:512] or None)
        if row.has_content():
            yield row
        elif tuple_index < 5:
            yield ParsedRow(line_no=line_no, reason="SQL tuple had no recognizable identity")


def _extract_tuples(body: str) -> Iterator[list[str]]:
    """Yield the cell values of each `( … )` tuple, quote-aware and escape-aware."""
    i = 0
    n = len(body)
    while i < n:
        while i < n and body[i] != "(":
            i += 1
        if i >= n:
            return
        i += 1
        cells: list[str] = []
        current: list[str] = []
        in_quote: str | None = None
        escape = False
        depth = 1
        while i < n:
            ch = body[i]
            if escape:
                current.append(ch)
                escape = False
            elif ch == "\\":
                escape = True
            elif in_quote:
                if ch == in_quote:
                    if i + 1 < n and body[i + 1] == in_quote:
                        current.append(ch)
                        i += 1
                    else:
                        in_quote = None
                else:
                    current.append(ch)
            elif ch in ("'", '"'):
                in_quote = ch
            elif ch == "(":
                depth += 1
                current.append(ch)
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    cells.append("".join(current))
                    break
                current.append(ch)
            elif ch == "," and depth == 1:
                cells.append("".join(current))
                current = []
            else:
                current.append(ch)
            i += 1
        i += 1
        if cells:
            cleaned = [c.strip() for c in cells]
            if all(c.upper() == "NULL" for c in cleaned):
                continue
            yield cleaned


# ── stealer logs ───────────────────────────────────────────────────────────


def _iter_stealer(lines: Iterable[str]) -> Iterator[ParsedRow]:
    block: dict[str, str] = {}
    line_no = 0
    start_no = 0

    def flush() -> ParsedRow | None:
        if not block:
            return None
        mapping: dict[str, str] = {}
        for key, value in block.items():
            canonical = map_field(key)
            if canonical:
                mapping[canonical] = value
            elif key.lower() in {"url", "host", "hosturl", "application", "soft"}:
                mapping["domain"] = value
            else:
                mapping[f"field:{key[:40]}"] = value
        row = _row_from_mapping(mapping, start_no, json.dumps(block, ensure_ascii=False)[:4096])
        row.attrs.setdefault("log_format", "stealer")
        return row

    for line_no, line in enumerate(lines, start=1):
        stripped = line.rstrip("\n")
        if not stripped.strip():
            row = flush()
            block = {}
            if row and row.has_content():
                yield row
            continue
        if ":" in stripped or "=" in stripped:
            sep = ":" if ":" in stripped else "="
            key, _, value = stripped.partition(sep)
            key = key.strip().strip('"').lstrip("\ufeff")
            if 0 < len(key) <= 40:
                if not block:
                    start_no = line_no
                block[key] = value.strip()
                continue
        # A URL line inside a block, or a bare credential line.
        if not block:
            yield from _iter_unknown([stripped])
    row = flush()
    if row and row.has_content():
        yield row


# ── key/value and config dumps ─────────────────────────────────────────────


def _iter_kv(lines: Iterable[str]) -> Iterator[ParsedRow]:
    for line_no, line in enumerate(lines, start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", "//", ";")):
            continue
        sep = "=" if "=" in stripped else (":" if ":" in stripped else None)
        if sep is None:
            row = _row_from_mapping({}, line_no, stripped[:4096])
            row.reason = "line has no separator"
            yield row
            continue
        key, _, value = stripped.partition(sep)
        canonical = map_field(key.strip())
        mapping: dict[str, str] = {}
        if canonical:
            mapping[canonical] = value.strip()
        elif value.strip():
            mapping[f"field:{key.strip()[:40]}"] = value.strip()
        row = _row_from_mapping(mapping, line_no, stripped[:4096])
        if not row.has_content():
            row.reason = "key/value line with no identity"
        yield row


# ── colon pairs (combolists) ───────────────────────────────────────────────


def _iter_colon_pairs(lines: Iterable[str]) -> Iterator[ParsedRow]:
    for line_no, line in enumerate(lines, start=1):
        stripped = line.strip()
        if not stripped:
            continue
        yield _parse_colon_line(stripped, line_no)


def _parse_colon_line(stripped: str, line_no: int) -> ParsedRow:
    """One `email:password` / `site:login:password` line. Shared so a caller that has a
    single line keeps its REAL line number instead of restarting at 1 — the line number
    is part of the occurrence identity, so resetting it would collide two occurrences."""
    parts = stripped.split(":")
    if len(parts) == 2:
        left, right = parts
        mapping: dict[str, str] = {"email" if is_email(left) else "username": left}
        mapping["password_hash" if _looks_hashed(right) else "password"] = right
        return _row_from_mapping(mapping, line_no, stripped[:4096])
    if len(parts) >= 3:
        site, ident, secret = parts[0], parts[1], parts[2]
        mapping = {"domain": site, "email" if is_email(ident) else "username": ident}
        mapping["password_hash" if _looks_hashed(secret) else "password"] = secret
        return _row_from_mapping(mapping, line_no, stripped[:4096])
    return ParsedRow(line_no=line_no, raw=stripped[:4096], reason="single token")


# ── hash dumps and bare identity lists ─────────────────────────────────────


def _iter_colon_records(lines: Iterable[str]) -> Iterator[ParsedRow]:
    """`field:field:field…` with no header: find the identity by shape, keep the rest.

    Field order differs per vendor, so position is not trusted for identity. The row is
    scanned for an email, then a phone, then a handle-shaped token; every other field is
    preserved as `field:cN` plus a *content* name when the value matches a known pattern
    (a year, a country, an email). Nothing is invented: a row with no identity-shaped
    field is counted as rejected.
    """
    for line_no, line in enumerate(lines, start=1):
        stripped = line.strip()
        if not stripped or _too_long(stripped):
            continue
        cells = [cell.strip() for cell in stripped.split(":")]
        if len(cells) < 2:
            yield ParsedRow(line_no=line_no, raw=stripped[:4096], reason="single field")
            continue
        mapping: dict[str, str] = {}
        identity_cell = None
        for index, cell in enumerate(cells):
            if not cell:
                continue
            if identity_cell is None and is_email(cell):
                mapping["email"] = cell
                identity_cell = index
                continue
            if identity_cell is None and _looks_like_phone(cell):
                mapping["phone"] = cell
                identity_cell = index
                continue
            mapping[f"field:c{index + 1}"] = cell
        if identity_cell is None:
            for index, cell in enumerate(cells):
                split = split_identity(cell)
                if split and 2 <= len(cell) <= 64:
                    mapping[split[0]] = cell
                    mapping.pop(f"field:c{index + 1}", None)
                    identity_cell = index
                    break
        row = _row_from_mapping(mapping, line_no, stripped[:4096])
        if not row.has_content():
            row.reason = "no identity-shaped field in the record"
        yield row


def _looks_like_phone(cell: str) -> bool:
    digits = sum(1 for ch in cell if ch.isdigit())
    if not 9 <= digits <= 15:
        return False
    # An all-digit field this long is an account/subscriber number, not prose.
    return all(ch.isdigit() or ch in "+- ()" for ch in cell)


def _iter_hash_list(lines: Iterable[str]) -> Iterator[ParsedRow]:
    for line_no, line in enumerate(lines, start=1):
        stripped = line.strip()
        if not stripped:
            continue
        if ":" in stripped:
            head, _, tail = stripped.rpartition(":")
            mapping = {"email" if is_email(head) else "username": head, "password_hash": tail}
            yield _row_from_mapping(mapping, line_no, stripped[:4096])
        elif ";" in stripped:
            head, _, tail = stripped.partition(";")
            mapping = {"email" if is_email(head) else "username": head, "password_hash": tail}
            yield _row_from_mapping(mapping, line_no, stripped[:4096])
        else:
            yield ParsedRow(line_no=line_no, password_hash=stripped, raw=stripped[:4096],
                            reason="bare hash with no identity")


def _iter_email_list(lines: Iterable[str]) -> Iterator[ParsedRow]:
    for line_no, line in enumerate(lines, start=1):
        stripped = line.strip().strip(";,")
        if not stripped:
            continue
        mapping = {"email" if is_email(stripped) else "username": stripped}
        row = _row_from_mapping(mapping, line_no, stripped[:4096])
        if not row.has_content():
            row.reason = "line is not an address"
        yield row


# ── last resort ────────────────────────────────────────────────────────────


def _iter_unknown(lines: Iterable[str]) -> Iterator[ParsedRow]:
    """No format cleared the floor. Try the shapes that need no global structure."""
    for line_no, line in enumerate(lines, start=1):
        stripped = line.strip()
        if not stripped:
            continue
        split = split_identity(stripped)
        if split and (" " not in stripped or len(stripped) < 128):
            yield ParsedRow(line_no=line_no, identity=stripped, raw=stripped[:4096])
            continue
        if "\t" in stripped:
            cells = stripped.split("\t")
        elif ";" in stripped:
            cells = stripped.split(";")
        elif stripped.count(":") >= 1 and "://" not in stripped:
            yield _parse_colon_line(stripped, line_no)
            continue
        elif "," in stripped:
            cells = next(csv.reader(io.StringIO(stripped)))
        else:
            yield ParsedRow(line_no=line_no, raw=stripped[:4096], reason="unrecognized line")
            continue
        mapping = _positional([c.strip() for c in cells])
        row = _row_from_mapping(mapping, line_no, stripped[:4096])
        if not row.has_content():
            row.reason = "no identity in delimited guess"
            if normalize_phone(stripped):
                row.identity = stripped
        yield row
