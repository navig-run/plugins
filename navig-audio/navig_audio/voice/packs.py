"""Offline voice packs — the on-device model registry, download and storage.

:mod:`navig_audio.voice.local_tts` speaks only what is installed here; this module owns
which packs NAVIG ships metadata for and how they land on disk under
``<config>/voice/packs/``.

A pack is a **pre-converted Piper archive** from the sherpa-onnx project's ``tts-models``
release: the rhasspy/piper-voices voice, the metadata + tokens conversion that release
documents, its original ``MODEL_CARD``, and the espeak-ng phonemiser data it needs — one
self-contained artifact, so install is download → verify → extract, with no build step
and no extra Python dependency. Provenance and license stay with the original voice:
each :class:`PackSpec` records the model card's own license verbatim, because Piper
voices do not share one (CC-BY 4.0, CC0 and public domain all ship here).

Safety contract:

* downloads stream into a temp dir inside the packs root, are checked against the pinned
  SHA-256, and only then extracted and atomically renamed into place — a partial download
  or a half-extracted directory never becomes visible as an installed pack;
* a pack name must match :data:`_NAME_RE` and the joined path must resolve inside the
  packs root, so no name can read or write elsewhere;
* re-installing an intact pack is a no-op; a directory whose manifest cannot be read is
  quarantined (renamed aside), never silently deleted — a failed read must not become a
  destructive write;
* ``remove`` deletes only that pack's own directory, never a sibling.

Nothing here runs at synthesis time: offline policy means speaking fetches nothing —
a missing phonemiser is an error with an install hint, never a silent download.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from navig_sdk.host import config_dir

#: Connect + read timeout for one download, seconds.
_DOWNLOAD_TIMEOUT = 60
_CHUNK = 1024 * 256
#: A pack name: alphanumerics joined by single ``-``/``_`` runs. No dots, no separators
#: at the ends — a directory name with no traversal affordance in it.
_NAME_RE = re.compile(r"^[A-Za-z0-9]+(?:[-_][A-Za-z0-9]+)*$")
_INSTALL_LOCK = threading.Lock()
#: Name of the phonemiser directory every pack archive carries.
_ESPEAK_DIR = "espeak-ng-data"


class PackError(RuntimeError):
    """A pack cannot be installed, verified or removed — the message says what to do."""


@dataclass(frozen=True)
class PackSpec:
    """One downloadable offline voice, pinned: URL, SHA-256, size, license."""

    name: str  # on-disk directory and the ``voice`` id clients pass (``en_US-…-medium``)
    lang: str  # "en" | "fr" | "ru"
    display: str  # human name for tables (the corpus voice, e.g. "Siwis")
    gender: str
    url: str  # exact asset URL in the pinned release
    sha256: str  # of the archive at ``url`` — measured, not assumed
    bytes: int  # archive size, shown before the download is confirmed
    license: str  # verbatim from the voice's model card — they differ per voice
    license_url: str
    source: str  # where the voice and its model card live
    engine: str = "piper"
    sample_rate: int = 22050
    note: str = ""

    @property
    def voice_id(self) -> str:
        return self.name


#: NAVIG's three first-class languages, in ``CORE_LANGUAGES`` order. Pinned to the
#: sherpa-onnx ``tts-models`` release; SHA-256 measured from the archives themselves.
PACKS: tuple[PackSpec, ...] = (
    PackSpec(
        name="fr_FR-siwis-medium",
        lang="fr",
        display="Siwis",
        gender="female",
        url="https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models/vits-piper-fr_FR-siwis-medium.tar.bz2",
        sha256="375909aa30842b3a4efa10b1beb1d761af792960ae6873b4d53889f96c66195b",
        bytes=67207459,
        license="CC-BY 4.0",
        license_url="https://datashare.is.ed.ac.uk/handle/10283/2353",
        source="rhasspy/piper-voices fr/fr_FR/siwis/medium — MODEL_CARD: dataset licence CC-BY 4.0",
        note="French (France) female · medium · 22.05 kHz",
    ),
    PackSpec(
        name="ru_RU-denis-medium",
        lang="ru",
        display="Denis",
        gender="female",
        url="https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models/vits-piper-ru_RU-denis-medium.tar.bz2",
        sha256="efa4c18e0b5e32b81d1b6df36b9d312831e5d545200e27848ef926a4cd930300",
        bytes=67190991,
        license="CC0",
        license_url="https://github.com/OHF-Voice/voice-datasets",
        source="rhasspy/piper-voices ru/ru_RU/denis/medium — MODEL_CARD: dataset licence CC0",
        note="Russian (Russia) · medium · 22.05 kHz",
    ),
    PackSpec(
        name="en_US-ljspeech-medium",
        lang="en",
        display="LJ Speech",
        gender="female",
        url="https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models/vits-piper-en_US-ljspeech-medium.tar.bz2",
        sha256="3dfb4b759d8be032a4903a9538d128b0fda2a06ab1de6cbc2d93a97e2dd83dba",
        bytes=67169893,
        license="public domain",
        license_url="https://keithito.com/LJ-Speech-Dataset/",
        source="rhasspy/piper-voices en/en_US/ljspeech/medium — MODEL_CARD: dataset public domain",
        note="English (US) female · medium · 22.05 kHz",
    ),
)

_BY_NAME: dict[str, PackSpec] = {p.name: p for p in PACKS}


def packs_root() -> Path:
    """Where packs live: ``<config>/voice/packs`` (isolated by ``NAVIG_CONFIG_DIR``)."""
    return config_dir() / "voice" / "packs"


def registry() -> tuple[PackSpec, ...]:
    return PACKS


def get_pack(name: str) -> PackSpec:
    spec = _BY_NAME.get(str(name))
    if spec is None:
        raise PackError(f"unknown pack {name!r} (known: {', '.join(p.name for p in PACKS)})")
    return spec


def _checked_name(name: str) -> str:
    """The same name back, or :class:`PackError` — no traversal shape passes."""
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name) or len(name) > 80:
        raise PackError(f"invalid pack name {name!r}")
    return name


def pack_dir(name: str, *, root: Path | None = None) -> Path:
    """The pack's directory, guaranteed inside the packs root after resolution."""
    _checked_name(name)
    base = (root or packs_root()).resolve()
    target = (base / name).resolve()
    if target.parent != base:
        raise PackError(f"pack path escapes the packs directory: {name!r}")
    return target


