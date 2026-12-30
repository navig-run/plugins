"""Pinned-commit preview builds: build one exact commit aside, switch to it, keep the last ones.

A preview is exported with `git archive` into its own folder, built there, and served by its
own systemd user unit through a `current` symlink. A build that fails changes nothing; a build
that does not answer is switched back.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tarfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from navig_sdk.files import atomic_write_json, load_json_for_update, load_json_safe

from navig_devhost.engine import paths, units
from navig_devhost.engine.apps import App, Apps, AppsError, Preview

Log = Callable[[str], None]
KEEP_BUILDS = 3
LOCKFILES = {"pnpm-lock.yaml": "pnpm", "package-lock.json": "npm", "yarn.lock": "yarn", "bun.lockb": "bun"}
INSTALL_ARGS = {
    "pnpm": ["install", "--offline", "--frozen-lockfile"],
    "npm": ["ci", "--offline", "--no-audit", "--no-fund"],
    "yarn": ["install", "--immutable"],
    "bun": ["install", "--frozen-lockfile"],
}


#: In every unit this module writes; a unit without it belongs to someone else.
_MANAGED = "managed by navig devhost"


class PreviewError(RuntimeError):
    """A preview step failed. The message is for the user."""


def _preview_of(app: App) -> Preview:
    if not app.preview:
        raise AppsError(f"apps.{app.name} has no 'preview' section")
    return app.preview


def _history_path() -> Path:
    return paths.devhost_dir() / "preview-history.json"


def history(name: str) -> list[dict]:
    return load_json_safe(_history_path(), default={}).get(name, [])


def _record(name: str, **entry: object) -> None:
    data = load_json_for_update(_history_path(), default={})
    entry["at"] = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    data.setdefault(name, []).append(entry)
    atomic_write_json(data, _history_path())


def current_build(apps: Apps, name: str) -> Optional[Path]:
    link = apps.previews() / name / "current"
    if not link.is_symlink():
        return None
    target = Path(os.path.realpath(link))
    return target if target.exists() else None


def _switch(apps: Apps, name: str, target: Path) -> None:
    link = apps.previews() / name / "current"
    link.parent.mkdir(parents=True, exist_ok=True)
    tmp = link.parent / ".current.tmp"
    if tmp.is_symlink():
        tmp.unlink()
    os.symlink(target, tmp, target_is_directory=True)
    try:
        os.replace(tmp, link)
    except OSError:  # Windows will not rename over an existing link
        if link.is_symlink():
            link.unlink()
        os.replace(tmp, link)


def _which(name: str) -> str:
    return shutil.which(name) or shutil.which(name, path=str(Path.home() / ".local" / "bin")) or name


def _command(argv: list[str], cwd: Path) -> list[str]:
    head = argv[0]
    if "/" in head:
        return [str(cwd / head), *argv[1:]]
    local = cwd / "node_modules" / ".bin" / head
    return [str(local) if local.exists() else _which(head), *argv[1:]]


def _quote(value: str) -> str:
    """One word of a unit file line: quoted when it has spaces, `%` kept literal."""
    value = value.replace("%", "%%")
    return f'"{value}"' if " " in value or '"' in value else value


def unit_text(apps: Apps, app: App) -> str:
    """The preview's systemd unit. It runs through `current`, so switching needs no edit."""
    spec = _preview_of(app)
    base = apps.previews() / app.name / "current"
    cwd = base / spec.cwd if spec.cwd else base
    head = spec.start[0]
    if head in ("node", "npm", "pnpm", "yarn", "bun"):
        exe = _which(head)
    elif "/" in head:
        exe = (cwd / head).as_posix()
    else:
        exe = (cwd / "node_modules" / ".bin" / head).as_posix()
    return "\n".join([
        "[Unit]",
        f"Description={app.name} preview (pinned commit, {_MANAGED})",
        "After=network-online.target",
        "",
        "[Service]",
        "Type=simple",
        f"WorkingDirectory={cwd.as_posix()}",
        *[f"Environment={_quote(f'{k}={v}')}" for k, v in spec.env.items()],
        *[f"EnvironmentFile={Path(f).expanduser().as_posix()}" for f in spec.environment_files],
        f"MemoryMax={spec.memory_max}",
        "Nice=5",
        "Restart=no",
        "ExecStart=" + " ".join(_quote(part) for part in [exe, *spec.start[1:]]),
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ])


def _unit_dir() -> Path:
    return Path.home() / ".config" / "systemd" / "user"


