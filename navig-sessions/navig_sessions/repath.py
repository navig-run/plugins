"""Carry AI-assistant and editor history along when a project folder moves.

Claude Code keys history by folder path, VS Code and its forks by path plus folder
creation time, so a moved project looks brand new. History is *copied* to the new key
(the old one stays). Files that are edited in place are backed up first.
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import shutil
import time
from pathlib import Path
from urllib.parse import quote, unquote

EDITORS = ("Code", "Code - Insiders", "Cursor", "Antigravity", "VSCodium")


class RepathError(RuntimeError):
    """The move list is unusable."""


def _norm(path: str) -> str:
    return path.replace("/", "\\").rstrip("\\").lower()


def load_moves(pairs: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Validate (old, new) pairs, longest old path first."""
    moves = []
    for old, new in pairs:
        old, new = old.strip().rstrip("\\/"), new.strip().rstrip("\\/")
        if not old or not new:
            raise RepathError("both the old and the new path are required")
        if _norm(new) == _norm(old) or _norm(new).startswith(_norm(old) + "\\"):
            raise RepathError(f"the new path is the old one or inside it: {new}")
        moves.append((old, new))
    if not moves:
        raise RepathError("nothing to do: the move list is empty")
    return sorted(moves, key=lambda m: len(m[0]), reverse=True)


def read_map(path: Path) -> list[tuple[str, str]]:
    """Tab-separated file with a ``from<TAB>to`` header."""
    with open(path, encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle, delimiter="\t"))
    if not rows or "from" not in rows[0] or "to" not in rows[0]:
        raise RepathError("the map needs a header line: from<TAB>to")
    return [(r["from"] or "", r["to"] or "") for r in rows]


def remap(path: str, moves) -> str | None:
    current = _norm(path)
    for old, new in moves:
        if current == _norm(old):
            return new
        if current.startswith(_norm(old) + "\\"):
            return new + path.rstrip("\\/")[len(old):]
    return None


