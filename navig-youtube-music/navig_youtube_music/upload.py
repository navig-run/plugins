"""Upload the operator's **own** audio into their YouTube Music library.

The app exposes this only as a human flow: avatar menu → **Upload music** → an OS file
picker. There is no upload endpoint in the app's local API, and NAVIG must not use copied
cookies/internal endpoints. The automated path that stays inside the app's own UI is Chromium's
file-chooser interception:

    Page.setInterceptFileChooserDialog(enabled=true)
    real click on the app's "Upload music" menu item
    ← Page.fileChooserOpened {backendNodeId}
    DOM.setFileInputFiles({files, backendNodeId})

Measured working on the installed build (2026-10-21): the menu item exists, the event fires
with ``mode: selectMultiple``, and the OS dialog never opens. That is the whole trick; the rest
of this module is policy and verification.

Policy (enforced here, not merely documented):

* **Only owned files may be uploaded.** The caller passes ``--owned`` as an explicit rights
  attestation. A file NAVIG downloaded itself (provenance sidecar ``ytm-download``) is refused
  outright — re-uploading streamed music would launder copyrighted audio.
* **A click is not success.** ``status: added`` is returned only when the uploaded title is
  observed on the library page; otherwise the honest result is ``pending`` with
  ``complete: false`` and instructions, because YouTube processes uploads asynchronously.
* Uploads are external writes: the CLI requires ``--yes`` (the same contract as other
  irreversible app changes).
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from . import download as downloadmod
from .cdp import CDPSession
from .errors import (
    DESTRUCTIVE_CONFIRMATION_REQUIRED,
    FILE_NOT_FOUND,
    FILE_UNSUPPORTED,
    INVALID_INPUT,
    UPLOAD_FAILED,
    UPLOAD_REFUSED,
    UPLOAD_UNAVAILABLE,
    MusicError,
)

#: Containers YouTube Music accepts (the app's upload dialog/docs; verified per file by
#: ffprobe before upload — never by extension alone).
UPLOAD_FORMATS = {".mp3", ".m4a", ".flac", ".ogg", ".wma", ".alac", ".wav"}

UPLOADS_URL = "https://music.youtube.com/library/uploads"

_AVATAR_BUTTON_JS = "document.querySelector('button[aria-label=\"Open avatar menu\"]')"

_OPEN_AVATAR_JS = (
    "(() => {"
    "const b = document.querySelector('button[aria-label=\"Open avatar menu\"]');"
    "if (!b) return false; b.click(); return true;"
    "})()"
)

_FIND_UPLOAD_ITEM_JS = """(() => {
  const item = Array.from(document.querySelectorAll('a, tp-yt-paper-item, [role="menuitem"]'))
    .find((el) => (el.textContent || '').trim() === 'Upload music');
  if (!item) return null;
  const target = item.closest('tp-yt-paper-item, a, [role="menuitem"]') || item;
  const rect = target.getBoundingClientRect();
  if (!rect.width || !rect.height) return null;
  return {x: rect.x + rect.width / 2, y: rect.y + rect.height / 2};
})()"""

_UPLOADS_PAGE_READY_JS = (
    "(() => location.pathname.indexOf('/library/uploads') !== -1"
    " && !!document.querySelector('ytmusic-app-layout, ytmusic-browse-response'))()"
)

_PAGE_TEXT_JS = "(() => (document.body ? (document.body.innerText || '') : ''))()"

_ROWS_TEXT_JS = """(() => Array.from(
  document.querySelectorAll('ytmusic-responsive-list-item-renderer, ytmusic-two-row-item-renderer')
).map((row) => (row.innerText || '').replace(/\\s+/g, ' ').trim()).filter(Boolean).slice(0, 200))()"""


def expand_paths(paths: list[str | Path]) -> list[Path]:
    """Expand files/directories into audio files without touching non-audio files."""
    files: list[Path] = []
    for raw in paths:
        path = Path(raw).expanduser()
        if not path.exists():
            raise MusicError(FILE_NOT_FOUND, f"no such file or directory: {path}")
        if path.is_dir():
            files.extend(
                sorted(
                    child
                    for child in path.rglob("*")
                    if child.is_file() and child.suffix.lower() in UPLOAD_FORMATS
                )
            )
        else:
            files.append(path)
    seen: set[str] = set()
    unique: list[Path] = []
    for path in files:
        resolved = str(path.resolve())
        if resolved not in seen:
            seen.add(resolved)
            unique.append(path)
    if not unique:
        raise MusicError(
            FILE_NOT_FOUND,
            "no uploadable audio files were found",
            f"Supported containers: {', '.join(sorted(UPLOAD_FORMATS))}",
        )
    return unique


def inspect_upload_file(path: str | Path) -> dict[str, Any]:
    """Validate one file for upload: readable audio, supported container, useful tags."""
    target = Path(path)
    if not target.is_file():
        raise MusicError(FILE_NOT_FOUND, f"no such file: {target}")
    if target.suffix.lower() not in UPLOAD_FORMATS:
        raise MusicError(
            FILE_UNSUPPORTED,
            f"{target.name}: {target.suffix or '(no extension)'} is not an uploadable audio container",
            f"Supported: {', '.join(sorted(UPLOAD_FORMATS))}",
        )
    info = downloadmod.probe_audio(target)
    tags = info.get("tags") or {}
    warnings: list[str] = []
    if not tags.get("title"):
        warnings.append("no title tag: YouTube Music will show the filename as the title")
    if not tags.get("artist"):
        warnings.append("no artist tag: the upload may appear under Unknown Artist")
    if info["duration_seconds"] <= 0:
        warnings.append("ffprobe reports zero duration")
    return {
        "path": str(target),
        "name": target.name,
        "bytes": info["bytes"],
        "sha256": info["sha256"],
        "codec": info["codec"],
        "duration_seconds": info["duration_seconds"],
        "tags": tags,
        "warnings": warnings,
        "owned_attestation_required": True,
    }


def assert_uploadable(paths: list[Path], *, owned: bool, assume_yes: bool) -> list[dict[str, Any]]:
    """The policy gate that runs before anything touches the app."""
    if not owned:
        raise MusicError(
            UPLOAD_REFUSED,
            "uploading requires explicit ownership confirmation",
            "Re-run with --owned to attest that you own or are licensed to upload these files. "
            "NAVIG never uploads music it downloaded from YouTube/streaming.",
            {"files": [str(path) for path in paths]},
        )
    if not assume_yes:
        raise MusicError(
            DESTRUCTIVE_CONFIRMATION_REQUIRED,
            "uploading writes to your YouTube Music library",
            "Re-run with --yes to confirm the upload. The files stay on disk.",
            {"files": [str(path) for path in paths]},
        )
    checked: list[dict[str, Any]] = []
    refused: list[dict[str, Any]] = []
    for path in paths:
        record = inspect_upload_file(path)
        if downloadmod.is_navig_download(path):
            refused.append(
                {
                    "path": str(path),
                    "reason": "this file was downloaded by NAVIG from streaming (provenance "
                              "'ytm-download'); uploading it would re-publish copyrighted audio",
                }
            )
        checked.append(record)
    if refused:
        raise MusicError(
            UPLOAD_REFUSED,
            f"{len(refused)} file(s) cannot be uploaded: they are streamed downloads",
            "NAVIG only uploads files you own (own recordings, licensed or public-domain audio). "
            "Use them locally or add the streaming version to your library instead.",
            {"refused": refused},
        )
    return checked


# ── the UI flow ────────────────────────────────────────────────────────────────


def _text(session: CDPSession) -> str:
    return str(session.evaluate(_PAGE_TEXT_JS) or "")


def _wait_uploads_page(session: CDPSession, *, timeout: float = 15.0) -> None:
    session.dispatch_navigation({"urlEndpoint": {"url": UPLOADS_URL}})
    session.wait_for_js(_UPLOADS_PAGE_READY_JS, timeout=timeout)
    session.wait_for_js(
        "(() => !!document.querySelector('button[aria-label=\"Open avatar menu\"]'))()",
        timeout=timeout,
    )


def _open_upload_chooser(session: CDPSession, *, timeout: float = 15.0) -> dict[str, Any]:
    """Click the app's Upload music menu item and capture the intercepted chooser event."""
    session.call("Page.enable")
    session.call("Page.setInterceptFileChooserDialog", {"enabled": True})
    try:
        if not session.evaluate(_OPEN_AVATAR_JS):
            raise MusicError(
                UPLOAD_UNAVAILABLE,
                "the YouTube Music account menu is not present on the page",
                "Open the app's main window, sign in, and let the library load. "
                "`navig music screenshot` shows what the page renders.",
            )
        rect = session.wait_for_js(_FIND_UPLOAD_ITEM_JS, timeout=timeout)
        if not isinstance(rect, dict):
            raise MusicError(
                UPLOAD_UNAVAILABLE,
                "this account/build does not expose 'Upload music'",
                "YouTube Music uploads depend on the account and region. The capability "
                "status will report unsupported until the menu item appears.",
            )
        session.mouse_click(float(rect["x"]), float(rect["y"]))
        event = session.wait_event("Page.fileChooserOpened", timeout=timeout)
        if event is None:
            raise MusicError(
                UPLOAD_UNAVAILABLE,
                "the app did not open a file chooser for 'Upload music'",
                "Retry once; if it persists, upload manually from the app's avatar menu and "
                "report it — the page's menu may have changed.",
            )
        params = event.get("params") or {}
        backend_node_id = int(params.get("backendNodeId") or 0)
        if not backend_node_id:
            raise MusicError(UPLOAD_FAILED, "the file chooser event carried no input node id")
        return {"backend_node_id": backend_node_id, "mode": str(params.get("mode") or "")}
    finally:
        try:
            session.call("Page.setInterceptFileChooserDialog", {"enabled": False})
        except Exception:  # noqa: BLE001 - the session may already be gone
            pass


