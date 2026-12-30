"""``vault inject`` — a structured config template in, the same config with secrets out.

Supported templates: JSON, YAML (one document, ``safe_load``), TOML, INI and
dotenv. Only string VALUES are substituted — never keys — with exactly the
references :mod:`navig_vault.resolution` understands (a whole value
``vault://…``, or ``${VAULT:…}`` tokens inside one). There is no template
language and nothing is evaluated: a template is data.

Every output is VERIFIED before it is handed back: it is parsed again and must
equal the substituted data. A construct this module cannot reproduce exactly
(several YAML documents, custom tags, a value TOML cannot round-trip, an INI
value with surrounding whitespace) is rejected instead of written half-correct.

What is lost on the way through: comments and layout (the output is a fresh
serialization of the data — the template itself is never rewritten).
"""

from __future__ import annotations

import configparser
import io
import json
import math
import re
from collections.abc import Callable, Iterator
from datetime import date, datetime, time
from pathlib import Path

__all__ = [
    "FORMATS",
    "InjectError",
    "detect_format",
    "dump",
    "iter_strings",
    "load",
    "load_file",
    "references_in",
    "render",
    "substitute",
]

FORMATS = ("json", "yaml", "toml", "ini", "env")
_SUFFIX = {".json": "json", ".yaml": "yaml", ".yml": "yaml", ".toml": "toml", ".ini": "ini",
           ".cfg": "ini", ".env": "env"}


class InjectError(ValueError):
    """A template that cannot be loaded, substituted or reproduced exactly (no values inside)."""


def detect_format(path: Path, explicit: str | None = None) -> str:
    if explicit:
        fmt = explicit.lower()
        if fmt not in FORMATS:
            raise InjectError(f"unknown format {explicit!r} (one of: {', '.join(FORMATS)})")
        return fmt
    from .scan import is_env_file  # noqa: PLC0415

    if is_env_file(path.name):
        return "env"
    fmt = _SUFFIX.get(path.suffix.lower())
    if fmt is None:
        raise InjectError(f"{path.name}: unknown config format — pass --format ({', '.join(FORMATS)})")
    return fmt


# ── loading ──────────────────────────────────────────────────────────────────


def _load_yaml(text: str):
    try:
        import yaml  # noqa: PLC0415
    except ImportError:
        raise InjectError("YAML needs PyYAML (pip install pyyaml)") from None
    try:
        docs = list(yaml.safe_load_all(text))
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" at line {mark.line + 1}" if mark is not None else ""
        raise InjectError(f"not valid YAML{where} (custom tags are not supported)") from None
    if len(docs) != 1:
        raise InjectError(f"a YAML template must hold exactly one document, found {len(docs)}")
    return docs[0]


def _load_toml(text: str):
    try:
        import tomllib  # noqa: PLC0415
    except ImportError:  # Python < 3.11
        try:
            import tomli as tomllib  # type: ignore[no-redef]  # noqa: PLC0415
        except ImportError:
            raise InjectError("TOML needs Python 3.11+ or tomli") from None
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise InjectError(f"not valid TOML ({exc})") from None


def _ini_parser() -> configparser.RawConfigParser:
    parser = configparser.RawConfigParser(strict=True, empty_lines_in_values=False)
    parser.optionxform = str  # type: ignore[assignment,method-assign]  # keep key case
    return parser


def _load_ini(text: str) -> dict:
    parser = _ini_parser()
    try:
        parser.read_string(text)
    except configparser.Error as exc:
        raise InjectError(f"not valid INI ({type(exc).__name__})") from None
    # Sections WITHOUT the DEFAULT keys folded in (items() would fold them), so the
    # round trip writes each key exactly where the template had it.
    data: dict = {}
    defaults = dict(parser.defaults())
    if defaults:
        data[parser.default_section] = defaults
    for section in parser.sections():
        data[section] = dict(parser._sections[section])  # noqa: SLF001 — the un-merged view
    return data