def espeak_data_dir(pack: Path | str) -> Path:
    """The phonemiser directory inside an installed pack (each pack bundles its own)."""
    d = pack if isinstance(pack, Path) else pack_dir(str(pack))
    return d / _ESPEAK_DIR


# ── reading installed state ───────────────────────────────────────────────────


def _read_json(path: Path) -> dict[str, Any] | None:
    """The manifest, ``None`` when absent, empty or unreadable (never a default dict)."""
    try:
        raw = path.read_text(encoding="utf-8")
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError, OSError):
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def installed_manifest(name: str, *, root: Path | None = None) -> dict[str, Any] | None:
    return _read_json(pack_dir(name, root=root) / "manifest.json")


def _entry_present(base: Path, entry: dict[str, Any]) -> bool:
    """Cheap presence: exact size for a file, a populated directory for a tree.

    The visible directory only ever appears via one atomic rename of a fully written
    temp dir, so presence + size is enough for "installed"; :func:`verify` re-hashes.
    """
    name = str(entry.get("name") or "")
    if not name:
        return False
    p = base / name
    try:
        if entry.get("kind") == "tree":
            return p.is_dir() and any(p.iterdir())
        want = entry.get("bytes")
        return p.is_file() and (not isinstance(want, int) or p.stat().st_size == want)
    except OSError:
        return False


def is_installed(name: str, *, root: Path | None = None) -> bool:
    """True only for a manifest whose every recorded file is present and sized right.

    A half-written directory (no manifest, one file short) reads as *not installed* —
    a partial download must never count.
    """
    d = pack_dir(name, root=root)
    manifest = _read_json(d / "manifest.json")
    if not manifest:
        return False
    files = manifest.get("files")
    if not isinstance(files, list) or not files:
        return False
    return all(_entry_present(d, e) for e in files if isinstance(e, dict))


def installed_packs(*, root: Path | None = None) -> list[PackSpec]:
    """The registry packs installed here, in registry order."""
    return [p for p in PACKS if is_installed(p.name, root=root)]


def installed_names(*, root: Path | None = None) -> list[str]:
    return [p.name for p in installed_packs(root=root)]


# ── hashing / download / extract ──────────────────────────────────────────────


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(_CHUNK):
            h.update(chunk)
    return h.hexdigest()


def _tree_summary(d: Path) -> tuple[int, int, str]:
    """(file count, total bytes, digest over every path+hash) for the espeak tree."""
    count = total = 0
    h = hashlib.sha256()
    for p in sorted(d.rglob("*"), key=lambda x: x.relative_to(d).as_posix()):
        if not p.is_file():
            continue
        count += 1
        total += p.stat().st_size
        rel = p.relative_to(d).as_posix()
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        h.update(_sha256(p).encode("ascii"))
        h.update(b"\n")
    return count, total, h.hexdigest()


