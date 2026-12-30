"""Third-party art that is too large for git: fetched once, pinned by size and MD5.

A project lists what it wants in a small file (`assets.want`), `assets --resolve` turns that into a
lock file of exact URLs, sizes and checksums, and `assets` downloads whatever is missing into a
gitignored folder inside the Unity project. Nothing is trusted because of where it came from: a
file that does not match its pinned size and checksum is deleted and reported.

The resolver speaks the Poly Haven API (https://polyhaven.com, every asset CC0). Anything else is
wanted by its address (`"type": "url"`): the resolver downloads it once to measure it, and pins
it the same way. Such a file may be a zip archive whose `unpack` list names the members to take
out next to it; nothing else in the archive is ever written.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import zipfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .core import Context, HarnessError, Report, read_json

USER_AGENT = "navig-unity-assets/1"   # a generic client name; no project or personal detail
API = "https://api.polyhaven.com"
TEXTURE_MAPS = {"diff": "Diffuse", "nor_gl": "nor_gl", "rough": "Rough", "arm": "arm", "ao": "AO", "disp": "Displacement"}


def settings(ctx: Context) -> dict[str, Any] | None:
    """The project's `assets` config: {want, lock, root}. None when it declares no fetched assets."""
    block = ctx.config.get("assets")
    if not block:
        return None
    for key in ("lock", "root"):
        if not block.get(key):
            raise HarnessError(f"the project config's assets.{key} is missing")
    return block


def read_lock(ctx: Context) -> tuple[Path, list[dict[str, Any]]]:
    block = settings(ctx)
    if block is None:
        return ctx.repo, []
    lock = read_json(ctx.repo / block["lock"])
    if not isinstance(lock, dict) or not isinstance(lock.get("files"), list):
        raise HarnessError(f"{block['lock']} is missing or is not an asset lock", "create it with: navig unity assets --resolve")
    root = ctx.repo / block["root"]
    for entry in lock["files"]:
        rel = str(entry.get("path", ""))
        # A lock entry decides where a download is written, so it is never allowed to leave the root.
        if not rel or rel.startswith(("/", "\\")) or ".." in Path(rel).parts or ":" in rel:
            raise HarnessError(f"asset lock entry has an unsafe path: {rel!r}")
        if not isinstance(entry.get("bytes"), int) or not str(entry.get("md5", "")).strip() or not str(entry.get("url", "")).strip():
            raise HarnessError(f"asset lock entry for {rel} needs url, bytes and md5")
        for member in entry.get("unpack") or []:
            _check_member(rel, member)
    return root, lock["files"]


def _check_member(rel: str, member: Any) -> None:
    """A member taken out of an archive is written beside it under its own name, so the name must
    be a plain file name: no folders, no drive, nothing that climbs out."""
    name = str(member)
    if not name or name in (".", "..") or any(mark in name for mark in ("/", "\\", ":")) or name != Path(name).name:
        raise HarnessError(f"asset lock entry for {rel} unpacks an unsafe member name: {member!r}")


MAX_MEMBER_BYTES = 256 * 1024 * 1024


def unpack(entry: dict[str, Any], root: Path) -> None:
    """Takes the named members out of a downloaded archive, next to it. Idempotent."""
    members = entry.get("unpack") or []
    if not members:
        return
    archive = root / entry["path"]
    try:
        with zipfile.ZipFile(archive) as bundle:
            for member in members:
                _check_member(entry["path"], member)
                try:
                    info = bundle.getinfo(member)
                except KeyError as exc:
                    raise HarnessError(f"{entry['path']} has no member {member!r}") from exc
                if info.file_size > MAX_MEMBER_BYTES:
                    raise HarnessError(f"{entry['path']}: member {member!r} is larger than {MAX_MEMBER_BYTES // (1024 * 1024)} MB")
                target = archive.parent / member
                if target.is_file() and target.stat().st_size == info.file_size:
                    continue
                partial = target.with_name(target.name + ".part")
                with bundle.open(info) as source, partial.open("wb") as out:
                    for chunk in iter(lambda: source.read(1 << 20), b""):
                        out.write(chunk)
                partial.replace(target)
    except zipfile.BadZipFile as exc:
        raise HarnessError(f"{entry['path']} is pinned as an archive but is not a zip file") from exc


def _unpacked(entry: dict[str, Any], root: Path) -> bool:
    folder = (root / entry["path"]).parent
    return all((folder / str(member)).is_file() for member in entry.get("unpack") or [])


