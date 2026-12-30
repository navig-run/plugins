"""Approval cards: review a post on Telegram and publish it with one tap.

A card is the post itself — the real image **or video** and the exact caption —
sent to the operator's own chat with ✅ Publish / ⏭ Skip / ☰ Menu. Nothing about
the post leaves the machine in a button: ``callback_data`` is ``sc:<action>:<card id>``
and the card id is a random token whose meaning lives in ``social_cards.db``.

The card is also the post's *review surface*: one Telegram message that stays one
message. ☰ Menu opens a submenu in place (Queue index, Details, Edit,
Regenerate); ↩ Back / ✕ Close returns to the review buttons. Navigation never
sends another message — only a **new post** (or a new *version* from Edit /
Regenerate) gets a new card.

* **Publish takes two taps** (Review post → Confirm): the second tap is the
  approval, so a stray thumb never posts to a public channel. The confirmation
  is bound to who pressed, where, and the destination, words and attachment
  shown; any change (or no first tap) asks for the review again.
* **Single use.** A press claims the card (``open`` → ``running``) in one
  UPDATE; a second press answers "already handled" instead of acting twice.
* **Bound to what was shown.** The card stores the content hash it displayed;
  when the card names a Studio post (``post_id``), the approval is recorded
  against that hash (``scheduled_posts.approve``) — an edited post refuses it.
* **Expires.** An old card answers "expired" and does nothing.
* **The action is the owner's own command** (``approve_argv``), set locally by
  the CLI that created the card — a button can only run what the operator's
  machine already registered for that one card. A failed run re-opens the card
  so it can be retried; the command itself must refuse a re-publish.
* **A run whose outcome is unknown stays closed** (timeout, killed, dropped
  connection): the card says to check the destination and offers two explicit
  answers — it is there, or it is not and the post goes back to review.
  "Published" is only said when a link or receipt came back.
* **Edit is a reply.** ✏️ Edit turns the card into a one-line prompt; the
  operator replies to *that same message* with the new caption. The card's
  ``edit_argv`` command is run with a UTF-8 file holding the caption as its last
  argument and must print the new card payload (JSON) as the last stdout line.
* **Regenerate is the producer's command** (``regen_argv``) — the producer owns
  the project context and the queue, so it can rewrite the post with them. Same
  payload contract. Both produce a **new version**: the old card is marked
  superseded and a fresh card is sent below it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import secrets
import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

PREFIX = "sc:"
MODULE = "social"
CAPTION_LIMIT = 1024
TEXT_LIMIT = 4096
RUN_TIMEOUT_S = 180
REGEN_TIMEOUT_S = 300
DEFAULT_TTL = timedelta(hours=26)
QUEUE_PAGE_SIZE = 7

_ACTIONS = frozenset({"p", "s", "c", "b", "m", "d", "q", "e", "r", "x", "u", "k"})

_SCHEMA = """
CREATE TABLE IF NOT EXISTS cards (
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  content_hash TEXT,
  post_id INTEGER,
  approve_argv TEXT NOT NULL,
  skip_argv TEXT,
  cwd TEXT,
  chat_id TEXT,
  message_id INTEGER,
  has_photo INTEGER NOT NULL DEFAULT 0,
  state TEXT NOT NULL DEFAULT 'open',
  result TEXT,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  decided_at TEXT
)
"""

# Columns added after the first release. Additive only — the live DB migrates in
# place on the first connection (PRAGMA table_info → ALTER TABLE ADD COLUMN).
_EXTRA_COLUMNS: tuple[tuple[str, str], ...] = (
    ("preview_html", "TEXT"),
    ("media_kind", "TEXT"),
    ("media_name", "TEXT"),
    ("media_bytes", "INTEGER"),
    ("media_path", "TEXT"),
    ("destination", "TEXT"),
    ("destination_url", "TEXT"),
    ("content_id", "TEXT"),
    ("queue_json", "TEXT"),
    ("queue_pos", "INTEGER"),
    ("scheduled_at", "TEXT"),
    ("edit_argv", "TEXT"),
    ("regen_argv", "TEXT"),
    ("editing", "INTEGER NOT NULL DEFAULT 0"),
    ("superseded_by", "TEXT"),
    ("networks_json", "TEXT"),
    # Brain mirrors of a linked producer's cards (see card_relay): the device that
    # owns the card, and the press it is waiting to carry out.
    ("origin", "TEXT"),
    ("decision", "TEXT"),
    # What was shown (attachment bytes) and who reviewed it (the pending confirm).
    ("media_sha", "TEXT"),
    ("confirm_json", "TEXT"),
)

# Columns a caller may update on a live card (see ``update_fields``).
_UPDATABLE = frozenset(
    {
        "title", "preview_html", "content_hash", "post_id", "approve_argv", "skip_argv",
        "chat_id", "message_id", "has_photo", "state", "result", "decided_at",
        "media_kind", "media_name", "media_bytes", "media_path", "destination",
        "destination_url", "content_id", "queue_json", "queue_pos", "scheduled_at",
        "edit_argv", "regen_argv", "editing", "superseded_by", "media_sha", "confirm_json",
    }
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def db_path() -> Path:
    from navig_sdk.host import data_dir

    return Path(data_dir()) / "social_cards.db"


def _conn(path: Path | None = None) -> sqlite3.Connection:
    p = path or db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(p), timeout=10, isolation_level=None)
    c.row_factory = sqlite3.Row
    c.execute(_SCHEMA)
    have = {row["name"] for row in c.execute("PRAGMA table_info(cards)")}
    for name, typ in _EXTRA_COLUMNS:
        if name not in have:
            c.execute(f"ALTER TABLE cards ADD COLUMN {name} {typ}")
    return c


def _row_to_card(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    card = dict(row)
    card["queue"] = _queue_of(card)
    raw = card.pop("networks_json", None)
    if raw:
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            parsed = []
        if isinstance(parsed, list):
            card["networks"] = [str(x) for x in parsed if str(x).strip()]
    return card


def _queue_of(card: dict[str, Any]) -> list[dict[str, Any]]:
    raw = card.get("queue_json")
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []


# ── store ────────────────────────────────────────────────────────────────────
def create(
    *,
    title: str,
    approve_argv: list[str],
    skip_argv: list[str] | None = None,
    cwd: str | None = None,
    content_hash: str | None = None,
    post_id: int | None = None,
    ttl: timedelta = DEFAULT_TTL,
    path: Path | None = None,
    preview_html: str = "",
    media_kind: str | None = None,
    media_name: str | None = None,
    media_bytes: int | None = None,
    media_path: str | None = None,
    destination: str | None = None,
    destination_url: str | None = None,
    content_id: str | None = None,
    queue: list[dict[str, Any]] | None = None,
    position: int | None = None,
    scheduled_at: str | None = None,
    edit_argv: list[str] | None = None,
    regen_argv: list[str] | None = None,
    networks: list[str] | None = None,
) -> str:
    if not approve_argv or not all(isinstance(a, str) and a for a in approve_argv):
        raise ValueError("approve_argv must be a non-empty list of strings")
    for label, argv in (("edit_argv", edit_argv), ("regen_argv", regen_argv)):
        if argv is not None and not all(isinstance(a, str) and a for a in argv):
            raise ValueError(f"{label} must be a list of non-empty strings")
    card_id = secrets.token_urlsafe(9)  # 12 chars; callback_data stays < 64 bytes
    now = _now()
    queue_json = json.dumps(queue, ensure_ascii=False) if queue else None
    nets = [str(n).strip() for n in (networks or []) if str(n).strip()]
    networks_json = json.dumps(nets, ensure_ascii=False) if nets else None
    with _conn(path) as c:
        c.execute(
            "INSERT INTO cards (id, title, content_hash, post_id, approve_argv, skip_argv, cwd,"
            " created_at, expires_at, preview_html, media_kind, media_name, media_bytes,"
            " media_path, destination, destination_url, content_id, queue_json, queue_pos,"
            " scheduled_at, edit_argv, regen_argv, networks_json) VALUES"
            " (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                card_id,
                title,
                content_hash,
                post_id,
                json.dumps(approve_argv),
                json.dumps(skip_argv) if skip_argv else None,
                cwd,
                _iso(now),
                _iso(now + ttl),
                preview_html or None,
                media_kind,
                media_name,
                media_bytes,
                media_path,
                destination,
                destination_url,
                content_id,
                queue_json,
                position,
                scheduled_at,
                json.dumps(edit_argv) if edit_argv else None,
                json.dumps(regen_argv) if regen_argv else None,
                networks_json,
            ),
        )
    return card_id


def get(card_id: str, path: Path | None = None) -> dict[str, Any] | None:
    with _conn(path) as c:
        row = c.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
    return _row_to_card(row)


def expire_stale_cards(path: Path | None = None) -> list[str]:
    """Flip open cards past their deadline to ``expired``; returns the changed ids.

    A card is only acted on when pressed, so an unapproved card used to linger as
    "open" forever — showing up as *Awaiting review* the morning after it had
    already lapsed. The daily freeze expires the post; the card must follow it.
    """
    now = _iso(_now())
    with _conn(path) as c:
        rows = c.execute(
            "SELECT id FROM cards WHERE state = 'open' AND expires_at < ?", (now,)
        ).fetchall()
    ids = [str(row["id"]) for row in rows]
    for card_id in ids:
        update_fields(
            card_id,
            path,
            state="expired",
            result="expired before a decision",
            decided_at=now,
            editing=0,
        )
    return ids


def list_cards(
    *, state: str | None = None, limit: int = 50, path: Path | None = None
) -> list[dict[str, Any]]:
    """Newest first. ``state`` filters one lifecycle state (open, approved, …)."""
    expire_stale_cards(path)
    sql = "SELECT * FROM cards"
    args: list[Any] = []
    if state:
        sql += " WHERE state = ?"
        args.append(state)
    sql += " ORDER BY created_at DESC LIMIT ?"
    args.append(max(1, min(int(limit), 500)))
    with _conn(path) as c:
        rows = c.execute(sql, args).fetchall()
    return [card for row in rows if (card := _row_to_card(row)) is not None]


def find_by_message(
    chat_id: str, message_id: int, path: Path | None = None
) -> dict[str, Any] | None:
    """The card a message belongs to (the Edit reply rides on its review card)."""
    with _conn(path) as c:
        row = c.execute(
            "SELECT * FROM cards WHERE chat_id = ? AND message_id = ? ORDER BY created_at DESC"
            " LIMIT 1",
            (str(chat_id), int(message_id)),
        ).fetchone()
    return _row_to_card(row)


def update_fields(card_id: str, path: Path | None = None, **fields: Any) -> None:
    clean = {k: v for k, v in fields.items() if k in _UPDATABLE}
    if not clean:
        return
    sets = ", ".join(f"{k} = ?" for k in clean)
    with _conn(path) as c:
        c.execute(f"UPDATE cards SET {sets} WHERE id = ?", (*clean.values(), card_id))


def mark_sent(
    card_id: str,
    chat_id: str,
    message_id: int,
    has_photo: bool,
    path: Path | None = None,
    *,
    media: dict[str, Any] | None = None,
) -> None:
    fields: dict[str, Any] = {
        "chat_id": str(chat_id),
        "message_id": int(message_id),
        "has_photo": int(has_photo),
    }
    if media:
        fields.update(
            {
                "media_kind": media.get("kind"),
                "media_name": media.get("name"),
                "media_bytes": media.get("bytes"),
                "media_path": media.get("path") or None,
                "media_sha": _fingerprint(media.get("path")),
            }
        )
    update_fields(card_id, path, **fields)


def claim(card_id: str, path: Path | None = None) -> tuple[bool, str]:
    """``open`` → ``running`` atomically. ``(ok, reason)``."""
    card = get(card_id, path)
    if card is None:
        return False, "unknown card"
    if card["state"] != "open":
        return False, f"already {card['state']}"
    if card["expires_at"] < _iso(_now()):
        update_fields(card_id, path, state="expired")
        return False, "expired"
    with _conn(path) as c:
        n = c.execute(
            "UPDATE cards SET state = 'running' WHERE id = ? AND state = 'open'",
            (card_id,),
        ).rowcount
    return (n == 1), ("ok" if n == 1 else "already handled")


def reopen(card_id: str, result: str, path: Path | None = None) -> None:
    """A failed action returns the card to review (state open, result recorded)."""
    update_fields(card_id, path, state="open", result=result[-900:])


def finish(card_id: str, state: str, result: str, path: Path | None = None) -> None:
    update_fields(
        card_id, path, state=state, result=result[-900:], decided_at=_iso(_now()), editing=0
    )


def set_editing(card_id: str, on: bool, path: Path | None = None) -> None:
    update_fields(card_id, path, editing=1 if on else 0)


def supersede(card_id: str, new_id: str, path: Path | None = None) -> None:
    update_fields(
        card_id,
        path,
        state="superseded",
        superseded_by=new_id,
        decided_at=_iso(_now()),
        editing=0,
    )


async def retire(card_id: str, new_id: str, *, channel: Any = None,
                 path: Path | None = None) -> None:
    """Retire an older card for the same content — one live card per post version."""
    card = get(card_id, path)
    if card is None or card["state"] != "open":
        return
    supersede(card_id, new_id, path)
    if not (card.get("chat_id") and card.get("message_id")):
        return
    key = "caption" if card.get("has_photo") else "text"
    method = "editMessageCaption" if card.get("has_photo") else "editMessageText"
    await _api(channel, method, {
        "chat_id": card["chat_id"],
        "message_id": card["message_id"],
        key: "↻ <b>Replaced</b> — use the newer card below.",
        "parse_mode": "HTML",
        "reply_markup": {"inline_keyboard": []},
    })


# ── formatting helpers ──────────────────────────────────────────────────────
def _display_dt(value: str | None) -> str:
    if not value:
        return ""
    try:
        dt = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return str(value)
    return dt.strftime("%Y-%m-%d %H:%M UTC")


def _display_slot(value: str | None) -> str:
    """A slot stamp like ``2026-10-21T10:00`` → ``2026-10-21 10:00``."""
    if not value:
        return ""
    return str(value).replace("T", " ").rstrip("Z")


def _size(n: int | None) -> str:
    if not n:
        return ""
    if n >= 1024 * 1024:
        return f"{n / (1024 * 1024):.1f}".removesuffix(".0") + " MB"
    if n >= 1024:
        return f"{n / 1024:.0f} kB"
    return f"{n} B"


def _strip_tags(html: str) -> str:
    return re.sub(r"<[^>]+>", "", html)


def _fit_html(html: str, room: int) -> str:
    """Keep *html* inside *room* chars; a cut never leaves a dangling tag."""
    if room <= 0:
        return ""
    if len(html) <= room:
        return html
    plain = _strip_tags(html)
    return plain[: max(0, room - 1)].rstrip() + "…"


def _link(url: str | None, label: str) -> str:
    safe = escape(label)
    if url and str(url).startswith(("https://", "http://")):
        return f'<a href="{escape(str(url), quote=True)}">{safe}</a>'
    return safe


def _media_facts(card: dict[str, Any]) -> str:
    """The one attachment line: what kind and how big, never a file name or path."""
    kind = (card.get("media_kind") or "").lower()
    label = {"video": "Video", "photo": "Image", "document": "File"}.get(kind)
    if not label:
        if not card.get("has_photo"):
            return "Text only"
        label = "Image"
    size = _size(card.get("media_bytes"))
    return f"{label} {size}" if size else label


def _destination_html(card: dict[str, Any]) -> str:
    label = card.get("destination") or ""
    if not label:
        return ""
    return "📬 " + _link(card.get("destination_url"), label)


def _queue_counts(card: dict[str, Any]) -> tuple[int, int, int]:
    queue = _queue_of(card)
    total = len(queue)
    sent = sum(1 for x in queue if str(x.get("state") or "") in ("sent", "published"))
    skipped = sum(1 for x in queue if str(x.get("state") or "") == "skipped")
    return total, sent, skipped


def _position(card: dict[str, Any]) -> int:
    queue = _queue_of(card)
    pos = card.get("queue_pos")
    if isinstance(pos, int) and 1 <= pos <= len(queue):
        return pos
    for i, item in enumerate(queue, 1):
        if str(item.get("state") or "") == "current":
            return i
    return 1


#: Queue states that will never be sent: they must not inflate the position.
_DEAD_STATES = ("sent", "published", "skipped", "expired", "failed")


def _sendable_summary(card: dict[str, Any]) -> tuple[int, int, int, int]:
    """``(position, posts_to_send, missed_before, total)``.

    The card is "post 1 of 29 to send", not "post 7 of 35": the six earlier
    slots expired without ever going out and must not make the owner think
    they are still waiting behind them. Missed slots are counted, not hidden.
    """
    queue = _queue_of(card)
    raw = _position(card)
    expired_before = 0
    sendable: list[int] = []
    for index, item in enumerate(queue, 1):
        state = str(item.get("state") or "")
        if state in _DEAD_STATES:
            if index < raw and state in ("expired", "failed"):
                expired_before += 1
            continue
        sendable.append(index)
    pos = (sendable.index(raw) + 1) if raw in sendable else 1
    return pos, len(sendable), expired_before, len(queue)


def _next_slot(card: dict[str, Any]) -> dict[str, Any] | None:
    queue = _queue_of(card)
    pos = _position(card)
    for item in queue[pos:]:
        if str(item.get("state") or "") not in _DEAD_STATES:
            return item
    return None


def _slot_line(item: dict[str, Any]) -> str:
    label = str(item.get("label") or item.get("ref") or "").strip()
    day = str(item.get("day") or "").strip()
    bits = [b for b in (day, label) if b]
    return escape(" · ".join(bits)) if bits else ""


def _queue_line(card: dict[str, Any]) -> str:
    pos, to_send, missed, total = _sendable_summary(card)
    if not total:
        return ""
    line = f"📋 <b>Post {pos} of {to_send} to send</b>"
    if missed:
        line += f" · <i>{missed} expired before it</i>"
    nxt = _next_slot(card)
    slot = _slot_line(nxt) if nxt else ""
    if slot:
        line += f"\n➡️ next {slot}"
    elif pos == to_send:
        line += " · last to send"
    return line


def _networks(card: dict[str, Any]) -> list[str]:
    """Every destination this card will post to, as labels (never a bare handle)."""
    out: list[str] = []
    for key in ("networks", "targets", "destinations"):
        value = card.get(key)
        if isinstance(value, (list, tuple)):
            for item in value:
                if isinstance(item, dict):
                    label = str(item.get("label") or item.get("name") or item.get("handle") or "").strip()
                else:
                    label = str(item or "").strip()
                if label and label not in out:
                    out.append(label)
        elif isinstance(value, str) and value.strip() and value.strip() not in out:
            out.append(value.strip())
    destination = str(card.get("destination") or "").strip()
    if destination and not any(destination in label for label in out):
        out.append(destination)
    return out


def _where(card: dict[str, Any]) -> str:
    """Where this would go — the platform and the handle, linked when we can."""
    targets = _networks(card)
    if not targets:
        return "Destination not recorded"
    destination = str(card.get("destination") or "").strip()
    url = str(card.get("destination_url") or "").strip()
    parts = [
        _link(url, target) if target == destination else escape(target)
        for target in targets[:6]
    ]
    shown = ", ".join(parts)
    if len(targets) > 6:
        shown += f" · +{len(targets) - 6}"
    if url.startswith("https://t.me/") and "telegram" not in shown.split("<")[0].lower():
        shown = f"Telegram · {shown}"
    return shown


# ── views (one message, rewritten in place) ─────────────────────────────────
def compose_review(
    card: dict[str, Any],
    preview_html: str | None = None,
    *,
    headline: str = "Ready for review",
    status: str = "Awaiting approval",
) -> str:
    """The review card: state, destination, plan, then the post exactly as it will read."""
    preview = (card.get("preview_html") or "") if preview_html is None else preview_html
    head = f"🔔 <b>{escape(card['title'])} · {headline}</b>\n"
    head += f"{_where(card)} · {_media_facts(card)}\n"
    head += f"<i>{status}</i>"
    sched = _display_slot(card.get("scheduled_at"))
    if sched:
        head += f"\n🗓 Planned {escape(sched)}"
    tail_bits = []
    q = _queue_line(card)
    if q:
        tail_bits.append(q)
    tail_bits.append(f"⏳ <i>Expires {escape(_display_dt(card['expires_at']))}</i>")
    tail = "\n\n" + "\n".join(tail_bits)
    limit = CAPTION_LIMIT if card.get("has_photo") or card.get("media_kind") else TEXT_LIMIT
    room = limit - len(head) - len(tail) - 2
    body = _fit_html(preview or "(no text)", room) or "(no text)"
    return head + "\n\n" + body + tail


def compose_confirm(card: dict[str, Any]) -> str:
    return compose_review(
        card,
        headline="Confirm publishing",
        status="The next tap publishes this now. It cannot be undone.",
    )


def compose_menu(card: dict[str, Any]) -> str:
    total, sent, skipped = _queue_counts(card)
    lines = [f"☰ <b>{escape(card['title'])}</b>", "<i>Review menu — nothing is posted.</i>", ""]
    dest = _destination_html(card)
    if dest:
        lines.append(dest)
    lines.append(_media_facts(card))
    if total:
        pos, to_send, missed, _ = _sendable_summary(card)
        queue_line = f"📋 <b>Post {pos} of {to_send} to send</b>"
        if missed:
            queue_line += f" · <i>{missed} expired before it</i>"
        if sent or skipped:
            queue_line += f" · {sent} sent"
            if skipped:
                queue_line += f" · {skipped} skipped"
        lines.append(queue_line)
    sched = _display_slot(card.get("scheduled_at"))
    if sched:
        lines.append(f"🗓 {escape(sched)}")
    lines.append(f"⏳ <i>Expires {escape(_display_dt(card['expires_at']))}</i>")
    lines.append("")
    lines.append("<i>Queue shows every post this channel will send.</i>")
    return "\n".join(lines)


def compose_details(card: dict[str, Any]) -> str:
    lines = [
        "🧾 <b>Details</b>",
        f"<i>{escape(card['title'])}</i>",
        "",
    ]
    dest = card.get("destination") or ""
    if dest:
        lines.append("📬 <b>Destination</b>")
        lines.append("  " + _link(card.get("destination_url"), dest))
    lines.append("🎬 <b>Media</b>")
    kind = (card.get("media_kind") or "text").lower()
    name = card.get("media_name") or ""
    size = _size(card.get("media_bytes"))
    lines.append("  " + escape(" · ".join(b for b in (kind, name, size) if b)))
    total, sent, skipped = _queue_counts(card)
    if total:
        lines.append("📋 <b>Queue</b>")
        pos, to_send, missed, _ = _sendable_summary(card)
        queue_line = f"  post {pos} of {to_send} to send"
        if missed:
            queue_line += f" · {missed} expired before it"
        if sent or skipped:
            queue_line += f" · {sent} sent · {skipped} skipped"
        lines.append(escape(queue_line))
    sched = _display_slot(card.get("scheduled_at"))
    if sched:
        lines.append(f"🗓 <b>Scheduled</b>\n  {escape(sched)}")
    lines.append("🔐 <b>Binding</b>")
    h = (card.get("content_hash") or "").replace("sha256:", "")
    binding = f"  draft version {h[:16]}…" if h else "  no content hash"
    if card.get("post_id"):
        binding += f" · studio post #{card['post_id']}"
    lines.append(escape(binding))
    if card.get("content_id"):
        lines.append("🆔 <b>Content</b>")
        lines.append("  " + escape(str(card["content_id"])))
    lines.append(f"⏳ <i>Expires {escape(_display_dt(card['expires_at']))}</i>")
    return "\n".join(lines)


def compose_queue(card: dict[str, Any], page: int | None = None) -> tuple[str, int, int]:
    """The index of every post that will be sent. Returns (text, page, pages)."""
    queue = _queue_of(card)
    total = len(queue)
    if not total:
        return ("📋 <b>Queue</b>\n\n<i>This card has no queue attached.</i>", 0, 1)
    pages = max(1, (total + QUEUE_PAGE_SIZE - 1) // QUEUE_PAGE_SIZE)
    pos = _position(card)
    if page is None:
        page = (pos - 1) // QUEUE_PAGE_SIZE
    page = max(0, min(page, pages - 1))
    start = page * QUEUE_PAGE_SIZE
    _, sent, skipped = _queue_counts(card)
    _, to_send, _, _ = _sendable_summary(card)
    expired = sum(1 for x in queue if str(x.get("state") or "") == "expired")
    counts = f"{total} posts · {to_send} to send · {sent} sent"
    if skipped:
        counts += f" · {skipped} skipped"
    if expired:
        counts += f" · {expired} expired"
    lines = [
        f"📋 <b>Queue</b> · page {page + 1}/{pages}",
        f"<i>{counts} · 👉 is this one</i>",
        "",
    ]
    icons = {"sent": "✅", "published": "✅", "skipped": "⏭", "expired": "⌛",
             "failed": "❌", "current": "👉"}
    for i in range(start, min(start + QUEUE_PAGE_SIZE, total)):
        item = queue[i]
        state = str(item.get("state") or "")
        icon = "👉" if i + 1 == pos else icons.get(state, "▫️")
        slot = _slot_line(item)
        lines.append(f"{icon} {i + 1:>2} · {slot}")
    lines += ["", "<i>✅ sent · ⏭ skipped · ⌛ expired · 👉 this post · ▫️ upcoming</i>"]
    return "\n".join(lines), page, pages


def compose_edit_prompt(card: dict[str, Any]) -> str:
    return (
        f"✏️ <b>Edit the caption</b>\n<i>{escape(card['title'])}</i>\n\n"
        "Reply to <b>this card</b> with the new caption.\n"
        "Telegram HTML is allowed (<code>&lt;b&gt;</code>, <code>&lt;i&gt;</code>, "
        "<code>&lt;a&gt;</code>).\n\n"
        "<i>Saving freezes a new version — a fresh card is sent below this one.</i>"
    )


# ── keyboards ────────────────────────────────────────────────────────────────
def _cb(action: str, card_id: str, arg: str | int | None = None) -> str:
    data = f"{PREFIX}{action}:{card_id}"
    if arg is not None:
        data += f":{arg}"
    return data


def keyboard(
    card_id: str,
    stage: str = "review",
    *,
    page: int | None = None,
    pages: int = 1,
    edit: bool = False,
    regen: bool = False,
) -> list[list[dict[str, str]]]:
    if stage == "confirm":
        return [
            [
                {"text": "✅ Confirm — publish now", "callback_data": _cb("c", card_id)},
                {"text": "↩ Back", "callback_data": _cb("b", card_id)},
            ]
        ]
    if stage == "unknown":
        return [
            [{"text": "✅ It is posted", "callback_data": _cb("k", card_id)}],
            [{"text": "🔁 Not there — review again", "callback_data": _cb("u", card_id)}],
        ]
    if stage == "menu":
        rows: list[list[dict[str, str]]] = [
            [
                {"text": "📋 Queue", "callback_data": _cb("q", card_id)},
                {"text": "🧾 Details", "callback_data": _cb("d", card_id)},
            ]
        ]
        actions = []
        if edit:
            actions.append({"text": "✏️ Edit", "callback_data": _cb("e", card_id)})
        if regen:
            actions.append({"text": "🔄 Regenerate", "callback_data": _cb("r", card_id)})
        if actions:
            rows.append(actions)
        rows.append([{"text": "↩ Back to card", "callback_data": _cb("b", card_id)}])
        return rows
    if stage == "queue":
        nav: list[dict[str, str]] = []
        if pages > 1:
            current = page or 0
            prev_page = (current - 1) % pages
            next_page = (current + 1) % pages
            nav.append({"text": "◀ Prev", "callback_data": _cb("q", card_id, prev_page)})
            nav.append({"text": "Next ▶", "callback_data": _cb("q", card_id, next_page)})
        rows = ([nav] if nav else []) + [
            [
                {"text": "↩ More", "callback_data": _cb("m", card_id)},
                {"text": "✕ Close", "callback_data": _cb("b", card_id)},
            ]
        ]
        return rows
    if stage == "details":
        return [[
            {"text": "↩ More", "callback_data": _cb("m", card_id)},
            {"text": "✕ Close", "callback_data": _cb("b", card_id)},
        ]]
    if stage == "edit":
        return [[{"text": "✕ Cancel", "callback_data": _cb("x", card_id)}]]
    return [
        [
            {"text": "👀 Review post", "callback_data": _cb("p", card_id)},
            {"text": "⏭ Skip", "callback_data": _cb("s", card_id)},
        ],
        [
            {"text": "☰ More", "callback_data": _cb("m", card_id)},
        ],
    ]


def compose_caption(
    title: str, preview_html: str, expires_at: str, note: str = ""
) -> str:
    """Legacy plain renderer kept for callers/tests that only have the three facts."""
    head = f"🔔 <b>{escape(title)}</b>\n<i>Preview — this is exactly what will be posted:</i>\n\n"
    tail = (
        f"\n\n⏳ <i>Expires {escape(expires_at.replace('T', ' ').rstrip('Z'))} UTC</i>"
    )
    if note:
        tail += f"\n{note}"
    room = CAPTION_LIMIT - len(head) - len(tail)
    body = (
        preview_html
        if len(preview_html) <= room
        else escape(_strip_tags(preview_html))[: max(0, room - 1)] + "…"
    )
    return head + body + tail


# ── the card message ─────────────────────────────────────────────────────────
def _media_payload(path: Path, card: dict[str, Any]) -> dict[str, Any]:
    return {
        "kind": (card.get("media_kind") or ("video" if path.suffix.lower() in
                                            (".mp4", ".mov", ".m4v", ".webm") else "photo")),
        "name": path.name,
        "bytes": path.stat().st_size if path.is_file() else None,
        "path": str(path.resolve()),
    }


def send(
    card_id: str,
    *,
    preview_html: str | None = None,
    photo: Path | None = None,
    video: Path | None = None,
    chat_id: str | None = None,
    path: Path | None = None,
) -> int:
    """Post the card to the operator's chat; returns the Telegram message id.

    A photo or video card carries the *real* media — the preview is the artifact.
    Text cards are plain messages.
    """
    import requests

    from navig.messaging.notify_operator import resolve_operator_chat_id
    from navig.messaging.secrets import resolve_telegram_bot_token

    card = get(card_id, path)
    if card is None:
        raise ValueError(f"no card {card_id}")
    token = resolve_telegram_bot_token()
    target = (chat_id or card.get("chat_id") or resolve_operator_chat_id() or "").strip()
    if not token or not target:
        raise RuntimeError(
            "Telegram is not configured (bot token / operator chat) — run: navig init"
        )
    media_path = video if video is not None else photo
    if media_path is not None and not media_path.is_file():
        raise FileNotFoundError(str(media_path))
    if preview_html is not None:
        update_fields(card_id, path, preview_html=preview_html)
        card["preview_html"] = preview_html
    if media_path is not None:
        media = _media_payload(media_path, card)
        update_fields(
            card_id,
            path,
            media_kind=media["kind"],
            media_name=media["name"],
            media_bytes=media["bytes"],
            media_path=media["path"],
        )
        card.update(
            media_kind=media["kind"],
            media_name=media["name"],
            media_bytes=media["bytes"],
            media_path=media["path"],
        )

    text = compose_review(card)
    markup = json.dumps({"inline_keyboard": keyboard(card_id, edit=bool(card.get("edit_argv")),
                                                     regen=bool(card.get("regen_argv")))})
    base = f"https://api.telegram.org/bot{token}"
    if media_path is not None and video is not None:
        with media_path.open("rb") as fh:
            resp = requests.post(
                f"{base}/sendVideo",
                data={
                    "chat_id": target,
                    "caption": text,
                    "parse_mode": "HTML",
                    "reply_markup": markup,
                    "supports_streaming": "true",
                },
                files={"video": (media_path.name, fh)},
                timeout=300,
            )
        has_media = True
    elif media_path is not None:
        with media_path.open("rb") as fh:
            resp = requests.post(
                f"{base}/sendPhoto",
                data={
                    "chat_id": target,
                    "caption": text,
                    "parse_mode": "HTML",
                    "reply_markup": markup,
                },
                files={"photo": (media_path.name, fh)},
                timeout=120,
            )
        has_media = True
    else:
        resp = requests.post(
            f"{base}/sendMessage",
            json={
                "chat_id": target,
                "text": text,
                "parse_mode": "HTML",
                "reply_markup": json.loads(markup),
                "disable_web_page_preview": True,
            },
            timeout=30,
        )
        has_media = False
    data = resp.json() if resp.content else {}
    if not data.get("ok"):
        raise RuntimeError(
            f"Telegram refused the card: {data.get('description') or resp.status_code}"
        )
    message_id = int(data["result"]["message_id"])
    mark_sent(
        card_id,
        target,
        message_id,
        has_media,
        path,
        media=_media_payload(media_path, card) if media_path is not None else None,
    )
    _register_with_brain(card_id, path)
    return message_id


def _register_with_brain(card_id: str, path: Path | None) -> None:
    """On a linked install the bot's presses land on the brain: tell it about the card.

    Best effort — the card is already on the phone; a brain that cannot be reached
    only means its buttons answer later (re-sent with ``telegram_post.py --card``).
    """
    try:
        from navig_social.social import card_relay

        if card_relay.linked():
            card_relay.register_card(card_id, path)
    except Exception:  # noqa: BLE001 — never fail a delivered card
        logger.warning("card %s: brain registration failed", card_id, exc_info=True)


# ── presses (run inside the Telegram bot process) ────────────────────────────
def _http_api(method: str, payload: dict[str, Any]) -> dict[str, Any]:
    """A bot call without a live channel (the OS / a CLI process)."""
    import requests

    from navig.messaging.secrets import resolve_telegram_bot_token

    token = resolve_telegram_bot_token()
    if not token:
        return {"ok": False, "description": "no telegram token"}
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{token}/{method}", json=payload, timeout=40
        )
        return resp.json() if resp.content else {}
    except Exception as exc:  # noqa: BLE001 — an edit must never lose an action's result
        return {"ok": False, "description": str(exc)}


async def _api(channel: Any, method: str, payload: dict[str, Any]) -> dict[str, Any]:
    if channel is not None:
        try:
            return await channel._api_call(method, payload) or {"ok": True}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "description": str(exc)}
    return await asyncio.to_thread(_http_api, method, payload)


async def _edit_body(
    channel: Any, card: dict[str, Any], text: str, markup: list | None
) -> None:
    """Rewrite the card's body and buttons in place (never a new message)."""
    key = "caption" if card.get("has_photo") else "text"
    method = "editMessageCaption" if card.get("has_photo") else "editMessageText"
    payload: dict[str, Any] = {
        "chat_id": card["chat_id"],
        "message_id": card["message_id"],
        key: text,
        "parse_mode": "HTML",
        "reply_markup": {"inline_keyboard": markup or []},
    }
    await _api(channel, method, payload)