def _download(url: str, dest: Path, *, expect_sha256: str, expect_bytes: int,
              progress: Callable[[int, int], None] | None = None) -> None:
    """Stream ``url`` to ``dest``; verify size and SHA-256 before it counts.

    On any failure the partial file is removed, so nothing unverified is ever left
    where a later step could mistake it for the real thing.
    """
    tmp = dest.with_name(dest.name + ".part")
    got = ""
    size = 0
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "navig-audio/voice-packs"})
        with urllib.request.urlopen(req, timeout=_DOWNLOAD_TIMEOUT) as resp, tmp.open("wb") as out:
            total = int(resp.headers.get("Content-Length") or expect_bytes or 0)
            done = 0
            h = hashlib.sha256()
            while chunk := resp.read(_CHUNK):
                out.write(chunk)
                h.update(chunk)
                done += len(chunk)
                if progress is not None:
                    progress(done, total or done)
            got, size = h.hexdigest(), done
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        tmp.unlink(missing_ok=True)
        raise PackError(f"download failed for {url} — {exc}") from exc
    try:
        if expect_bytes and size != expect_bytes:
            raise PackError(
                f"size mismatch for {dest.name}: expected {expect_bytes:,} bytes, got {size:,} "
                "- the release may have changed; this install is pinned, refusing to continue"
            )
        if got != expect_sha256:
            raise PackError(
                f"checksum mismatch for {dest.name}: expected {expect_sha256}, got {got or 'nothing'} "
                "- refusing to install unverified audio"
            )
        tmp.replace(dest)
    except PackError:
        tmp.unlink(missing_ok=True)
        raise


def _member_is_plain(member: tarfile.TarInfo) -> bool:
    """A member a pre-3.12 interpreter may extract: no abs/``..`` path, no links, no devices."""
    parts = Path(member.name).parts
    if member.name.startswith("/") or ".." in parts:
        return False
    if member.issym() or member.islnk():
        return False
    return member.isfile() or member.isdir()


def _safe_extract(archive: Path, into: Path) -> None:
    """Extract a bzip2 tar so no member can land outside ``into``.

    3.12+ uses the stdlib ``data`` extraction filter; older Pythons (the plugin supports
    >=3.10) get an explicit member check — a symlink or ``../`` member never extracts.
    """
    try:
        with tarfile.open(archive, "r:bz2") as t:
            try:
                t.extractall(into, filter="data")
            except TypeError:  # Python < 3.12: no extraction filters
                bad = [m.name for m in t.getmembers() if not _member_is_plain(m)]
                if bad:
                    raise PackError(
                        f"refusing to extract {archive.name}: unsafe member {bad[0]!r}"
                    ) from None
                t.extractall(into)
    except (tarfile.TarError, OSError) as exc:
        raise PackError(f"could not extract {archive.name}: {exc}") from exc


def _flatten_single_top(d: Path) -> None:
    """The archives wrap everything in one ``vits-piper-<name>/`` dir — lift it."""
    entries = list(d.iterdir())
    if len(entries) != 1 or not entries[0].is_dir():
        raise PackError("the pack archive had an unexpected layout")
    top = entries[0]
    for child in list(top.iterdir()):
        child.rename(d / child.name)
    top.rmdir()


def _validate_pack_tree(d: Path, name: str) -> None:
    if not list(d.glob("*.onnx")):
        raise PackError(f"the archive for {name} contained no .onnx model")
    if not (d / "tokens.txt").is_file():
        raise PackError(f"the archive for {name} contained no tokens.txt")
    if not espeak_data_dir(d).is_dir():
        raise PackError(f"the archive for {name} contained no { _ESPEAK_DIR } (phonemiser data)")


def _quarantine(d: Path) -> Path:
    """Set an unreadable/broken pack dir aside instead of deleting it."""
    dest = d.with_name(f".{d.name}.quarantine-{int(time.time())}")
    d.rename(dest)
    return dest


# ── install / verify / remove ─────────────────────────────────────────────────


