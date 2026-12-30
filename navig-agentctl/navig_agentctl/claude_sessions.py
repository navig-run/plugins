"""Claude Code session discovery — read-only, local, no network.

Two sources, joined on the session id:

* **The on-disk session log** (``~/.claude/projects/<project>/<id>.jsonl``) — the durable
  record: title, cwd, git branch, last turn role/text, last activity. Read in bounded chunks;
  a 100 MB file is normal here, so this module never loads one whole.
* **``claude agents --json``** — what the CLI itself says is live: process id, idle/busy,
  interactive vs background. Liveness truth belongs to that command, never to a heuristic.

Nothing in this module writes to ``~/.claude``, spawns a session, or reads credentials. A
missing/unreadable file is an absent session, never an exception that kills the board.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

#: Bounded tail per session log. 128 KiB covers a normal turn's closing report; the module
#: never reads a whole 100 MB log to answer "what was the last message".
TAIL_BYTES = 128 * 1024
#: Custom titles are written wherever the operator first renamed the tab; scan bounded.
TITLE_SCAN_LINES = 20_000
#: `claude agents --json` is a local subprocess, not a network call — but it can hang on a
#: wedged install, so it gets a ceiling.
AGENTS_TIMEOUT_S = 20

_DONE_HINTS = re.compile(
    r"(final answer|final report|final closeout|session closed|close-out|landed on "
    r"(?:`?origin/)?main|all work is (?:landed|merged|complete)|nothing is lost|"
    r"worktree(?:s)? (?:removed|cleaned)|verified.*(?:clean|green)|can be closed)",
    re.IGNORECASE,
)
_BUSY_HINT = re.compile(r"claude is working", re.IGNORECASE)


@dataclass
class SessionRecord:
    """One Claude Code session as seen on disk plus (optionally) the live process view."""

    session_id: str
    project_dir: str = ""
    title: str = ""
    agent_name: str = ""
    cwd: str = ""
    git_branch: str = ""
    last_active: str = ""
    mb: float = 0.0
    last_type: str = ""
    last_role: str = ""
    last_text: str = ""
    first_prompt: str = ""  # the operator's opening instruction, for the review card
    state: str = "unknown"  # awaiting-tool-result | waiting | unknown
    done_hint: bool = False
    closed: bool = False  # the session's own SESSION CLOSED marker
    live: str = ""  # idle | busy | "" (no live process)
    pid: int = 0
    extra: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "project_dir": self.project_dir,
            "title": self.title,
            "agent_name": self.agent_name,
            "cwd": self.cwd,
            "git_branch": self.git_branch,
            "last_active": self.last_active,
            "mb": round(self.mb, 1),
            "last_type": self.last_type,
            "last_role": self.last_role,
            "last_text": self.last_text,
            "first_prompt": self.first_prompt,
            "state": self.state,
            "done_hint": self.done_hint,
            "closed": self.closed,
            "live": self.live,
            "pid": self.pid,
        }


def projects_dir() -> Path:
    """``~/.claude/projects`` — Claude Code's documented on-disk location."""
    override = os.environ.get("NAVIG_CLAUDE_PROJECTS_DIR", "").strip()
    if override:
        return Path(override)
    return Path.home() / ".claude" / "projects"