async def _set_view(
    channel: Any, card: dict[str, Any], view: str, page: int | None = None
) -> None:
    edit = bool(card.get("edit_argv"))
    regen = bool(card.get("regen_argv"))
    if view == "menu":
        text = compose_menu(card)
        markup = keyboard(card["id"], "menu", edit=edit, regen=regen)
    elif view == "details":
        text = compose_details(card)
        markup = keyboard(card["id"], "details")
    elif view == "queue":
        text, page, pages = compose_queue(card, page)
        markup = keyboard(card["id"], "queue", page=page, pages=pages)
    elif view == "edit":
        text = compose_edit_prompt(card)
        markup = keyboard(card["id"], "edit")
    else:
        text = compose_review(card)
        markup = keyboard(card["id"], edit=edit, regen=regen)
    await _edit_body(channel, card, text, markup)


async def _set_result(
    channel: Any, card: dict[str, Any], html: str, markup: list | None = None
) -> None:
    text = f"🔔 <b>{escape(card['title'])}</b>\n\n{html}"
    await _edit_body(channel, card, text, markup)


async def _run(argv: list[str], cwd: str | None) -> tuple[int, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd or None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
    except OSError as exc:
        # A missing executable or cwd must come back as a failure the caller handles
        # (it reopens the card) — raising here left the claimed card stuck in 'running'.
        return 127, f"could not start {argv[0] if argv else 'command'}: {exc}"
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=REGEN_TIMEOUT_S)
    except asyncio.TimeoutError:
        proc.kill()
        return 124, f"timed out after {REGEN_TIMEOUT_S}s"
    return proc.returncode or 0, (out or b"").decode("utf-8", "replace")


