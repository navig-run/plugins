"""Session facts — read a DSH transcript into one plain, render-ready dict.

A DSH session is a single file of **concatenated zstd frames**, each frame one
JSONL record::

    ~/.dsh/sessions/<workspace>/<session-id>/session.v4.jsonl.zstd

``zstandard``'s stream reader is told to read across frames, which is the whole
trick; a one-shot ``decompress`` stops after the first frame (the session header)
and silently hides the other 99% of the transcript.

Nothing here calls a model. This is the deterministic half of the pipeline: the
report is only as honest as these numbers, so every count comes straight from
record types the host wrote (``tool/call``, ``tool/result``, ``turn/start`` …),
never from prose.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

def _zstd():
    """Import ``zstandard`` at the one place that decompresses, not at import time.

    It is the only third-party dependency on the facts path, and `navig-debrief --help`
    must answer on an install that never reads a session (the standalone-plugin guard
    runs exactly that check). The hint stays the same, just later.
    """
    try:
        import zstandard  # noqa: PLC0415
    except ImportError as exc:  # pragma: no cover — a clear install hint beats a traceback
        raise ImportError(
            "navig-debrief needs the 'zstandard' package to read .jsonl.zstd sessions "
            "(pip install zstandard)"
        ) from exc
    return zstandard

SCHEMA = 1
SESSION_SUFFIX = "session.v4.jsonl.zstd"


class DebriefError(RuntimeError):
    """A user-facing failure (missing session, unreadable file, no browser)."""


# --------------------------------------------------------------------------- #
# discovery
# --------------------------------------------------------------------------- #


def dsh_home() -> Path:
    """``$DSH_HOME`` when set (the desktop app sets it), else ``~/.dsh``."""
    env = os.environ.get("DSH_HOME", "").strip()
    return Path(env) if env else Path.home() / ".dsh"


def session_files(root: Path | None = None) -> list[Path]:
    """Every session transcript under the DSH home, newest first."""
    base = (root or dsh_home()) / "sessions"
    if not base.is_dir():
        return []
    files = [p for p in base.glob(f"*/*/{SESSION_SUFFIX}") if p.is_file()]
    return sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)


def _first_frame(path: Path) -> dict[str, Any]:
    """Decode only the first zstd frame — the session header record.

    ``decompressobj()`` stops at the frame boundary (the rest is ``unused_data``),
    so peeking at 30 sessions costs a few reads of a few KB, not 30 full decodes.
    """
    try:
        with path.open("rb") as fh:
            raw = _zstd().ZstdDecompressor().decompressobj().decompress(fh.read(16 * 1024))
    except Exception as exc:  # noqa: BLE001 — a broken file must not kill discovery
        raise DebriefError(f"cannot read session header: {path} ({exc})") from exc
    line = raw.decode("utf-8", "replace").splitlines()
    for candidate in line:
        try:
            rec = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict) and rec.get("type") == "session":
            return rec
    raise DebriefError(f"not a DSH session transcript: {path}")


@dataclass(slots=True)
class SessionRef:
    path: Path
    id: str
    cwd: str
    created_at: int
    title: str = ""

    @property
    def label(self) -> str:
        return self.title.strip() or self.id


def _ref(path: Path) -> SessionRef:
    meta = _first_frame(path)
    return SessionRef(
        path=path,
        id=str(meta.get("id") or path.parent.name),
        cwd=str(meta.get("cwd") or ""),
        created_at=int(meta.get("createdAt") or 0),
    )


def find_session(spec: str | None = None, cwd: Path | None = None) -> SessionRef:
    """Resolve ``spec`` (``latest``/empty, an id substring, or a file path).

    Preference for "latest": a session whose recorded cwd is the current
    workspace, then the newest overall. An explicit id that matches nothing is a
    usage error, not a silent fallback — picking the wrong session and calling it
    "latest" would make every number in the report a lie.
    """
    text = (spec or "").strip()
    if text and Path(text).suffix == ".zstd" and Path(text).is_file():
        ref = _ref(Path(text))
        return ref
    files = session_files()
    if not files:
        raise DebriefError(
            f"no DSH sessions under {dsh_home() / 'sessions'} "
            "(set DSH_HOME if the sessions live elsewhere)"
        )
    if text and text.lower() not in {"last", "latest", "recent"}:
        needle = text.lower()
        matches = [
            p
            for p in files
            if needle in p.parent.name.lower() or needle in p.name.lower()
        ]
        if not matches:
            raise DebriefError(f"no session matches {text!r} under {dsh_home() / 'sessions'}")
        return _ref(matches[0])
    here = str((cwd or Path.cwd()).resolve()).lower()
    for path in files:
        try:
            ref = _ref(path)
        except DebriefError:
            continue
        if ref.cwd.lower() == here:
            return ref
    return _ref(files[0])


def find_session_by_id(session_id: str) -> SessionRef:
    needle = session_id.strip().lower()
    for path in session_files():
        if needle in path.parent.name.lower():
            return _ref(path)
    raise DebriefError(f"no session matches {session_id!r}")


# --------------------------------------------------------------------------- #
# decoding
# --------------------------------------------------------------------------- #


def read_records(path: Path) -> list[dict[str, Any]]:
    """Decode every frame of a transcript into records, in file order."""
    try:
        with path.open("rb") as fh:
            raw = _zstd().ZstdDecompressor().stream_reader(fh, read_across_frames=True).read()
    except Exception as exc:  # noqa: BLE001
        raise DebriefError(f"cannot decode {path}: {exc}") from exc
    records: list[dict[str, Any]] = []
    for line in raw.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue  # a torn final line is not worth failing the whole debrief
        if isinstance(rec, dict):
            records.append(rec)
    if not records:
        raise DebriefError(f"empty transcript: {path}")
    return records


# --------------------------------------------------------------------------- #
# normalisation helpers
# --------------------------------------------------------------------------- #

_CHANGE_RE = re.compile(
    r"\b("
    r"remove-item|rm\b|del\b|erase\b|set-content|add-content|clear-content|new-item|"
    r"move-item|copy-item|rename-item|set-service|stop-service|start-service|"
    r"sc(\.exe)?\s+(config|stop|start|delete)|reg(add|\.exe)?\s+(add|delete|import)|"
    r"stop-process|start-process|uninstall|winget|dism|sfc\b|chkdsk|"
    r"npm\s+(i|install|add|uninstall|remove)|pnpm\s+(add|remove|install)|"
    r"pip\s+(install|uninstall)|uv\s+pip\s+(install|uninstall)|"
    r"git\s+(commit|push|merge|checkout|reset|clean|rebase|cherry-pick)|"
    r"setx|new-netfirewallrule|netsh\s+\w+\s+set"
    r")",
    re.IGNORECASE,
)
_INSPECT_RE = re.compile(
    r"\b("
    r"get-[a-z]+|select-[a-z]+|where-object|test-path|resolve-path|measure-object|"
    r"format-(table|list|wide)|convertto-json|convertfrom-json|"
    r"dir\b|ls\b|cat\b|type\b|findstr|rg\b|grep\b|"
    r"git\s+(status|diff|log|show|branch|rev-parse)|"
    r"query\b|wmic\b|systeminfo|whoami|hostname|"
    r"write-output|echo\b|head\b|tail\b|wc\b"
    r")",
    re.IGNORECASE,
)

_TOOL_ROLE = {
    "read": "inspect",
    "grep": "inspect",
    "glob": "inspect",
    "read_image": "inspect",
    "web_search": "inspect",
    "web_fetch": "inspect",
    "list_agents": "inspect",
    "write": "change",
    "edit": "change",
    "todo_write": "plan",
    "ask_user_question": "plan",
    "present": "deliver",
}


def classify(tool: str, command: str = "") -> str:
    """Best-effort role for the visual map. Heuristic and labelled as such."""
    if tool == "pwsh":
        text = command or ""
        if _CHANGE_RE.search(text):
            return "change"
        if _INSPECT_RE.search(text):
            return "inspect"
        return "run"
    return _TOOL_ROLE.get(tool, "run")


def _rel(path: str, cwd: str) -> str:
    try:
        return str(Path(path).resolve().relative_to(Path(cwd).resolve())).replace("\\", "/")
    except (ValueError, OSError):
        return path


def _args(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _clip(text: str, limit: int = 220) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _iso(ms: int | None) -> str:
    if not ms:
        return ""
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat()


def _result_text(message: dict[str, Any]) -> str:
    content = message.get("content") or []
    parts: list[str] = []
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text") or ""))
    elif isinstance(content, str):
        parts.append(content)
    return "\n".join(parts).strip()


# --------------------------------------------------------------------------- #
# the facts
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class _Turn:
    index: int
    start: int = 0
    end: int = 0
    summary: str = ""
    calls: list[dict[str, Any]] = field(default_factory=list)


def build_facts(path: Path) -> dict[str, Any]:
    """Normalise one transcript into the dict the renderer consumes."""
    records = read_records(path)
    header = next((r for r in records if r.get("type") == "session"), {})
    cwd = str(header.get("cwd") or "")
    session_id = str(header.get("id") or path.parent.name)

    title = ""
    model = ""
    turns: dict[int, _Turn] = {}
    results: dict[str, dict[str, Any]] = {}
    calls: list[dict[str, Any]] = []
    deliverables: list[dict[str, Any]] = []
    todos: list[dict[str, str]] = []
    times: list[int] = []

    for rec in records:
        kind = rec.get("type")
        data = rec.get("data") or {}
        ts = int(rec.get("time") or 0)
        if ts:
            times.append(ts)

        if kind == "session/title":
            title = str(data.get("title") or title)

        elif kind == "request/context":
            model = str(data.get("model") or model)

        elif kind == "turn/start":
            idx = int(data.get("turn") or 0)
            turns.setdefault(idx, _Turn(index=idx)).start = ts

        elif kind == "turn/end":
            idx = int(data.get("turn") or 0)
            turns.setdefault(idx, _Turn(index=idx)).end = ts

        elif kind == "assistant/message":
            idx = int(data.get("turn") or 0)
            turn = turns.setdefault(idx, _Turn(index=idx))
            content = (data.get("message") or {}).get("content") or []
            if not turn.summary and isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "text":
                        text = str(block.get("text") or "").strip()
                        if text:
                            turn.summary = _clip(text, 240)
                            break

        elif kind == "tool/call":
            name = str(data.get("name") or "?")
            args = _args(data.get("arguments"))
            call_id = str(data.get("callId") or "")
            command = str(args.get("command") or "")
            detail = ""
            if name in {"write", "edit", "read"}:
                detail = _rel(str(args.get("file_path") or args.get("path") or ""), cwd)
            elif name == "pwsh":
                label = str(args.get("description") or "").strip()
                if not label and command:
                    label = command.splitlines()[0]
                detail = _clip(label, 140)
            elif name == "present":
                detail = f"{len(args.get('files') or [])} file(s)"
            call = {
                "name": name,
                "callId": call_id,
                "ts": ts,
                "turn": int(data.get("turn") or 0),
                "role": classify(name, command),
                "detail": detail,
                "args": args,
                "ok": True,
            }
            calls.append(call)
            turns.setdefault(call["turn"], _Turn(index=call["turn"])).calls.append(call)

        elif kind == "tool/result":
            message = data.get("message") or {}
            call_id = str(data.get("toolCallId") or (message.get("source") or {}).get("callId") or "")
            results[call_id] = {
                "ok": not bool(data.get("isError")),
                "text": _result_text(message),
            }

        elif kind == "deliverables/presented":
            for item in data.get("files") or []:
                if isinstance(item, dict):
                    deliverables.append(
                        {
                            "path": str(item.get("path") or ""),
                            "description": _clip(str(item.get("description") or ""), 200),
                            "turn": int(data.get("turn") or 0),
                        }
                    )

        elif kind == "todo/write":
            raw = data.get("todos") or []
            if isinstance(raw, list):
                todos = [
                    {
                        "content": _clip(str(t.get("content") or ""), 160),
                        "status": str(t.get("status") or "pending"),
                    }
                    for t in raw
                    if isinstance(t, dict)
                ]

    for call in calls:
        result = results.get(call["callId"])
        if result is not None:
            call["ok"] = result["ok"]

    # Presenters re-present the same artifact as it evolves; one card per path.
    unique_deliverables: dict[str, dict[str, Any]] = {}
    for item in deliverables:
        unique_deliverables[item["path"]] = item
    deliverables = list(unique_deliverables.values())

    # ---- aggregate ------------------------------------------------------- #
    tool_counts: dict[str, dict[str, Any]] = {}
    for call in calls:
        row = tool_counts.setdefault(
            call["name"], {"name": call["name"], "count": 0, "failed": 0, "role": call["role"]}
        )
        row["count"] += 1
        if not call["ok"]:
            row["failed"] += 1
    tools = sorted(tool_counts.values(), key=lambda r: (-r["count"], r["name"]))

    files: dict[str, dict[str, Any]] = {}
    commands: list[dict[str, Any]] = []
    images = 0
    for call in calls:
        args = call["args"]
        if call["name"] in {"write", "edit"}:
            raw_path = str(args.get("file_path") or args.get("path") or "")
            if raw_path:
                rel = _rel(raw_path, cwd)
                row = files.setdefault(
                    rel, {"path": rel, "ops": 0, "writes": 0, "edits": 0, "failed": 0}
                )
                row["ops"] += 1
                row["writes" if call["name"] == "write" else "edits"] += 1
                if not call["ok"]:
                    row["failed"] += 1
        elif call["name"] == "pwsh":
            command = str(args.get("command") or "").strip()
            if command:
                commands.append(
                    {
                        "command": _clip(command, 400),
                        "description": _clip(str(args.get("description") or ""), 120),
                        "ok": call["ok"],
                        "role": call["role"],
                        "turn": call["turn"],
                    }
                )
        elif call["name"] == "read_image":
            images += 1

    turn_rows = []
    for idx in sorted(turns):
        turn = turns[idx]
        summary = turn.summary
        if not summary:
            names = list(dict.fromkeys(c["name"] for c in turn.calls))
            summary = (
                f"{len(turn.calls)} tool calls — " + ", ".join(names[:4])
                if names
                else f"Turn {idx}"
            )
        turn_rows.append(
            {
                "index": idx,
                "start": _iso(turn.start),
                "end": _iso(turn.end),
                "durationMs": max(0, turn.end - turn.start) if turn.end and turn.start else 0,
                "summary": summary,
                "tools": sorted({c["name"] for c in turn.calls}),
                "calls": [
                    {
                        "name": c["name"],
                        "role": c["role"],
                        "detail": c["detail"],
                        "ok": c["ok"],
                    }
                    for c in turn.calls
                ],
            }
        )

    started = int(header.get("createdAt") or (min(times) if times else 0))
    ended = max(times) if times else started
    role_counts: dict[str, int] = {}
    for call in calls:
        role_counts[call["role"]] = role_counts.get(call["role"], 0) + 1

    return {
        "schema": SCHEMA,
        "source": str(path),
        "session": {
            "id": session_id,
            "title": title or "Untitled session",
            "cwd": cwd,
            "model": model,
            "startedAt": _iso(started),
            "endedAt": _iso(ended),
            "durationMs": max(0, ended - started),
        },
        "stats": {
            "turns": len(turn_rows),
            "toolCalls": len(calls),
            "failedCalls": sum(1 for c in calls if not c["ok"]),
            "files": len(files),
            "commands": len(commands),
            "deliverables": len(deliverables),
            "images": images,
            "roles": role_counts,
        },
        "tools": tools,
        "turns": turn_rows,
        "files": sorted(files.values(), key=lambda r: (-r["ops"], r["path"])),
        "commands": commands,
        "deliverables": deliverables,
        "todos": todos,
    }


def session_title(path: Path) -> str:
    """The last ``session/title`` record — costs a full decode, so callers opt in."""
    try:
        for rec in read_records(path):
            if rec.get("type") == "session/title":
                title = str((rec.get("data") or {}).get("title") or "").strip()
                if title:
                    return title
    except DebriefError:
        return ""
    return ""


def session_index(
    root: Path | None = None, limit: int | None = None, titles: bool = False
) -> list[dict[str, Any]]:
    """Lightweight listing for ``navig debrief list`` / the gallery."""
    paths = session_files(root)
    if limit:
        paths = paths[: max(1, limit)]
    rows: list[dict[str, Any]] = []
    for path in paths:
        try:
            ref = _ref(path)
        except DebriefError:
            continue
        rows.append(
            {
                "id": ref.id,
                "title": ref.label,
                "cwd": ref.cwd,
                "createdAt": _iso(ref.created_at),
                "path": str(path),
                "mtime": path.stat().st_mtime,
            }
        )
    if titles:
        for row in rows:
            found = session_title(Path(row["path"]))
            if found:
                row["title"] = found
    return rows


def iter_sessions(root: Path | None = None) -> Iterable[SessionRef]:
    for path in session_files(root):
        try:
            yield _ref(path)
        except DebriefError:
            continue

