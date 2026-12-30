"""Convert cooked Unreal Engine 4 assets inside ``.pak`` archives into real media.

Two converters, one pass per game (``ue_pass``):

* **Textures (and plain ``USoundWave`` sounds)** — UE Viewer (``umodel``, MIT) reads the
  paks directly and exports ``Texture2D`` as PNG, one top-level content folder at a time
  (``/Game/<folder>/*``, recursive), into ``media/ue/textures/``. Meshes, animations and
  static meshes are skipped (``-nomesh -noanim -nostat``) — this pass is for images and
  sound, not 3D. ``-nooverwrite`` + a per-folder state file make it resumable.
* **Wwise audio** — UE4 Wwise integrations cook every ``.wem`` into an ``AkMediaAsset``
  whose payload is a plain RIFF/WAVE stream inside the ``.ubulk`` (or the ``.uexp`` for
  small media). umodel cannot export those, so the media folders are bulk-unpacked with
  ``repak unpack -i``, the RIFF stream is carved to ``.wem`` and decoded to ``.ogg`` by
  vgmstream (``media.convert_audio``) into ``media/ue/audio/`` with the language folders
  (``English(US)``, ``Russian(RU)``…) preserved. Staging is deleted afterwards.

Encrypted paks (no AES key) and non-UE4 ``.pak`` files (CEF, UE3, custom formats) are
recorded and skipped — never a failure of the game. Nothing is executed from the archive.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Callable, Optional

from navig_mobile.unpack import media, tools
from navig_mobile.unpack.pak import _run, find_paks

Log = Callable[[str], None]

STATE_NAME = "_state.json"
UMODEL_TIMEOUT = 4 * 3600   # one top-level folder of a big game can take a while
# repak's pak format version → the closest umodel ``-game`` tag. Cooked packages are
# usually unversioned, so the tag decides how umodel reads them.
VERSION_TAG = {
    "V3": "ue4.15", "V4": "ue4.19", "V5": "ue4.20", "V6": "ue4.21", "V7": "ue4.22",
    "V8A": "ue4.23", "V8B": "ue4.24", "V9": "ue4.25", "V10": "ue4.25", "V11": "ue4.26",
}
# Folders that hold no texture/sound worth a umodel pass (Wwise has its own converter).
SKIP_TOP = {"wwisebanks", "wwiseaudio", "maps", "movies"}
_RIFF = re.compile(rb"RIFF(.{4})WAVE", re.S)


# ── pak inspection ───────────────────────────────────────────────────────────

def pak_info(pak: Path, repak: str) -> dict:
    """``repak info`` parsed: ``{"version", "mount", "encrypted", "error"}``."""
    rc, out = _run([repak, "info", str(pak)], tail=None)
    info: dict = {"version": None, "mount": "", "encrypted": False, "error": ""}
    if rc != 0:
        info["error"] = out[-300:]
        return info
    for line in out.splitlines():
        key, _, val = line.partition(":")
        key, val = key.strip().lower(), val.strip()
        if key == "version":
            info["version"] = val
        elif key == "mount point":
            info["mount"] = val
        elif key == "encrypted index":
            info["encrypted"] = val.lower() == "true"
    return info


def game_tag(version: Optional[str]) -> str:
    return VERSION_TAG.get(version or "", "ue4.26")


def list_all(pak: Path, repak: str) -> list[str]:
    rc, out = _run([repak, "list", str(pak)], tail=None)
    return [ln.strip() for ln in out.splitlines() if ln.strip()] if rc == 0 else []


def content_tops(entries: list[str]) -> list[str]:
    """Top-level folders of the *game* content (``<Project>/Content/<top>/…``).

    Engine and plugin content are left out: they are shared UE boilerplate, not the
    game's own art. A top whose files are only maps is skipped too.
    """
    tops: dict[str, set[str]] = {}
    for e in entries:
        parts = e.replace("\\", "/").split("/")
        if ".." in parts or len(parts) < 4 or parts[1] != "Content":
            continue
        if parts[0] in ("Engine",) or parts[0].startswith("Plugins"):
            continue
        tops.setdefault(parts[2], set()).add(Path(parts[-1]).suffix.lower())
    return sorted(t for t, exts in tops.items()
                  if t.lower() not in SKIP_TOP and exts - {".umap"})


def wwise_media_dirs(entries: list[str]) -> list[str]:
    """Parent folders of every Wwise media asset (``…/WwiseBanks/…/Media/<id>.uasset``)."""
    dirs = set()
    for e in entries:
        norm = e.replace("\\", "/")
        if "/WwiseBanks/" in norm and "/Media/" in norm and ".." not in norm.split("/"):
            dirs.add(norm.rsplit("/", 1)[0])
    return sorted(dirs)


# ── Wwise media → .wem ───────────────────────────────────────────────────────

def carve_wem(blob: bytes) -> Optional[bytes]:
    """The first RIFF/WAVE stream inside an AkMediaAsset payload, or None."""
    m = _RIFF.search(blob)
    if not m:
        return None
    size = int.from_bytes(m.group(1), "little") + 8
    start = m.start()
    if size < 44 or start + size > len(blob):
        return None
    return blob[start:start + size]


def stage_wem(unpacked: Path, wem_root: Path) -> int:
    """Carve one ``.wem`` per media asset under ``unpacked`` into ``wem_root``.

    The ``.ubulk`` holds the stream for streamed media; small media live in the ``.uexp``.
    The path below ``WwiseBanks/`` is kept so language folders survive.
    """
    n = 0
    for asset in unpacked.rglob("*.uasset"):
        payload = None
        for ext in (".ubulk", ".uexp"):
            cand = asset.with_suffix(ext)
            if cand.exists():
                payload = carve_wem(cand.read_bytes())
                if payload:
                    break
        if not payload:
            continue
        rel = asset.relative_to(unpacked).as_posix()
        rel = rel.split("/WwiseBanks/", 1)[-1] if "/WwiseBanks/" in rel else rel
        dest = (wem_root / rel).with_suffix(".wem")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(payload)
        n += 1
    return n


# ── state ────────────────────────────────────────────────────────────────────

def _load_state(out: Path) -> dict:
    try:
        return json.loads((out / STATE_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_state(out: Path, state: dict) -> None:
    out.mkdir(parents=True, exist_ok=True)
    tmp = out / (STATE_NAME + ".tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(out / STATE_NAME)


def _retire_converted(wem_root: Path, audio_out: Path) -> int:
    """Drop every ``.wem`` that has its ``.ogg``; returns how many still have none."""
    missing = 0
    for wem in list(wem_root.rglob("*.wem")):
        ogg = (audio_out / wem.relative_to(wem_root)).with_suffix(".ogg")
        if ogg.exists() and ogg.stat().st_size:
            wem.unlink()
        else:
            ogg.unlink(missing_ok=True)  # an empty leftover would make the retry skip it
            missing += 1
    return missing


def _count(root: Path, exts: tuple[str, ...]) -> int:
    return sum(1 for f in root.rglob("*") if f.suffix.lower() in exts) if root.exists() else 0


# ── the pass ─────────────────────────────────────────────────────────────────

def _umodel_folder(umodel: str, paks_dir: Path, tag: str, top: str, out: Path,
                   log_file: Path) -> int:
    cmd = [umodel, "-export", "-png", "-sounds", "-nomesh", "-noanim", "-nostat",
           "-nolightmap", "-nooverwrite", f"-game={tag}", f"-path={paks_dir}",
           f"-out={out}", f"/Game/{top}/*"]
    with open(log_file, "ab") as fh:
        fh.write(f"\n=== /Game/{top}/* ({tag})\n".encode())
        fh.flush()
        try:
            return subprocess.run(cmd, stdout=fh, stderr=subprocess.STDOUT,
                                  timeout=UMODEL_TIMEOUT).returncode
        except subprocess.TimeoutExpired:
            return 124
        except OSError:
            return 127


def _append_report(game_dir: Path, rows: list[list[str]]) -> None:
    report = game_dir / "REPORT.md"
    if not report.exists() or not rows:
        return
    text = report.read_text(encoding="utf-8")
    marker = "\n## Unreal assets\n"
    if marker in text:
        head, _, tail = text.partition(marker)
        nxt = tail.find("\n## ")
        text = head.rstrip() + "\n" + (tail[nxt:] if nxt != -1 else "")
    lines = ["\n## Unreal assets", "",
             "| Paks folder | Engine tag | Result |", "|---|---|---|"]
    lines += ["| " + " | ".join(c.replace("|", "/") for c in r) + " |" for r in rows]
    report.write_text(text.rstrip() + "\n" + "\n".join(lines) + "\n", encoding="utf-8")


def ue_pass(game_dir: Path, *, log: Log = print, textures: bool = True, audio: bool = True,
            force: bool = False) -> dict:
    """Convert every readable UE4 pak folder under ``data/``; resumable per content folder."""
    data = game_dir / "data"
    summary = {"pak_dirs": 0, "folders": 0, "png": 0, "sounds": 0, "wem": 0, "ogg": 0,
               "encrypted": 0, "unreadable": 0, "failed": 0}
    if not data.exists():
        return summary
    groups: dict[Path, list[Path]] = {}
    for pak in find_paks(data):
        groups.setdefault(pak.parent, []).append(pak)
    if not groups:
        return summary
    repak = tools.find("repak")
    if not repak:
        raise FileNotFoundError(
            "repak not found (read Unreal .pak) — run `navig mobile unpack setup`.")
    umodel = tools.find("umodel") if textures else None
    if textures and not umodel:
        raise FileNotFoundError(
            "umodel not found (convert Unreal textures/sounds) — run `navig mobile unpack setup`.")

    out = game_dir / "media" / "ue"
    state = {} if force else _load_state(out)
    rows: list[list[str]] = []
    for paks_dir, paks in sorted(groups.items()):
        key = paks_dir.relative_to(data).as_posix()
        entries: list[str] = []
        version, notes = None, []
        for pak in paks:
            info = pak_info(pak, repak)
            if info["error"]:
                notes.append(f"{pak.name}: not a UE4 pak")
                summary["unreadable"] += 1
                continue
            if info["encrypted"]:
                notes.append(f"{pak.name}: encrypted index (no AES key)")
                summary["encrypted"] += 1
                continue
            version = version or info["version"]
            entries += list_all(pak, repak)
        if not entries:
            rows.append([key, "-", "; ".join(notes) or "no readable entries"])
            continue
        summary["pak_dirs"] += 1
        tag = game_tag(version)
        done = state.setdefault(key, {"folders": {}, "audio": None})
        out.mkdir(parents=True, exist_ok=True)

        if textures and umodel:
            tex_out = out / "textures"
            for top in content_tops(entries):
                if top in done["folders"] and done["folders"][top] == 0:
                    continue
                log(f"{game_dir.name}: umodel /Game/{top}/*")
                rc = _umodel_folder(umodel, paks_dir, tag, top, tex_out, out / "_umodel.log")
                done["folders"][top] = rc
                summary["folders"] += 1
                if rc != 0:
                    summary["failed"] += 1
                _save_state(out, state)

        if audio and done.get("audio") is None:
            dirs = wwise_media_dirs(entries)
            if dirs:
                stage = out / "_stage"
                wem_root = out / "_wem"
                unpacked = True
                for pak in paks:
                    cmd = [repak, "unpack", "-q", "-f", "-o", str(stage)]
                    for d in dirs:
                        cmd += ["-i", d]
                    rc, _ = _run(cmd + [str(pak)], timeout=3600)
                    unpacked = unpacked and rc == 0
                n = stage_wem(stage, wem_root) if stage.exists() else 0
                res = media.convert_audio(wem_root, out / "audio", "*.wem") if n else {}
                shutil.rmtree(stage, ignore_errors=True)
                missing = _retire_converted(wem_root, out / "audio")
                log(f"{game_dir.name}: wwise {n} media → {res.get('ogg', 0)} ogg")
                if unpacked and not missing:
                    shutil.rmtree(wem_root, ignore_errors=True)
                    done["audio"] = {"wem": n, "ogg": res.get("ogg", 0)}
                else:  # not marked done: the next run extracts and converts again
                    summary["failed"] += 1
                    notes.append("Wwise audio incomplete"
                                 + (f": {missing} file(s) not converted" if missing else ": unpack failed"))
            else:
                done["audio"] = {"wem": 0, "ogg": 0}
            _save_state(out, state)

        png = _count(out / "textures", (".png", ".tga"))
        snd = _count(out / "textures", (".ogg", ".wav", ".mp3", ".adpcm"))
        aud = done.get("audio") or {}
        bad = [t for t, rc in done["folders"].items() if rc != 0]
        rows.append([key, tag, f"{png} images, {snd} sounds, {aud.get('ogg', 0)} Wwise ogg"
                     + (f"; umodel failed on {', '.join(bad)}" if bad else "")
                     + (f"; {'; '.join(notes)}" if notes else "")])
    summary["png"] = _count(out / "textures", (".png", ".tga"))
    summary["sounds"] = _count(out / "textures", (".ogg", ".wav", ".mp3", ".adpcm"))
    summary["ogg"] = _count(out / "audio", (".ogg",))
    summary["wem"] = sum((v.get("audio") or {}).get("wem", 0) for v in state.values())
    _append_report(game_dir, rows)
    return summary