_LOCAL_PATH = re.compile(
    r"""(?:[A-Za-z]:[\\/]|(?<![\w:/.])/(?=(?:home|Users|tmp|var|opt|root|srv|mnt)/))"""
    r"""(?:[^\\/:*?"'<>|\r\n]+[\\/])*([^\\/:*?"'<>|\s]*)"""
)
_AMBIGUOUS = re.compile(
    r"timed?[ -]?out|timeout|connection (?:reset|aborted|closed)|remote ?disconnected", re.I
)


def _tail(text: str, lines: int = 4) -> str:
    """The last lines of a command's output, with local paths reduced to the file name."""
    rows = [r for r in text.strip().splitlines() if r.strip()]
    return _LOCAL_PATH.sub(lambda m: m.group(1) or "…", "\n".join(rows[-lines:]))


def _outcome_unknown(rc: int, out: str) -> bool:
    """Did the command start and then lose track of whether the post went out?"""
    return rc == 124 or rc < 0 or (rc not in (0, 127) and bool(_AMBIGUOUS.search(out)))


def _receipt(out: str, destination_url: str | None) -> tuple[str, str]:
    """``(link, receipt id)`` the provider returned; empty strings when it gave neither."""
    link = ident = ""
    for line in reversed(out.strip().splitlines()):
        try:
            data = json.loads(line.strip())
        except ValueError:
            continue
        if isinstance(data, dict):
            link = str(data.get("url") or data.get("message_url") or data.get("permalink") or "")
            ident = str(data.get("message_id") or data.get("post_id") or data.get("receipt") or "")
            if link or ident:
                break
    if not link.startswith("https://"):
        host = re.match(r"https://[^/]+/", str(destination_url or ""))
        patterns = [r"https://t\.me/[\w/]+/\d+"]
        if host:
            patterns.append(re.escape(host.group(0)) + r"[^\s\"'<>]*\d")
        found = re.search("|".join(patterns), out)
        link = found.group(0) if found else ""
    if not ident:
        found = re.search(r"\bmessage(?:[ _]id)?[ =:#]+(\d+)", out, re.I)
        ident = f"message {found.group(1)}" if found else ""
    return link, ident