def _load_env(text: str) -> dict:
    from .env_file import parse_env_text  # noqa: PLC0415

    env = parse_env_text(text)
    if env.errors:
        raise InjectError("; ".join(f"line {i.line}: {i.message}" for i in env.errors))
    out = {}
    for b in env.effective():
        if b.interpolates and re.search(r"\$\{(?!(?:VAULT|BLACKBOX|CRED):)", b.value):
            raise InjectError(f"{b.key}: ${{NAME}} interpolation is not supported in an inject "
                              "template — use `navig vault run --env-file` for that")
        out[b.key] = b.value
    return out


def _load_json(text: str):
    def no_dupes(pairs):
        keys = [k for k, _ in pairs]
        if len(keys) != len(set(keys)):
            raise InjectError("a JSON object repeats a key")
        return dict(pairs)

    try:
        return json.loads(text, object_pairs_hook=no_dupes)
    except json.JSONDecodeError as exc:
        raise InjectError(f"not valid JSON (line {exc.lineno})") from None


_LOADERS: dict[str, Callable[[str], object]] = {
    "json": _load_json,
    "yaml": _load_yaml,
    "toml": _load_toml,
    "ini": _load_ini,
    "env": _load_env,
}


def load(text: str, fmt: str):
    if text.startswith("﻿"):
        text = text[1:]
    return _LOADERS[fmt](text)


def load_file(path: Path, fmt: str | None = None):
    """``(data, fmt)`` for *path*. ``InjectError`` when unreadable or unsupported."""
    fmt = detect_format(path, fmt)
    try:
        text = path.read_bytes().decode("utf-8")
    except OSError as exc:
        raise InjectError(f"{path.name}: cannot be read ({type(exc).__name__})") from None
    except UnicodeDecodeError:
        raise InjectError(f"{path.name}: not UTF-8 text") from None
    return load(text, fmt), fmt


# ── walking and substituting ────────────────────────────────────────────────


def iter_strings(data, path: tuple = ()) -> Iterator[tuple[tuple, str]]:
    """Every string VALUE in *data* with its key path (keys themselves are never yielded)."""
    if isinstance(data, str):
        yield path, data
    elif isinstance(data, dict):
        for k, v in data.items():
            yield from iter_strings(v, (*path, k))
    elif isinstance(data, list):
        for i, v in enumerate(data):
            yield from iter_strings(v, (*path, i))


def _map_strings(data, fn):
    if isinstance(data, str):
        return fn(data)
    if isinstance(data, dict):
        return {k: _map_strings(v, fn) for k, v in data.items()}
    if isinstance(data, list):
        return [_map_strings(v, fn) for v in data]
    return data


def substitute(data, resolver):
    """*data* with every reference resolved through *resolver* (a ``ReferenceResolver``)."""
    return _map_strings(data, resolver.substitute)


# ── dumping ──────────────────────────────────────────────────────────────────

_BARE_KEY = re.compile(r"^[A-Za-z0-9_-]+$")
_TOML_ESC = {'"': '\\"', "\\": "\\\\", "\b": "\\b", "\t": "\\t", "\n": "\\n", "\f": "\\f", "\r": "\\r"}


def _toml_str(s: str) -> str:
    out = []
    for ch in s:
        if ch in _TOML_ESC:
            out.append(_TOML_ESC[ch])
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def _toml_key(k) -> str:
    if not isinstance(k, str):
        raise InjectError("TOML keys must be strings")
    return k if _BARE_KEY.match(k) else _toml_str(k)


def _toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        if math.isnan(v):
            return "nan"
        if math.isinf(v):
            return "inf" if v > 0 else "-inf"
        return repr(v)
    if isinstance(v, str):
        return _toml_str(v)
    if isinstance(v, (datetime, date, time)):
        return v.isoformat()
    if isinstance(v, list):
        return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{" + ", ".join(f"{_toml_key(k)} = {_toml_value(x)}" for k, x in v.items()) + "}"
    raise InjectError(f"TOML cannot hold a {type(v).__name__}")


def _is_aot(v) -> bool:
    return isinstance(v, list) and bool(v) and all(isinstance(x, dict) for x in v)


def _dump_toml_table(table: dict, prefix: tuple, out: list[str]) -> None:
    for k, v in table.items():
        if not isinstance(v, dict) and not _is_aot(v):
            out.append(f"{_toml_key(k)} = {_toml_value(v)}")
    for k, v in table.items():
        name = (*prefix, _toml_key(k))
        if isinstance(v, dict):
            out.append("")
            out.append(f"[{'.'.join(name)}]")
            _dump_toml_table(v, name, out)
        elif _is_aot(v):
            for item in v:
                out.append("")
                out.append(f"[[{'.'.join(name)}]]")
                _dump_toml_table(item, name, out)