def _write_unit(apps: Apps, app: App) -> None:
    path = _unit_dir() / f"{_preview_of(app).unit}.service"
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and _MANAGED not in path.read_text(encoding="utf-8", errors="replace"):
        raise PreviewError(f"{path} was not written by navig devhost; rename it or pick another preview.unit")
    path.write_text(unit_text(apps, app), encoding="utf-8")
    units.systemctl("daemon-reload")


def healthy(port: int, path: str, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while True:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=3) as reply:
                if reply.status < 400:
                    return True
        except (urllib.error.URLError, OSError, ValueError):
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(1)


def _serve(apps: Apps, app: App, target: Path, seconds: float) -> str:
    """Point `current` at target and restart. Returns "" when it answers, else why not."""
    spec = _preview_of(app)
    _write_unit(apps, app)
    _switch(apps, app.name, target)
    units.systemctl("reset-failed", spec.unit)
    res = units.systemctl("restart", spec.unit, timeout=120)
    if res.returncode != 0:
        return (res.stderr or res.stdout).strip()[:300] or f"systemctl restart {spec.unit} failed"
    if not healthy(spec.port, spec.health, seconds):
        return f"http://127.0.0.1:{spec.port}{spec.health} never answered"
    return ""


def _restore(apps: Apps, app: App, previous: Optional[Path]) -> None:
    spec = _preview_of(app)
    if previous:
        _switch(apps, app.name, previous)
        units.systemctl("restart", spec.unit, timeout=120)
    else:
        units.systemctl("stop", spec.unit)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return units.run(["git", "-C", str(repo), *args], timeout=300)


def _export(repo: Path, rev: str, dest: Path) -> None:
    archive = dest.parent / f"{dest.name}.tar"
    res = _git(repo, "archive", "--format=tar", f"--output={archive}", rev)
    if res.returncode != 0:
        raise PreviewError(f"git archive failed: {res.stderr.strip()[:300]}")
    try:
        with tarfile.open(archive) as tar:
            if hasattr(tarfile, "data_filter"):
                tar.extractall(dest, filter="data")
            else:  # Python before the extraction filters; the archive is our own repository
                tar.extractall(dest)
    finally:
        archive.unlink(missing_ok=True)


def _install(build: Path, cwd: Path, timeout: float, log: Log) -> None:
    """Install from the nearest lockfile, walking up to the repository root (monorepos)."""
    for folder in [cwd, *cwd.parents]:
        for lock, manager in LOCKFILES.items():
            if (folder / lock).exists():
                log(f"installing {manager} dependencies")
                res = units.run([_which(manager), *INSTALL_ARGS[manager]], timeout=timeout, cwd=folder)
                if res.returncode != 0:
                    raise PreviewError(f"{manager} install failed: {(res.stderr or res.stdout)[-500:]}")
                return
        if folder == build:
            break
    raise PreviewError("no lockfile found, cannot install dependencies reproducibly")


def _build(app: App, rev: str, final: Path, timeout: float, log: Log) -> None:
    spec = _preview_of(app)
    tmp = final.parent / f".{final.name}.tmp"
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    try:
        _export(spec.repo, rev, tmp)
        for name in spec.copy_env:
            source = spec.repo / name
            if source.is_file():
                (tmp / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, tmp / name)
                os.chmod(tmp / name, 0o600)
        cwd = tmp / spec.cwd if spec.cwd else tmp
        if spec.build:
            _install(tmp, cwd, timeout, log)
            log("building")
            res = units.run(_command(spec.build, cwd), timeout=timeout, cwd=cwd)
            if res.returncode != 0:
                raise PreviewError(f"build failed:\n{(res.stderr or res.stdout)[-800:]}")
        elif any((folder / lock).exists() for folder in (cwd, tmp) for lock in LOCKFILES):
            _install(tmp, cwd, timeout, log)
        if not (cwd / spec.artifact).exists() and not (tmp / spec.artifact).exists():
            raise PreviewError(f"the build finished but '{spec.artifact}' is not there (preview.artifact)")
        if final.exists():
            shutil.rmtree(final)  # an incomplete earlier build of the same commit
        os.replace(tmp, final)
    finally:
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)


def _complete(spec: Preview, build: Path) -> bool:
    return (build / spec.artifact).exists() or bool(spec.cwd and (build / spec.cwd / spec.artifact).exists())


