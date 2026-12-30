"""One build path shared by the CLI and the agent tool.

``build_report`` is deliberately boring: resolve the session, derive facts,
render, optionally capture PNGs, return the manifest. No Rich here — the console
formatting belongs to the command, and the agent tool wants a plain dict.

``build_presentation`` is the deck-side twin: same session resolution, but the
artifact is the slide presentation (``presentation.html`` + ``presentation.json``),
optionally exported to PDF and optionally preview-captured.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from navig_debrief.facts import DebriefError, build_facts, find_session
from navig_debrief.present import write_presentation
from navig_debrief.presentation import (
    Presentation,
    load_presentation,
    presentation_from_story,
)
from navig_debrief.render import write_report
from navig_debrief.shots import capture, capture_url, find_browser, print_pdf
from navig_debrief.story import load_story

DEFAULT_WIDTH = 1280
EXPORT_FORMATS = {"pdf"}
# Honest failure text for formats with no pathway in this build (the office
# exporter lives in a plugin that is not part of this tree yet).
_EXPORT_UNAVAILABLE = {
    "pptx": "PPTX export has no pathway in this build — use --export pdf",
}


def default_root() -> Path:
    env = os.environ.get("NAVIG_DEBRIEF_DIR", "").strip()
    return Path(env) if env else Path.home() / ".navig" / "debrief"


_SECTION_RE = re.compile(r'<section[^>]*data-section="([^"]+)"')


def _sections_in(html_text: str) -> list[str]:
    """Section ids in the rendered document, in reading order."""
    seen: list[str] = []
    for sid in _SECTION_RE.findall(html_text):
        if sid not in seen:
            seen.append(sid)
    return seen


def build_report(
    session: str | None = None,
    out: str | Path | None = None,
    story: str | Path | None = None,
    width: int = DEFAULT_WIDTH,
    shots: bool = False,
    dpr: int = 1,
    sections: list[str] | None = None,
) -> dict[str, Any]:
    """Build (and optionally screenshot) a debrief. Returns its manifest."""
    ref = find_session(session)
    facts = build_facts(ref.path)
    facts["session"]["title"] = facts["session"]["title"] or ref.label

    out_dir = Path(out) if out else default_root() / _safe_id(ref.id)
    report = write_report(facts, out_dir, Path(story) if story else None)

    manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
    manifest["sections"] = _sections_in(report.read_text(encoding="utf-8"))
    manifest["report"] = str(report)
    manifest["shots"] = []

    if shots:
        wanted = sections or manifest["sections"]
        made = capture(
            report, out_dir / "shots", width=width, sections=wanted, dpr=dpr
        )
        # Merge: re-shooting one section must not erase the others from the manifest.
        merged = {item["id"]: item for item in manifest.get("shots") or []}
        for item in made:
            merged[item["id"]] = item
        order = ["report"] + [sid for sid in manifest["sections"] if sid in merged]
        manifest["shots"] = [merged[i] for i in order if i in merged]
        manifest["reportShot"] = str(out_dir / "shots" / "report.png")
        # Old section shots (commands, roles, …) must not linger next to the new page.
        # The deck stages its media in the same folder: those files are not ours.
        deck_media = _presentation_media(out_dir)
        if deck_media is not None:
            keep = {"report", *manifest["sections"]}
            for png in (out_dir / "shots").glob("*.png"):
                if png.stem not in keep and png.name not in deck_media:
                    png.unlink(missing_ok=True)

    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return manifest


def _presentation_media(out_dir: Path) -> set[str] | None:
    """File names under ``shots/`` the saved deck references; None if unreadable.

    ``capture-*`` is the deck's own naming, so those are always kept. A spec that
    exists but cannot be read returns None: a failed read must not turn into
    deleting media the deck may still need.
    """
    names = {png.name for png in (out_dir / "shots").glob("capture-*.png")}
    spec = out_dir / "presentation.json"
    if not spec.is_file():
        return names
    try:
        deck = load_presentation(spec)
    except DebriefError:
        return None
    for media in _iter_media(deck):
        src = str(media.get("src") or "")
        if src.startswith("shots/"):
            names.add(Path(src).name)
    return names


def _safe_id(session_id: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", session_id).strip("-")
    return cleaned or "session"


def shots_available() -> bool:
    return find_browser() is not None


# --------------------------------------------------------------------------- #
# presentations
# --------------------------------------------------------------------------- #


def plan_out_dir(title: str) -> Path:
    """Stable output folder for a plan deck (rebuilding overwrites, by design)."""
    return default_root() / f"plan-{_safe_id(title.lower())}"


def _validate_exports(exports: list[str] | None) -> list[str]:
    wanted: list[str] = []
    for item in exports or []:
        fmt = str(item).strip().lower().lstrip(".")
        if fmt in _EXPORT_UNAVAILABLE:
            raise DebriefError(_EXPORT_UNAVAILABLE[fmt])
        if fmt not in EXPORT_FORMATS:
            raise DebriefError(
                f"unknown export format {item!r} — available: {', '.join(sorted(EXPORT_FORMATS))}"
            )
        if fmt not in wanted:
            wanted.append(fmt)
    return wanted


def _iter_media(deck: Presentation) -> list[dict[str, Any]]:
    media: list[dict[str, Any]] = []
    for slide in deck.slides:
        if slide["kind"] == "showcase" and slide.get("media"):
            media.append(slide["media"])
        elif slide["kind"] == "before_after":
            media.extend([slide["before"], slide["after"]])
    return media


def _stage_media(
    deck: Presentation,
    out_dir: Path,
    story_base: Path | None,
    width: int = DEFAULT_WIDTH,
    capture: bool = True,
) -> list[str]:
    """Make every visual self-contained under the artifact folder.

    * local captures that live elsewhere are copied to ``shots/``;
    * ``http(s)`` sources are screenshotted once (browser permitting) into
      ``shots/capture-<hash>.png`` — the hash keeps re-builds from re-firing
      the browser;
    * sources that resolve nowhere are left alone so the renderer can show its
      honest "capture not found" schematic.

    Returns the paths of captures taken during this build.
    """
    from hashlib import sha256

    shots_dir = out_dir / "shots"
    taken: list[str] = []
    can_capture = capture and find_browser() is not None
    seen_remote: dict[str, str] = {}   # url -> its staged capture, rewritten everywhere
    for index, media in enumerate(_iter_media(deck)):
        src = str(media.get("src") or "")
        if not src:
            continue
        if src.startswith(("http://", "https://")):
            if src in seen_remote:
                media["src"] = seen_remote[src]
                media["remote"] = src
                continue
            if not can_capture:
                continue
            digest = sha256(src.encode("utf-8")).hexdigest()[:12]
            target = shots_dir / f"capture-{digest}.png"
            if not target.is_file():
                shots_dir.mkdir(parents=True, exist_ok=True)
                capture_url(src, target, width=width, height=800)
                taken.append(str(target))
            media["src"] = seen_remote[src] = target.relative_to(out_dir).as_posix()
            media["remote"] = src
            continue
        if src.startswith("data:"):
            continue
        candidates = [Path(src)]
        if not Path(src).is_absolute():
            if story_base is not None:
                candidates.insert(0, story_base / src)
            candidates.append(out_dir / src)
        found = next((p for p in candidates if p.is_file()), None)
        if found is None:
            continue
        try:
            in_out = found.resolve().is_relative_to(out_dir.resolve())
        except (OSError, ValueError):  # pragma: no cover — odd filesystems
            in_out = False
        if in_out:
            media["src"] = found.resolve().relative_to(out_dir.resolve()).as_posix()
            continue
        shots_dir.mkdir(parents=True, exist_ok=True)
        staged = shots_dir / f"{index:02d}-{found.name}"
        # Compare content, not size: an edited capture can keep its byte length.
        data = found.read_bytes()
        if not staged.is_file() or staged.read_bytes() != data:
            staged.write_bytes(data)
        media["src"] = staged.relative_to(out_dir).as_posix()
    return taken


def _merge_manifest(out_dir: Path, updates: dict[str, Any]) -> dict[str, Any]:
    """Merge presentation facts into the folder's manifest without losing the report."""
    path = out_dir / "manifest.json"
    data: dict[str, Any] = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
            else:
                path.with_suffix(".json.bak").write_text(
                    path.read_text(encoding="utf-8"), encoding="utf-8"
                )
        except (OSError, json.JSONDecodeError):
            # Never let a failed read become a silent wipe of the old manifest.
            try:
                path.replace(path.with_suffix(".json.corrupt"))
            except OSError:  # pragma: no cover
                pass
    data.update(updates)
    data.setdefault("generatedAt", datetime.now(timezone.utc).isoformat())
    out_dir.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    return data


