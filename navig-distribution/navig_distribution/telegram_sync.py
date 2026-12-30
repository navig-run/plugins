"""Read recent personal messages from the owner's Telegram account into the intake.

This module is the only place in vacation mode that touches the network, and it
only *reads*. Sending stays behind the approval gate in ``telegram_outreach``.

Group chatter is deliberately excluded: a campaign's business is what a person
wrote to us, not what a hundred testers said to each other.
"""

from __future__ import annotations

import contextlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

DEFAULT_DAYS = 7
MAX_DIALOGS = 300
MAX_PER_CHAT = 40


def _text_of(message: Any) -> str:
    text = getattr(message, "message", None) or getattr(message, "text", None) or ""
    return str(text)


CAMPAIGN_DIR = Path.home() / "campaign"


def campaign_session(account: str) -> Path | None:
    """The campaign runner's own session for ``account``, when one is configured."""
    if not account:
        return None
    path = CAMPAIGN_DIR / "sessions" / f"{account}.session"
    return path if path.exists() else None


@contextlib.asynccontextmanager
async def _client(account: str):
    """A campaign session when it exists, otherwise NAVIG's own Telegram account.

    The campaign session is the one that actually receives tester replies, so it
    wins; NAVIG's core session is a fallback for a machine that only has that.
    """
    path = campaign_session(account)
    if path is not None:
        from telethon import TelegramClient  # optional dependency, imported late

        env: dict[str, str] = {}
        env_file = CAMPAIGN_DIR / ".env"
        if env_file.exists():
            for line in env_file.read_text(encoding="utf-8").splitlines():
                key, _, value = line.strip().partition("=")
                if key in {"TG_API_ID", "TG_API_HASH"} and value:
                    env[key] = value
        if not env.get("TG_API_ID") or not env.get("TG_API_HASH"):
            raise RuntimeError(
                f"the campaign session exists at {path} but {env_file} has no "
                "TG_API_ID / TG_API_HASH")
        client = TelegramClient(str(path), int(env["TG_API_ID"]), env["TG_API_HASH"])
        await client.connect()
        try:
            if not await client.is_user_authorized():
                raise RuntimeError(f"the campaign session at {path} is not authorised")
            yield client
        finally:
            await client.disconnect()
        return
    from navig.telegram.user_client import UserClient

    async with UserClient() as client:
        yield client


async def fetch_recent(*, days: int = DEFAULT_DAYS, account: str = "") -> list[dict[str, Any]]:
    """Personal (`non-bot, non-group`) inbound messages newer than ``days``."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=max(1, int(days)))
    out: list[dict[str, Any]] = []
    async with _client(account) as client:
        me = await client.get_me()
        async for dialog in client.iter_dialogs(limit=MAX_DIALOGS):
            entity = getattr(dialog, "entity", None)
            if entity is None or getattr(dialog, "is_group", False):
                continue
            if getattr(dialog, "is_channel", False) or getattr(entity, "bot", False):
                continue
            if getattr(entity, "id", None) == getattr(me, "id", None):
                continue
            try:
                messages = await client.get_messages(entity, limit=MAX_PER_CHAT)
            except Exception:  # noqa: BLE001 — one unreadable chat must not stop the sweep
                continue
            for message in reversed(messages or []):
                if getattr(message, "out", False):
                    continue
                stamp = getattr(message, "date", None)
                if stamp is not None:
                    if stamp.tzinfo is None:
                        stamp = stamp.replace(tzinfo=timezone.utc)
                    if stamp < cutoff:
                        continue
                text = _text_of(message)
                if not text.strip():
                    continue
                sender = getattr(message, "sender", None)
                out.append({
                    "id": str(getattr(message, "id", "")),
                    "platform": "telegram",
                    "chat_id": str(getattr(entity, "id", "")),
                    "identity": str(getattr(entity, "id", "")),
                    "sender": (getattr(sender, "first_name", None)
                               or getattr(entity, "first_name", None)
                               or getattr(entity, "title", None) or ""),
                    "username": getattr(entity, "username", None) or "",
                    "text": text,
                    "received_at": (stamp.astimezone(timezone.utc).replace(microsecond=0).isoformat()
                                    if stamp is not None else None),
                })
    return out

async def send_to_me(text: str, *, account: str = "") -> dict[str, Any]:
    """Write one message into the owner's own Saved Messages.

    A digest is for the owner, never for a tester: the recipient is the account's
    own peer, so this path cannot reach a third party even if it is misused.
    """
    body = str(text or "").strip()
    if not body:
        raise ValueError("a digest needs something to say")
    async with _client(account) as client:
        me = await client.get_me()
        peer = getattr(me, "id", None) or "me"
        message = await client.send_message(peer, body)
    return {"ok": True, "message_id": getattr(message, "id", None), "peer": str(peer)}


