"""``vault adopt`` — move plaintext secrets out of dotenv files and into the vault.

Two steps, and the second never starts unless the first fully succeeded:

1. **Plan** (read-only): find secret-looking values (:mod:`navig_vault.detect`),
   propose ``vault://projects/<project>[/<dir>][/<env>]/<key>`` for each, and check
   the vault — a label that already holds the SAME value is reused (so re-running
   is a no-op), one that holds a DIFFERENT value is a conflict and is left alone.
2. **Apply**: write every new item compare-and-swap (``expected_version=0``) and
   read it back; only when every secret is verified in the vault are files
   rewritten. A file is rewritten by splicing the reference over the old value —
   comments, order, quoting of other keys, line endings and the BOM stay
   byte-for-byte — re-parsed in memory to prove only the adopted keys changed,
   and swapped in atomically (``ReplaceFileW`` on Windows keeps its ACL; POSIX
   keeps its mode). A file that changed since the plan is not touched.

No backup copy of a file is ever written (that would be a second plaintext copy).
A crash between steps leaves the secrets in the vault and the files as they were;
the next run reuses the stored items and finishes the rewrite.

The plan's ``as_dict`` holds labels, keys and line numbers — never a value.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .detect import POSSIBLE, Detection, detect
from .env_file import EnvFile, binding_refs, parse_env_text
from .refs import SCHEME, parse_ref
from .scan import Scope, discover, git_info, project_name

__all__ = ["AdoptError", "AdoptionPlan", "Candidate", "apply_adoption", "plan_adoption"]

ADOPT, REUSE, CONFLICT, SKIP = "adopt", "reuse", "conflict", "skip"


class AdoptError(RuntimeError):
    pass


@dataclass
class Candidate:
    key: str
    line: int
    start: int
    end: int
    detection: Detection
    label: str
    action: str = ADOPT
    note: str = ""
    value: str = field(default="", repr=False)

    @property
    def ref(self) -> str:
        return SCHEME + self.label

    def as_dict(self) -> dict:
        return {"key": self.key, "line": self.line, "level": self.detection.level,
                "reason": self.detection.reason, "ref": self.ref, "action": self.action,
                "note": self.note}


@dataclass
class FilePlan:
    path: Path
    rel: str
    digest: str
    env: EnvFile | None
    candidates: list[Candidate] = field(default_factory=list)
    ordinary: list[dict] = field(default_factory=list)
    manual: list[dict] = field(default_factory=list)
    error: str = ""
    git: dict = field(default_factory=dict)
    result: str = ""

    def as_dict(self) -> dict:
        return {"file": self.rel, "error": self.error, "git": self.git, "result": self.result,
                "candidates": [c.as_dict() for c in self.candidates],
                "ordinary": self.ordinary, "manual": self.manual}


@dataclass
class AdoptionPlan:
    root: Path
    project: str
    files: list[FilePlan]
    structured: list[dict]
    skipped: list[dict]

    def selected(self) -> list[Candidate]:
        return [c for f in self.files for c in f.candidates if c.action in (ADOPT, REUSE)]

    def as_dict(self) -> dict:
        return {"root": str(self.root), "project": self.project,
                "files": [f.as_dict() for f in self.files],
                "structured": self.structured, "skipped": self.skipped,
                "summary": self.summary()}

    def summary(self) -> dict:
        cands = [c for f in self.files for c in f.candidates]
        return {
            "files": len(self.files),
            "to_adopt": sum(c.action == ADOPT for c in cands),
            "reused": sum(c.action == REUSE for c in cands),
            "conflicts": sum(c.action == CONFLICT for c in cands),
            "skipped": sum(c.action == SKIP for c in cands),
            "manual": sum(len(f.manual) for f in self.files) + len(self.structured),
        }


# ── planning ─────────────────────────────────────────────────────────────────


def _env_segment(name: str) -> str:
    if name == ".env":
        return ""
    if name.startswith(".env."):
        return name[5:]
    if name.endswith(".env"):
        return name[:-4]
    return name


def _slug(part: str) -> str:
    import re  # noqa: PLC0415

    return re.sub(r"[^a-z0-9._-]+", "-", part.lower()).strip("-.")


def suggest_label(project: str, rel_dir: str, file_name: str, key: str) -> str:
    parts = ["projects", project]
    parts += [_slug(p) for p in rel_dir.split("/") if p and _slug(p)]
    seg = _slug(_env_segment(file_name))
    if seg:
        parts.append(seg)
    parts.append(_slug(key).replace("-", "_") or "secret")
    return "/".join(parts)


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()


def _stored_value(vault, label: str) -> str | None:
    from .refs import VaultRef, resolve_ref  # noqa: PLC0415

    if vault._store.get(label) is None:
        return None
    return resolve_ref(vault, VaultRef(label=label))


def plan_adoption(
    root: Path,
    vault,
    *,
    project: str | None = None,
    recursive: bool = False,
    excludes: tuple[str, ...] = (),
    include_possible: bool = False,
    only: tuple[str, ...] = (),
    labels: dict[str, str] | None = None,
) -> AdoptionPlan:
    """A read-only migration proposal. *labels* maps KEY → ``vault://…`` overrides."""
    scope: Scope = discover(root, recursive=recursive, excludes=excludes)
    proj = project_name(scope.root, project)
    overrides = {k: parse_ref(v).label for k, v in (labels or {}).items()}
    files: list[FilePlan] = []
    by_value: dict[bytes, str] = {}  # identical values share one label
    label_value: dict[str, bytes] = {}

    from .core import acting_as  # noqa: PLC0415

    for path in scope.env_files:
        try:
            raw = path.read_bytes()
        except OSError as exc:
            files.append(FilePlan(path=path, rel=scope.rel(path), digest="", env=None,
                                  error=f"cannot be read ({type(exc).__name__}) — not touched"))
            continue
        fp = FilePlan(path=path, rel=scope.rel(path), digest=hashlib.sha256(raw).hexdigest(), env=None)
        files.append(fp)
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            fp.error = "not UTF-8 text — not touched"
            continue
        env = parse_env_text(text, path)
        fp.env = env
        if env.errors:
            fp.error = "; ".join(f"line {i.line}: {i.message}" for i in env.errors) + " — not touched"
            continue
        effective = {id(b) for b in env.effective()}
        rel_dir = str(Path(fp.rel).parent.as_posix()).strip(".")
        for b in env.bindings:
            if binding_refs(b):
                continue
            det = detect(b.key, b.value)
            if id(b) not in effective:
                if det.level != "ordinary":
                    fp.manual.append({"key": b.key, "line": b.line,
                                      "reason": "an earlier duplicate that still holds a value — delete the line"})
                continue
            if only and b.key not in only:
                continue
            wanted = det.is_secret or (include_possible and det.level == POSSIBLE)
            if not wanted:
                fp.ordinary.append({"key": b.key, "line": b.line, "level": det.level})
                continue
            digest = _digest(b.value)
            label = overrides.get(b.key) or by_value.get(digest) or suggest_label(proj, rel_dir, path.name, b.key)
            cand = Candidate(b.key, b.line, b.start, b.end, det, label, value=b.value)
            if label in label_value and label_value[label] != digest:
                cand.action, cand.note = CONFLICT, "another value in this plan already uses that label"
            else:
                with acting_as("vault.adopt"):
                    stored = _stored_value(vault, label)
                if stored is not None:
                    if hmac.compare_digest(_digest(stored), digest):
                        cand.action, cand.note = REUSE, "the vault already holds this value"
                    else:
                        cand.action, cand.note = CONFLICT, (
                            "the vault holds a different value at this label — pass --label "
                            f"{b.key}=vault://… or --project to choose another")
                label_value.setdefault(label, digest)
                by_value.setdefault(digest, label)
            fp.candidates.append(cand)

    structured = []
    if scope.structured_files:
        from .doctor import structured_plaintext  # noqa: PLC0415

        for path in scope.structured_files:
            for hit in structured_plaintext(path):
                structured.append({"file": scope.rel(path), **hit,
                                   "reason": "structured file — move this value by hand"})
    return AdoptionPlan(root=scope.root, project=proj, files=files, structured=structured, skipped=scope.skipped)


