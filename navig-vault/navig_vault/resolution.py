"""Secret Resolution — the one place a reference in a config value becomes a secret.

Every surface that reads a reference out of a file or a flag goes through here:
``navig vault run --env-file``, ``vault inject``, ``vault resolve``, ``vault doctor``
and ``vault adopt``'s write verification. The grammar is :mod:`navig_vault.refs`;
this module adds *where* a value comes from and *why* it could not be read.

Where a value comes from (one lookup, in this order):

1. **This machine's vault** — the label as written. For the common
   ``vault://<provider>/<field>`` shape (field ∈ api_key/token/password/secret)
   whose label is absent, the ``<field>`` of the ``<provider>`` credential that
   ``navig vault set <provider>`` stores is read instead.
2. **The vault authority** this machine is enrolled with (``navig vault join``),
   under its grants, TTL cache and revocation rules — only for a label this
   machine does not hold. A local copy always wins, so a local copy can be
   older than the authority's; ``vault doctor`` reports that shadowing.

What a value may look like, in text that is resolved:

* the whole value is a reference: ``vault://openai/api_key#field?v=3``;
* references inside a longer value: ``postgres://app:${VAULT:schema/db_password}@db/app``
  (``${BLACKBOX:…}`` / ``${CRED:…}`` are accepted spellings of ``${VAULT:…}``).

Expansion is ONE pass: a resolved value is never scanned again, so a secret that
happens to contain ``${VAULT:…}`` or ``vault://`` stays literal and no reference
can cycle. Placeholders that are not vault tokens (``${HOME}``, ``${PORT}``) are
never touched here.

Failures are :class:`ResolutionError` with a stable ``code`` and a message that
names the reference, never a value. Nothing falls back to an empty string or to
the literal ``vault://`` text.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .refs import SCHEME, VaultRef, parse_ref, resolve_ref

__all__ = [
    "CODES",
    "Found",
    "ReferenceResolver",
    "Resolved",
    "ResolutionError",
    "find_references",
    "has_references",
    "lookup",
    "resolve_reference",
]

# Stable failure codes (machine output, exit-code mapping, doctor findings).
MALFORMED = "MALFORMED"
UNRESOLVED = "UNRESOLVED"
ACCESS_DENIED = "ACCESS_DENIED"
VAULT_LOCKED = "VAULT_LOCKED"
AUTHORITY_UNAVAILABLE = "AUTHORITY_UNAVAILABLE"
CACHE_EXPIRED = "CACHE_EXPIRED"
AUTHORITY_ERROR = "AUTHORITY_ERROR"
UNREADABLE = "UNREADABLE"
ERROR = "ERROR"
CODES = (MALFORMED, UNRESOLVED, ACCESS_DENIED, VAULT_LOCKED, AUTHORITY_UNAVAILABLE,
         CACHE_EXPIRED, AUTHORITY_ERROR, UNREADABLE, ERROR)

# A provider credential's own fields (mirrors the CLI's _CREDENTIAL_FIELDS).
_CREDENTIAL_FIELDS = frozenset({"api_key", "token", "password", "secret"})

# ${VAULT:body} and its legacy spellings. The body is parsed as `vault://<body>`.
_TOKEN = re.compile(r"\$\{(VAULT|BLACKBOX|CRED):([^}]*)\}")


class ResolutionError(Exception):
    """A reference that did not resolve. ``str()`` names the reference, never a value."""

    def __init__(self, code: str, ref: str, message: str) -> None:
        super().__init__(f"{ref}: {message}")
        self.code = code
        self.ref = ref
        self.message = message

    def as_dict(self) -> dict:
        return {"ref": self.ref, "code": self.code, "message": self.message}


@dataclass(frozen=True)
class Resolved:
    """A resolved reference. ``value`` is kept out of ``repr`` so it cannot reach a log."""

    ref: VaultRef
    source: str  # "local" | "authority" | "cache"
    version: int | None
    label: str
    value: str = field(repr=False)

    def meta(self) -> dict:
        return {"ref": self.ref.uri(), "label": self.label, "source": self.source, "version": self.version}


@dataclass(frozen=True)
class Found:
    """One reference located in a piece of text."""

    start: int
    end: int
    raw: str
    kind: str  # "exact" (the whole value) | "embedded" (a ${VAULT:…} token)
    ref: VaultRef | None = None
    error: str | None = None


# ── locating references ──────────────────────────────────────────────────────


def has_references(text: object) -> bool:
    """Cheap pre-check — no parsing, no vault access."""
    return isinstance(text, str) and ("vault://" in text or "${" in text) and bool(
        text.strip().startswith(SCHEME) or _TOKEN.search(text)
    )


def find_references(text: str, *, embedded: bool = True) -> list[Found]:
    """Every reference in *text*: the whole value, or ``${VAULT:…}`` tokens inside it.

    ``embedded=False`` (single-quoted dotenv values) only recognises a whole-value
    reference. A malformed reference is returned with ``error`` set, not dropped,
    so callers fail closed on it.
    """
    if not isinstance(text, str) or ("vault://" not in text and "${" not in text):
        return []
    stripped = text.strip()
    if stripped.startswith(SCHEME):
        start = text.index(stripped)
        try:
            return [Found(start, start + len(stripped), stripped, "exact", parse_ref(stripped))]
        except ValueError as exc:
            return [Found(start, start + len(stripped), stripped, "exact", error=str(exc))]
    if not embedded:
        return []
    out: list[Found] = []
    for m in _TOKEN.finditer(text):
        body = m.group(2).strip()
        try:
            ref = parse_ref(SCHEME + body) if body else None
            if ref is None:
                raise ValueError("empty reference")
            out.append(Found(m.start(), m.end(), m.group(0), "embedded", ref))
        except ValueError as exc:
            out.append(Found(m.start(), m.end(), m.group(0), "embedded", error=str(exc)))
    return out


# ── resolving one reference ──────────────────────────────────────────────────


def _federation(vault, factory):
    if factory is not None:
        return factory(vault)
    from .federation.client import FederationClient  # noqa: PLC0415

    return FederationClient(vault)


def _provider_field_fallback(vault, ref: VaultRef) -> VaultRef | None:
    """``vault://openai/api_key`` → the ``api_key`` field of the ``openai`` credential."""
    if ref.field is not None or ref.version is not None:
        return None
    provider, sep, fld = ref.label.partition("/")
    if not sep or "/" in fld or fld not in _CREDENTIAL_FIELDS:
        return None
    if vault._store.get(provider) is None:
        return None
    return VaultRef(label=provider, field=fld)