def _export_pdf(html_path: Path, out_dir: Path, width: int) -> str:
    pdf = print_pdf(html_path, out_dir / "presentation.pdf", width=width, height=max(720, width // 2))
    return str(pdf)


def _finalize_deck(
    deck: Presentation,
    out_dir: Path,
    *,
    story_base: Path | None,
    exports: list[str] | None,
    width: int,
    session_info: dict[str, Any] | None,
    stats: dict[str, Any] | None,
    capture: bool = True,
) -> dict[str, Any]:
    formats = _validate_exports(exports)
    captured = _stage_media(deck, out_dir, story_base, width=width, capture=capture)
    html_path = write_presentation(deck, out_dir, base_dir=out_dir)
    made: list[str] = []
    for fmt in formats:
        if fmt == "pdf":
            made.append(_export_pdf(html_path, out_dir, width))
    manifest = _merge_manifest(
        out_dir,
        {
            "presentation": str(html_path),
            "presentationSpec": str(out_dir / "presentation.json"),
            "presentationSlides": [s["id"] for s in deck.slides],
            "presentationMode": deck.mode,
            "presentationProfile": deck.profile,
            "presentationGeneratedAt": deck.generated_at,
            "presentationExports": made,
            **({"session": session_info} if session_info else {}),
            **({"stats": stats} if stats else {}),
            **({"presentationCaptures": captured} if captured else {}),
        },
    )
    return manifest


def build_presentation(
    session: str | None = None,
    out: str | Path | None = None,
    story: str | Path | None = None,
    presentation: str | Path | None = None,
    profile: str = "standard",
    technical: bool = False,
    capture: bool = True,
    exports: list[str] | None = None,
    width: int = DEFAULT_WIDTH,
) -> dict[str, Any]:
    """Build the slide presentation for a session. Returns its manifest."""
    ref = find_session(session)
    facts = build_facts(ref.path)
    facts["session"]["title"] = facts["session"]["title"] or ref.label

    story_path = Path(story) if story else None
    story_obj = load_story(story_path)
    if presentation:
        deck = load_presentation(Path(presentation))
        story_base: Path | None = Path(presentation).resolve().parent
    else:
        deck = presentation_from_story(facts, story_obj, profile=profile, technical=technical)
        story_base = story_obj.base_dir
    if deck.mode == "plan":
        raise DebriefError(
            "that presentation is a proposal (mode=plan) — render it with "
            "`navig debrief --plan --presentation <file>`"
        )

    out_dir = Path(out) if out else default_root() / _safe_id(ref.id)
    manifest = _finalize_deck(
        deck,
        out_dir,
        story_base=story_base,
        exports=exports,
        width=width,
        session_info=facts["session"],
        stats=facts["stats"],
        capture=capture,
    )
    return manifest


def build_plan(
    deck: Presentation,
    out: str | Path | None = None,
    exports: list[str] | None = None,
    width: int = DEFAULT_WIDTH,
    story_base: Path | None = None,
) -> dict[str, Any]:
    """Write a proposed-work deck (never mixed into a session's artifacts).

    ``story_base`` is the authored spec's folder, so relative media resolve
    beside it exactly as they do for a completed deck.
    """
    if deck.mode != "plan":
        raise DebriefError("build_plan only renders proposals (mode=plan)")
    out_dir = Path(out) if out else plan_out_dir(deck.title)
    return _finalize_deck(
        deck,
        out_dir,
        story_base=story_base,
        exports=exports,
        width=width,
        session_info={"id": out_dir.name, "title": deck.title, "mode": "plan"},
        stats={},
    )
