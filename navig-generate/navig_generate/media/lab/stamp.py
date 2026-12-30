"""Provenance: mark generated images as AI-made, in metadata people and tools can read.

One run writes four things with ExifTool (the binary ``navig exif`` also uses):

* ``DigitalSourceType`` = the IPTC news code ``trainedAlgorithmicMedia`` — the standard
  "made by an algorithm trained on media" flag image tools look for;
* ``Comment``: who made it, with what provider and prompt hash, and when — each only when it is
  known (the command line, or the file's ``<name>.json`` sidecar); the day of the stamp is
  ``stamped=``, never passed off as the day the picture was made;
* ``Description``: the alt text, when one is given;
* ``Software``: navig.

**This is a label, not a signature.** Anyone can write or remove these tags — no C2PA
claim is made, and the command says so in its own output. Every file it touches is
re-read afterwards and the written values are checked: a stamp that was not written is
reported as failed, never as done.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .common import LabError

# IPTC Digital Source Type: an algorithm trained on media created it.
AI_SOURCE = "http://cv.iptc.org/newscodes/digitalsourcetype/trainedAlgorithmicMedia"
SOFTWARE = "navig"
READ_TAGS = ("DigitalSourceType", "Comment", "Description", "Software")
# WebP and TIFF have no native comment exiftool can write (measured with exiftool 13.59: the
# write exits 0 and `Comment` reads back empty), so the provenance line is also written to
# XMP, which every supported format carries. Read by its full name so an older EXIF
# UserComment already in the file cannot answer for it.
XMP_COMMENT = "XMP-exif:UserComment"


@dataclass
class StampEntry:
    path: str
    applied: list[str]
    verified: dict[str, str]
    failed: list[str]
    from_sidecar: bool = False   # provider/prompt/created were read from the file's .json sidecar

    @property
    def ok(self) -> bool:
        return bool(self.applied) and not self.failed

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class StampResult:
    entries: list[StampEntry]
    note: str = ("label only: these tags are writable and removable by anyone — "
                 "this is attribution, not a cryptographic signature")

    @property
    def ok(self) -> bool:
        return all(e.ok for e in self.entries)

    def to_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "note": self.note, "entries": [asdict(e) for e in self.entries]}


def _exe() -> str:
    exe = shutil.which("exiftool")
    if not exe:
        raise LabError("exiftool is not on PATH — metadata stamps need it "
                       "(scoop install exiftool / apt install libimage-exiftool-perl)")
    return exe


def _run(args: list[str]) -> subprocess.CompletedProcess:
    """Run exiftool with every argument in a UTF-8 argfile (``-@``).

    On Windows the command line goes through the ANSI code page, so non-Latin text in argv
    reaches exiftool mangled (measured: ``Café Жар`` was written as ``Cafe ???``). An argfile
    is read as bytes, and ``-charset filename=utf8`` makes exiftool decode the paths in it as UTF-8 too.
    """
    import tempfile  # noqa: PLC0415

    if any("\n" in a or "\r" in a for a in args):
        raise LabError("metadata values must be single lines")
    with tempfile.TemporaryDirectory(prefix="navig-stamp-") as td:
        argfile = Path(td) / "args.txt"
        argfile.write_text("\n".join(["-charset", "filename=utf8", *args]) + "\n", encoding="utf-8")
        return subprocess.run([_exe(), "-@", str(argfile)], capture_output=True,  # noqa: S603
                              text=True, encoding="utf-8", errors="replace", timeout=120, check=False)


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _read(path: Path) -> dict[str, str]:
    proc = _run(["-s", "-a", *[f"-{t}" for t in READ_TAGS], f"-{XMP_COMMENT}", str(path)])
    out: dict[str, str] = {}
    for line in (proc.stdout or "").splitlines():
        if ":" in line:
            key, _, value = line.partition(":")
            out[key.strip()] = value.strip()
    # The XMP copy prints as `UserComment`; a file with no native comment is still labelled.
    if not out.get("Comment") and out.get("UserComment"):
        out["Comment"] = out["UserComment"]
    return out


def prompt_hash(prompt: str | None) -> str | None:
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:12] if prompt else None


def comment_for(*, provider: str | None, prompt: str | None, note: str | None = None,
                created: str | None = None) -> str:
    """The provenance line. Only what is known goes in: no ``provider=unknown`` filler, and
    the creation day only when a record says so — the stamp's own day is ``stamped=``."""
    import datetime  # noqa: PLC0415

    parts = ["AI-generated"]
    if note and _one_line(note):
        parts = [_one_line(note)[:120]]
    if provider and _one_line(provider):
        parts.append(f"provider={_one_line(provider)[:60]}")
    h = prompt_hash(prompt)
    if h:
        parts.append(f"prompt-sha256={h}")
    if created and _one_line(created):
        parts.append(f"created={_one_line(created)[:32]}")
    parts.append(f"stamped={datetime.date.today().isoformat()}")
    return "navig: " + "; ".join(parts)  # exiftool writes an iTXt chunk for non-Latin-1 text


def _known(path: Path, provider: str | None, prompt: str | None) -> tuple[str | None, str | None, str | None, bool]:
    """(provider, prompt, created, read from the sidecar) — what is given wins, a sidecar fills
    the gaps (the same ``<name>.json`` record ``navig generate ingest`` reads)."""
    side = load_sidecar(path) or {}
    def text(*keys):
        for k in keys:
            v = side.get(k)
            if isinstance(v, (str, int, float)) and str(v).strip():
                return str(v).strip()
        return None
    got_provider = provider or text("provider")
    got_prompt = prompt or text("prompt")
    created = text("created", "created_at", "date")
    used = bool((not provider and text("provider")) or (not prompt and text("prompt")) or created)
    return got_provider, got_prompt, created, used


