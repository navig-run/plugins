"""Safe file moves: move, trash and restore with a log.

The one rule: an original is removed only after its copy is complete and verified.
On the same volume a move is a single rename. Across volumes the tree is copied into a
staging folder next to the destination, verified (sizes plus SHA-256, or sizes only in
the faster ``size`` mode), checked against a second listing of the source, renamed into
place, and only then is the original removed.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import time
import uuid
from pathlib import Path

VERIFY_MODES = ("hash", "size")
_CHUNK = 1024 * 1024


class MoveError(RuntimeError):
    """The operation was refused or failed. The message says what was left where."""


def _long(path: Path | str) -> str:
    """Extended-length form on Windows, so deep trees do not fail at 260 characters."""
    text = os.path.abspath(str(path))
    if os.name != "nt" or text.startswith("\\\\?\\"):
        return text
    if text.startswith("\\\\"):
        return "\\\\?\\UNC\\" + text[2:]
    return "\\\\?\\" + text


def _norm(path: Path | str) -> str:
    return os.path.normcase(os.path.abspath(str(path))).rstrip("\\/")


def _within(child: str, parent: str) -> bool:
    return child == parent or child.startswith(parent + os.sep)


def is_link(path: Path | str) -> bool:
    """A symlink, junction or other reparse point."""
    try:
        info = os.lstat(_long(path))
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    return bool(getattr(info, "st_file_attributes", 0) & 0x400)


def protected_folders() -> tuple[list[str], list[str]]:
    """``(exact, trees)``: folders that never move, and roots whose whole content never moves."""
    exact: list[str] = []
    trees: list[str] = []
    env = os.environ
    home = str(Path.home())
    if os.name == "nt":
        for key in ("SystemRoot", "windir"):
            if env.get(key):
                trees.append(env[key])
        for key in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432", "ProgramData",
                    "APPDATA", "LOCALAPPDATA", "PUBLIC"):
            if env.get(key):
                exact.append(env[key])
        exact.append(os.path.join(home, "AppData"))
    else:
        trees += ["/bin", "/boot", "/dev", "/etc", "/lib", "/lib64", "/proc", "/sbin", "/sys", "/usr"]
        exact += ["/home", "/var", "/opt", "/root", "/Users", "/System", "/Library"]
    exact += [home, os.path.dirname(home)]
    return [_norm(p) for p in exact], [_norm(p) for p in trees]


def check_source(path: Path | str) -> Path:
    """Resolve *path* and refuse drive roots, system folders, links and missing paths."""
    raw = os.path.abspath(os.path.expanduser(str(path)))
    if not os.path.lexists(_long(raw)):
        raise MoveError(f"does not exist: {raw}")
    if is_link(raw):
        raise MoveError(f"is a link or junction, not moving it: {raw}")
    # Resolve links in the parents, so a junction cannot smuggle a system folder past us.
    real = os.path.join(os.path.realpath(os.path.dirname(raw)), os.path.basename(raw))
    _refuse_protected(real)
    return Path(real)


def _refuse_protected(path: str) -> None:
    norm = _norm(path)
    drive, tail = os.path.splitdrive(os.path.abspath(path))
    if not tail.strip("\\/"):
        raise MoveError(f"refusing a drive root: {path}")
    exact, trees = protected_folders()
    for tree in trees:
        if _within(norm, tree):
            raise MoveError(f"refusing a system folder: {path}")
    for folder in exact + trees:
        if _within(folder, norm):
            raise MoveError(f"refusing {path}: it is, or contains, a system folder ({folder})")


def check_destination(source: Path, dest: Path | str) -> Path:
    """The destination must be new, or an empty folder receiving a folder."""
    raw = os.path.abspath(os.path.expanduser(str(dest)))
    real = os.path.join(os.path.realpath(os.path.dirname(raw)), os.path.basename(raw))
    _refuse_protected(real)
    if _within(_norm(real), _norm(source)):
        raise MoveError(f"destination is inside the source: {real}")
    if os.path.lexists(_long(real)):
        if is_link(real) or not os.path.isdir(_long(real)) or not os.path.isdir(_long(source)):
            raise MoveError(f"destination already exists: {real}")
        if os.listdir(_long(real)):
            raise MoveError(f"destination folder is not empty: {real}")
    return Path(real)


def scan(root: Path) -> tuple[dict[str, tuple[int, int]], list[str], list[str]]:
    """``(files, folders, links)`` below *root*; keys are relative paths ('' for a file)."""
    base = _long(root)
    if os.path.isfile(base):
        info = os.stat(base)
        return {"": (info.st_size, info.st_mtime_ns)}, [], []
    files: dict[str, tuple[int, int]] = {}
    folders: list[str] = []
    links: list[str] = []
    stack = [""]
    while stack:
        rel = stack.pop()
        current = os.path.join(base, rel) if rel else base
        with os.scandir(current) as entries:  # an unreadable folder raises: never skip data
            for entry in entries:
                child = os.path.join(rel, entry.name) if rel else entry.name
                if is_link(entry.path):
                    links.append(child)
                elif entry.is_dir(follow_symlinks=False):
                    folders.append(child)
                    stack.append(child)
                else:
                    info = entry.stat(follow_symlinks=False)
                    files[child] = (info.st_size, info.st_mtime_ns)
    return files, folders, links


def _nearest_existing(path: Path) -> Path:
    current = path
    while not os.path.exists(_long(current)) and current.parent != current:
        current = current.parent
    return current


def same_volume(source: Path, dest: Path) -> bool:
    try:
        return os.stat(_long(source)).st_dev == os.stat(_long(_nearest_existing(dest.parent))).st_dev
    except OSError:
        return False


def plan_move(source: Path | str, dest: Path | str) -> dict:
    """What a move would do. Changes nothing, raises :class:`MoveError` when refused."""
    src = check_source(source)
    dst = check_destination(src, dest)
    try:
        files, _folders, links = scan(src)
    except OSError as exc:
        raise MoveError(f"cannot read all of {src}: {exc}") from exc
    rename = same_volume(src, dst)
    if links and not rename:
        raise MoveError(
            f"{src} holds {len(links)} link(s)/junction(s), e.g. {links[0]}; "
            "a copy to another volume would not reproduce them"
        )
    return {
        "source": str(src),
        "dest": str(dst),
        "files": len(files),
        "bytes": sum(size for size, _ in files.values()),
        "method": "rename" if rename else "copy, verify, remove original",
    }


def _copy_file(src: str, dst: str, verify: str) -> None:
    digest = hashlib.sha256()
    with open(src, "rb") as reader, open(dst, "xb") as writer:
        while chunk := reader.read(_CHUNK):
            digest.update(chunk)
            writer.write(chunk)
        writer.flush()
        os.fsync(writer.fileno())
    shutil.copystat(src, dst)
    if os.path.getsize(src) != os.path.getsize(dst):
        raise MoveError(f"size differs after copying {src}")
    if verify == "hash":
        check = hashlib.sha256()
        with open(dst, "rb") as reader:
            while chunk := reader.read(_CHUNK):
                check.update(chunk)
        if check.digest() != digest.digest():
            raise MoveError(f"content differs after copying {src}")


def _force_writable(func, path, _exc) -> None:
    os.chmod(path, stat.S_IWRITE)
    func(path)


def _remove(path: Path) -> None:
    target = _long(path)
    if os.path.isdir(target) and not is_link(target):
        shutil.rmtree(target, onerror=_force_writable)
    else:
        try:
            os.remove(target)
        except PermissionError:
            os.chmod(target, stat.S_IWRITE)
            os.remove(target)


def _copy_verified(src: Path, dst: Path, verify: str) -> None:
    """Copy *src* to the new path *dst* through a staging name; the source is not touched."""
    files, folders, links = scan(src)
    if links:
        raise MoveError(f"links inside {src} cannot be copied to another volume")
    staging = dst.parent / f".{dst.name}.partial-{uuid.uuid4().hex[:8]}"
    try:
        if os.path.isdir(_long(src)):
            os.mkdir(_long(staging))
            for folder in sorted(folders):
                os.makedirs(os.path.join(_long(staging), folder), exist_ok=True)
            for rel in sorted(files):
                _copy_file(os.path.join(_long(src), rel), os.path.join(_long(staging), rel), verify)
        else:
            _copy_file(_long(src), _long(staging), verify)
        copied = {rel: size for rel, (size, _) in scan(staging)[0].items()}
        if copied != {rel: size for rel, (size, _) in files.items()}:
            raise MoveError(f"the copy of {src} is incomplete")
        if scan(src)[0] != files:
            raise MoveError(f"{src} changed while it was being copied")
        if os.path.isdir(_long(dst)):
            os.rmdir(_long(dst))  # an empty destination folder
        os.rename(_long(staging), _long(dst))
    finally:
        if os.path.lexists(_long(staging)):
            _remove(staging)


def transfer(source: Path, dest: Path, *, verify: str = "hash") -> str:
    """Move *source* to *dest* (both already checked). Returns the method used."""
    if verify not in VERIFY_MODES:
        raise MoveError(f"unknown verify mode: {verify}")
    try:
        os.makedirs(_long(dest.parent), exist_ok=True)
        if same_volume(source, dest):
            if os.path.isdir(_long(dest)):
                os.rmdir(_long(dest))
            os.rename(_long(source), _long(dest))
            return "rename"
        _copy_verified(source, dest, verify)
    except OSError as exc:
        raise MoveError(f"failed, the original is untouched: {source}: {exc}") from exc
    except MoveError as exc:
        raise MoveError(f"{exc}; the original is untouched") from exc
    try:
        _remove(source)
    except OSError as exc:
        raise MoveError(
            f"copied and verified to {dest}, but removing the original failed ({exc}); "
            f"what is left of it is at {source}"
        ) from exc
    return f"copy ({verify} verified)"


# -- trash and restore log ----------------------------------------------------


def navig_trash_dir() -> Path:
    """navig's recycle folder when navig is installed, the same location otherwise."""
    env = os.environ.get("NAVIG_TRASH_DIR")
    if env:
        return Path(env)
    try:
        from navig.platform.paths import trash_dir
    except ImportError:  # standalone install
        return Path.home() / ".navig" / ".trash"
    return trash_dir()


