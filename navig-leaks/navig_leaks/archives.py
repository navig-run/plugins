"""Archive adapters with hard limits.

WHAT EACH BACKEND ACTUALLY PROMISES (measured, not assumed)
-----------------------------------------------------------
ZIP      `ZipExtFile` streams a member: constant memory, forward-only, no seek.
TAR.GZ   `tarfile` in `r|*` mode streams: constant memory, forward-only. `r:gz` does NOT
         stream — it indexes the whole member table first.
GZ       `gzip.open` streams: constant memory.
7Z       `py7zr` has no forward-only member reader for solid archives. It must unpack to
         disk first. This adapter therefore extracts ONE member to an owner-only
         temporary directory beside the container and streams that file; a solid archive
         forces extraction of the folder it belongs to, which is a real cost and is
         documented rather than hidden (docs/LIMITS.md).
RAR      `rarfile` shells out to `unrar`/`bsdtar`; `RarFile.open()` streams when a
         backend binary is present. Without one, the member is reported unsupported
         instead of silently skipped.

WHAT IS REFUSED, AND WHY EACH ONE IS A REAL ATTACK
--------------------------------------------------
  traversal      `../../etc/passwd` or `C:\\Windows\\x` inside a member name
  symlink escape a tar entry whose link target leaves the extraction root
  bombs          a member whose declared ratio exceeds the cap (a 40 KB file that
                 expands to 4 GB is not data, it is a denial of service)
  oversized      a member beyond `max_member_bytes`
  nesting        archives inside archives beyond `max_archive_depth`
  entries        more than `max_archive_entries` members
"""

from __future__ import annotations

import bz2
import gzip
import lzma
import os
import shutil
import stat
import tarfile
import tempfile
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO

from .errors import ArchiveError, LimitExceeded, UnsafePath

if TYPE_CHECKING:
    from collections.abc import Iterator

ZIP_EXT = {".zip", ".zipx", ".cbz"}
TAR_EXT = {".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz", ".tbz2", ".tar.xz", ".txz"}
GZ_EXT = {".gz"}          # single-file gzip, not .tar.gz
BZ2_EXT = {".bz2"}
XZ_EXT = {".xz"}
SEVEN_EXT = {".7z"}
RAR_EXT = {".rar"}

_ARCHIVE_SUFFIXES = ZIP_EXT | TAR_EXT | GZ_EXT | BZ2_EXT | XZ_EXT | SEVEN_EXT | RAR_EXT

# Windows reserved names, checked per path segment of a member name.
_RESERVED = {"con", "prn", "aux", "nul"} | {f"com{i}" for i in range(1, 10)} | {
    f"lpt{i}" for i in range(1, 10)
}


@dataclass(slots=True)
class ArchiveLimits:
    max_member_bytes: int = 2 * 1024**3
    max_depth: int = 2
    max_entries: int = 200_000
    max_compression_ratio: int = 200


@dataclass(slots=True)
class Member:
    archive: Path
    name: str
    size: int
    compressed_size: int | None = None
    index: int = 0
    depth: int = 0
    reason: str = ""
    _opener: object = field(default=None, repr=False)

    @property
    def suffix(self) -> str:
        return Path(self.name).suffix.lower()

    def open_stream(self) -> BinaryIO:
        if self._opener is None:
            raise ArchiveError(f"no reader for {self.name}")
        return self._opener()  # type: ignore[operator]


def archive_kind(path: Path) -> str | None:
    name = path.name.lower()
    for suffix in sorted(_ARCHIVE_SUFFIXES, key=len, reverse=True):
        if name.endswith(suffix):
            if suffix in GZ_EXT and any(name.endswith(t) for t in (".tar.gz", ".tgz")):
                return "tar"
            if suffix in ZIP_EXT:
                return "zip"
            if suffix in TAR_EXT:
                return "tar"
            if suffix in GZ_EXT:
                return "gz"
            if suffix in BZ2_EXT:
                return "bz2"
            if suffix in XZ_EXT:
                return "xz"
            if suffix in SEVEN_EXT:
                return "7z"
            if suffix in RAR_EXT:
                return "rar"
    return None


def is_archive(path: Path) -> bool:
    return archive_kind(path) is not None