def install(name: str, *, root: Path | None = None,
            progress: Callable[[int, int], None] | None = None) -> Path:
    """Install ``name``: download → verify → extract → record, atomically. Idempotent.

    Returns the pack directory; raises :class:`PackError` with an actionable message.
    """
    spec = get_pack(name)
    with _INSTALL_LOCK:
        base = root or packs_root()
        base.mkdir(parents=True, exist_ok=True)
        dest = pack_dir(name, root=base)
        if is_installed(name, root=base):
            return dest
        if dest.exists():
            # Present but not installed = a previous partial run or a failed read.
            # Quarantine (rename), never blind-delete: evidence stays inspectable.
            try:
                _quarantine(dest)
            except OSError as exc:
                raise PackError(f"cannot replace the broken pack directory {dest}: {exc}") from exc
        tmp = Path(tempfile.mkdtemp(prefix=f".{name}.", dir=base))
        try:
            archive = tmp / f"{name}.tar.bz2"
            _download(spec.url, archive, expect_sha256=spec.sha256,
                      expect_bytes=spec.bytes, progress=progress)
            _safe_extract(archive, tmp)
            archive.unlink(missing_ok=True)
            _flatten_single_top(tmp)
            _validate_pack_tree(tmp, name)
            files = _manifest_files(tmp)
            manifest = {
                "name": spec.name,
                "lang": spec.lang,
                "voice_id": spec.voice_id,
                "engine": spec.engine,
                "url": spec.url,
                "sha256": spec.sha256,
                "bytes": spec.bytes,
                "license": spec.license,
                "license_url": spec.license_url,
                "source": spec.source,
                "sample_rate": spec.sample_rate,
                "files": files,
                "installed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            (tmp / "manifest.json").write_text(
                json.dumps(manifest, indent=1, sort_keys=True), encoding="utf-8"
            )
            try:
                tmp.rename(dest)
            except OSError:
                # A concurrent install won the race — accept its dir if it is intact.
                shutil.rmtree(tmp, ignore_errors=True)
                if not is_installed(name, root=base):
                    raise
                return dest
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    if not is_installed(name, root=base):
        raise PackError(f"{name} did not install cleanly — run it again")
    return dest


def _manifest_files(d: Path) -> list[dict[str, Any]]:
    """Record every extracted file: plain files with their hash, the espeak tree summary."""
    out: list[dict[str, Any]] = []
    for p in sorted(d.rglob("*"), key=lambda x: x.relative_to(d).as_posix()):
        if not p.is_file() or p.name == "manifest.json":
            continue
        rel = p.relative_to(d)
        if rel.parts and rel.parts[0] == _ESPEAK_DIR:
            continue  # summarised as one tree entry below
        out.append({"name": rel.as_posix(), "sha256": _sha256(p), "bytes": p.stat().st_size})
    tree = d / _ESPEAK_DIR
    if tree.is_dir():
        count, total, digest = _tree_summary(tree)
        out.append({"name": _ESPEAK_DIR, "kind": "tree", "files": count,
                    "bytes": total, "sha256": digest})
    return out


def verify(name: str, *, root: Path | None = None) -> list[str]:
    """Every problem with an installed pack (empty list = intact). Not installed → one line."""
    get_pack(name)
    d = pack_dir(name, root=root)
    manifest = _read_json(d / "manifest.json")
    if not manifest:
        return [f"{name} is not installed (navig voice packs install {name})"]
    files = manifest.get("files")
    if not isinstance(files, list) or not files:
        return ["manifest lists no files"]
    problems: list[str] = []
    for entry in files:
        if not isinstance(entry, dict):
            problems.append("manifest has a malformed file entry")
            continue
        pname = str(entry.get("name") or "?")
        p = d / pname
        if entry.get("kind") == "tree":
            if not p.is_dir():
                problems.append(f"missing: {pname}/")
                continue
            count, total, digest = _tree_summary(p)
            if count != entry.get("files") or total != entry.get("bytes"):
                problems.append(f"{pname}/ differs ({count} files, {total} bytes vs manifest)")
            elif digest != entry.get("sha256"):
                problems.append(f"{pname}/ checksum differs")
            continue
        if not p.is_file():
            problems.append(f"missing: {pname}")
            continue
        want_bytes = entry.get("bytes")
        if isinstance(want_bytes, int) and p.stat().st_size != want_bytes:
            problems.append(f"size differs: {pname}")
            continue
        want_sha = entry.get("sha256")
        if isinstance(want_sha, str) and want_sha and _sha256(p) != want_sha:
            problems.append(f"checksum differs: {pname}")
    if espeak_data_dir(d).is_dir() is False:
        problems.append(f"missing: {_ESPEAK_DIR}/ (phonemiser data)")
    return problems


def remove(name: str, *, root: Path | None = None) -> None:
    """Delete exactly this pack's directory — never a sibling, never outside the root."""
    get_pack(name)
    d = pack_dir(name, root=root)
    if not d.is_dir():
        raise PackError(f"{name} is not installed")
    base = (root or packs_root()).resolve()
    # Re-check the containment invariant right before the destructive act.
    if d.resolve().parent != base or d.resolve() == base:
        raise PackError(f"refusing to delete outside the packs directory: {d}")
    shutil.rmtree(d)


def total_installed_bytes(*, root: Path | None = None) -> int:
    n = 0
    for p in installed_packs(root=root):
        for e in (installed_manifest(p.name, root=root) or {}).get("files") or []:
            if isinstance(e, dict) and isinstance(e.get("bytes"), int):
                n += e["bytes"]
    return n


def fmt_bytes(n: int) -> str:
    """``67207459`` → ``"67.2 MB"`` (decimal, the size a download tab shows)."""
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f} MB"
    if n >= 1_000:
        return f"{n / 1_000:.1f} KB"
    return f"{n} B"
