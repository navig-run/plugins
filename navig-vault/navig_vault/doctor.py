"""``vault doctor`` — what the references in a project's config files will actually do.

Read-only: files are parsed, every reference is resolved IN MEMORY under the
``vault.doctor`` audit actor, and the report holds keys, references, labels,
versions and codes — never a value. A reference is reported ``RESOLVED`` only
after it resolved through the path ``vault run`` / ``vault inject`` would use.

Findings (``code`` → severity):

* ``RESOLVED`` ok · every :data:`navig_vault.resolution.CODES` failure → error;
* ``PARSE_ERROR`` / ``UNREADABLE_FILE`` / ``UNSUPPORTED`` error · ``DUPLICATE_KEY`` warning;
* ``PLAINTEXT`` warning (confirmed/likely secret in a file) · ``POSSIBLE_SECRET`` info;
* ``DUPLICATE_PLAINTEXT`` warning — the same secret pasted in several places;
* ``ENV_SHADOW`` warning — this shell already exports a DIFFERENT value: ``vault run``
  replaces it, but a plain dotenv loader (which never overrides) keeps the stale one;
* ``LOCAL_SHADOW`` info — this machine is enrolled with an authority but holds its
  own copy, which wins; a rotation on the authority does not reach it. Info, not a
  warning: most local items are deliberately local, and asking the authority whether
  it holds the same label would be a network read (and a cache write) — not read-only;
* ``PINNED_OLD`` warning — ``?v=N`` older than the item's current version;
* ``NEEDS_LAUNCHER`` info — references in JSON/YAML/TOML/INI: only ``vault inject``
  (or a NAVIG-aware loader) resolves them; the program itself sees ``vault://…``;
* ``COMPOSE_ENV_FILE`` warning — a Compose ``env_file:`` pointing at a file with
  references: Compose hands the literal ``vault://…`` to the container;
* ``FILE_PERMISSIONS`` warning (POSIX) — a file holding plaintext secrets is readable
  by group/others. Not checked on Windows (ACLs; reported in ``checks``).
"""

from __future__ import annotations

import hashlib
import hmac
import os
import stat
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .detect import CONFIRMED, LIKELY, POSSIBLE, detect
from .env_file import EnvFileError, binding_refs, parse_env_file
from .resolution import ReferenceResolver, ResolutionError
from .scan import Scope, discover

__all__ = ["Finding", "Report", "inspect_references", "structured_plaintext"]

OK, INFO, WARNING, ERROR = "ok", "info", "warning", "error"
# Each place of a duplicated secret gets its own finding; naming every other place in
# every one of them grows as N² (57 copies made 57 findings of ~5 KB each).
_DUPLICATE_PLACES_SHOWN = 3
_COMPOSE_NAMES = {"docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"}


@dataclass
class Finding:
    file: str
    key: str
    code: str
    severity: str
    message: str
    line: int | None = None
    ref: str | None = None
    label: str | None = None
    source: str | None = None
    version: int | None = None
    next: str = ""

    def as_dict(self) -> dict:
        return {k: v for k, v in asdict(self).items() if v not in (None, "")}


@dataclass
class Report:
    root: str
    findings: list[Finding] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    checks: dict = field(default_factory=dict)

    def counts(self) -> dict:
        def n(*codes):
            return sum(f.code in codes for f in self.findings)

        from .resolution import CODES  # noqa: PLC0415

        return {
            "files": len(self.files),
            "resolved": n("RESOLVED"),
            "failed": n(*CODES),
            "plaintext": n("PLAINTEXT"),
            "shadowed": n("ENV_SHADOW", "LOCAL_SHADOW"),
            "errors": sum(f.severity == ERROR for f in self.findings),
            "warnings": sum(f.severity == WARNING for f in self.findings),
        }

    def exit_code(self, *, strict: bool = False) -> int:
        c = self.counts()
        return 1 if c["errors"] or (strict and c["warnings"]) else 0

    def as_dict(self) -> dict:
        return {"root": self.root, "files": self.files, "summary": self.counts(),
                "checks": self.checks, "findings": [f.as_dict() for f in self.findings]}


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()


def _dotted(path: tuple) -> str:
    return ".".join(str(p) for p in path)


def structured_plaintext(path: Path) -> list[dict]:
    """Secret-looking plaintext values in a JSON/YAML/TOML/INI file: ``[{key, level, reason}]``."""
    from .config_inject import InjectError, iter_strings, load_file  # noqa: PLC0415

    try:
        data, _ = load_file(path)
    except InjectError:
        return []
    hits = []
    for key_path, value in iter_strings(data):
        name = next((str(p) for p in reversed(key_path) if isinstance(p, str)), "")
        det = detect(name, value)
        if det.is_secret:
            hits.append({"key": _dotted(key_path), "level": det.level, "reason": det.reason})
    return hits


