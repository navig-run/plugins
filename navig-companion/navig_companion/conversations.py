"""Read the operator's recent conversations for context-aware quizzes.

Two stores are used, in order of freshness:

* ``~/.navig/data/chats.db`` — NAVIG's imported chats (conversations/messages).
* ``~/.navig/data/recall/index.db`` — the recall index of every agent session on
  this machine (Claude/Codex/NAVIG jsonl transcripts). This is usually the most
  recent one — "what was I talking about" lives here.

Everything is read-only. A missing or locked database is a normal condition, not
an error: the caller falls back to a plain quiz.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

HOME = Path.home() / ".navig"
CHATS_DB = HOME / "data" / "chats.db"
RECALL_DB = HOME / "data" / "recall" / "index.db"


@dataclass(frozen=True)
class ConversationRef:
    id: str
    title: str
    source: str  # "chats" | "recall"
    when: str
    turns: int


def _connect(path: Path) -> sqlite3.Connection | None:
    try:
        return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return None


def recent(limit: int = 10) -> list[ConversationRef]:
    """Recent conversations, newest first, without loading their text."""
    refs: list[ConversationRef] = []
    con = _connect(CHATS_DB)
    if con is not None:
        try:
            for row in con.execute(
                "select id, title, coalesce(updated_at, created_at, ''), message_count "
                "from conversations order by coalesce(updated_at, created_at, '') desc limit ?",
                (limit,),
            ):
                refs.append(ConversationRef(str(row[0]), str(row[1] or "Untitled chat"), "chats", str(row[2]), int(row[3] or 0)))
        except sqlite3.Error:
            pass
        finally:
            con.close()

    con = _connect(RECALL_DB)
    if con is not None:
        try:
            for row in con.execute(
                "select s.source_id, s.title, s.project, s.last_ts, s.turns "
                "from sources s where s.turns > 0 order by s.last_ts desc limit ?",
                (limit,),
            ):
                title = str(row[1] or "")
                project = str(row[2] or "")
                label = title or f"{project or 'session'}"
                refs.append(ConversationRef(f"recall:{row[0]}", label, "recall", str(row[3] or ""), int(row[4] or 0)))
        except sqlite3.Error:
            pass
        finally:
            con.close()

    refs.sort(key=lambda ref: ref.when, reverse=True)
    return refs[:limit]


def load(ref: str | None = None, *, max_turns: int = 40) -> tuple[str, str]:
    """(title, transcript text) for a reference or the newest conversation."""
    refs = recent(limit=20)
    chosen: ConversationRef | None = None
    if ref:
        if ref.startswith("recall:") or ref.startswith("chats:"):
            chosen = next((r for r in refs if r.id == ref), None)
        elif ref.isdigit():
            index = int(ref)
            chosen = refs[index] if 0 <= index < len(refs) else None
        else:
            lowered = ref.lower()
            chosen = next((r for r in refs if lowered in r.title.lower()), None)
    if chosen is None and refs:
        chosen = refs[0]
    if chosen is None:
        return "", ""

    if chosen.source == "chats":
        con = _connect(CHATS_DB)
        if con is not None:
            try:
                rows = list(
                    con.execute(
                        "select role, text from messages where conversation_id = ? order by position desc limit ?",
                        (chosen.id.replace("chats:", ""), max_turns),
                    )
                )
            except sqlite3.Error:
                rows = []
            finally:
                con.close()
            if rows:
                rows.reverse()
                text = "\n".join(f"{role}: {str(body or '').strip()}" for role, body in rows if body)
                return chosen.title, text

    con = _connect(RECALL_DB)
    if con is not None:
        try:
            source_id = chosen.id.split(":", 1)[1] if chosen.id.startswith("recall:") else None
            if source_id:
                rows = list(
                    con.execute(
                        "select speaker, text from turns where source_id = ? order by ts desc limit ?",
                        (source_id, max_turns),
                    )
                )
                rows.reverse()
                text = "\n".join(f"{speaker}: {str(body or '').strip()[:4000]}" for speaker, body in rows if body)
                title = chosen.title
                if not title:
                    title = next(
                        (str(r[0]) for r in con.execute("select title from sources where source_id = ?", (source_id,))),
                        "session",
                    )
                return title, text
        except sqlite3.Error:
            pass
        finally:
            con.close()
    return chosen.title, ""


def list_text(limit: int = 10) -> str:
    refs = recent(limit=limit)
    if not refs:
        return "no recent conversations found"
    lines = []
    for index, ref in enumerate(refs):
        lines.append(f"{index}. [{ref.source}] {ref.title} — {ref.when} ({ref.turns} turns)")
    return "\n".join(lines)


def as_context(transcript: str, *, max_chars: int = 6000) -> str:
    """Trim a transcript for the LLM prompt."""
    text = transcript.strip()
    return text[-max_chars:] if len(text) > max_chars else text


__all__ = ["ConversationRef", "recent", "load", "list_text", "as_context"]