def lookup(vault, ref: VaultRef | str, *, federation=None) -> tuple[str, dict]:
    """``(value, {"source", "version", "label"})`` — raising the engine's own exceptions.

    ``KeyError`` absent · ``ValueError`` bad reference / no such field ·
    ``PermissionError`` no grant · ``VaultLocked`` · federation errors.
    ``federation`` is a ``FederationClient`` factory (tests inject one).
    """
    parsed = parse_ref(ref) if isinstance(ref, str) else ref
    item = vault._store.get(parsed.label)
    if item is not None:
        value = resolve_ref(vault, parsed)
        return value, {"source": "local", "label": parsed.label,
                       "version": parsed.version if parsed.version is not None else item.version}
    fallback = _provider_field_fallback(vault, parsed)
    if fallback is not None:
        item = vault._store.get(fallback.label)
        try:
            value = resolve_ref(vault, fallback)
        except ValueError:
            raise KeyError(parsed.label) from None
        return value, {"source": "local", "label": fallback.label, "version": item.version}
    fed = _federation(vault, federation)
    if fed.enrolled():
        value, meta = fed.resolve_detail(parsed.uri())
        return value, {"source": meta.get("source", "authority"), "label": parsed.label,
                       "version": meta.get("version")}
    raise KeyError(parsed.label)