def _verify_upload(
    session: CDPSession,
    files: list[dict[str, Any]],
    *,
    wait_seconds: float,
    poll_s: float = 2.0,
) -> dict[str, Any]:
    """Observe the upload; only claim 'added' when the library shows the title."""
    wanted = {
        (row["tags"].get("title") or Path(row["path"]).stem).strip().lower()
        for row in files
    }
    deadline = time.monotonic() + max(0.0, wait_seconds)
    last_text = ""
    last_rows: list[str] = []
    while True:
        try:
            last_text = _text(session)
            last_rows = list(session.evaluate(_ROWS_TEXT_JS) or [])
        except MusicError:
            break
        blob = (last_text + "\n" + "\n".join(last_rows)).lower()
        if any(title and title in blob for title in wanted):
            return {
                "status": "added",
                "verified": True,
                "complete": True,
                "evidence": "the uploaded title is rendered on the library/uploads page",
                "wait_seconds": round(wait_seconds - max(0.0, deadline - time.monotonic()), 1),
            }
        if time.monotonic() >= deadline:
            break
        time.sleep(poll_s)
    return {
        "status": "pending",
        "verified": False,
        "complete": False,
        "evidence": "files were handed to the app's upload dialog, but the library did not "
                    "show them yet (YouTube processes uploads asynchronously)",
        "observed_page_excerpt": (last_text or "")[-300:],
        "observed_rows": last_rows[:5],
        "hint": "Check the app's Library → Uploads page in a minute; the upload may still be "
                "processing.",
    }