def volume_index(path: Path) -> int | None:
    """`.001`..`.044` style multi-volume index, or None."""
    name = path.name
    if len(name) > 4 and name[-4] == "." and name[-3:].isdigit():
        return int(name[-3:])
    return None


def volume_base(path: Path) -> Path | None:
    index = volume_index(path)
    if index is None or index != 1:
        return None
    return path.with_name(path.name[:-4])


def safe_member_name(name: str) -> str:
    """Reject a member name that would escape the extraction root. Returns the reason."""
    if not name or "\x00" in name:
        return "empty or NUL-containing member name"
    normalized = name.replace("\\", "/")
    if normalized.startswith("/"):
        return "absolute member path"
    if len(normalized) > 1 and normalized[1] == ":":
        return "member path carries a drive letter"
    parts = [p for p in normalized.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        return "member path contains '..'"
    if not parts:
        return "member path is empty"
    for part in parts:
        stem = part.split(".")[0].lower()
        if stem in _RESERVED:
            return f"member path uses the reserved name '{stem}'"
        if any(ch in part for ch in '<>:"|?*'):
            return "member path contains characters illegal on Windows"
    return ""


@contextmanager
def open_archive(path: Path, limits: ArchiveLimits, depth: int = 0,
                 password: str | None = None) -> Iterator[list[Member]]:
    """List the members of an archive. Does not extract anything."""
    kind = archive_kind(path)
    if kind is None:
        raise ArchiveError(f"{path} is not a supported archive")
    members: list[Member] = []
    if kind == "zip":
        with zipfile.ZipFile(path) as zf:
            for index, info in enumerate(zf.infolist()):
                if info.is_dir():
                    continue
                reason = _member_guard(info.filename, info.file_size, info.compress_size,
                                       limits, index)
                members.append(Member(path, info.filename, info.file_size,
                                      info.compress_size, index, depth, reason,
                                      _opener=_zip_opener(zf.filename, info.filename, password)))
    elif kind == "tar":
        with tarfile.open(path, mode="r|*") as tf:
            for index, info in enumerate(tf):
                if not info.isfile():
                    continue
                if info.issym() or info.islnk():
                    continue
                reason = _member_guard(info.name, info.size, None, limits, index)
                members.append(Member(path, info.name, info.size, None, index, depth, reason,
                                      _opener=_tar_opener(path, info.name)))
    elif kind in {"gz", "bz2", "xz"}:
        name = path.name
        for suffix in (".gz", ".bz2", ".xz"):
            if name.lower().endswith(suffix):
                name = name[: -len(suffix)]
                break
        size = path.stat().st_size
        members.append(Member(path, name, size, size, 0, depth, "",
                              _opener=_plain_opener(path, kind)))
    elif kind == "7z":
        members.extend(_seven_members(path, limits, depth, password))
    elif kind == "rar":
        members.extend(_rar_members(path, limits, depth, password))
    if len(members) > limits.max_entries:
        raise LimitExceeded(
            f"{path} declares {len(members)} members, above the "
            f"{limits.max_entries} entry cap"
        )
    yield members


def _member_guard(name: str, size: int, compressed: int | None,
                  limits: ArchiveLimits, index: int) -> str:
    reason = safe_member_name(name)
    if reason:
        return reason
    if size > limits.max_member_bytes:
        return f"member is {size} bytes, above the {limits.max_member_bytes} cap"
    if compressed and compressed > 0 and size / compressed > limits.max_compression_ratio:
        return (f"member declares a {size / compressed:.0f}:1 expansion ratio, "
                f"above the {limits.max_compression_ratio}:1 bomb guard")
    return ""


def _zip_opener(archive: str, member: str, password: str | None = None):  # noqa: ANN202
    def _open() -> BinaryIO:
        zf = zipfile.ZipFile(archive)
        try:
            return zf.open(member, pwd=password.encode() if password else None)  # type: ignore[return-value]
        except Exception:
            zf.close()
            raise

    return _open


def _tar_opener(archive: Path, member: str):  # noqa: ANN202 - closure
    def _open() -> BinaryIO:
        # Not a context manager on purpose: the caller owns this stream and closes it
        # when the member has been consumed (see ingest._process_archive).
        tf = tarfile.open(archive, mode="r|*")  # noqa: SIM115
        for info in tf:
            if info.name == member and info.isfile():
                extracted = tf.extractfile(info)
                if extracted is None:
                    raise ArchiveError(f"{member} has no readable stream")
                return extracted
        raise ArchiveError(f"{member} disappeared while streaming {archive}")

    return _open


def _plain_opener(path: Path, kind: str):  # noqa: ANN202 - closure
    def _open() -> BinaryIO:
        if kind == "gz":
            return gzip.open(path, "rb")
        if kind == "bz2":
            return bz2.open(path, "rb")
        return lzma.open(path, "rb")

    return _open


def _seven_members(path: Path, limits: ArchiveLimits, depth: int,
                   password: str | None = None) -> list[Member]:
    try:
        import py7zr  # noqa: PLC0415
    except Exception as exc:  # pragma: no cover - optional dependency
        raise ArchiveError(
            "7z support needs the optional dependency: pip install 'navig-leaks[archives]'"
        ) from exc

    members: list[Member] = []
    try:
        archive = py7zr.SevenZipFile(path, mode="r", password=password)
    except Exception as exc:
        raise _encryption_error(path, exc) from exc
    with archive as zf:
        if getattr(zf, "password_protected", False) and not password:
            # Fail fast with the fix, instead of listing members and then failing on
            # every extraction with a bare `PasswordRequired`.
            raise ArchiveError(
                f"{path.name} is an encrypted archive (AES) and no password was supplied. "
                "Provide one through a key source: NAVIG_LEAKS_ARCHIVE_PASSWORD or "
                "`add --archive-password-stdin` — never on the command line."
            )
        infos = zf.list()
        for index, info in enumerate(infos):
            if info.is_directory:
                continue
            reason = _member_guard(info.filename, int(info.uncompressed or 0),
                                   int(info.compressed or 0) or None, limits, index)
            members.append(Member(path, info.filename, int(info.uncompressed or 0),
                                  int(info.compressed or 0) or None, index, depth, reason,
                                  _opener=_seven_opener(path, info.filename, limits, password)))
    return members


def _seven_opener(archive: Path, member: str, limits: ArchiveLimits,
                  password: str | None = None):  # noqa: ANN202
    """7z cannot stream a member. Extract this one member to an owner-only temp dir."""
    def _open() -> BinaryIO:
        import py7zr  # noqa: PLC0415

        temp_dir = Path(tempfile.mkdtemp(prefix="navig-leaks-7z-"))
        try:
            os.chmod(temp_dir, 0o700)
        except OSError:
            pass
        try:
            with py7zr.SevenZipFile(archive, mode="r", password=password) as zf:
                zf.extract(path=temp_dir, targets=[member])
        except Exception as exc:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise _encryption_error(archive, exc) from exc
        target = temp_dir / member
        if not target.is_file():
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise ArchiveError(f"{member} was not extracted from {archive}")
        # The caller's reader closes and the temp dir is removed by `member_temp_cleanup`.
        # noqa is separate from the reason: ruff needs the directive to be the only
        # trailing comment it parses.
        handle = open(target, "rb")  # noqa: SIM115
        _TEMP_DIRS[id(handle)] = temp_dir
        return handle

    return _open


_TEMP_DIRS: dict[int, Path] = {}


def release_temp(handle: BinaryIO) -> None:
    """Delete the extraction directory created for a 7z member, if any."""
    directory = _TEMP_DIRS.pop(id(handle), None)
    if directory:
        shutil.rmtree(directory, ignore_errors=True)


_RAR_BACKENDS = (
    ("UNRAR_TOOL", ("unrar.exe", "unrar")),
    ("UNAR_TOOL", ("unar.exe", "unar")),
    ("BSDTAR_TOOL", ("bsdtar.exe", "bsdtar", "tar.exe", "tar")),
    ("SEVENZIP_TOOL", ("7z.exe", "7z", "7za.exe", "7za")),
)


def configure_rar_backend() -> str:
    """Point `rarfile` at any extractor that exists on this machine.

    `rarfile` is a wrapper around an external tool and its default is `unrar`. 7-Zip and
    bsdtar both read RAR, and 7-Zip is present on most Windows boxes — so the honest
    behaviour is to find one, not to insist on the one whose licence forbids bundling.
    Returns the backend that was configured, or "" when none was found.
    """
    try:
        import shutil  # noqa: PLC0415

        import rarfile  # noqa: PLC0415
    except Exception:  # pragma: no cover - optional dependency
        return ""
    for attribute, candidates in _RAR_BACKENDS:
        for candidate in candidates:
            found = shutil.which(candidate)
            if found:
                try:
                    setattr(rarfile, attribute, found)
                except Exception:  # noqa: S112  # a backend that refuses the attribute is skipped
                    continue
                return f"{attribute}={found}"
    return ""


def _rar_members(path: Path, limits: ArchiveLimits, depth: int,
                 password: str | None = None) -> list[Member]:
    try:
        import rarfile  # noqa: PLC0415
    except Exception as exc:  # pragma: no cover - optional dependency
        raise ArchiveError(
            "RAR support needs the optional dependency: pip install 'navig-leaks[archives]'"
        ) from exc
    if not configure_rar_backend():
        raise ArchiveError(
            "no RAR extractor was found (looked for unrar, unar, bsdtar, 7z). "
            "Install one of them, or convert the archive to ZIP/7z."
        )
    members: list[Member] = []
    try:
        with rarfile.RarFile(path, pwd=password) as rf:
            for index, info in enumerate(rf.infolist()):
                if info.isdir():
                    continue
                reason = _member_guard(info.filename, info.file_size,
                                       getattr(info, "compress_size", None), limits, index)
                members.append(Member(path, info.filename, info.file_size,
                                      getattr(info, "compress_size", None), index, depth,
                                      reason, _opener=_rar_opener(path, info.filename, password)))
    except Exception as exc:
        raise ArchiveError(f"cannot read RAR {path}: {exc}") from exc
    return members


def _rar_opener(archive: Path, member: str, password: str | None = None):  # noqa: ANN202
    def _open() -> BinaryIO:
        import rarfile  # noqa: PLC0415

        rf = rarfile.RarFile(archive, pwd=password)
        return rf.open(member)  # type: ignore[return-value]

    return _open


_ENCRYPTION_MARKERS = ("password", "encrypted", "crypto")


def _encryption_error(path: Path, exc: BaseException) -> ArchiveError:
    """Encrypted archives are refused unless a key was supplied — and the message says
    which key, not just "failed"."""
    text = f"{type(exc).__name__} {exc}".lower()
    if any(marker in text for marker in _ENCRYPTION_MARKERS):
        return ArchiveError(
            f"{path.name} is an encrypted archive and no password was supplied. "
            "Pass one through a key source: NAVIG_LEAKS_ARCHIVE_PASSWORD, or "
            "`add --archive-password-stdin` (never on the command line)."
        )
    return ArchiveError(f"cannot read {path.name}: {exc}")


def looks_like_special_file(path: Path) -> bool:
    """Devices, FIFOs and sockets are not corpus files."""
    try:
        mode = path.lstat().st_mode
    except OSError:
        return True
    if stat.S_ISLNK(mode):
        return False  # symlinks are followed only if the target stays inside the root
    return not (stat.S_ISREG(mode) or stat.S_ISDIR(mode))


def resolve_inside(root: Path, candidate: Path) -> Path | None:
    """Real path of `candidate` when it stays inside `root`, else None (symlink escape)."""
    try:
        real_root = root.resolve(strict=False)
        real = candidate.resolve(strict=False)
    except OSError:
        return None
    if real == real_root or real_root in real.parents:
        return real
    return None


def refused_archive_reason(path: Path) -> str | None:
    """Cheap pre-checks before spending a read on the archive."""
    if not path.is_file():
        return f"{path} is not a file"
    if path.stat().st_size == 0:
        return f"{path} is empty"
    kind = archive_kind(path)
    if kind is None:
        return None
    if kind == "7z":
        try:
            import py7zr  # noqa: F401, PLC0415
        except Exception:
            return "7z support is not installed (pip install 'navig-leaks[archives]')"
    if kind == "rar":
        try:
            import rarfile  # noqa: F401, PLC0415

            rarfile.tool_setup()  # type: ignore[attr-defined]
        except Exception:
            return "RAR support needs an unrar backend (pip install 'navig-leaks[archives]' and unrar)"
    return None


def ensure_safe_output(directory: Path) -> None:
    if not directory.exists():
        directory.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass
    if directory.is_symlink():
        raise UnsafePath(f"refusing to extract into a symlinked directory: {directory}")
