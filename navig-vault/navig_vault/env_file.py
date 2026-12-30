"""Dotenv files for Secret Resolution — parse with positions, build a child environment.

The parser follows python-dotenv's grammar (the de-facto standard most tools
copy), with positions kept so ``vault adopt`` can rewrite one value and leave
every other byte of the file alone:

* ``KEY=value`` / ``export KEY=value``; blank lines and ``# comments``;
* unquoted values end at the line, a `` #`` (whitespace + hash) starts a comment;
* ``'single'`` — literal, only ``\\'`` and ``\\\\`` are escapes; may span lines;
* ``"double"`` — ``\\n \\t \\" \\\\ …`` escapes decoded; may span lines;
* LF, CRLF and CR line endings, a UTF-8 BOM, values containing ``=``.

One deliberate difference: ``${…}`` is NOT expanded inside single quotes (POSIX
shells and Docker Compose agree; python-dotenv expands everywhere).

Expansion of a value, ONE pass, never re-scanned:

* the whole value is ``vault://…`` → the secret;
* ``${VAULT:…}`` tokens → secrets;
* ``${NAME}`` / ``${NAME:-default}`` → an earlier definition in the selected
  files, or the inherited environment (which one wins follows ``override``,
  exactly like python-dotenv). ``default`` applies only when NAME is unset.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from .resolution import MALFORMED, ReferenceResolver, ResolutionError, find_references

__all__ = [
    "Binding",
    "EnvFile",
    "EnvFileError",
    "Issue",
    "build_environment",
    "parse_env_file",
    "parse_env_text",
]

_KEY_OK = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")
_DOUBLE_ESCAPES = {"\\": "\\", "'": "'", '"': '"', "a": "\a", "b": "\b", "f": "\f",
                   "n": "\n", "r": "\r", "t": "\t", "v": "\v"}
# ${VAULT:…} (resolved by the vault) or ${NAME} / ${NAME:-default} (environment).
_EXPAND = re.compile(
    r"\$\{(?:(?P<ns>VAULT|BLACKBOX|CRED):(?P<body>[^}]*)|(?P<name>[^}:]*)(?::-(?P<default>[^}]*))?)\}"
)


class EnvFileError(ValueError):
    """A file that could not be read or parsed safely (messages never carry values)."""


@dataclass(frozen=True)
class Issue:
    line: int
    severity: str  # "error" | "warning"
    message: str

    def as_dict(self) -> dict:
        return {"line": self.line, "severity": self.severity, "message": self.message}


@dataclass(frozen=True)
class Binding:
    """One ``KEY=value``. ``start``/``end`` delimit the raw value text (quotes included)."""

    key: str
    value: str = field(repr=False)
    quote: str  # "" | "'" | '"'
    line: int
    start: int
    end: int

    @property
    def interpolates(self) -> bool:
        return self.quote != "'"


@dataclass
class EnvFile:
    path: Path | None
    text: str
    bom: bool
    bindings: list[Binding]
    issues: list[Issue]

    @property
    def errors(self) -> list[Issue]:
        return [i for i in self.issues if i.severity == "error"]

    def effective(self) -> list[Binding]:
        """The bindings that count: the last definition of each key, in file order."""
        last: dict[str, Binding] = {}
        for b in self.bindings:
            last[b.key] = b
        return [b for b in self.bindings if last[b.key] is b]


# ── parsing ──────────────────────────────────────────────────────────────────


def _line_of(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _eol(text: str, pos: int) -> int:
    """Index of the line break at/after *pos* (or len)."""
    n = len(text)
    while pos < n and text[pos] not in "\r\n":
        pos += 1
    return pos


def _skip_break(text: str, pos: int) -> int:
    if text.startswith("\r\n", pos):
        return pos + 2
    if pos < len(text) and text[pos] in "\r\n":
        return pos + 1
    return pos


def _skip_blanks(text: str, pos: int) -> int:
    while pos < len(text) and text[pos] in " \t":
        pos += 1
    return pos


def _scan_quoted(text: str, pos: int, quote: str) -> int:
    """Index just past the closing *quote* starting at *pos* (the opening quote), or -1."""
    i, n = pos + 1, len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n and text[i + 1] in (quote, "\\"):
            i += 2
            continue
        if ch == quote:
            return i + 1
        i += 1
    return -1


def _decode(raw: str, quote: str) -> str:
    out, i, n = [], 0, len(raw)
    while i < n:
        ch = raw[i]
        if ch == "\\" and i + 1 < n:
            nxt = raw[i + 1]
            if quote == "'" and nxt in ("'", "\\"):
                out.append(nxt)
                i += 2
                continue
            if quote == '"' and nxt in _DOUBLE_ESCAPES:
                out.append(_DOUBLE_ESCAPES[nxt])
                i += 2
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _unquoted_end(text: str, start: int, eol: int) -> int:
    """End of an unquoted value: before a whitespace-led ``#`` comment, trailing blanks dropped."""
    i = start
    while i < eol:
        if text[i] == "#" and i > start and text[i - 1] in " \t":
            break
        i += 1
    while i > start and text[i - 1] in " \t":
        i -= 1
    return i