def stamp(paths: list[Path | str], *, alt: str | None = None, provider: str | None = None,
          prompt: str | None = None, note: str | None = None) -> StampResult:
    if not paths:
        raise LabError("give at least one image file")
    if alt is not None:
        alt = _one_line(alt)        # one tag value; a newline would end the argfile line
        if len(alt) < 3 or len(alt) > 4000:
            raise LabError("alt text must be 3–4000 characters")
    entries: list[StampEntry] = []
    for given in paths:
        path = Path(given)
        if not path.is_file():
            entries.append(StampEntry(str(path), [], {}, ["file not found"]))
            continue
        # Per file: each picture's own record, never one batch-wide guess.
        f_provider, f_prompt, f_created, from_sidecar = _known(path, provider, prompt)
        comment = comment_for(provider=f_provider, prompt=f_prompt, note=note, created=f_created)
        args = ["-overwrite_original", f"-DigitalSourceType={AI_SOURCE}", f"-Comment={comment}",
                f"-{XMP_COMMENT}={comment}", f"-Software={SOFTWARE}"]
        if alt:
            args.append(f"-Description={alt.strip()}")
        proc = _run([*args, str(path)])
        applied = [] if proc.returncode != 0 else [t for t in ("DigitalSourceType", "Comment",
                                                               "Software") + (("Description",) if alt else ())
                                                   ]
        read = _read(path)
        want = {"DigitalSourceType": AI_SOURCE, "Comment": comment, "Software": SOFTWARE}
        if alt:
            want["Description"] = alt.strip()
        verified = {k: read.get(k, "") for k in want}
        failed = [k for k, v in want.items() if verified.get(k) != v]
        if proc.returncode != 0:
            # exiftool refused the file itself (read-only, not an image, empty, wrong extension):
            # its own line is the reason. No alt sidecar either — that is for a format that took
            # the write but cannot hold the text, and it was being dropped beside a .txt file.
            entries.append(StampEntry(str(path), [], verified,
                                      [(proc.stderr or proc.stdout or "exiftool failed").strip()[:200]],
                                      from_sidecar))
            continue
        if alt and "Description" in failed:
            # A format that cannot hold the text as given: keep it losslessly beside the
            # image instead of pretending the tag is there.
            sidecar = path.with_suffix(path.suffix + ".alt.txt")
            sidecar.write_text(alt.strip() + "\n", encoding="utf-8")
            failed = [k for k in failed if k != "Description"]
            failed.append(f"Description not stored as given (alt kept in {sidecar.name})")
        entries.append(StampEntry(str(path), applied, verified, failed, from_sidecar))
    return StampResult(entries)


VISION_SIDE = 1568  # long side sent to the vision model: enough to describe, far under upload caps


def _vision_copy(path: Path) -> tuple[bytes, str]:
    """(bytes, media type) of an upright, bounded JPEG/PNG copy for the vision model.

    The raw file can be a 20 MB camera JPEG (over provider upload caps), a TIFF/BMP no vision
    API accepts, or a phone photo whose rotation lives only in EXIF (described sideways).
    """
    import io  # noqa: PLC0415

    from .common import open_rgb  # noqa: PLC0415

    img = open_rgb(path)
    img.thumbnail((VISION_SIDE, VISION_SIDE))
    buf = io.BytesIO()
    if img.mode == "RGBA":
        img.save(buf, format="PNG")
        return buf.getvalue(), "image/png"
    img.save(buf, format="JPEG", quality=88)
    return buf.getvalue(), "image/jpeg"


def describe(path: Path) -> str:
    """One sentence of alt text, read from the picture by the configured vision model.

    Goes through ``navig_sdk.ai`` with the image inline (``image_part``); anything the model
    refuses to do — no AI configured, wrong provider shape, network — becomes a plain error
    that tells you to pass ``--alt`` yourself. The text is normalised to one line and capped.
    """
    from navig_sdk.ai import AIError, generate as ai_generate, image_part  # noqa: PLC0415

    if not path.is_file():
        raise LabError(f"no such image: {path}")
    data, media = _vision_copy(path)
    try:
        answer = ai_generate([
            {"role": "user", "content": [
                {"type": "text", "text": "Describe this image for alt text: one plain sentence, "
                                         "max 30 words, no leading quotes, no 'image of'."},
                image_part(data, media_type=media),
            ]},
        ], system="You write alt text. Answer with the sentence only.")
    except (AIError, ValueError, OSError) as exc:
        raise LabError(f"could not describe the image ({exc}) — pass the text yourself with --alt") from exc
    text = " ".join(str(answer or "").split()).strip().strip('"')
    if not text:
        raise LabError("the model returned no description — pass the text yourself with --alt")
    return text[:4000]


def load_sidecar(path: Path) -> dict[str, Any] | None:
    """A ``.gen.json``/``.json`` sidecar beside a file, when one exists (prompt/provider)."""
    for cand in (path.with_suffix(path.suffix + ".json"), path.with_suffix(".json")):
        if cand.is_file():
            try:
                data = json.loads(cand.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict):
                return data
    return None
