"""The query language: a bounded parser that emits parameterized SQL.

WHY NOT `f"... WHERE email = '{user_input}'"`
---------------------------------------------
Because the corpus contains names with quotes in them, and because a search box that
concatenates strings is an injection point even in a local tool — the container holds
millions of people's credentials, and "local" describes where it runs, not who can type
into it. Every value here is a bound parameter. The only strings interpolated into SQL
are this module's own literals.

WHY BOUNDED
-----------
A query parser is a denial-of-service surface. `((((((…` recursing forever, a 10 MB
query, 5 000 OR clauses, or an unbounded `LIKE '%term%'` scan all turn one command into a
locked machine. The limits below are enforced before any SQL is built:

    depth ≤ 8 · terms ≤ 32 · query length ≤ 2048 · leading-wildcard LIKE refused

WHAT THE OPERATORS MEAN
-----------------------
    email:alice@example.com        keyed exact match on the normalized address
    username:alice                 keyed exact match on the normalized handle
    username:ali*                  prefix match on the stored normalized value
    domain:example.com             the record's domain (or the address's domain)
    leak_type:stealer_log          a source of this type contains the record
    country:RU                     source country hint
    source:telegram                source location/provenance contains this text
    tag:verified                   a source carries this tag
    has:phone                      the record carries that data class
    first_seen:>2023-01-01         observation window (>, >=, <, <=, =)
    "exact phrase"                 metadata full-text (FTS5, escaped)
    AND / OR / NOT / ( )
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from . import crypto, normalize
from .errors import QueryError

if TYPE_CHECKING:
    from collections.abc import Iterable

MAX_QUERY_CHARS = 2048
MAX_TERMS = 32
MAX_DEPTH = 8

FIELDS = {
    "email", "username", "domain", "leak_type", "country", "source", "tag",
    "has", "first_seen", "last_seen", "vendor", "type", "kind",
}

_TOKEN = re.compile(
    r"""
    \s*(?:
        (?P<lparen>\()
      | (?P<rparen>\))
      | (?P<quoted>"(?:[^"\\]|\\.)*")
      | (?P<word>[^\s()"]+)
    )
    """,
    re.VERBOSE,
)


# ── AST ────────────────────────────────────────────────────────────────────


@dataclass(slots=True)
class Predicate:
    field: str | None
    value: str
    wildcard: bool = False
    operator: str = "="


@dataclass(slots=True)
class Not:
    child: Node


@dataclass(slots=True)
class And:
    children: list[Node] = field(default_factory=list)


@dataclass(slots=True)
class Or:
    children: list[Node] = field(default_factory=list)


Node = Predicate | Not | And | Or


# ── parsing ────────────────────────────────────────────────────────────────


def parse(text: str) -> Node:
    if text is None or not text.strip():
        raise QueryError("empty query")
    if len(text) > MAX_QUERY_CHARS:
        raise QueryError(f"query is {len(text)} characters; the cap is {MAX_QUERY_CHARS}")
    if any(ord(ch) < 32 and ch not in "\t\n\r" for ch in text):
        raise QueryError("query contains control characters")

    tokens = _tokenize(text)
    if not tokens:
        raise QueryError("query has no terms")
    parser = _Parser(tokens)
    node = parser.parse_or(depth=0)
    if parser.position != len(tokens):
        raise QueryError(f"unexpected token at position {parser.position}")
    return node


def _tokenize(text: str) -> list[tuple[str, str]]:
    tokens: list[tuple[str, str]] = []
    position = 0
    while position < len(text):
        match = _TOKEN.match(text, position)
        if not match:
            # A lone `"` that never closes a phrase is DATA, not a syntax error: an
            # operator pasting a value out of a dump must not get a tokenizer crash.
            tokens.append(("word", text[position]))
            position += 1
            continue
        position = match.end()
        for name in ("lparen", "rparen", "quoted", "word"):
            value = match.group(name)
            if value is not None:
                if name == "quoted":
                    value = _unescape(value[1:-1])
                tokens.append((name, value))
                break
    return _merge_field_phrases(tokens)


def _merge_field_phrases(tokens: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """`email: "a b@example.com"` and `email:"a b@example.com"` mean the same thing.

    The tokenizer cannot see the field prefix when the value arrives as a quoted phrase
    (a word may not contain a quote), so the two tokens are fused here. Without this,
    any quoted value after a field is read as "field needs a value".
    """
    merged: list[tuple[str, str]] = []
    index = 0
    while index < len(tokens):
        kind, value = tokens[index]
        if (
            kind == "word"
            and value.endswith(":")
            and index + 1 < len(tokens)
            and tokens[index + 1][0] == "quoted"
        ):
            merged.append(("word", value + tokens[index + 1][1]))
            index += 2
            continue
        merged.append(tokens[index])
        index += 1
    return merged


def _unescape(value: str) -> str:
    return value.replace('\\"', '"').replace("\\\\", "\\")


class _Parser:
    def __init__(self, tokens: list[tuple[str, str]]) -> None:
        self.tokens = tokens
        self.position = 0
        self.terms = 0

    def _peek(self) -> tuple[str, str] | None:
        return self.tokens[self.position] if self.position < len(self.tokens) else None

    def _take(self) -> tuple[str, str]:
        token = self.tokens[self.position]
        self.position += 1
        return token

    def parse_or(self, depth: int) -> Node:
        if depth > MAX_DEPTH:
            raise QueryError(f"query nests deeper than {MAX_DEPTH} levels")
        children = [self.parse_and(depth + 1)]
        while self._peek() and self._peek()[0] == "word" and self._peek()[1].upper() == "OR":
            self._take()
            children.append(self.parse_and(depth + 1))
        return children[0] if len(children) == 1 else Or(children)

    def parse_and(self, depth: int) -> Node:
        children = [self.parse_not(depth + 1)]
        while True:
            token = self._peek()
            if token is None:
                break
            if token[0] == "word" and token[1].upper() == "AND":
                self._take()
                children.append(self.parse_not(depth + 1))
                continue
            if token[0] in {"word", "quoted", "lparen"} and not (
                token[0] == "word" and token[1].upper() in {"AND", "OR"}
            ):
                # Implicit AND: `email:a domain:b`. A keyword is NOT an operand — without
                # this exclusion every OR query dies with "operator OR where a term was
                # expected", because the implicit-AND branch claimed the OR first.
                children.append(self.parse_not(depth + 1))
                continue
            break
        return children[0] if len(children) == 1 else And(children)

    def parse_not(self, depth: int) -> Node:
        token = self._peek()
        if token and token[0] == "word" and token[1].upper() == "NOT":
            self._take()
            return Not(self.parse_not(depth + 1))
        return self.parse_primary(depth + 1)

    def parse_primary(self, depth: int) -> Node:
        if depth > MAX_DEPTH:
            raise QueryError(f"query nests deeper than {MAX_DEPTH} levels")
        token = self._peek()
        if token is None:
            raise QueryError("query ends where a term was expected")
        kind, value = token
        if kind == "lparen":
            self._take()
            node = self.parse_or(depth + 1)
            if not self._peek() or self._peek()[0] != "rparen":
                raise QueryError("unbalanced parenthesis")
            self._take()
            return node
        if kind == "word" and value.upper() in {"AND", "OR"}:
            raise QueryError(f"operator {value.upper()} where a term was expected")
        self._take()
        self.terms += 1
        if self.terms > MAX_TERMS:
            raise QueryError(f"query has more than {MAX_TERMS} terms")
        if kind == "quoted":
            return Predicate(None, value)
        return self._word_predicate(value)

    def _word_predicate(self, word: str) -> Predicate:
        if ":" in word:
            prefix, _, rest = word.partition(":")
            lowered = prefix.lower()
            if lowered in _REFUSED_FIELDS:
                raise QueryError(
                    f"'{lowered}:' is not searchable — the corpus stores no plaintext "
                    "secret. Use `navig leaks check --password-stdin`."
                )
            if lowered in FIELDS and rest:
                return _field_predicate(lowered, rest)
            if lowered in FIELDS and not rest:
                raise QueryError(f"field {prefix} needs a value")
        return Predicate(None, word)


# Fields that are deliberately NOT searchable. Accepting `password:x` as a bare term
# would tell an operator that passwords are queryable, which they are not: the corpus
# stores a keyed digest and comparing it is a separate, audited command.
_REFUSED_FIELDS = frozenset({"password", "pass", "pwd", "passwd", "secret", "hash"})


def _field_predicate(name: str, raw: str) -> Predicate:
    if name in _REFUSED_FIELDS:
        raise QueryError(
            f"'{name}:' is not searchable — the corpus stores no plaintext secret. "
            "Use `navig leaks check --password-stdin` (defensive statistics only)."
        )
    if raw.startswith("*"):
        raise QueryError("a leading wildcard is refused: it forces a full scan")
    wildcard = raw.endswith("*")
    value = raw[:-1] if wildcard else raw
    operator = "="
    if name in {"first_seen", "last_seen"}:
        for candidate in (">=", "<=", ">", "<", "="):
            if raw.startswith(candidate):
                operator = candidate
                value = raw[len(candidate):]
                break
        if not value:
            raise QueryError(f"field {name} needs a date after the comparison")
        wildcard = False
    if name in {"type"}:
        name = "leak_type"
    return Predicate(name, value, wildcard=wildcard, operator=operator)


# ── compilation ────────────────────────────────────────────────────────────

_SAFE_TAG = re.compile(r"^[A-Za-z0-9:_.\-]{1,64}$")


@dataclass(slots=True)
class CompiledQuery:
    where_sql: str
    params: list[Any]
    terms: int
    explain: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"sql": self.where_sql, "params": [str(p) for p in self.params],
                "terms": self.terms, "explain": self.explain}


class Compiler:
    def __init__(self, search_key: bytes, field_restriction: str | None = None,
                 token_resolver=None) -> None:
        self.search_key = search_key
        self.field_restriction = field_restriction
        # Resolves `source:` tokens to a bounded set of source ids in ONE query. Without
        # it the token subquery is re-evaluated for every candidate record, which is how
        # the "optimised" version first came out SLOWER than the LIKE it replaced.
        self.token_resolver = token_resolver
        self.params: list[Any] = []
        self.explain: list[str] = []

    def compile(self, node: Node) -> CompiledQuery:
        sql = self._visit(node)
        return CompiledQuery(sql, self.params, self._terms(node), self.explain)

    def _terms(self, node: Node) -> int:
        if isinstance(node, Predicate):
            return 1
        if isinstance(node, Not):
            return self._terms(node.child)
        return sum(self._terms(child) for child in node.children)

    def _visit(self, node: Node) -> str:
        if isinstance(node, Or):
            return "(" + " OR ".join(self._visit(child) for child in node.children) + ")"
        if isinstance(node, And):
            return "(" + " AND ".join(self._visit(child) for child in node.children) + ")"
        if isinstance(node, Not):
            return f"(NOT {self._visit(node.child)})"
        return self._predicate(node)

    def _predicate(self, node: Predicate) -> str:
        field_name = node.field or self.field_restriction
        value = node.value
        if field_name in {None, "any"}:
            return self._any(value)
        if field_name == "email":
            return self._identity("email", value, node.wildcard)
        if field_name == "username":
            return self._identity("username", value, node.wildcard)
        if field_name == "kind":
            self.params.append(value)
            self.explain.append(f"identity kind = {value}")
            return "(r.identity_kind = ?)"
        if field_name == "domain":
            domain = normalize.normalize_domain(value)
            if not domain:
                raise QueryError(f"'{value}' is not a domain")
            # "everything for this domain" includes its subdomains: a leak of
            # shop.example.com is a leak of example.com's perimeter, and an operator
            # asking about example.com expects to see it.
            self.params.extend([domain[0], f"%.{_like_escape(domain[0])}"])
            self.explain.append(f"domain = {domain[0]} or a subdomain of it")
            return ("(EXISTS (SELECT 1 FROM domains d WHERE d.id = r.domain_id"
                    " AND (d.domain = ? OR d.domain LIKE ? ESCAPE '\\')))")
        if field_name == "leak_type":
            self.params.append(value)
            self.explain.append(f"source leak_type = {value}")
            return self._source_exists("s.source_type = ?")
        if field_name == "country":
            self.params.append(value.upper())
            self.explain.append(f"source country_hint = {value.upper()}")
            return self._source_exists("s.country_hint = ?")
        if field_name == "vendor":
            self.params.append(f"%{_like_escape(value)}%")
            self.explain.append("source vendor LIKE ?")
            return self._source_exists("s.vendor LIKE ? ESCAPE '\\'")
        if field_name == "source":
            tokens = _source_tokens(value)
            if tokens and self.token_resolver is not None:
                ids = self.token_resolver(tokens)
                if ids:
                    placeholders = ",".join("?" for _ in ids)
                    self.params.extend(ids)
                    self.explain.append(
                        f"source ids {ids[:8]}{'…' if len(ids) > 8 else ''} from the token index"
                    )
                    return self._source_exists(f"o.source_id IN ({placeholders})")
            if tokens:
                # Token intersection: one indexed lookup per token instead of a LIKE over
                # every occurrence. Measured 1.31 s at 1M rows before, sub-millisecond after.
                placeholders = ",".join("?" for _ in tokens)
                self.params.extend(tokens)
                self.explain.append(f"source tokens {tokens} (indexed intersection)")
                return self._source_exists(
                    "o.source_id IN (SELECT ts.source_id FROM source_tokens ts"
                    f" WHERE ts.token IN ({placeholders})"
                    " GROUP BY ts.source_id HAVING COUNT(DISTINCT ts.token) = "
                    f"{len(tokens)})"
                )
            pattern = f"%{_like_escape(value)}%"
            self.params.extend([pattern, pattern])
            self.explain.append("source location/provenance LIKE ? (no usable token)")
            return self._source_exists(
                "(s.original_location LIKE ? ESCAPE '\\' OR s.provenance LIKE ? ESCAPE '\\')"
            )
        if field_name == "tag":
            if not _SAFE_TAG.match(value):
                raise QueryError(f"'{value}' is not a valid tag")
            self.params.append(value)
            self.explain.append(f"source tag = {value}")
            return self._source_exists("s.id IN (SELECT source_id FROM tags WHERE tag = ?)")
        if field_name == "has":
            self.params.append(value.lower())
            self.explain.append(f"record has data class {value.lower()}")
            if value.lower() in {"email", "username", "password", "password_hash"}:
                column = {
                    "email": "r.identity_kind = 'email'",
                    "username": "r.identity_kind = 'username'",
                    "password": "r.password_digest IS NOT NULL",
                    "password_hash": "r.password_class IS NOT NULL AND r.password_class != 'plaintext'",
                }[value.lower()]
                return f"({column})"
            return ("(EXISTS (SELECT 1 FROM attributes a WHERE a.record_id = r.id"
                    " AND a.key = ?))")
        if field_name in {"first_seen", "last_seen"}:
            column = "r.first_seen" if field_name == "first_seen" else "r.last_seen"
            self.params.append(value)
            self.explain.append(f"{column} {node.operator} ?")
            return f"({column} {node.operator} ?)"
        raise QueryError(f"unknown field '{field_name}'")

    def _any(self, value: str) -> str:
        """A bare term: try it as an identity, then as source metadata."""
        split = normalize.split_identity(value)
        clauses: list[str] = []
        params: list[Any] = []
        if split:
            kind, normalized_value = split
            for probe_kind, probe_value in ((kind, normalized_value), ("username", normalized_value)):
                key, _ = crypto.identity_keys(self.search_key, probe_kind, probe_value)
                clauses.append("r.identity_key = ?")
                params.append(key)
        fts = _fts_phrase(value)
        clauses.append(
            "EXISTS (SELECT 1 FROM occurrences o2 JOIN sources_fts f ON f.rowid = o2.source_id"
            " WHERE o2.record_id = r.id AND sources_fts MATCH ?)"
        )
        params.append(fts)
        self.params.extend(params)
        self.explain.append(f"bare term '{value}': identity keys + metadata FTS")
        return "(" + " OR ".join(clauses) + ")"

    def _identity(self, kind: str, value: str, wildcard: bool) -> str:
        if wildcard:
            if kind == "email":
                normalized = normalize.normalize_email(value)
                prefix = (normalized or value).lower()
            else:
                prefix = (normalize.normalize_username(value) or value).lower()
            if prefix.startswith("%"):
                raise QueryError("a leading wildcard is refused: it forces a full scan")
            self.params.append(prefix.replace("%", "\\%").replace("_", "\\_") + "%")
            self.explain.append(f"{kind} prefix scan LIKE ?")
            return (f"(r.identity_kind = '{kind}' AND r.normalized_value LIKE ? ESCAPE '\\')")
        if kind == "email":
            normalized = normalize.normalize_email(value)
            if not normalized:
                raise QueryError(f"'{value}' is not an email address")
        else:
            normalized = normalize.normalize_username(value)
            if not normalized:
                raise QueryError(f"'{value}' is not a username")
        key, digest = crypto.identity_keys(self.search_key, kind, normalized)
        self.params.extend([key, digest])
        self.explain.append(f"{kind} = {normalized} (keyed HMAC, confirmed on the full digest)")
        if kind == "username":
            # A CSV row can carry BOTH an address and a separate login. The address wins
            # the record identity; the login is kept as `field:username`. Searching the
            # handle must still find it, or half a vendor's usernames are unreachable
            # because of a column-order accident.
            self.params.append(normalized)
            self.explain.append("or a recorded login attribute equals the handle")
            return ("((r.identity_key = ? AND r.identity_digest = ?)"
                    " OR EXISTS (SELECT 1 FROM attributes a WHERE a.record_id = r.id"
                    " AND a.key = 'field:username' AND a.value = ?))")
        return "(r.identity_key = ? AND r.identity_digest = ?)"

    def _source_exists(self, predicate: str) -> str:
        return ("(EXISTS (SELECT 1 FROM occurrences o JOIN sources s ON s.id = o.source_id"
                f" WHERE o.record_id = r.id AND {predicate}))")


_TOKEN_SPLIT = re.compile(r"[^0-9a-zа-яё]+", re.IGNORECASE)
_MAX_SOURCE_TOKENS = 6


def _source_tokens(value: str) -> list[str]:
    """The same splitter the writer uses, so `source:bundle` and `bundle.zip` agree."""
    tokens: list[str] = []
    for token in _TOKEN_SPLIT.split(value.lower()):
        if len(token) >= 2 and token not in tokens:
            tokens.append(token)
        if len(tokens) >= _MAX_SOURCE_TOKENS:
            break
    return tokens


def _like_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _fts_phrase(value: str) -> str:
    """Escape for FTS5: a double-quoted phrase with internal quotes doubled."""
    return '"' + value.replace('"', '""') + '"'


def compile_query(search_key: bytes, text: str, *, field: str | None = None,
                  token_resolver=None) -> CompiledQuery:
    node = parse(text)
    return Compiler(search_key, field, token_resolver=token_resolver).compile(node)


def compiled_select(where_sql: str, *, limit: int, offset: int) -> str:
    """The one SELECT shape every search uses. Kept here so the projection cannot drift."""
    return f"""
        SELECT r.id, r.identity_kind, r.normalized_value, r.first_seen, r.last_seen,
               r.source_count, r.password_len, r.password_class, r.record_classification,
               d.domain,
               (SELECT COUNT(*) FROM occurrences o WHERE o.record_id = r.id) AS occurrences,
               (SELECT GROUP_CONCAT(DISTINCT s.source_type)
                  FROM occurrences o JOIN sources s ON s.id = o.source_id
                 WHERE o.record_id = r.id) AS source_types
          FROM records r
          LEFT JOIN domains d ON d.id = r.domain_id
         WHERE {where_sql}
         ORDER BY r.last_seen DESC, r.id DESC
         LIMIT {int(limit)} OFFSET {int(offset)}
    """


def count_select(where_sql: str) -> str:
    return f"SELECT COUNT(*) FROM records r WHERE {where_sql}"


def iter_terms(node: Node) -> Iterable[Predicate]:
    if isinstance(node, Predicate):
        yield node
    elif isinstance(node, Not):
        yield from iter_terms(node.child)
    else:
        for child in node.children:
            yield from iter_terms(child)