def prune(apps: Apps, name: str) -> list[str]:
    """Remove old build folders: the live one and the newest KEEP_BUILDS deployed stay."""
    base = apps.previews() / name
    keep = {current_build(apps, name)}
    for row in reversed(history(name)):
        if len(keep) > KEEP_BUILDS:
            break
        if row.get("ok") and row.get("dir"):
            keep.add(Path(os.path.realpath(row["dir"])))
    removed = []
    for folder in base.iterdir() if base.exists() else ():
        if folder.name.startswith(".") or folder.is_symlink() or not folder.is_dir():
            continue
        if Path(os.path.realpath(folder)) not in keep:
            shutil.rmtree(folder, ignore_errors=True)
            removed.append(folder.name)
    return removed


def deploy(apps: Apps, name: str, ref: str = "main", *, allow_dirty: bool = False,
           timeout: float = 900, wait: float = 120, log: Log = print) -> None:
    app = apps.get(name)
    spec = _preview_of(app)
    res = _git(spec.repo, "rev-parse", "--verify", f"{ref}^{{commit}}")
    if res.returncode != 0:
        raise PreviewError(f"unknown revision '{ref}' in {spec.repo}")
    rev = res.stdout.strip()
    status = _git(spec.repo, "status", "--porcelain")
    if status.returncode != 0:
        raise PreviewError(f"cannot read the checkout: {status.stderr.strip()[:200]}")
    if status.stdout.strip() and not allow_dirty:
        raise PreviewError(f"{spec.repo} has uncommitted changes; commit first or pass --allow-dirty")
    short = rev[:12]
    subject = _git(spec.repo, "log", "-1", "--format=%s", rev).stdout.strip()[:120]
    final = apps.previews() / name / short
    previous = current_build(apps, name)

    if _complete(spec, final):
        log(f"{short} is already built; switching to it")
    else:
        try:
            _build(app, rev, final, timeout, log)
        except PreviewError:
            _record(name, rev=rev, short=short, ok=False, reason="build-failed", subject=subject)
            raise

    why = _serve(apps, app, final, wait)
    if why:
        tail = units.journal(spec.unit, 15)
        _restore(apps, app, previous)
        _record(name, rev=rev, short=short, ok=False, reason="health-check-failed", subject=subject)
        back = f"switched back to {previous.name}" if previous else "stopped (no earlier build)"
        raise PreviewError(f"{short} did not serve ({why}); {back}\n{tail}")
    _record(name, rev=rev, short=short, ok=True, dir=str(final), port=spec.port, subject=subject)
    for gone in prune(apps, name):
        log(f"removed old build {gone}")
    log(f"{name}: preview of {short} on port {spec.port} ({subject})")


def previous_build(apps: Apps, name: str) -> Optional[dict]:
    """The good build deployed before the live one.

    The history is replayed: a deployment goes on top, a rollback goes back down to the build
    it restored. So A, B, A can return to B, and two rollbacks go two versions back instead
    of bouncing between the last two.
    """
    def back_to(folder: str) -> None:
        index = next((i for i in range(len(order) - 1, -1, -1) if order[i]["dir"] == folder), None)
        if index is not None:
            del order[index + 1 :]

    order: list[dict] = []
    for row in history(name):
        if not (row.get("ok") and row.get("dir")):
            continue
        if row.get("rollback"):
            back_to(row["dir"])
        elif not order or order[-1]["dir"] != row["dir"]:
            order.append(row)
    live = current_build(apps, name)

    def is_live(row: dict) -> bool:
        return bool(live) and Path(os.path.realpath(row["dir"])) == live

    top = next((row for row in reversed(order) if is_live(row)), None)
    if top:
        back_to(top["dir"])
    return next((row for row in reversed(order) if not is_live(row) and Path(row["dir"]).exists()), None)


def rollback(apps: Apps, name: str, *, wait: float = 60, log: Log = print) -> None:
    app = apps.get(name)
    spec = _preview_of(app)
    row = previous_build(apps, name)
    if not row:
        raise PreviewError(f"no earlier good build of {name} to roll back to")
    live = current_build(apps, name)
    why = _serve(apps, app, Path(row["dir"]), wait)
    if why:
        _restore(apps, app, live)
        raise PreviewError(f"rollback to {row['short']} did not serve ({why}); kept the build that was live")
    _record(name, rev=row["rev"], short=row["short"], ok=True, rollback=True, dir=row["dir"],
            port=spec.port, subject=row.get("subject", ""))
    log(f"{name}: rolled back to {row['short']} on port {spec.port}")


def status(apps: Apps) -> list[dict]:
    rows = []
    for name, app in apps.apps.items():
        if not app.preview:
            continue
        live = current_build(apps, name)
        rows.append({"app": name, "build": live.name if live else None, "port": app.preview.port,
                     "serving": healthy(app.preview.port, app.preview.health, 0)})
    return rows