# ── applying ─────────────────────────────────────────────────────────────────


def _render(fp: FilePlan, cands: list[Candidate]) -> str:
    text = fp.env.text
    for c in sorted(cands, key=lambda c: c.start, reverse=True):
        text = text[: c.start] + c.ref + text[c.end :]
    return text


def _verify_render(fp: FilePlan, cands: list[Candidate], new_text: str) -> None:
    before = fp.env.bindings
    after = parse_env_text(new_text).bindings
    changed = {c.key: c.ref for c in cands}
    if parse_env_text(new_text).errors or len(before) != len(after):
        raise AdoptError(f"{fp.rel}: the rewrite would not parse the same — not touched")
    lines_changed = {(c.key, c.line) for c in cands}
    for old, new in zip(before, after):
        if old.key != new.key:
            raise AdoptError(f"{fp.rel}: the rewrite would reorder keys — not touched")
        if (old.key, old.line) in lines_changed:
            if new.value != changed[old.key]:
                raise AdoptError(f"{fp.rel}: {old.key} would not read back as its reference — not touched")
        elif old.value != new.value:
            raise AdoptError(f"{fp.rel}: {old.key} would change although it was not adopted — not touched")


def _replace_file(path: Path, data: bytes) -> None:
    """Swap *data* in for *path* atomically, keeping its permissions (ACL on Windows)."""
    tmp = path.with_name(f".{path.name}.navig-adopt-{os.getpid()}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(tmp, flags, 0o600)
    try:
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        if os.name == "nt":
            import ctypes  # noqa: PLC0415

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
            # ReplaceFileW keeps the replaced file's ACL, attributes and creation time.
            if not kernel32.ReplaceFileW(str(path), str(tmp), None, 0x2, None, None):
                raise OSError(ctypes.get_last_error(), f"ReplaceFileW failed for {path.name}")
        else:
            import shutil  # noqa: PLC0415

            st = path.stat()
            shutil.copymode(path, tmp)
            chown = getattr(os, "chown", None)  # POSIX only; this branch never runs on Windows
            if chown is not None:
                try:
                    chown(tmp, st.st_uid, st.st_gid)
                except PermissionError:
                    pass  # not ours to give away: the mode was kept, the owner stays us
            os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def apply_adoption(plan: AdoptionPlan, vault) -> AdoptionPlan:
    """Execute *plan*. Raises :class:`AdoptError` (and touches no file) if any vault write fails."""
    from .core import VaultConflict, acting_as  # noqa: PLC0415
    from .resolution import ResolutionError, resolve_reference  # noqa: PLC0415

    selected = plan.selected()
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    written: dict[str, Candidate] = {}
    with acting_as("vault.adopt"):
        for c in selected:
            if c.label in written:
                continue
            if c.action == ADOPT:
                meta = {"source": "adopt", "adopted_from": [], "env_key": c.key,
                        "project": plan.project, "adopted_at": stamp}
                meta["adopted_from"] = sorted({f.rel for f in plan.files for x in f.candidates if x.label == c.label})
                try:
                    vault.put(c.label, json.dumps({"value": c.value}).encode("utf-8"), metadata=meta,
                              expected_version=0)
                except VaultConflict:
                    stored = _stored_value(vault, c.label)
                    if stored is None or not hmac.compare_digest(_digest(stored), _digest(c.value)):
                        raise AdoptError(f"{c.ref}: written by someone else meanwhile — nothing rewritten") from None
            try:
                back = resolve_reference(vault, c.ref).value
            except ResolutionError as exc:
                raise AdoptError(f"{c.ref}: could not be read back ({exc.code}) — nothing rewritten") from None
            if not hmac.compare_digest(_digest(back), _digest(c.value)):
                raise AdoptError(f"{c.ref}: read back a different value — nothing rewritten")
            written[c.label] = c

    for fp in plan.files:
        cands = [c for c in fp.candidates if c.action in (ADOPT, REUSE)]
        if not cands or fp.env is None:
            continue
        if hashlib.sha256(fp.path.read_bytes()).hexdigest() != fp.digest:
            fp.result = "changed since the plan — not touched (run adopt again)"
            continue
        new_text = _render(fp, cands)
        _verify_render(fp, cands, new_text)
        data = (("\ufeff" if fp.env.bom else "") + new_text).encode("utf-8")
        _replace_file(fp.path, data)
        if fp.path.read_bytes() != data:
            raise AdoptError(f"{fp.rel}: the file on disk does not match the rewrite")
        fp.result = f"{len(cands)} value(s) replaced by references"
        fp.git = git_info(fp.path)
    return plan