def _dump_toml(data) -> str:
    if not isinstance(data, dict):
        raise InjectError("a TOML document is a table")
    out: list[str] = []
    _dump_toml_table(data, (), out)
    return "\n".join(out).lstrip("\n") + "\n"


def _dump_ini(data) -> str:
    if not isinstance(data, dict) or not all(isinstance(v, dict) for v in data.values()):
        raise InjectError("an INI document is sections of key = value")
    parser = _ini_parser()
    for section, values in data.items():
        if section != parser.default_section:
            parser.add_section(section)
        for k, v in values.items():
            if not isinstance(v, str):
                raise InjectError("INI values are strings")
            if v != v.strip():
                raise InjectError(f"[{section}] {k}: INI cannot keep leading or trailing whitespace")
            parser.set(section, k, v)
    buf = io.StringIO()
    parser.write(buf)
    return buf.getvalue()


def _dump_env(data) -> str:
    from .env_file import _KEY_OK  # noqa: PLC0415

    lines = []
    for k, v in data.items():
        if not isinstance(k, str) or not _KEY_OK.match(k):
            raise InjectError(f"invalid variable name {k!r}")
        # Single quotes: literal for every common dotenv reader (no ${…} expansion);
        # only \\ and \' are escapes inside them.
        lines.append(f"{k}='" + str(v).replace("\\", "\\\\").replace("'", "\\'") + "'")
    return "\n".join(lines) + "\n"


def _dump_yaml(data) -> str:
    import yaml  # noqa: PLC0415

    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True, default_flow_style=False)


_DUMPERS: dict[str, Callable[[object], str]] = {
    "json": lambda d: json.dumps(d, indent=2, ensure_ascii=False) + "\n",
    "yaml": _dump_yaml,
    "toml": _dump_toml,
    "ini": _dump_ini,
    "env": _dump_env,
}


def _same(a, b) -> bool:
    if isinstance(a, float) and isinstance(b, float) and math.isnan(a) and math.isnan(b):
        return True
    if isinstance(a, dict) and isinstance(b, dict):
        return list(a) == list(b) and all(_same(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b))
    return type(a) is type(b) and a == b


def dump(data, fmt: str) -> str:
    """Serialize *data* as *fmt* and prove it parses back to *data* (``InjectError`` if not)."""
    try:
        text = _DUMPERS[fmt](data)
    except InjectError:
        raise
    except Exception as exc:  # noqa: BLE001 — a serializer refusing a value (never echoed)
        raise InjectError(f"cannot be written as {fmt.upper()} ({type(exc).__name__})") from None
    try:
        back = load(text, fmt)
    except InjectError:
        raise InjectError(f"the {fmt.upper()} output would not parse back — not written") from None
    if not _same(back, data):
        raise InjectError(f"the {fmt.upper()} output would not read back identically — not written")
    return text


def references_in(data) -> list:
    """Every reference in *data*'s string values (``Found`` objects, malformed ones included)."""
    from .resolution import find_references  # noqa: PLC0415

    return [f for _, value in iter_strings(data) for f in find_references(value)]


def render(path: Path, resolver, fmt: str | None = None) -> tuple[str, str, int]:
    """``(text, fmt, n_refs)``: *path* loaded, its references resolved, re-serialized and verified.

    Raises the first :class:`~navig_vault.resolution.ResolutionError`; a caller that
    wants to report EVERY failure runs ``resolver.resolve_all`` over
    :func:`references_in` first (``vault inject`` does).
    """
    from .resolution import MALFORMED, ResolutionError  # noqa: PLC0415

    data, fmt = load_file(path, fmt)
    found = references_in(data)
    for f in found:
        if f.error:
            raise ResolutionError(MALFORMED, f.raw, f.error)
    errors = resolver.resolve_all([f.ref for f in found])
    if errors:
        raise errors[0]
    return dump(substitute(data, resolver), fmt), fmt, len({f.ref.uri() for f in found})