def _iso(mtime: float) -> str:
    return datetime.fromtimestamp(mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def _tail_lines(path: Path, max_bytes: int = TAIL_BYTES) -> list[str]:
    try:
        size = path.stat().st_size
        with open(path, "rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                fh.readline()  # discard the partial first line
            blob = fh.read()
    except OSError:
        return []
    return blob.decode("utf-8", "replace").splitlines()


def _head_lines(path: Path, max_lines: int = TITLE_SCAN_LINES) -> Iterable[str]:
    try:
        with open(path, "rb") as fh:
            for index, raw in enumerate(fh):
                if index >= max_lines:
                    break
                yield raw.decode("utf-8", "replace")
    except OSError:
        return


def _message_text(record: dict[str, Any]) -> str:
    message = record.get("message") or {}
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text") or ""))
        return "\n".join(part for part in parts if part)
    return ""


def _has_tool_use(record: dict[str, Any]) -> bool:
    message = record.get("message") or {}
    content = message.get("content")
    return isinstance(content, list) and any(
        isinstance(block, dict) and block.get("type") == "tool_use" for block in content
    )


def read_session(path: Path, *, title_scan: bool = True) -> SessionRecord:
    """Parse one ``.jsonl`` session file into a :class:`SessionRecord` (never raises)."""
    session_id = path.stem
    try:
        stat = path.stat()
    except OSError:
        return SessionRecord(session_id=session_id)
    record = SessionRecord(
        session_id=session_id,
        project_dir=path.parent.name,
        last_active=_iso(stat.st_mtime),
        mb=round(stat.st_size / (1024 * 1024), 2),
    )

    tail = _tail_lines(path)
    for line in tail:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        if entry.get("sessionId") and entry.get("sessionId") != session_id:
            continue
        cwd = str(entry.get("cwd") or "")
        if cwd:
            record.cwd = cwd
        branch = str(entry.get("gitBranch") or "")
        if branch:
            record.git_branch = branch
        kind = str(entry.get("type") or "")
        if kind in ("assistant", "user"):
            record.last_type = kind
            record.last_role = str((entry.get("message") or {}).get("role") or kind)
            text = _message_text(entry)
            if text:
                record.last_text = text[-4000:]
            elif _has_tool_use(entry):
                record.last_text = record.last_text or ""
            record.extra["last_has_tool_use"] = _has_tool_use(entry)

    record.state = _derive_state(record)
    record.done_hint = bool(_DONE_HINTS.search(record.last_text or ""))
    from navig_agentctl.close_marker import is_close_marker

    record.closed = is_close_marker(record.last_text or "")

    if title_scan and (not record.title or not record.first_prompt):
        for line in _head_lines(path):
            if (
                "custom-title" not in line
                and "agent-name" not in line
                and '"type":"user"' not in line.replace(" ", "")
            ):
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if entry.get("type") == "custom-title" and entry.get("customTitle"):
                record.title = str(entry["customTitle"]).strip()
            elif entry.get("type") == "agent-name" and entry.get("agentName"):
                record.agent_name = str(entry["agentName"]).strip()
            elif entry.get("type") == "user" and not record.first_prompt:
                text = _message_text(entry)
                candidate = _compact_prompt(text)
                # Skip machine noise (task notifications, tool ids, error banners): the
                # opening instruction is the first human sentence in the log.
                if len(candidate) >= 8 and _looks_like_human_prompt(candidate):
                    record.first_prompt = candidate
            if record.title and record.agent_name and record.first_prompt:
                break
    if not record.title:
        record.title = record.agent_name or _first_prompt_title(record.first_prompt or record.last_text)
    return record


def _compact_prompt(text: str, limit: int = 240) -> str:
    """A short, human 'what was this session about' line from the opening instruction."""
    clean = re.sub(r"<[^>]+>", " ", text or "")
    clean = re.sub(r"```.*?```", " ", clean, flags=re.DOTALL)
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean[:limit]


_MACHINE_NOISE = (
    "task-notification",
    "task-id",
    "toolu_",
    "completed agent",
    "output completed",
    "api error",
    "safety classifier",
    "request interrupted",
    "this session is being continued",
    "you have access to",
    "available tools",
    "mcp__",
    "[image:",
    "(no first prompt)",
    "run directly in claude code",
    "not sent to you as a request",
    "command below",
    "the user sent a new message",
    "continue from where you left off",
    "set model to",
    "system-reminder",
    "tool_result",
)


def _looks_like_human_prompt(text: str) -> bool:
    lowered = (text or "").lower().strip()
    if not lowered:
        return False
    if lowered.startswith(("<", "[", "/", "!")):
        return False
    return not any(marker in lowered for marker in _MACHINE_NOISE)


def _derive_state(record: SessionRecord) -> str:
    """A turn that the user ended is 'waiting' (for the operator); an unanswered user
    message is 'awaiting-tool-result'. Liveness overrides it in :func:`merge_live`."""
    if record.last_role == "user":
        return "awaiting-tool-result"
    if record.last_role == "assistant":
        return "waiting"
    return "unknown"


def _first_prompt_title(text: str, limit: int = 70) -> str:
    clean = re.sub(r"<[^>]+>", " ", text or "")
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean[:limit]


def scan_sessions(
    *,
    project: str = "e--projects-apps-navig",
    limit: int = 400,
    title_scan: bool = True,
) -> list[SessionRecord]:
    """Sessions for one Claude project directory (default: this NAVIG checkout)."""
    root = projects_dir() / project
    if not root.is_dir():
        return []
    files = sorted(
        (p for p in root.glob("*.jsonl") if p.is_file()),
        key=lambda p: p.stat().st_mtime if p.exists() else 0,
        reverse=True,
    )[:limit]
    return [read_session(path, title_scan=title_scan) for path in files]


def find_session(session_id: str, *, project: str = "e--projects-apps-navig") -> SessionRecord | None:
    sid = (session_id or "").strip()
    if not sid or not re.fullmatch(r"[0-9a-fA-F-]{8,64}", sid):
        return None
    path = projects_dir() / project / f"{sid}.jsonl"
    if not path.is_file():
        return None
    return read_session(path)


def read_events(
    session_id: str, *, project: str = "e--projects-apps-navig", max_bytes: int = TAIL_BYTES
) -> list[str]:
    """Recent raw text segments (for review evidence: what the session actually said)."""
    path = projects_dir() / project / f"{session_id}.jsonl"
    out: list[str] = []
    if not path.is_file():
        return out
    for line in _tail_lines(path, max_bytes=max_bytes):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and entry.get("type") in ("assistant", "user"):
            text = _message_text(entry)
            if text:
                out.append(text)
    return out


# -- live process view -----------------------------------------------------


def _resolve_cli(exe: str) -> list[str]:
    """Windows ships ``claude`` as a ``.cmd`` shim that CreateProcess cannot exec directly."""
    import shutil
    import sys

    found = shutil.which(exe)
    if not found:
        return [exe]
    if sys.platform == "win32" and found.lower().endswith((".cmd", ".bat")):
        return [os.environ.get("COMSPEC", "cmd.exe"), "/c", found]
    return [found]


def live_agents() -> dict[str, dict[str, Any]]:
    """``claude agents --json`` keyed by session id. Empty on any failure (honest unknown)."""
    exe = os.environ.get("NAVIG_CLAUDE_BIN", "").strip() or "claude"
    try:
        proc = subprocess.run(  # noqa: S603
            [*_resolve_cli(exe), "agents", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=AGENTS_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if proc.returncode != 0:
        return {}
    try:
        rows = json.loads(proc.stdout or "[]")
    except ValueError:
        return {}
    if not isinstance(rows, list):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        sid = str(row.get("sessionId") or "").strip()
        if sid:
            out[sid] = row
    return out


def merge_live(records: Iterable[SessionRecord], agents: dict[str, dict[str, Any]]) -> list[SessionRecord]:
    """Attach liveness and let a busy process override the on-disk heuristic."""
    merged: list[SessionRecord] = []
    for record in records:
        live = agents.get(record.session_id)
        if live:
            record.live = str(live.get("status") or "")
            record.pid = int(live.get("pid") or 0)
            record.cwd = record.cwd or str(live.get("cwd") or "")
            if live.get("name"):
                record.agent_name = record.agent_name or str(live["name"])
            if record.live == "busy":
                record.state = "working"
            elif record.live == "idle" and record.state == "unknown":
                record.state = "waiting"
        merged.append(record)
    return merged


def match_title(records: Iterable[SessionRecord], title: str) -> SessionRecord | None:
    """Resolve a VS Code tab title to a session, exact first then normalized."""
    target = _normalize_title(title)
    if not target:
        return None
    exact: list[SessionRecord] = []
    loose: list[SessionRecord] = []
    for record in records:
        for candidate in (record.title, record.agent_name):
            norm = _normalize_title(candidate)
            if not norm:
                continue
            if norm == target:
                exact.append(record)
                break
            if len(norm) >= 12 and (norm.startswith(target) or target.startswith(norm)):
                loose.append(record)
                break
    if exact:
        return max(exact, key=lambda r: r.last_active)
    if len(loose) == 1:
        return loose[0]
    return None


def _normalize_title(value: str) -> str:
    text = re.sub(r"[^a-z0-9]+", " ", (value or "").lower()).strip()
    text = re.sub(r"\s+", " ", text)
    return text