def log_path() -> Path:
    return navig_trash_dir() / "disk-restore-log.jsonl"


def _append_log(record: dict) -> None:
    path = log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def read_log() -> list[dict]:
    """Logged operations, oldest first, with ``restored`` filled in."""
    try:
        text = log_path().read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    records: dict[str, dict] = {}
    for line in text.splitlines():
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if item.get("op") == "restore":
            if item.get("id") in records:
                records[item["id"]]["restored"] = item.get("when")
        elif item.get("id"):
            records[item["id"]] = {**item, "restored": None}
    return list(records.values())


def trash_destination(source: Path) -> Path:
    """A fresh slot on the source's own volume, so trashing is a rename."""
    stamp = f"disk-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    central = navig_trash_dir()
    if same_volume(source, central / "x"):
        return central / stamp / source.name
    anchor = Path(os.path.splitdrive(str(source))[0] + os.sep)
    if os.name != "nt":
        anchor = source.parent
        while anchor.parent != anchor and os.stat(anchor.parent).st_dev == os.stat(source).st_dev:
            anchor = anchor.parent
    return anchor / ".trash" / stamp / source.name


def _record(op: str, plan: dict, *, reason: str = "") -> dict:
    return {
        "id": uuid.uuid4().hex[:8],
        "op": op,
        "when": time.strftime("%Y-%m-%d %H:%M:%S"),
        "source": plan["source"],
        "dest": plan["dest"],
        "files": plan["files"],
        "bytes": plan["bytes"],
        "reason": reason,
    }