def md5_of(path: Path) -> str:
    digest = hashlib.md5()  # noqa: S324 - an integrity pin published by the source, not a security boundary
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def missing(ctx: Context, *, verify: bool = False) -> list[dict[str, Any]]:
    """Lock entries that are absent or the wrong size (or, with verify, the wrong checksum)."""
    root, files = read_lock(ctx)
    absent = []
    for entry in files:
        path = root / entry["path"]
        if not path.is_file() or path.stat().st_size != entry["bytes"] or (verify and md5_of(path) != entry["md5"]):
            absent.append(entry)
        elif not _unpacked(entry, root):
            unpack(entry, root)   # the archive is here and matches its pin: only its members are missing
    return absent


def _get(url: str, timeout: float) -> Any:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})  # noqa: S310 - URLs come from the pinned lock
    return urllib.request.urlopen(request, timeout=timeout)  # noqa: S310


def download(entry: dict[str, Any], root: Path, *, timeout: float = 60.0, attempts: int = 3) -> None:
    """Downloads one file next to its destination and moves it into place only when it matches."""
    target = root / entry["path"]
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".part")
    last = ""
    for attempt in range(attempts):
        try:
            digest = hashlib.md5()  # noqa: S324
            size = 0
            with _get(entry["url"], timeout) as response, partial.open("wb") as out:
                for chunk in iter(lambda: response.read(1 << 20), b""):
                    out.write(chunk)
                    digest.update(chunk)
                    size += len(chunk)
            if size != entry["bytes"] or digest.hexdigest() != entry["md5"]:
                partial.unlink(missing_ok=True)
                raise HarnessError(
                    f"{entry['path']} does not match its pin (got {size} bytes, md5 {digest.hexdigest()[:12]}; "
                    f"expected {entry['bytes']} bytes, md5 {entry['md5'][:12]})",
                    "the source changed the file; pin it again with: navig unity assets --resolve",
                )
            partial.replace(target)
            unpack(entry, root)
            return
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last = str(exc)
            partial.unlink(missing_ok=True)
            if attempt + 1 < attempts:
                time.sleep(2 * (attempt + 1))
    raise HarnessError(f"could not download {entry['path']}: {last}", "check the network, then run: navig unity assets")


def fetch(ctx: Context, report: Report, *, verify: bool = False) -> bool:
    started = time.monotonic()
    done = 0
    try:
        if settings(ctx) is None:
            report.step("assets", "passed", 0.0, "this project fetches no assets")
            return True
        root, files = read_lock(ctx)
        todo = missing(ctx, verify=verify)
        total = sum(entry["bytes"] for entry in todo)
        for index, entry in enumerate(todo, 1):
            print(f"  [{index}/{len(todo)}] {entry['path']} ({entry['bytes'] / 1e6:.1f} MB)", flush=True)
            download(entry, root)
            done += entry["bytes"]
    except HarnessError as exc:
        report.step("assets", "failed", time.monotonic() - started, str(exc), exc.hint or "")
        return False
    report.step("assets", "passed", time.monotonic() - started,
                f"{len(files)} files present, {len(todo)} fetched ({done / 1e6:.0f} of {total / 1e6:.0f} MB)")
    return True


def ensure(ctx: Context, report: Report) -> bool:
    """For builds: the pinned art is there, or is fetched now. A build without it would succeed
    and ship a different-looking app, and stopping to make the operator run one more command
    for files whose exact bytes are already pinned helps nobody. `NAVIG_UNITY_NO_FETCH=1` keeps
    the build from touching the network: it then stops and names the command, as before."""
    try:
        if settings(ctx) is None or not missing(ctx):
            return True
    except HarnessError as exc:
        report.step("assets", "failed", 0.0, str(exc), exc.hint or "")
        return False
    if os.environ.get("NAVIG_UNITY_NO_FETCH", "").strip() not in ("", "0"):
        return check(ctx, report)
    return fetch(ctx, report)


def check(ctx: Context, report: Report) -> bool:
    """Fails, with the command that fixes it, when a pinned file is not there. Downloads nothing."""
    try:
        if settings(ctx) is None:
            return True
        absent = missing(ctx)
    except HarnessError as exc:
        report.step("assets", "failed", 0.0, str(exc), exc.hint or "")
        return False
    if not absent:
        return True
    size = sum(entry["bytes"] for entry in absent)
    report.step("assets", "blocked", 0.0, f"{len(absent)} pinned asset file(s) are not downloaded ({size / 1e6:.0f} MB)",
                "run: navig unity assets")
    return False