class _Inspector:
    def __init__(self, scope: Scope, resolver: ReferenceResolver, environ: dict[str, str]) -> None:
        self.scope = scope
        self.resolver = resolver
        self.environ = {k.upper(): v for k, v in environ.items()} if os.name == "nt" else dict(environ)
        self.report = Report(root=str(scope.root))
        self.plain: dict[bytes, list[tuple[str, str, int | None]]] = {}
        self.env_refs: dict[Path, bool] = {}
        self._enrolled: bool | None = None

    def add(self, **kw) -> None:
        self.report.findings.append(Finding(**kw))

    def enrolled(self) -> bool:
        if self._enrolled is None:
            fed = self.resolver._federation  # noqa: SLF001 — the resolver's own factory
            try:
                if fed is not None:
                    client = fed(self.resolver.vault)
                else:
                    from .federation.client import FederationClient  # noqa: PLC0415

                    client = FederationClient(self.resolver.vault)
                self._enrolled = bool(client.enrolled())
            except Exception:  # noqa: BLE001 — unknown enrolment is reported as not enrolled
                self._enrolled = False
        return self._enrolled

    # one reference
    def check_ref(self, rel: str, key: str, line: int | None, found, env_key: str | None) -> None:
        if found.error:
            self.add(file=rel, key=key, line=line, code="MALFORMED", severity=ERROR, ref=found.raw,
                     message=found.error, next="fix the reference (vault://<label>[#field][?v=N])")
            return
        uri = found.ref.uri()
        try:
            got = self.resolver.resolve(found.ref)
        except ResolutionError as exc:
            self.add(file=rel, key=key, line=line, code=exc.code, severity=ERROR, ref=uri,
                     message=exc.message, next=_next_for(exc.code, uri))
            return
        self.add(file=rel, key=key, line=line, code="RESOLVED", severity=OK, ref=uri, label=got.label,
                 source=got.source, version=got.version, message="resolves", next="—")
        if found.ref.version is not None and got.source == "local":
            current = self.resolver.vault.version_of(got.label)
            if current and found.ref.version < current:
                self.add(file=rel, key=key, line=line, code="PINNED_OLD", severity=WARNING, ref=uri,
                         label=got.label, version=found.ref.version,
                         message=f"pinned to version {found.ref.version}; the item is at version {current}",
                         next="drop ?v= to follow the current version")
        if got.source == "local" and self.enrolled():
            self.add(file=rel, key=key, line=line, code="LOCAL_SHADOW", severity=INFO, ref=uri,
                     label=got.label, source="local",
                     message="this machine's own copy wins over the vault authority's — a rotation "
                             "on the authority will not reach it",
                     next=f"navig vault delete {got.label}  (to read it from the authority)")
        if env_key is not None and found.kind == "exact":
            inherited = self.environ.get(env_key.upper() if os.name == "nt" else env_key)
            if inherited is not None and not hmac.compare_digest(_digest(inherited), _digest(got.value)):
                self.add(file=rel, key=key, line=line, code="ENV_SHADOW", severity=WARNING, ref=uri,
                         message="this shell exports a different value: `navig vault run` replaces it, "
                                 "but a plain dotenv loader keeps the stale one",
                         next=f"unset {env_key}  (or launch with navig vault run)")

    def plaintext(self, rel: str, key: str, line: int | None, value: str, *, name: str) -> None:
        det = detect(name, value)
        if det.level in (CONFIRMED, LIKELY):
            self.add(file=rel, key=key, line=line, code="PLAINTEXT", severity=WARNING,
                     message=f"plaintext secret ({det.reason})",
                     next=f"navig vault adopt {rel} --only {key}" if line is not None
                     else "move it into the vault by hand: navig vault set vault://<label> --stdin")
            self.plain.setdefault(_digest(value), []).append((rel, key, line))
        elif det.level == POSSIBLE:
            self.add(file=rel, key=key, line=line, code="POSSIBLE_SECRET", severity=INFO,
                     message=f"may be a secret ({det.reason})", next="—")

    # files
    def env_file(self, path: Path) -> None:
        rel = self.scope.rel(path)
        self.report.files.append(rel)
        try:
            env = parse_env_file(path)
        except EnvFileError as exc:
            self.add(file=rel, key="", code="UNREADABLE_FILE", severity=ERROR, message=str(exc).split(": ", 1)[-1])
            return
        for issue in env.issues:
            code = "PARSE_ERROR" if issue.severity == "error" else (
                "DUPLICATE_KEY" if "defined again" in issue.message else "PARSE_WARNING")
            self.add(file=rel, key="", line=issue.line, code=code,
                     severity=ERROR if issue.severity == "error" else WARNING, message=issue.message)
        has_refs = False
        plaintext_here = False
        for b in env.effective():
            found = binding_refs(b)
            if found:
                has_refs = True
                for f in found:
                    self.check_ref(rel, b.key, b.line, f, b.key)
            else:
                before = len(self.report.findings)
                self.plaintext(rel, b.key, b.line, b.value, name=b.key)
                plaintext_here |= any(f.code == "PLAINTEXT" for f in self.report.findings[before:])
        self.env_refs[path.resolve()] = has_refs
        if plaintext_here:
            self.permissions(path, rel)

    def permissions(self, path: Path, rel: str) -> None:
        if os.name == "nt":
            return
        try:
            mode = path.stat().st_mode
        except OSError:
            return
        if mode & (stat.S_IRWXG | stat.S_IRWXO):
            self.add(file=rel, key="", code="FILE_PERMISSIONS", severity=WARNING,
                     message=f"holds plaintext secrets and is readable beyond its owner ({stat.filemode(mode)})",
                     next=f"chmod 600 {rel}")

    def structured_file(self, path: Path) -> None:
        from .config_inject import InjectError, iter_strings, load_file  # noqa: PLC0415
        from .resolution import find_references  # noqa: PLC0415

        rel = self.scope.rel(path)
        try:
            data, _fmt = load_file(path)
        except InjectError as exc:
            if find_references_in_text(path):
                self.add(file=rel, key="", code="UNSUPPORTED", severity=ERROR,
                         message=f"holds references but cannot be read: {exc}")
            return
        self.report.files.append(rel)
        refs = 0
        for key_path, value in iter_strings(data):
            key = _dotted(key_path)
            found = find_references(value)
            if found:
                refs += len(found)
                for f in found:
                    self.check_ref(rel, key, None, f, None)
            else:
                name = next((str(p) for p in reversed(key_path) if isinstance(p, str)), "")
                self.plaintext(rel, key, None, value, name=name)
        if refs:
            self.add(file=rel, key="", code="NEEDS_LAUNCHER", severity=INFO,
                     message=f"{refs} reference(s) here are resolved only by `navig vault inject`",
                     next=f"navig vault inject --template {rel} -- <command> {{file}}")
        if path.name in _COMPOSE_NAMES and isinstance(data, dict):
            self.compose(path, rel, data)

    def compose(self, path: Path, rel: str, data: dict) -> None:
        services = data.get("services")
        if not isinstance(services, dict):
            return
        for name, svc in services.items():
            if not isinstance(svc, dict):
                continue
            entries = svc.get("env_file")
            entries = entries if isinstance(entries, list) else [entries] if entries else []
            for entry in entries:
                target = entry.get("path") if isinstance(entry, dict) else entry
                if not isinstance(target, str):
                    continue
                env_path = (path.parent / target).resolve()
                has = self.env_refs.get(env_path)
                if has is None and env_path.is_file():
                    try:
                        env = parse_env_file(env_path)
                        has = any(binding_refs(b) for b in env.effective())
                    except EnvFileError:
                        has = False
                if has:
                    self.add(file=rel, key=f"services.{name}.env_file", code="COMPOSE_ENV_FILE",
                             severity=WARNING,
                             message=f"{target} holds vault references; Compose passes them to the "
                                     "container literally",
                             next="list the keys under `environment: KEY: ${KEY}` and start with "
                                  f"navig vault run --env-file {target} -- docker compose up")

    def duplicates(self) -> None:
        for places in self.plain.values():
            if len(places) < 2:
                continue
            shown = [f"{r}:{k}" for r, k, _ in places[:_DUPLICATE_PLACES_SHOWN]]
            more = len(places) - len(shown)
            where = ", ".join(shown) + (f", and {more} more" if more else "")
            for rel, key, line in places:
                self.add(file=rel, key=key, line=line, code="DUPLICATE_PLAINTEXT", severity=WARNING,
                         message=f"the same secret appears in {len(places)} places ({where})",
                         next="adopt them together: one vault item, one reference each")