def parse_env_text(text: str, path: Path | None = None) -> EnvFile:
    """Parse dotenv *text*. Problems are returned as issues — the parser never guesses."""
    bom = text.startswith("\ufeff")
    if bom:
        text = text[1:]
    bindings: list[Binding] = []
    issues: list[Issue] = []
    seen: dict[str, int] = {}
    pos, n = 0, len(text)
    while pos < n:
        line_start = pos
        pos = _skip_blanks(text, pos)
        eol = _eol(text, pos)
        if pos >= eol or text[pos] == "#":
            pos = _skip_break(text, eol)
            continue
        line = _line_of(text, line_start)
        if text.startswith("export", pos) and pos + 6 < eol and text[pos + 6] in " \t":
            pos = _skip_blanks(text, pos + 6)
        key_start = pos
        while pos < eol and text[pos] not in "= \t":
            pos += 1
        key = text[key_start:pos]
        pos = _skip_blanks(text, pos)
        if pos >= eol or text[pos] != "=":
            if not key.startswith("#"):
                issues.append(Issue(line, "warning", f"{key or 'line'} has no '=' — ignored"))
            pos = _skip_break(text, eol)
            continue
        if not _KEY_OK.match(key):
            issues.append(Issue(line, "error", f"invalid variable name {key!r}"))
            pos = _skip_break(text, eol)
            continue
        pos = _skip_blanks(text, pos + 1)
        quote = text[pos] if pos < n and text[pos] in "'\"" else ""
        if quote:
            close = _scan_quoted(text, pos, quote)
            if close < 0:
                issues.append(Issue(line, "error", f"{key}: unterminated {quote} quote"))
                break  # the rest of the file is inside the quote: nothing after it is trustworthy
            v_start, v_end = pos, close
            value = _decode(text[pos + 1 : close - 1], quote)
            rest = _skip_blanks(text, close)
            after = _eol(text, rest)
            if rest < after and text[rest] != "#":
                issues.append(Issue(_line_of(text, close), "error",
                                    f"{key}: unexpected text after the closing quote"))
                pos = _skip_break(text, after)
                continue
            pos = _skip_break(text, after)
        else:
            v_start, v_end = pos, _unquoted_end(text, pos, eol)
            value = text[v_start:v_end]
            pos = _skip_break(text, eol)
        if key in seen:
            issues.append(Issue(line, "warning", f"{key} is defined again (line {seen[key]}); the last one wins"))
        seen[key] = line
        bindings.append(Binding(key, value, quote, line, v_start, v_end))
    return EnvFile(path=path, text=text, bom=bom, bindings=bindings, issues=issues)


def parse_env_file(path: str | Path) -> EnvFile:
    """Read and parse one dotenv file. ``EnvFileError`` when it cannot be read as UTF-8."""
    p = Path(path)
    try:
        raw = p.read_bytes()
    except FileNotFoundError:
        raise EnvFileError(f"{p}: no such file") from None
    except OSError as exc:
        raise EnvFileError(f"{p}: cannot be read ({type(exc).__name__})") from None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise EnvFileError(f"{p}: not UTF-8 text (byte {exc.start})") from None
    return parse_env_text(text, p)