def _run_logged(op: str, plan: dict, verify: str, reason: str = "") -> dict:
    record = _record(op, plan, reason=reason)
    # Logged before the move: an interrupted run must still say where the data went.
    _append_log(record)
    try:
        method = transfer(Path(plan["source"]), Path(plan["dest"]), verify=verify)
    except MoveError:
        if not os.path.lexists(_long(plan["dest"])):
            _append_log({"op": "restore", "id": record["id"], "when": "never moved"})
        raise
    return {**plan, "id": record["id"], "method": method}


def move(source: Path | str, dest: Path | str, *, verify: str = "hash") -> dict:
    return _run_logged("move", plan_move(source, dest), verify)


def plan_trash(source: Path | str) -> dict:
    src = check_source(source)
    if _within(_norm(src), _norm(navig_trash_dir())) or ".trash" in src.parts:
        raise MoveError(f"already in a trash folder: {src}")
    return plan_move(src, trash_destination(src))


def trash(source: Path | str, *, reason: str = "", verify: str = "hash") -> dict:
    return _run_logged("trash", plan_trash(source), verify, reason)


def find_record(key: str) -> dict:
    """A logged, not yet restored operation by id or original path (newest wins)."""
    wanted = _norm(os.path.expanduser(key))
    open_records = [r for r in read_log() if not r["restored"]]
    for record in reversed(open_records):
        if record["id"] == key or _norm(record["source"]) == wanted:
            return record
    raise MoveError(f"nothing to restore for: {key}")


def restore(key: str, *, apply: bool = False, verify: str = "hash") -> dict:
    """Put a moved or trashed item back where it came from."""
    record = find_record(key)
    plan = plan_move(record["dest"], record["source"])
    plan["id"] = record["id"]
    if apply:
        plan["method"] = transfer(Path(plan["source"]), Path(plan["dest"]), verify=verify)
        _append_log({"op": "restore", "id": record["id"], "when": time.strftime("%Y-%m-%d %H:%M:%S")})
    return plan