def _destination_name(card: dict[str, Any]) -> str:
    return escape(str(card.get("destination") or "the destination"))


def _published_html(card: dict[str, Any], out: str) -> str:
    link, ident = _receipt(out, card.get("destination_url"))
    if link:
        return f"✅ <b>Published</b>\n{_link(link, 'Open the post')}"
    if ident:
        return f"✅ <b>Published</b>\nReceipt: {escape(ident)}"
    return (
        "📨 <b>Accepted by provider</b>\n"
        f"No link or receipt came back — check {_destination_name(card)} to see it live."
    )


async def _set_unknown(channel: Any, card: dict[str, Any]) -> None:
    markup = keyboard(card["id"], "unknown")
    url = str(card.get("destination_url") or "")
    if url.startswith("https://"):
        markup = [[{"text": "Open destination", "url": url}]] + markup
    await _set_result(
        channel,
        card,
        "❓ <b>Outcome unknown</b>\nThe command started but never confirmed, so the post may "
        f"already be live.\nCheck {_destination_name(card)} first, then answer below.",
        markup,
    )


def _binding(card: dict[str, Any]) -> str:
    """Everything a confirmation was given for: destination, words and attachment."""
    facts = [
        card.get("destination"), card.get("destination_url"), card.get("preview_html"),
        card.get("content_hash"), card.get("media_sha"), _fingerprint(card.get("media_path")),
        card.get("approve_argv"),
    ]
    return hashlib.sha256(json.dumps(facts).encode("utf-8")).hexdigest()