# ── references in a file ─────────────────────────────────────────────────────


def binding_refs(b: Binding):
    """The references a binding's value holds (``Found`` objects, malformed ones included)."""
    return find_references(b.value, embedded=b.interpolates)


def file_refs(env: EnvFile) -> list:
    out = []
    for b in env.effective():
        out.extend(binding_refs(b))
    return out


# ── building the child environment ───────────────────────────────────────────


class _EnvMap:
    """A dict that matches keys case-insensitively on Windows (as the OS does)."""

    def __init__(self, base: dict[str, str]) -> None:
        self.data = dict(base)
        self._fold = os.name == "nt"
        self._index = {k.upper(): k for k in self.data} if self._fold else None

    def _real(self, key: str) -> str | None:
        if self._fold:
            return self._index.get(key.upper())
        return key if key in self.data else None

    def get(self, key: str) -> str | None:
        real = self._real(key)
        return None if real is None else self.data[real]

    def __contains__(self, key: str) -> bool:
        return self._real(key) is not None

    def set(self, key: str, value: str) -> None:
        real = self._real(key)
        if real is not None and real != key:
            del self.data[real]
        self.data[key] = value
        if self._fold:
            self._index[key.upper()] = key


@dataclass
class EnvResult:
    env: dict[str, str] = field(repr=False)
    bound: list[dict]  # [{key, source: "vault"|"file"|"inherited", refs: [...], file}]
    warnings: list[str]


def _expand(b: Binding, resolver: ReferenceResolver, lookup) -> str:
    found = binding_refs(b)
    if found and found[0].kind == "exact":
        return resolver.resolve(found[0].ref).value
    if not b.interpolates or "${" not in b.value:
        return b.value

    def sub(m: re.Match) -> str:
        if m.group("ns"):
            from .refs import SCHEME, parse_ref  # noqa: PLC0415

            try:
                ref = parse_ref(SCHEME + m.group("body").strip())
            except ValueError as exc:
                raise ResolutionError(MALFORMED, m.group(0), str(exc)) from None
            return resolver.resolve(ref).value
        got = lookup(m.group("name"))
        if got is None:
            return m.group("default") or ""
        return got

    return _EXPAND.sub(sub, b.value)


def build_environment(
    files: list[EnvFile],
    base_env: dict[str, str],
    resolver: ReferenceResolver,
    *,
    override: bool = True,
) -> EnvResult:
    """The child environment: *base_env* + the files' bindings, references resolved.

    Precedence (documented in the HANDBOOK): a value holding a vault reference
    always replaces an inherited one; an ordinary value replaces it unless
    ``override=False``. Later files win over earlier ones. Raises
    :class:`ResolutionError` for the first failure AFTER every reference was
    attempted — callers that want all failures call ``resolver.resolve_all``
    first (``vault run`` does).
    """
    defined: dict[str, str] = {}
    out = _EnvMap(base_env)
    base = _EnvMap(base_env)
    bound: list[dict] = []
    warnings: list[str] = []

    def lookup(name: str) -> str | None:
        if override:
            if name in defined:
                return defined[name]
            return base.get(name)
        got = base.get(name)
        return got if got is not None else defined.get(name)

    for env in files:
        for b in env.effective():
            refs = [f.raw for f in binding_refs(b)]
            value = _expand(b, resolver, lookup)
            defined[b.key] = value
            inherited = base.get(b.key)
            label = str(env.path) if env.path else "<text>"
            if refs:
                if inherited is not None and inherited != value:
                    warnings.append(
                        f"{b.key}: the inherited environment value was replaced by {', '.join(refs)}"
                    )
                out.set(b.key, value)
                bound.append({"key": b.key, "source": "vault", "refs": refs, "file": label})
            elif override or inherited is None:
                out.set(b.key, value)
                bound.append({"key": b.key, "source": "file", "refs": [], "file": label})
            else:
                bound.append({"key": b.key, "source": "inherited", "refs": [], "file": label})
    return EnvResult(env=out.data, bound=bound, warnings=warnings)
