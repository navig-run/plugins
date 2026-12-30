"""Telegram delivery for the daily brief: one formatted message + the .md file.

Telegram does not render Markdown *files* in a viewer — it shows a text document and renders the
message body. So the brief goes out as both: a formatted summary message (Telegram markup, clickable
sources) and the complete `.md` attached as a document you can open in Typora on any device.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from navig_perplexity.brief import source_headings

API = "https://api.telegram.org/bot{token}/{method}"


class TelegramError(RuntimeError):
    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.hint = hint


def _load_config() -> dict:
    """NAVIG's global config (yaml), read directly — no dependency on `navig` being on PATH."""
    candidates = []
    override = os.environ.get("NAVIG_CONFIG_DIR", "").strip()
    if override:
        candidates.append(Path(override) / "config.yaml")
    candidates.append(Path.home() / ".navig" / "config.yaml")
    for path in candidates:
        try:
            import yaml  # noqa: PLC0415 - optional, ships with navig core
        except ImportError:  # pragma: no cover
            yaml = None
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        if yaml is not None:
            try:
                data = yaml.safe_load(text) or {}
            except Exception:  # noqa: BLE001 - a broken config is not a crash
                data = {}
            if isinstance(data, dict):
                return data
        return {}
    return {}


def _config_value(key: str) -> str:
    """Dotted lookup in the global config (e.g. telegram.bot_token)."""
    node = _load_config()
    for part in key.split("."):
        if not isinstance(node, dict) or part not in node:
            return ""
        node = node[part]
    if isinstance(node, list):
        return str(node[0]) if node else ""
    return str(node) if node is not None else ""


def _shared_token() -> str:
    """The bot token as NAVIG core resolves it (vault, then ``.env``, then config).

    Reading only the environment and ``config.yaml`` missed a token kept in the vault, so
    `brief --telegram` refused on an install that had one. Core is optional here.
    """
    try:
        from navig.messaging.secrets import resolve_telegram_bot_token  # noqa: PLC0415

        return str(resolve_telegram_bot_token() or "").strip()
    except Exception:  # noqa: BLE001 - core missing or vault locked: fall back to config
        return ""


def token() -> str:
    return (os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
            or _shared_token()
            or _config_value("telegram.bot_token"))


def default_chat() -> str:
    return (os.environ.get("TELEGRAM_CHAT_ID", "").strip()
            or _config_value("telegram.owner_uid")
            or _config_value("telegram.chat_id")
            or _config_value("telegram.allowed_users"))


def masked(value: str) -> str:
    return f"{value[:4]}…{value[-4:]}" if len(value) > 12 else ("****" if value else "(none)")


def _error_detail(exc: urllib.error.HTTPError) -> str:
    try:
        payload = json.loads(exc.read().decode("utf-8", "replace"))
        return str(payload.get("description") or "")[:200]
    except (OSError, ValueError):
        return ""