# ---- pinning -----------------------------------------------------------------------------


def _api(path: str) -> Any:
    try:
        with _get(f"{API}/{path}", 60.0) as response:
            return json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        raise HarnessError(f"could not read {API}/{path}: {exc}") from exc


def _entry(path: str, node: dict[str, Any]) -> dict[str, Any]:
    return {"path": path, "url": node["url"], "bytes": int(node["size"]), "md5": node["md5"]}


def resolve_one(want: dict[str, Any], files: dict[str, Any]) -> list[dict[str, Any]]:
    """Lock entries for one wanted asset, from the source's own file listing."""
    name, resolution = want["asset"], want.get("res", "1k")
    kind = want.get("type", "model")
    entries: list[dict[str, Any]] = []
    try:
        if kind == "model":
            fbx = files["fbx"][resolution]["fbx"]
            entries.append(_entry(f"{name}/{name}.fbx", fbx))
            for rel, node in sorted(fbx.get("include", {}).items()):
                entries.append(_entry(f"{name}/{rel}", node))
        elif kind == "texture":
            for short in want.get("maps", ["diff", "nor_gl", "rough"]):
                node = files[TEXTURE_MAPS[short]][resolution][want.get("format", "jpg")]
                entries.append(_entry(f"{name}/{name}_{short}_{resolution}.{want.get('format', 'jpg')}", node))
        elif kind == "hdri":
            node = files["tonemapped"] if want.get("format", "jpg") == "jpg" else files["hdri"][resolution]["hdr"]
            entries.append(_entry(f"{name}/{name}.{want.get('format', 'jpg')}", node))
        else:
            raise HarnessError(f"asset '{name}' has an unknown type '{kind}' (model, texture, hdri or url)")
    except KeyError as exc:
        raise HarnessError(f"the source has no {exc} for '{name}' at {resolution}") from exc
    return entries


def resolve_url(want: dict[str, Any]) -> dict[str, Any]:
    """Pins a file wanted by its address: downloaded once here to learn its size and checksum."""
    name, url = str(want.get("asset", "")), str(want.get("url", ""))
    if not name or not url.startswith("https://"):
        raise HarnessError(f"a url asset needs a name and an https address (got {name!r})")
    file_name = url.rsplit("/", 1)[-1].split("?", 1)[0] or name
    digest = hashlib.md5()  # noqa: S324 - an integrity pin, not a security boundary
    size = 0
    try:
        with _get(url, 120.0) as response:
            for chunk in iter(lambda: response.read(1 << 20), b""):
                digest.update(chunk)
                size += len(chunk)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise HarnessError(f"could not read {url}: {exc}") from exc
    if size == 0:
        raise HarnessError(f"{url} returned an empty file")
    entry: dict[str, Any] = {"path": f"{name}/{file_name}", "url": url, "bytes": size, "md5": digest.hexdigest()}
    for key in ("unpack", "license"):
        if want.get(key):
            entry[key] = want[key]
    for member in entry.get("unpack") or []:
        _check_member(entry["path"], member)
    return entry


def resolve(ctx: Context) -> int:
    """Rewrites the lock from the want list. Returns the number of pinned files."""
    block = settings(ctx)
    if block is None or not block.get("want"):
        raise HarnessError("the project config has no assets.want file to resolve")
    wanted = read_json(ctx.repo / block["want"])
    if not isinstance(wanted, dict) or not isinstance(wanted.get("assets"), list):
        raise HarnessError(f"{block['want']} must be an object with an 'assets' list")
    entries: list[dict[str, Any]] = []
    for want in wanted["assets"]:
        if want.get("type") == "url":
            entries.append(resolve_url(want))
        else:
            entries += resolve_one(want, _api("files/" + want["asset"]))
    paths = [entry["path"] for entry in entries]
    if len(paths) != len(set(paths)):
        raise HarnessError("two wanted assets resolve to the same file path")
    lock = {
        "v": 1,
        "source": "https://polyhaven.com, and the addresses of entries that carry their own license",
        "license": "CC0 1.0 (public domain)",
        "files": sorted(entries, key=lambda entry: entry["path"]),
    }
    (ctx.repo / block["lock"]).write_text(json.dumps(lock, indent=2) + "\n", encoding="utf-8", newline="\n")
    return len(entries)