def _attachment_changed(card: dict[str, Any]) -> bool:
    shown = card.get("media_sha")
    # A mirror on the brain has no file: the computer that holds it checks before publishing.
    if not shown or not card.get("media_path") or card.get("origin"):
        return False
    return _fingerprint(card["media_path"]) != shown


def _pressed_by(callback_query: dict[str, Any]) -> list[str]:
    chat = ((callback_query.get("message") or {}).get("chat") or {}).get("id")
    return [str((callback_query.get("from") or {}).get("id")), str(chat)]


def _confirm_refusal(card: dict[str, Any], callback_query: dict[str, Any]) -> str:
    """Why this confirm press must not publish; empty when it may."""
    try:
        seen = json.loads(card.get("confirm_json") or "")
    except ValueError:
        return "tap Review post again"
    if seen.get("who") != _pressed_by(callback_query):
        return "the review was opened by someone else or elsewhere — tap Review post"
    if seen.get("bind") != _binding(card) or _attachment_changed(card):
        return "the post changed since you reviewed it — review it again"
    return ""


def _payload_of(out: str) -> dict[str, Any] | None:
    """The producer's new card payload: the last JSON object printed."""
    for line in reversed(out.strip().splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if isinstance(data, dict) and (
            data.get("preview_html") or data.get("caption") or data.get("content_hash")
        ):
            return data
    return None


def _record_studio_approval(card: dict[str, Any]) -> None:
    if not card.get("post_id"):
        return
    from navig.store.scheduled_posts import get_scheduled_posts

    get_scheduled_posts().approve(
        int(card["post_id"]),
        decided_by="telegram-card",
        content_hash=card.get("content_hash") or None,
    )


def _rewrite_expect_hash(argv: list[str], new_hash: str | None) -> list[str]:
    """Keep the caller's ``--expect-hash`` guard pointed at the version shown."""
    if not new_hash:
        return list(argv)
    out = list(argv)
    for i, token in enumerate(out[:-1]):
        if token == "--expect-hash":
            out[i + 1] = new_hash
            break
    return out


def _fingerprint(media_path: Any) -> str | None:
    """Content hash of a media file; None when there is none to read."""
    if not media_path:
        return None
    digest = hashlib.sha256()
    try:
        with open(str(media_path), "rb") as fh:
            while chunk := fh.read(1 << 20):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _payload_media_path(payload: dict[str, Any]) -> Any:
    """Both forms a producer may use: ``media.path`` or a top-level ``media_path``."""
    media = payload.get("media") if isinstance(payload.get("media"), dict) else {}
    return media.get("path") or payload.get("media_path")


def _media_changed(
    old: dict[str, Any], payload: dict[str, Any], before: str | None = None
) -> bool:
    """True only when the producer replaced the media file itself.

    A caption-only edit/regenerate stays in the SAME message — that is the whole
    point of the card. Only a genuinely new artifact needs a new message.
    """
    new_path = _payload_media_path(payload)
    old_path = old.get("media_path")
    # A producer may overwrite the file it was given: compare what it holds, not its name.
    if old_path and (not new_path or Path(str(new_path)) == Path(str(old_path))):
        after = _fingerprint(old_path)
        if after is not None and after != before:
            return True
    if not new_path:
        return False
    if not old_path:
        return True
    try:
        return Path(str(new_path)).resolve() != Path(str(old_path)).resolve()
    except OSError:
        return True


def _apply_in_place(
    card: dict[str, Any], payload: dict[str, Any], path: Path | None
) -> dict[str, Any]:
    """Adopt the producer's new caption/hash/binding into this same card."""
    new_hash = payload.get("content_hash") or card.get("content_hash")
    try:
        argv = json.loads(card["approve_argv"])
    except (TypeError, ValueError):
        argv = []
    approve = payload.get("approve_argv")
    if not isinstance(approve, list) or not approve:
        approve = _rewrite_expect_hash([str(a) for a in argv], new_hash)
    queue = payload.get("queue")
    update_fields(
        card["id"],
        path,
        title=str(payload.get("title") or card["title"]),
        preview_html=str(
            payload.get("preview_html")
            or payload.get("caption")
            or card.get("preview_html")
            or ""
        ),
        content_hash=new_hash,
        post_id=payload.get("post_id", card.get("post_id")),
        approve_argv=json.dumps([str(a) for a in approve]),
        content_id=payload.get("content_id") or card.get("content_id"),
        queue_json=(json.dumps(queue, ensure_ascii=False)
                    if isinstance(queue, list) else card.get("queue_json")),
        queue_pos=payload.get("position") or card.get("queue_pos"),
        scheduled_at=payload.get("scheduled_at") or card.get("scheduled_at"),
        editing=0,
        confirm_json=None,
        state="open",
    )
    return get(card["id"], path) or card


def _new_version(
    old: dict[str, Any], payload: dict[str, Any], *, channel: Any, path: Path | None
) -> dict[str, Any] | None:
    """Freeze a new card version from a producer payload and send it below the old card.

    Only used when the artifact's media really changed (a message's media cannot
    be swapped in place). Caption-only edits keep the original message.
    """
    media = payload.get("media") if isinstance(payload.get("media"), dict) else {}
    approve = payload.get("approve_argv")
    if not isinstance(approve, list) or not approve:
        approve = _rewrite_expect_hash(
            json.loads(old["approve_argv"]), payload.get("content_hash")
        )
    queue = payload.get("queue") if isinstance(payload.get("queue"), list) else old.get("queue")
    media_path = _payload_media_path(payload) or old.get("media_path")
    try:
        new_id = create(
            title=str(payload.get("title") or old["title"]),
            approve_argv=[str(a) for a in approve],
            skip_argv=(json.loads(old["skip_argv"]) if old.get("skip_argv") else None),
            cwd=old.get("cwd"),
            content_hash=payload.get("content_hash") or old.get("content_hash"),
            post_id=payload.get("post_id", old.get("post_id")),
            preview_html=str(
                payload.get("preview_html") or payload.get("caption") or old.get("preview_html")
                or ""
            ),
            media_kind=media.get("kind") or old.get("media_kind"),
            media_name=media.get("name") or old.get("media_name"),
            media_bytes=media.get("bytes") or old.get("media_bytes"),
            media_path=media_path,
            destination=payload.get("destination") or old.get("destination"),
            destination_url=payload.get("destination_url") or old.get("destination_url"),
            content_id=payload.get("content_id") or old.get("content_id"),
            queue=queue,
            position=payload.get("position") or old.get("queue_pos"),
            scheduled_at=payload.get("scheduled_at") or old.get("scheduled_at"),
            edit_argv=(json.loads(old["edit_argv"]) if old.get("edit_argv") else None),
            regen_argv=(json.loads(old["regen_argv"]) if old.get("regen_argv") else None),
            path=path,
        )
    except ValueError:
        return None
    media_file = Path(str(media_path or ""))
    try:
        if media_file.is_file():
            kind = str(media.get("kind") or old.get("media_kind") or "photo")
            if kind == "video":
                send(new_id, video=media_file, chat_id=old.get("chat_id"), path=path)
            else:
                send(new_id, photo=media_file, chat_id=old.get("chat_id"), path=path)
        else:
            send(new_id, chat_id=old.get("chat_id"), path=path)
    except Exception as exc:  # noqa: BLE001 — a failed send must not lose the new card row
        finish(new_id, "failed", f"card not delivered: {exc}", path)
        return {"error": str(exc), "card_id": new_id}
    supersede(old["id"], new_id, path)
    return {"card_id": new_id, "preview_html": payload.get("preview_html")}


async def publish(
    card_id: str, *, channel: Any = None, path: Path | None = None, claimed: bool = False
) -> tuple[bool, str]:
    """Run the card's approve command once, on a confirmed card."""
    card = get(card_id, path)
    if card is None:
        return False, "This card no longer exists"
    if not claimed:  # a press handler claims before it spawns (see handle)
        ok, reason = claim(card_id, path)
        if not ok:
            return False, f"Not done: {reason}"
    card = get(card_id, path) or card
    if _attachment_changed(card):
        detail = "the attachment changed since it was reviewed"
        reopen(card_id, detail, path)
        await _set_result(
            channel,
            card,
            "❌ <b>Not published</b> — the attachment changed since you reviewed it.",
            keyboard(card_id, "review", edit=bool(card.get("edit_argv")),
                     regen=bool(card.get("regen_argv"))),
        )
        return False, detail
    try:
        _record_studio_approval(card)
    except Exception as exc:  # noqa: BLE001 — a refused binding stops the publish
        reopen(card_id, f"approval refused: {exc}", path)
        await _set_result(
            channel,
            card,
            f"❌ <b>Approval refused</b>\n<code>{escape(str(exc))[:300]}</code>",
            keyboard(card_id, "review", edit=bool(card.get("edit_argv")),
                     regen=bool(card.get("regen_argv"))),
        )
        return False, str(exc)
    await _set_result(
        channel, card, "⏳ <b>Sending…</b>\nWaiting for the provider. Nothing to press."
    )
    try:
        rc, out = await _run(json.loads(card["approve_argv"]), card.get("cwd"))
    except asyncio.CancelledError:  # shutting down mid-send: never offer a blind retry
        finish(card_id, "unknown", "interrupted while sending", path)
        raise
    if rc == 0:
        finish(card_id, "approved", out, path)
        await _set_result(channel, card, _published_html(card, out))
        return True, _tail(out, 3)
    if _outcome_unknown(rc, out):
        finish(card_id, "unknown", out or f"exit {rc}", path)
        await _set_unknown(channel, card)
        return False, f"outcome unknown (exit {rc}): {_tail(out)}"
    # Re-open: the operator may retry; the command itself refuses a re-publish.
    reopen(card_id, out, path)
    await _set_result(
        channel,
        card,
        f"❌ <b>Not published</b> (exit {rc})\n<code>{escape(_tail(out))}</code>",
        keyboard(card_id, "review", edit=bool(card.get("edit_argv")),
                 regen=bool(card.get("regen_argv"))),
    )
    return False, f"exit {rc}: {_tail(out)}"


async def skip(
    card_id: str, *, channel: Any = None, path: Path | None = None, claimed: bool = False
) -> tuple[bool, str]:
    card = get(card_id, path)
    if card is None:
        return False, "This card no longer exists"
    if not claimed:  # a press handler claims before it spawns (see handle)
        ok, reason = claim(card_id, path)
        if not ok:
            return False, f"Not done: {reason}"
    argv = json.loads(card["skip_argv"]) if card.get("skip_argv") else None
    rc, out = (await _run(argv, card.get("cwd"))) if argv else (0, "skipped")
    finish(card_id, "skipped" if rc == 0 else "failed", out, path)
    if rc == 0:
        await _set_result(channel, card, "⏭ <b>Skipped</b> — nothing was posted.")
        return True, "skipped"
    await _set_result(
        channel, card, f"❌ <b>Skip failed</b> (exit {rc})\n<code>{escape(_tail(out))}</code>"
    )
    return False, _tail(out)


async def _apply_producer(
    card: dict[str, Any],
    argv: list[str],
    *,
    extra_args: list[str],
    channel: Any,
    path: Path | None,
    working_html: str,
) -> tuple[bool, str]:
    """Run a producer command that re-freezes the post and prints a new card payload."""
    await _set_result(channel, card, working_html)
    before = _fingerprint(card.get("media_path"))
    rc, out = await _run(argv + extra_args, card.get("cwd"))
    payload = _payload_of(out) if rc == 0 else None
    if payload is None:
        reopen(card["id"], out, path)
        note = (
            f"❌ <b>Not changed</b> (exit {rc})\n<code>{escape(_tail(out))}</code>"
            if rc != 0
            else "❌ <b>Not changed</b> — the command returned no new card payload."
        )
        await _set_result(
            channel,
            card,
            note,
            keyboard(card["id"], "review", edit=bool(card.get("edit_argv")),
                     regen=bool(card.get("regen_argv"))),
        )
        return False, _tail(out)
    if not _media_changed(card, payload, before):
        # The normal edit/regenerate path: same message, new version inside it.
        updated = _apply_in_place(card, payload, path)
        await _set_view(channel, updated, "review")
        return True, updated["id"]
    result = _new_version(card, payload, channel=channel, path=path)
    if not result or result.get("error"):
        reopen(card["id"], json.dumps(result or {}), path)
        await _set_result(
            channel,
            card,
            "❌ <b>New version could not be delivered</b>\n"
            f"<code>{escape(str((result or {}).get('error') or 'unknown'))[:300]}</code>",
            keyboard(card["id"], "review", edit=bool(card.get("edit_argv")),
                     regen=bool(card.get("regen_argv"))),
        )
        return False, "delivery failed"
    await _set_result(
        channel,
        card,
        "↻ <b>New media — the card below replaces this one.</b>",
    )
    return True, str(result.get("card_id") or "")


async def edit_caption(
    card_id: str, caption: str, *, channel: Any = None, path: Path | None = None
) -> tuple[bool, str]:
    """Apply an operator-authored caption via the producer's ``edit_argv``."""
    card = get(card_id, path)
    if card is None:
        return False, "This card no longer exists"
    if not card.get("edit_argv"):
        return False, "Editing is not available for this card."
    if card["state"] != "open":
        return False, f"Already {card['state']}"
    if not caption.strip():
        return False, "The new caption is empty."
    set_editing(card_id, False, path)
    fd, tmp = tempfile.mkstemp(prefix="navig-card-edit-", suffix=".txt")
    try:
        with open(fd, "w", encoding="utf-8") as fh:
            fh.write(caption)
        return await _apply_producer(
            card,
            json.loads(card["edit_argv"]),
            extra_args=[tmp],
            channel=channel,
            path=path,
            working_html="✏️ <b>Applying your edit…</b>",
        )
    finally:
        try:
            Path(tmp).unlink(missing_ok=True)
        except OSError:
            pass


async def regenerate(
    card_id: str, *, channel: Any = None, path: Path | None = None, claimed: bool = False
) -> tuple[bool, str]:
    """Run the producer's ``regen_argv`` — a fresh post from queue + project context."""
    card = get(card_id, path)
    if card is None:
        return False, "This card no longer exists"
    if not card.get("regen_argv"):
        return False, "Regeneration is not available for this card."
    if not claimed:  # a press handler claims before it spawns (see handle)
        ok, reason = claim(card_id, path)
        if not ok:
            return False, f"Not done: {reason}"
    card = get(card_id, path) or card
    return await _apply_producer(
        card,
        json.loads(card["regen_argv"]),
        extra_args=[],
        channel=channel,
        path=path,
        working_html="🔄 <b>Regenerating</b> with the queue and project context…",
    )


_RELAY_NOTES = {
    "publish": "⏳ <b>Publishing…</b>\nThe computer that holds this post carries it out — "
               "usually within seconds (when it is on).",
    "skip": "⏳ <b>Skipping…</b>",
    "regenerate": "🔄 <b>Regenerating…</b>",
    "edit": "✏️ <b>Applying your edit…</b>",
}


async def _relay(channel: Any, card: dict[str, Any], decision: str, text: str = "",
                 path: Path | None = None) -> None:
    """A claimed mirror card: leave the decision for the producer that owns it."""
    from navig_social.social import card_relay

    card_relay.decide(card["id"], decision, text, path)
    await _set_result(channel, card, _RELAY_NOTES[decision])


async def handle(
    channel: Any, callback_query: dict[str, Any], data: str, *, path: Path | None = None
) -> None:
    from navig.telegram.plugin_callbacks import answer

    body = data[len(PREFIX):] if data.startswith(PREFIX) else ""
    action, _, rest = body.partition(":")
    card_id, _, arg = rest.partition(":")
    if action not in _ACTIONS or not card_id:
        await answer(channel, callback_query, "Unknown button")
        return
    card = get(card_id, path)
    if card is None:
        await answer(channel, callback_query, "This card no longer exists")
        return
    if card["state"] == "unknown":
        if action == "k":
            finish(card_id, "approved", "confirmed by the operator after checking", path)
            await answer(channel, callback_query, "Recorded as posted")
            await _set_result(
                channel, card, "✅ <b>Posted</b> — confirmed by you after checking."
            )
        elif action == "u":
            reopen(card_id, "operator checked: not posted", path)
            update_fields(card_id, path, confirm_json=None, decided_at=None)
            await answer(channel, callback_query, "Back to review")
            await _set_view(channel, get(card_id, path) or card, "review")
        else:
            await answer(channel, callback_query, "Outcome unknown — check the destination first")
            await _set_unknown(channel, card)
        return
    if card["state"] != "open" or action in ("u", "k"):
        done = {"running": "sending", "approved": "sent"}.get(card["state"], card["state"])
        await answer(channel, callback_query, f"Already {done}")
        return
    if card["expires_at"] < _iso(_now()):
        finish(card_id, "expired", "expired before a decision", path)
        await answer(channel, callback_query, "Expired — nothing was posted")
        await _set_result(channel, card, "⌛ <b>Expired</b> — nothing was posted.")
        return

    # ── navigation: all of it rewrites this one message ──
    if action == "p":
        if _attachment_changed(card):
            await answer(channel, callback_query,
                         "The attachment changed since this card was sent — send a new card.")
            return
        seen = {"who": _pressed_by(callback_query), "bind": _binding(card)}
        update_fields(card_id, path, confirm_json=json.dumps(seen))
        await answer(channel, callback_query, "Check the preview, then confirm")
        await _edit_body(channel, card, compose_confirm(card), keyboard(card_id, "confirm"))
        return
    if action in ("b", "x", "m"):
        update_fields(card_id, path, confirm_json=None)
    if action == "b":
        set_editing(card_id, False, path)
        await answer(channel, callback_query)
        await _set_view(channel, card, "review")
        return
    if action == "x":
        set_editing(card_id, False, path)
        await answer(channel, callback_query, "Edit cancelled")
        await _set_view(channel, card, "review")
        return
    if action == "m":
        await answer(channel, callback_query)
        await _set_view(channel, card, "menu")
        return
    if action == "d":
        await answer(channel, callback_query)
        await _set_view(channel, card, "details")
        return
    if action == "q":
        await answer(channel, callback_query)
        try:
            page = int(arg) if arg else 0
        except ValueError:
            page = 0
        await _set_view(channel, card, "queue", page)
        return
    if action == "e":
        if not card.get("edit_argv"):
            await answer(channel, callback_query, "Editing is not available for this card.")
            return
        set_editing(card_id, True, path)
        await answer(channel, callback_query, "Reply to the card with the new caption")
        await _set_view(channel, card, "edit")
        return
    if action == "r":
        if not card.get("regen_argv"):
            await answer(channel, callback_query, "Regeneration is not available for this card.")
            return
        ok, reason = claim(card_id, path)
        if not ok:
            await answer(channel, callback_query, f"Already handled ({reason})")
            return None
        await answer(channel, callback_query, "Regenerating…")
        if card.get("origin"):
            await _relay(channel, card, "regenerate", path=path)
            return None
        return _spawn(
            _report(regenerate(card_id, channel=channel, path=path, claimed=True), channel,
                    card, "Regeneration failed"),
            f"social-card-regen-{card_id}",
        )

    # Skip and the confirmed publish are single-use: claim the card HERE, before the
    # press returns, so a second tap while the command runs is refused — the work
    # itself then runs off the update loop.
    if action == "c":
        refusal = _confirm_refusal(card, callback_query)
        if refusal:
            update_fields(card_id, path, confirm_json=None)
            await answer(channel, callback_query, f"Not published: {refusal}")
            await _set_view(channel, card, "review")
            return None
    ok, reason = claim(card_id, path)
    if not ok:
        await answer(channel, callback_query, f"Already handled ({reason})")
        return None
    if card.get("origin"):  # a linked producer's card: it does the work, not us
        await answer(channel, callback_query, "Skipping…" if action == "s" else "Publishing…")
        await _relay(channel, card, "skip" if action == "s" else "publish", path=path)
        return None
    if action == "s":
        await answer(channel, callback_query, "Skipping…")
        return _spawn(
            _report(skip(card_id, channel=channel, path=path, claimed=True), channel, card,
                    "Skip failed"),
            f"social-card-skip-{card_id}",
        )

    # action == "c": the confirmed publish
    await answer(channel, callback_query, "Publishing…")
    return _spawn(
        _report(publish(card_id, channel=channel, path=path, claimed=True), channel, card,
                "Not published"),
        f"social-card-publish-{card_id}",
    )


async def _report(action: Any, channel: Any, card: dict[str, Any], what: str) -> None:
    """Await a card action; a refusal that never reached the card is said in the chat.

    The callback query was already answered ("Publishing…"), and Telegram takes
    only one answer per press — so a late failure is a message, not a toast.
    publish/skip/regenerate write their own result onto the card; this only
    covers the cases that stop before it (card gone, already handled).
    """
    ok, detail = await action
    if ok or channel is None or not card.get("chat_id"):
        return
    if detail.startswith("Not done") or "no longer exists" in detail:
        try:
            await channel.send_message(
                str(card["chat_id"]), f"{what}: {escape(detail[:300])}", parse_mode="HTML"
            )
        except Exception:  # noqa: BLE001 — best effort
            pass


def _spawn(coro: Any, name: str) -> asyncio.Task:
    """Run the claimed action off the update loop.

    Telegram polling awaits each update in turn, so an inline publish (up to
    ``RUN_TIMEOUT_S``) froze every other button and message for its duration.
    The card is already claimed (``running``), so a second press still answers
    "already handled" while the task runs.
    """
    try:
        from navig.core.background import spawn
    except ImportError:  # a core older than the helper
        task = asyncio.ensure_future(coro)
        _BG.add(task)
        task.add_done_callback(_BG.discard)
        return task
    return spawn(coro, name=name)


_BG: set[asyncio.Task] = set()


async def handle_reply(
    channel: Any, chat_id: Any, reply_to: Any, text: str, *, path: Path | None = None
) -> bool:
    """A reply to an editing card is its new caption. True when it was consumed.

    Shared by the ``telegram:message`` hook (inside the daemon) and the
    standalone card runner (`navig social card-runner`) used on installs whose
    brain is another computer.
    """
    text = (text or "").strip()
    if not text or not reply_to or chat_id is None:
        return False
    card = find_by_message(str(chat_id), int(reply_to), path)
    if card is None or not card.get("editing") or card["state"] != "open":
        return False
    if card.get("origin"):
        ok, _reason = claim(card["id"], path)
        if ok:
            set_editing(card["id"], False, path)
            await _relay(channel, card, "edit", text, path)
        return True
    ok, detail = await edit_caption(card["id"], text, channel=channel, path=path)
    if not ok and channel is not None:
        try:
            await channel.send_message(
                str(chat_id), f"✏️ Edit not applied: {escape(detail[:300])}", parse_mode="HTML"
            )
        except Exception:  # noqa: BLE001 — best effort
            pass
    return True


async def handle_message(event: Any) -> None:
    """``telegram:message`` hook: a reply to an editing card is its new caption."""
    if getattr(event, "cancel", False):
        return
    context = getattr(event, "context", None) or {}
    if context.get("is_group"):
        return
    if not _module_enabled():
        return
    meta = context.get("metadata") or {}
    consumed = await handle_reply(
        context.get("channel"),
        context.get("chat_id"),
        meta.get("reply_to"),
        str(context.get("text") or ""),
    )
    if consumed:
        event.cancel = True


def _module_enabled() -> bool:
    try:
        from navig.modules.registry import get_registry

        return bool(get_registry().is_enabled(MODULE))
    except Exception:  # noqa: BLE001 — unreadable state must not eat chat
        return False