def upload_files(
    session: CDPSession,
    checked: list[dict[str, Any]],
    *,
    wait_seconds: float = 60.0,
) -> dict[str, Any]:
    """Run the verified upload flow for already-policy-checked files."""
    if not checked:
        raise MusicError(INVALID_INPUT, "no files to upload")
    session.verify_page()
    _wait_uploads_page(session)
    chooser = _open_upload_chooser(session)
    paths = [row["path"] for row in checked]
    session.set_file_input_files(paths, backend_node_id=chooser["backend_node_id"])
    time.sleep(1.5)  # let the page mount its upload dialog before polling it
    verification = _verify_upload(session, checked, wait_seconds=wait_seconds)
    return {
        "files": [
            {
                "path": row["path"],
                "name": row["name"],
                "bytes": row["bytes"],
                "sha256": row["sha256"],
                "tags": row["tags"],
                "warnings": row["warnings"],
            }
            for row in checked
        ],
        "count": len(checked),
        "status": verification["status"],
        "verified": verification["verified"],
        "complete": verification["complete"],
        "transport": "cdp:file-chooser-interception",
        "chooser": {"mode": chooser.get("mode", ""), "backend_node_id": chooser["backend_node_id"]},
        "verification": verification,
        "policy": {
            "owned_attested": True,
            "refuses_streamed_downloads": True,
            "uploads_are_external_writes": True,
        },
        "provenance": "cdp:Page.fileChooserOpened + DOM.setFileInputFiles",
    }


def capability_probe(session: CDPSession) -> dict[str, Any]:
    """Read-only: does this account/build expose the Upload music menu item?"""
    session.verify_page()
    _wait_uploads_page(session)
    try:
        session.evaluate(_OPEN_AVATAR_JS)
        rect = session.wait_for_js(_FIND_UPLOAD_ITEM_JS, timeout=8.0)
    finally:
        try:
            session.call("Input.dispatchKeyEvent", {"type": "keyDown", "windowsVirtualKeyCode": 27})
            session.call("Input.dispatchKeyEvent", {"type": "keyUp", "windowsVirtualKeyCode": 27})
        except Exception:  # noqa: BLE001
            pass
    return {
        "upload_menu_present": bool(rect),
        "provenance": "cdp:avatar-menu",
        "evidence": "the avatar menu renders an 'Upload music' item" if rect else
                    "no 'Upload music' item for this account/build",
    }


def _json_dumps(value: Any) -> str:  # pragma: no cover - debugging helper
    return json.dumps(value, ensure_ascii=False, default=str)