def _post(method: str, key: str, data: dict[str, Any], *, timeout: float = 30.0) -> dict[str, Any]:
    url = API.format(token=urllib.parse.quote(key, safe=":"), method=method)
    body = urllib.parse.urlencode(data).encode()
    request = urllib.request.Request(url, data=body, method="POST",
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - fixed host
            return json.loads(response.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        detail = _error_detail(exc)
        if exc.code == 401:
            raise TelegramError(f"Telegram rejected the bot token ({masked(key)})") from None
        if exc.code == 400 and "chat not found" in detail.lower():
            raise TelegramError("Telegram: chat not found",
                                "open the bot in Telegram and press Start once, or pass --telegram <chat id>") from None
        raise TelegramError(f"Telegram error {exc.code}: {detail}") from None
    except (urllib.error.URLError, OSError) as exc:
        raise TelegramError(f"could not reach Telegram: {str(exc)[:160]}") from None


def _post_file(method: str, key: str, fields: dict[str, Any], *, file_field: str,
               path: Path, timeout: float = 60.0) -> dict[str, Any]:
    url = API.format(token=urllib.parse.quote(key, safe=":"), method=method)
    boundary = f"----navig{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n"
                      f"{value}\r\n".encode())
    chunks.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{file_field}\"; "
                  f"filename=\"{path.name}\"\r\nContent-Type: text/markdown\r\n\r\n".encode())
    chunks.append(path.read_bytes())
    chunks.append(f"\r\n--{boundary}--\r\n".encode())
    request = urllib.request.Request(url, data=b"".join(chunks), method="POST",
                                     headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - fixed host
            return json.loads(response.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        raise TelegramError(f"Telegram error {exc.code}: {_error_detail(exc)}") from None
    except (urllib.error.URLError, OSError) as exc:
        raise TelegramError(f"could not reach Telegram: {str(exc)[:160]}") from None


def summary_html(markdown: str, *, limit: int = 380) -> str:
    """A Telegram-renderable summary: title, one line per topic, first lines of each answer."""
    lines = markdown.splitlines()
    parts: list[str] = []
    topic = ""
    in_sources = False
    headings = source_headings()
    body: list[str] = []
    def flush() -> None:
        nonlocal body
        if topic:
            excerpt = " ".join(" ".join(body).split())[:limit]
            if excerpt:
                parts.append(f"<b>{_html(topic)}</b>\n{_html(excerpt)}")
        body = []
    for line in lines:
        if line.startswith("# "):
            parts.append(f"<b>{_html(line[2:].strip())}</b>")
        elif line.startswith("## "):
            flush()
            topic = re.sub(r"^\d+\.\s*", "", line[3:].strip())
            in_sources = False
        elif line.strip("*") in headings and line.startswith("**"):
            in_sources = True
        elif topic and not in_sources and line.strip() and not line.startswith("_"):
            body.append(line.strip())
    flush()
    return "\n\n".join(parts)[:4000]


def _html(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def post_brief(path: Path, *, chat: str = "", caption: str = "") -> dict[str, Any]:
    """Send the summary message and the document; one bot token, one chat."""
    key = token()
    if not key:
        raise TelegramError("no Telegram bot token configured",
                            "set TELEGRAM_BOT_TOKEN, or `navig config set telegram.bot_token <token>`")
    target = str(chat or default_chat()).strip()
    if not target:
        raise TelegramError("no Telegram chat configured",
                            "pass --telegram <chat id>, or `navig config set telegram.owner_uid <your id>`")
    markdown = path.read_text(encoding="utf-8")
    message = summary_html(markdown) or markdown[:3800]
    sent_message = _post("sendMessage", key, {
        "chat_id": target, "text": message, "parse_mode": "HTML",
        "disable_web_page_preview": "true"})
    document = _post_file("sendDocument", key, {"chat_id": target,
                                                "caption": caption or path.name},
                          file_field="document", path=path)
    return {"ok": True, "chat": str(target), "file": str(path),
            "message_id": (sent_message.get("result") or {}).get("message_id"),
            "document_id": (document.get("result") or {}).get("message_id")}


#: The Brain never received the document, so sending it from here cannot send it twice.
_NOT_RECEIVED = ("brain_not_upgraded", "unreachable")


def deliver_brief(path: Path, *, chat: str = "", title: str = "Daily brief") -> dict[str, Any]:
    """Send the brief to NAVIG OS and Telegram, as formatted text.

    The ``.md`` file comes along only when the text did not fit in one Telegram message.

    NAVIG core delivers it (:mod:`navig.notify.document`): through the Brain on a linked machine, and
    following the "Daily briefing" switches. An explicit *chat*, a core without that module, or a
    Brain that cannot take documents falls back to posting from this machine.

    Returns ``{ok, sent, feed, …}``: *sent* is Telegram, *feed* is NAVIG OS, *reason* says what is
    missing. Raises :class:`TelegramError` when it could not be delivered.
    """
    if chat:
        return _deliver_from_here(path, chat=chat, title=title)
    try:
        from navig.brain.client import BrainUnavailable  # noqa: PLC0415
        from navig.notify import document  # noqa: PLC0415
    except ImportError:
        return _deliver_from_here(path, title=title)
    try:
        outcome = document.deliver(path.name, path.read_text(encoding="utf-8"), type_key="briefing")
    except BrainUnavailable as exc:
        if exc.reason not in _NOT_RECEIVED:
            raise TelegramError(f"the brief was not delivered: {exc}") from exc
        why = ("the Brain needs an update to take documents" if exc.reason == "brain_not_upgraded"
               else "the Brain could not be reached")
        result = _deliver_from_here(path, title=title)
        reason = "; ".join(r for r in (result.get("reason"), f"Not in NAVIG OS: {why}") if r)
        return {**result, "feed": False, "reason": reason}
    except ValueError as exc:
        raise TelegramError(f"the brief was not delivered: {exc}") from exc

    result = {"file": str(path), "feed_id": outcome.get("feed_id"), "feed": bool(outcome.get("feed_id"))}
    if outcome.get("skipped") == "duplicate":
        return {**result, "ok": True, "sent": False, "reason": "This brief was already delivered."}
    telegram = next((c for c in outcome.get("channels") or [] if c.get("channel") == "telegram"), None)
    result.update(ok=document.delivered(outcome), sent=bool(telegram and telegram.get("ok")))
    if telegram is None:
        result["reason"] = "Telegram is off or paused for the daily briefing"
    elif not telegram.get("ok"):
        result["reason"] = f"Telegram did not take it: {telegram.get('detail') or 'no reason given'}"
    return result


def _deliver_from_here(path: Path, *, chat: str = "", title: str = "Daily brief") -> dict[str, Any]:
    """Record the brief in this install's Feed and post it while ``briefing`` is on for Telegram.

    Without NAVIG core there is no switch to follow, so it is simply posted.
    """
    try:
        from navig.notify.publish import publish_sync  # noqa: PLC0415
    except ImportError:
        return {**post_brief(path, chat=chat), "sent": True, "feed": False}
    box: dict[str, Any] = {}

    def _send() -> bool:
        try:
            box["sent"] = post_brief(path, chat=chat)
        except TelegramError as exc:
            box["error"] = exc
            raise
        return True

    markdown = path.read_text(encoding="utf-8")
    outcome = publish_sync("briefing", title, markdown, telegram=_send, data={"source": "perplexity"})
    if "error" in box:
        raise box["error"]
    feed = {"feed_id": outcome.get("feed_id"), "feed": bool(outcome.get("feed_id"))}
    if "sent" not in box:
        return {"ok": True, "sent": False, "file": str(path), **feed,
                "reason": "Telegram is off or paused for the daily briefing"}
    return {**box["sent"], "sent": True, **feed}


def send_message(text: str, *, chat: str = "") -> dict[str, Any]:
    key = token()
    if not key:
        raise TelegramError("no Telegram bot token configured",
                            "set TELEGRAM_BOT_TOKEN, or `navig config set telegram.bot_token <token>`")
    target = str(chat or default_chat()).strip()
    if not target:
        raise TelegramError("no Telegram chat configured", "pass a chat id or configure telegram.owner_uid")
    result = _post("sendMessage", key, {"chat_id": target, "text": text, "parse_mode": "HTML"})
    return {"ok": True, "chat": target, "message_id": (result.get("result") or {}).get("message_id")}
