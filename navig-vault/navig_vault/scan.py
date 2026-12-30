"""Which files ``vault adopt`` / ``vault doctor`` may look at — an explicit, bounded scope.

* The root is what the operator named. A home directory, a drive/filesystem root,
  or any ancestor of the home directory is refused: the whole machine is never
  in scope by accident.
* Symlinks and Windows junctions are never followed or read (a link could point
  anywhere); every visited directory must stay under the root.
* Dependency, build, cache and VCS directories are skipped; ``--exclude`` globs
  add more. ``.gitignore`` is NOT a filter here: ``.env`` files are usually
  ignored, and they are exactly what this looks for.
"""

from __future__ import annotations

import fnmatch
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

__all__ = ["Scope", "ScopeError", "discover", "git_info", "is_env_file", "project_name"]

EXCLUDED_DIRS = frozenset({
    ".git", ".hg", ".svn", "node_modules", ".venv", "venv", "__pycache__", ".tox", ".nox",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", "dist", "build", "out", "target", ".next",
    ".nuxt", ".svelte-kit", ".turbo", ".cache", ".parcel-cache", "coverage", ".dev",
    ".terraform", "vendor", "bower_components", ".gradle", ".idea",
})
STRUCTURED_SUFFIXES = (".json", ".yaml", ".yml", ".toml", ".ini")
_LOCKFILES = frozenset({"package-lock.json", "pnpm-lock.yaml", "yarn.lock", "poetry.lock",
                        "Cargo.lock", "composer.lock", "Pipfile.lock", "bun.lock"})
MAX_FILE_BYTES = 1_000_000
MAX_FILES = 5000


class ScopeError(ValueError):
    pass


@dataclass
class Scope:
    root: Path
    env_files: list[Path] = field(default_factory=list)
    structured_files: list[Path] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)

    def rel(self, path: Path) -> str:
        base = self.root if self.root.is_dir() else self.root.parent
        try:
            return path.relative_to(base).as_posix()
        except ValueError:
            return path.as_posix()


def is_env_file(name: str) -> bool:
    return name == ".env" or name.startswith(".env.") or (name.endswith(".env") and len(name) > 4)


def _is_link(path: Path) -> bool:
    if path.is_symlink():
        return True
    isjunction = getattr(os.path, "isjunction", None)
    return bool(isjunction and isjunction(path))


def _refuse_broad(root: Path) -> None:
    home = Path.home().resolve()
    if root == home or root.parent == root:
        raise ScopeError(f"{root} is too broad a scope — name a project directory")
    try:
        home.relative_to(root)
    except ValueError:
        return
    raise ScopeError(f"{root} contains your home directory — name a project directory")


def discover(root: Path, *, recursive: bool = False, excludes: tuple[str, ...] = (),
             structured: bool = True) -> Scope:
    """The files in scope under *root* (a file, or a directory)."""
    if _is_link(root):
        raise ScopeError(f"{root} is a link — name the real path")
    if not root.exists():
        raise ScopeError(f"{root}: no such file or directory")
    root = root.resolve()
    scope = Scope(root=root)
    if root.is_file():
        if is_env_file(root.name):
            scope.env_files.append(root)
        elif root.suffix.lower() in STRUCTURED_SUFFIXES:
            scope.structured_files.append(root)
        else:
            scope.env_files.append(root)  # an explicitly named file is read as dotenv
        return scope
    _refuse_broad(root)

    def excluded(rel: str, name: str) -> bool:
        return any(fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(name, pat) for pat in excludes)

    count = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        here = Path(dirpath)
        keep = []
        for d in sorted(dirnames):
            sub = here / d
            rel = sub.relative_to(root).as_posix()
            if d in EXCLUDED_DIRS or excluded(rel, d):
                continue
            if _is_link(sub):
                scope.skipped.append({"path": rel, "reason": "link not followed"})
                continue
            keep.append(d)
        dirnames[:] = keep if recursive else []
        for name in sorted(filenames):
            path = here / name
            rel = path.relative_to(root).as_posix()
            env = is_env_file(name)
            struct = structured and path.suffix.lower() in STRUCTURED_SUFFIXES and name not in _LOCKFILES
            if not (env or struct) or excluded(rel, name):
                continue
            if _is_link(path):
                scope.skipped.append({"path": rel, "reason": "link not followed"})
                continue
            try:
                if path.stat().st_size > MAX_FILE_BYTES:
                    scope.skipped.append({"path": rel, "reason": "larger than 1 MB"})
                    continue
            except OSError:
                continue
            count += 1
            if count > MAX_FILES:
                raise ScopeError(f"more than {MAX_FILES} candidate files under {root} — narrow the scope")
            (scope.env_files if env else scope.structured_files).append(path)
    return scope


def _git(args: list[str], cwd: Path) -> tuple[int, str]:
    try:
        proc = subprocess.run(  # noqa: S603 — fixed git argv, no secret on it
            ["git", *args], cwd=str(cwd), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return 127, ""
    return proc.returncode, proc.stdout.strip()


def git_info(path: Path) -> dict:
    """``{"repo", "tracked", "committed", "ignored"}`` for *path* — no file content is read."""
    cwd = path.parent
    code, top = _git(["rev-parse", "--show-toplevel"], cwd)
    if code != 0 or not top:
        return {"repo": False, "tracked": False, "committed": False, "ignored": False}
    tracked = _git(["ls-files", "--error-unmatch", "--", path.name], cwd)[0] == 0
    committed = bool(_git(["log", "--all", "-1", "--format=%h", "--", path.name], cwd)[1])
    ignored = _git(["check-ignore", "-q", "--", path.name], cwd)[0] == 0
    return {"repo": True, "tracked": tracked, "committed": committed, "ignored": ignored, "top": top}


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9._-]+", "-", text.lower()).strip("-.") or "project"


def project_name(root: Path, explicit: str | None = None) -> str:
    if explicit:
        return _slug(explicit)
    base = root if root.is_dir() else root.parent
    code, top = _git(["rev-parse", "--show-toplevel"], base)
    if code == 0 and top:
        return _slug(Path(top).name)
    return _slug(base.name)