def slug(path: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def rewrite_text(text: str, moves) -> str:
    """Replace old paths (plain, forward-slash and JSON-escaped) in one pass."""
    table: dict[str, str] = {}
    for old, new in moves:
        for conv in (lambda p: p.replace("/", "\\"), lambda p: p.replace("\\", "/"),
                     lambda p: p.replace("/", "\\").replace("\\", "\\\\")):
            table.setdefault(conv(old).lower(), conv(new))
    alternatives = "|".join(re.escape(k) for k in sorted(table, key=len, reverse=True))
    # A following name character means a sibling folder ("proj" vs "proj-old"), not this one.
    pattern = re.compile(f"(?:{alternatives})(?![\\w\\-]|\\.\\w| [\\w(])", re.IGNORECASE)
    return pattern.sub(lambda m: table[m.group(0).lower()], text)


def _transcript_cwd(folder: Path) -> str | None:
    """The working folder recorded in any transcript of a Claude project folder."""
    for transcript in sorted(folder.glob("*.jsonl")):
        try:
            with open(transcript, encoding="utf-8", errors="replace") as handle:
                for number, line in enumerate(handle):
                    if number > 50:
                        break
                    if '"cwd"' not in line:
                        continue
                    try:
                        cwd = json.loads(line).get("cwd")
                    except (json.JSONDecodeError, AttributeError):
                        continue
                    if cwd:
                        return cwd
        except OSError:
            continue
    return None


class Run:
    """One dry run or apply: collects actions, backs up what it edits."""

    def __init__(self, moves, *, apply: bool, live_files: bool, backup_root: Path) -> None:
        self.moves = moves
        self.apply = apply
        self.live_files = live_files
        self.backup = backup_root / f"repath-{time.strftime('%Y%m%d-%H%M%S')}"
        self.actions: list[dict] = []
        self.created: list[str] = []

    def note(self, store: str, action: str, detail: str) -> None:
        self.actions.append({"store": store, "action": action, "detail": detail})

    def _backup(self, file: Path) -> None:
        self.backup.mkdir(parents=True, exist_ok=True)
        name = re.sub(r"[\\/:]+", "__", str(file.resolve())).strip("_")
        shutil.copy2(file, self.backup / name)

    def _write(self, file: Path, text: str) -> None:
        self._backup(file)
        temp = file.with_name(file.name + ".repath-tmp")
        temp.write_bytes(text.encode("utf-8"))
        os.replace(temp, file)

    def copy_missing(self, source: Path, dest: Path) -> int:
        """Copy every file of *source* that *dest* lacks; never overwrite."""
        count = 0
        for item in source.rglob("*"):
            if not item.is_file():
                continue
            target = dest / item.relative_to(source)
            if target.exists():
                continue
            count += 1
            if not self.apply:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            # Under another name until complete: a cut-short copy would look done to a rerun.
            temp = target.with_name(target.name + ".repath-tmp")
            shutil.copy2(item, temp)
            if temp.stat().st_size < item.stat().st_size:
                raise OSError(f"incomplete copy: {target}")
            os.replace(temp, target)
            self.created.append(str(target))
        return count

    # -- Claude Code --------------------------------------------------------

    def claude(self, profile: Path, config: Path) -> None:
        store = f"claude:{profile.name}"
        projects = profile / "projects"
        folders = sorted(p for p in projects.iterdir() if p.is_dir()) if projects.is_dir() else []
        for folder in folders:
            for old, new in self.moves:
                old_slug = slug(old).lower()
                name = folder.name.lower()
                if name != old_slug and not name.startswith(old_slug + "-"):
                    continue
                cwd = _transcript_cwd(folder)
                if cwd is None and name != old_slug:
                    self.note(store, "skip", f"{folder.name}: no transcript says which folder it is")
                    break
                if cwd is not None and remap(cwd, [(old, new)]) is None:
                    continue  # a sibling such as proj-old: a shorter move may still claim it
                new_name = slug(new) + folder.name[len(old_slug):]
                new_name = (new_name[0].upper() if folder.name[0].isupper()
                            else new_name[0].lower()) + new_name[1:]
                count = self.copy_missing(folder, projects / new_name)
                if count:
                    self.note(store, "copy", f"{folder.name} -> {new_name} ({count} files)")
                else:
                    self.note(store, "done", f"{new_name} already has this history")
                break
        plans = profile / "plans"
        for plan in sorted(plans.glob("*.md")) if plans.is_dir() else []:
            text = plan.read_bytes().decode("utf-8", errors="surrogateescape")
            changed = rewrite_text(text, self.moves)
            if changed != text:
                self.note(store, "rewrite", f"plans/{plan.name}")
                if self.apply:
                    self._backup(plan)
                    plan.write_bytes(changed.encode("utf-8", errors="surrogateescape"))
        if config.is_file():
            self._claude_json(store, config)

    def _claude_json(self, store: str, config: Path) -> None:
        duplicates: list[str] = []

        def pairs(items):
            seen = set()
            for key, _ in items:
                if key in seen:
                    duplicates.append(key)
                seen.add(key)
            return dict(items)

        try:
            data = json.loads(config.read_text(encoding="utf-8"), object_pairs_hook=pairs)
        except (OSError, json.JSONDecodeError) as exc:
            self.note(store, "error", f"cannot read {config.name}: {exc}")
            return
        projects = data.get("projects") if isinstance(data, dict) else None
        if not isinstance(projects, dict):
            return
        changes = []
        for key in projects:
            new = remap(key, self.moves)
            if new:
                changes.append((key, new.replace("\\", "/") if "/" in key else new))
        if not changes:
            return
        if duplicates:
            self.note(store, "error", f"{config.name} has duplicate keys; rewriting would drop "
                                      "data. Run `navig doctor claude-json --fix` first")
            return
        for old_key, new_key in changes:
            if new_key in projects:
                self.note(store, "keep-both", f"{new_key} already has settings; {old_key} kept")
            else:
                self.note(store, "rename-key", f"{old_key} -> {new_key}")
        if not self.live_files:
            self.note(store, "needs-live-files", f"{config.name} is in use: close Claude Code and "
                                                 "add --live-files")
            return
        if not self.apply:
            return
        for old_key, new_key in changes:
            if new_key not in projects:
                projects[new_key] = projects.pop(old_key)
        self._write(config, json.dumps(data, indent=2, ensure_ascii=False))

    # -- VS Code and forks ----------------------------------------------------

    def editor(self, name: str, user_dir: Path) -> None:
        storage = user_dir / "workspaceStorage"
        if not storage.is_dir():
            return
        for marker in sorted(storage.glob("*/workspace.json")):
            try:
                folder = json.loads(marker.read_text(encoding="utf-8")).get("folder", "")
            except (OSError, json.JSONDecodeError, AttributeError):
                continue
            old = from_uri(folder)
            new = remap(old, self.moves) if old else None
            if not new:
                continue
            if not os.path.isdir(new):
                self.note(name, "skip", f"{new} does not exist yet: move the folder first")
                continue
            source = marker.parent
            dest = storage / workspace_id(new)
            if source == dest:
                continue
            if not dest.exists():
                self.note(name, "copy", f"history of {old} -> {new}")
                if self.apply:
                    shutil.copytree(source, dest)
                    (dest / "workspace.json").write_text(
                        json.dumps({"folder": to_uri(new)}, indent=2), encoding="utf-8"
                    )
                    self.created.append(str(dest))
            else:
                count = sum(
                    self.copy_missing(source / sub, dest / sub)
                    for sub in ("chatSessions", "chatEditingSessions")
                    if (source / sub).is_dir()
                )
                if count:
                    self.note(name, "merge", f"chat history of {old} -> {new} ({count} files)")
        recent = user_dir / "globalStorage" / "storage.json"
        if recent.is_file():
            text = recent.read_text(encoding="utf-8")
            changed = text
            for old, new in self.moves:
                changed = re.sub(re.escape(to_uri(old)) + r'(?=["/])', lambda _m, n=new: to_uri(n),
                                 changed, flags=re.IGNORECASE)
            if changed != text:
                if not self.live_files:
                    self.note(name, "needs-live-files", f"recent folders list: close {name} and "
                                                        "add --live-files")
                else:
                    self.note(name, "rewrite", "recent folders list")
                    if self.apply:
                        self._write(recent, changed)

    def finish(self) -> dict:
        if self.apply and (self.created or self.backup.is_dir()):
            self.backup.mkdir(parents=True, exist_ok=True)
            (self.backup / "manifest.json").write_text(
                json.dumps({"moves": self.moves, "created": self.created,
                            "actions": self.actions}, indent=2),
                encoding="utf-8",
            )
        return {
            "applied": self.apply,
            "actions": self.actions,
            "backup": str(self.backup) if self.backup.is_dir() else None,
        }


def _fs_path(path: str) -> str:
    path = path.replace("/", "\\")
    return path[0].lower() + path[1:]


def to_uri(path: str) -> str:
    return "file:///" + quote(_fs_path(path).replace("\\", "/"), safe="/")


def from_uri(uri: str) -> str | None:
    if not isinstance(uri, str) or not uri.startswith("file:///"):
        return None
    return unquote(uri[len("file:///"):]).replace("/", "\\")


def workspace_id(path: str) -> str:
    """The id VS Code computes on Windows: md5(path + folder creation time in ms)."""
    info = os.stat(path)
    born = getattr(info, "st_birthtime_ns", info.st_ctime_ns) // 1_000_000
    return hashlib.md5(f"{_fs_path(path)}{born}".encode(), usedforsecurity=False).hexdigest()


def run(pairs, *, apply: bool = False, live_files: bool = False, home: Path | None = None,
        app_data: Path | None = None, backup_root: Path | None = None) -> dict:
    moves = load_moves(pairs)
    home = home or Path.home()
    if app_data is None and os.name == "nt" and os.environ.get("APPDATA"):
        app_data = Path(os.environ["APPDATA"])
    if backup_root is None:
        try:
            from navig.platform.paths import config_dir

            backup_root = config_dir() / "backups"
        except ImportError:  # standalone install
            backup_root = home / ".navig" / "backups"
    job = Run(moves, apply=apply, live_files=live_files, backup_root=backup_root)
    try:
        for profile in sorted(p for p in home.glob(".claude*") if (p / "projects").is_dir()):
            config = home / ".claude.json" if profile.name == ".claude" else profile / ".claude.json"
            job.claude(profile, config)
        if app_data is None:
            job.note("editors", "skip", "editor history is handled on Windows only")
        else:
            for name in EDITORS:
                job.editor(name, app_data / name / "User")
    except OSError as exc:
        job.note("files", "error", f"{exc}; what was copied so far is listed in the backup folder")
    return job.finish()