def _classify(exc: BaseException, ref: str) -> ResolutionError:
    """Map an engine exception to a coded error. Messages carry labels, never values."""
    from .federation.client import (  # noqa: PLC0415
        AuthorityUnavailable,
        DeviceRevoked,
        FederationError,
    )

    name = type(exc).__name__
    if isinstance(exc, KeyError):
        return ResolutionError(UNRESOLVED, ref, "nothing is stored at this reference")
    if isinstance(exc, PermissionError):
        return ResolutionError(ACCESS_DENIED, ref, "this device has no grant for it on the vault authority")
    if isinstance(exc, DeviceRevoked):
        return ResolutionError(ACCESS_DENIED, ref, "the vault authority no longer accepts this device")
    if isinstance(exc, AuthorityUnavailable):
        if getattr(exc, "cache_expired", False):
            return ResolutionError(CACHE_EXPIRED, ref, "the vault authority is unreachable and the cached copy expired")
        return ResolutionError(AUTHORITY_UNAVAILABLE, ref, "the vault authority is unreachable and nothing is cached")
    if isinstance(exc, FederationError):
        return ResolutionError(AUTHORITY_ERROR, ref, str(exc))
    if name == "VaultLocked":
        return ResolutionError(VAULT_LOCKED, ref, "the vault is locked — unlock it first (navig vault status)")
    if name == "CryptoError":
        return ResolutionError(UNREADABLE, ref, "the item does not decrypt under this vault's key")
    if isinstance(exc, ValueError):
        # Reached only after the reference itself parsed: a missing #field.
        return ResolutionError(UNRESOLVED, ref, str(exc))
    return ResolutionError(ERROR, ref, f"could not be read ({name})")


def resolve_reference(vault, ref: VaultRef | str, *, federation=None) -> Resolved:
    """Resolve one reference or raise :class:`ResolutionError`."""
    text = ref if isinstance(ref, str) else ref.uri()
    try:
        parsed = parse_ref(ref) if isinstance(ref, str) else ref
    except ValueError as exc:
        raise ResolutionError(MALFORMED, text, str(exc)) from None
    try:
        value, meta = lookup(vault, parsed, federation=federation)
    except Exception as exc:  # noqa: BLE001 — every failure becomes a coded, value-free error
        raise _classify(exc, parsed.uri()) from None
    return Resolved(ref=parsed, source=meta["source"], version=meta.get("version"),
                    label=meta.get("label", parsed.label), value=value)


# ── one operation's worth of references ──────────────────────────────────────


class ReferenceResolver:
    """Resolves the references of ONE operation: each distinct reference is read once.

    Nothing is cached beyond this object's life — there is no process-wide
    plaintext cache. The vault is opened lazily, so text without references never
    pays for decryption. Every read is audited under *actor*.
    """

    def __init__(self, vault=None, *, actor: str = "vault.resolve", federation=None) -> None:
        self._vault = vault
        self._actor = actor
        self._federation = federation
        self._done: dict[str, Resolved] = {}
        self._failed: dict[str, ResolutionError] = {}

    @property
    def vault(self):
        if self._vault is None:
            from .core import get_vault  # noqa: PLC0415

            self._vault = get_vault()
        return self._vault

    def resolve(self, ref: VaultRef | str) -> Resolved:
        key = ref if isinstance(ref, str) else ref.uri()
        if key in self._done:
            return self._done[key]
        if key in self._failed:
            raise self._failed[key]
        from .core import acting_as  # noqa: PLC0415

        try:
            with acting_as(self._actor):
                got = resolve_reference(self.vault, ref, federation=self._federation)
        except ResolutionError as exc:
            self._failed[key] = exc
            raise
        except Exception as exc:  # noqa: BLE001 — opening the vault itself failed (locked, …)
            err = _classify(exc, key)
            self._failed[key] = err
            raise err from None
        self._done[key] = got
        return got

    def resolve_all(self, refs) -> list[ResolutionError]:
        """Resolve every reference; return ALL failures (empty = everything resolved)."""
        errors: list[ResolutionError] = []
        seen: set[str] = set()
        for ref in refs:
            key = ref if isinstance(ref, str) else ref.uri()
            if key in seen:
                continue
            seen.add(key)
            try:
                self.resolve(ref)
            except ResolutionError as exc:
                errors.append(exc)
        return errors

    def resolved(self) -> list[Resolved]:
        return list(self._done.values())

    def substitute(self, text: str, *, embedded: bool = True) -> str:
        """*text* with its references replaced — one pass, never re-scanned."""
        found = find_references(text, embedded=embedded)
        if not found:
            return text
        for f in found:
            if f.error:
                raise ResolutionError(MALFORMED, f.raw, f.error)
        if found[0].kind == "exact":
            return self.resolve(found[0].ref).value
        out, pos = [], 0
        for f in found:
            out.append(text[pos:f.start])
            out.append(self.resolve(f.ref).value)
            pos = f.end
        out.append(text[pos:])
        return "".join(out)