def find_references_in_text(path: Path) -> bool:
    try:
        text = path.read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return False
    return "vault://" in text or "${VAULT:" in text


def _next_for(code: str, uri: str) -> str:
    return {
        "UNRESOLVED": f"navig vault set {uri} --stdin",
        "MALFORMED": "fix the reference (vault://<label>[#field][?v=N])",
        "ACCESS_DENIED": "ask the authority for a grant: navig vault grant <device> <label>",
        "VAULT_LOCKED": "navig vault status",
        "AUTHORITY_UNAVAILABLE": "check the authority, or: navig vault status",
        "CACHE_EXPIRED": "reconnect to the authority (the cached copy is too old to use)",
    }.get(code, "navig vault status")


def inspect_references(
    root: Path,
    *,
    recursive: bool = False,
    excludes: tuple[str, ...] = (),
    resolver: ReferenceResolver | None = None,
    environ: dict[str, str] | None = None,
) -> Report:
    """A read-only report over *root* (a file or a directory). Raises ``ScopeError``."""
    scope = discover(root, recursive=recursive, excludes=excludes)
    insp = _Inspector(scope, resolver or ReferenceResolver(actor="vault.doctor"),
                      dict(os.environ) if environ is None else environ)
    for path in scope.env_files:
        insp.env_file(path)
    for path in scope.structured_files:
        insp.structured_file(path)
    insp.duplicates()
    insp.report.checks = {
        "file_permissions": "not checked on Windows (ACLs)" if os.name == "nt" else "checked",
        "skipped": scope.skipped,
    }
    order = {ERROR: 0, WARNING: 1, INFO: 2, OK: 3}
    insp.report.findings.sort(key=lambda f: (order[f.severity], f.file, f.line or 0, f.key))
    return insp.report
