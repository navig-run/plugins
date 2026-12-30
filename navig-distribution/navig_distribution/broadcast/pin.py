"""Pin the navig code a workspace's scheduled jobs import.

navig-distribution, navig-social and navig-text are usually installed
*editable* from a navig checkout that other sessions switch to their own
branches. A scheduled job importing from there runs whatever branch the
checkout holds. A pin is a snapshot of those packages at one commit, written to
``<workspace>/_pin/site``; the workspace's wrappers put that folder first on
``PYTHONPATH`` so the snapshot wins over the editable installs.

The swap is all-or-nothing: the new snapshot is built beside the old one,
proven to import from itself in a fresh interpreter, and only then moved into
place. A failed pin leaves the previous one untouched.
"""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
import tarfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

# (path inside the navig repo, importable package name)
PINNED_PACKAGES: tuple[tuple[str, str], ...] = (
    ("plugins/navig-distribution/navig_distribution", "navig_distribution"),
    ("plugins/navig-social/navig_social", "navig_social"),
    ("plugins/navig-text/navig_text", "navig_text"),
)

PIN_DIR = "_pin"
PIN_FILE = "PIN.txt"


class PinError(RuntimeError):
    """The pin could not be built; the previous pin is unchanged."""


@dataclass(frozen=True)
class PinResult:
    sha: str
    ref: str
    repo: Path
    site: Path


def _git(repo: Path, *args: str, binary: bool = False) -> bytes | str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=False)
    if proc.returncode != 0:
        msg = proc.stderr.decode("utf-8", "replace").strip() or f"git {args[0]} failed"
        raise PinError(msg)
    return proc.stdout if binary else proc.stdout.decode("utf-8", "replace").strip()


def pin_record(workspace: Path) -> dict[str, str]:
    """What the current pin says about itself ({} when there is none)."""
    path = workspace / PIN_DIR / PIN_FILE
    if not path.is_file():
        return {}
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[0] == "navig":  # navig <ref> <sha> pinned …
            out["ref"], out["sha"] = parts[1], parts[2]
        elif len(parts) >= 2 and parts[0] == "repo":
            out["repo"] = line.split(None, 1)[1].strip()
    return out


def resolve_repo(workspace: Path, explicit: str | None = None) -> Path:
    """--repo → $NAVIG_REPO → the repo the current pin was taken from."""
    for candidate in (explicit, os.environ.get("NAVIG_REPO"), pin_record(workspace).get("repo")):
        if candidate:
            path = Path(candidate).expanduser()
            if (path / ".git").exists():
                return path
            raise PinError(f"{path} is not a git checkout of navig")
    raise PinError("no navig checkout known — pass --repo <path> or set NAVIG_REPO")


def _extract(archive: bytes, dest: Path) -> None:
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        if sys.version_info >= (3, 12):
            tar.extractall(dest, filter="data")
        else:  # pragma: no cover — older interpreters
            for member in tar.getmembers():
                target = (dest / member.name).resolve()
                if not str(target).startswith(str(dest.resolve())):
                    raise PinError(f"archive member escapes the stage: {member.name}")
            tar.extractall(dest)


def _imports_from(site: Path) -> str | None:
    """None when every package imports from ``site``; otherwise why not."""
    names = [name for _, name in PINNED_PACKAGES]
    probe = (
        "import importlib,os,sys\n"
        "root=os.path.normcase(os.path.abspath(sys.argv[1]))\n"
        "mods=[importlib.import_module(n) for n in sys.argv[2:]]\n"
        "sys.exit(0 if all(os.path.normcase(os.path.abspath(m.__file__)).startswith(root) "
        "for m in mods) else 3)\n"
    )
    env = {**os.environ, "PYTHONPATH": str(site)}
    # cwd=site: `python -c` puts the cwd first on sys.path, so run from a folder holding
    # the real package and the probe imports that copy, never the snapshot
    proc = subprocess.run([sys.executable, "-c", probe, str(site), *names],
                          capture_output=True, env=env, cwd=str(site), check=False)
    if proc.returncode == 0:
        return None
    if proc.returncode == 3:
        return "a package imported from outside the snapshot"
    tail = proc.stderr.decode("utf-8", "replace").strip().splitlines()[-1:] or ["no output"]
    return tail[0]


def pin(workspace: Path, repo: Path, ref: str = "origin/main", *, fetch: bool = True) -> PinResult:
    """Snapshot the pinned packages at ``ref`` into ``<workspace>/_pin/site``."""
    root = workspace / PIN_DIR
    site, new, old, stage = root / "site", root / "site.new", root / "site.old", root / "stage"
    if fetch:
        _git(repo, "fetch", "-q", "origin")
    sha = str(_git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}"))

    for leftover in (stage, new):
        shutil.rmtree(leftover, ignore_errors=True)
    stage.mkdir(parents=True)
    new.mkdir(parents=True)
    try:
        archive = _git(repo, "archive", "--format=tar", sha,
                       *[src for src, _ in PINNED_PACKAGES], binary=True)
        _extract(bytes(archive), stage)
        for src, name in PINNED_PACKAGES:
            shutil.move(str(stage / src), str(new / name))
        why = _imports_from(new)
        if why:
            raise PinError(f"the new snapshot does not import from itself ({why}) — kept the old pin")
    except Exception:
        shutil.rmtree(new, ignore_errors=True)
        raise
    finally:
        shutil.rmtree(stage, ignore_errors=True)

    shutil.rmtree(old, ignore_errors=True)
    if site.exists():
        site.rename(old)
    new.rename(site)
    shutil.rmtree(old, ignore_errors=True)  # a handle still open only leaves it behind

    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    (root / PIN_FILE).write_text(f"navig {ref} {sha} pinned {stamp}\nrepo {repo}\n",
                                 encoding="utf-8")
    return PinResult(sha=sha, ref=ref, repo=repo, site=site)
