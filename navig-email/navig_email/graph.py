"""Microsoft Graph mailbox, normalized to the Gmail JSON shape the mailroom already speaks.

The rest of the plugin (watch, rules, stats, the OTP pipeline) was written against one
message shape: Gmail's raw JSON. Rather than fork every consumer, this backend translates
Graph into that shape — headers as ``payload.headers``, the body as plain text in
``payload._text`` (what ``_extract_body`` returns), ``internalDate`` in milliseconds, and
a ``threadId`` from ``conversationId``.

Incremental sync uses Graph's **delta query**: the ``@odata.deltaLink`` is the cursor and
travels opaquely in the watch state (``graph:<base64url>``), exactly like Gmail's
historyId. An invalid or expired delta is a 404 — the same signal that makes the watch
fall back to a time-window search.

Attribution caveat: Graph does not return the SMTP ``Authentication-Results`` header, so
OTP mail read through Graph usually has no SPF/DKIM verdict. The gates treat that as
"unverified" and hold the code for a click instead of submitting — a Graph mailbox is
therefore a reader, not (yet) an auto-submit path. Say it plainly rather than pretending.
"""

from __future__ import annotations

import base64
import re
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from navig_sdk.files import atomic_write_json, load_json_safe

from . import graph_auth
from .errors import ConnectorAPIError, ConnectorAuthError
from .imap import html_to_text

CONNECTOR_ID = "outlook_graph"
GRAPH = "https://graph.microsoft.com/v1.0"
CURSOR_PREFIX = "graph:"
PAGE_LIMIT = 5

_SELECT = (
    "id,conversationId,internetMessageId,receivedDateTime,subject,from,toRecipients,ccRecipients,"
    "bodyPreview,hasAttachments,isDraft,parentFolderId,internetMessageHeaders,body"
)


def _state_path(state_path: Path | None) -> Path:
    if state_path is not None:
        return Path(state_path)
    import os

    base = Path(os.environ.get("NAVIG_DATA_DIR", Path.home() / ".navig" / "data"))
    return base / "mailroom" / "graph_state.json"


def encode_cursor(link: str) -> str:
    raw = base64.urlsafe_b64encode(str(link).encode("utf-8")).decode("ascii").rstrip("=")
    return f"{CURSOR_PREFIX}{raw}"


def decode_cursor(cursor: str) -> str:
    text = str(cursor or "")
    if not text.startswith(CURSOR_PREFIX):
        raise ConnectorAPIError(CONNECTOR_ID, 404, "history cursor is not a Graph delta link")
    raw = text[len(CURSOR_PREFIX) :]
    if not raw or raw == "0":
        raise ConnectorAPIError(CONNECTOR_ID, 404, "no Graph delta link yet")
    padding = "=" * (-len(raw) % 4)
    try:
        return base64.urlsafe_b64decode(raw + padding).decode("utf-8")
    except (ValueError, UnicodeDecodeError) as exc:
        raise ConnectorAPIError(CONNECTOR_ID, 404, "corrupt Graph delta link") from exc


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _search_term(query: str) -> tuple[str, str]:
    """``("subject", "verification code")`` from a Gmail-syntax query, best effort."""
    subject = re.search(r'subject:"([^"]+)"', query)
    if subject:
        return "subject", subject.group(1)
    subject = re.search(r"subject:(\S+)", query)
    if subject:
        return "subject", subject.group(1)
    body = re.search(r'body:"([^"]+)"', query)
    if body:
        return "", body.group(1)
    return "", ""


def to_gmail_message(raw: dict[str, Any]) -> dict[str, Any]:
    """Graph ``message`` → the raw-Gmail JSON shape every consumer already understands."""
    headers = [
        {"name": str(h.get("name", "")), "value": str(h.get("value", ""))}
        for h in (raw.get("internetMessageHeaders") or [])
        if isinstance(h, dict) and h.get("name")
    ]

    def header(name: str) -> str:
        low = name.lower()
        for item in headers:
            if item["name"].lower() == low:
                return item["value"]
        return ""

    sender = (raw.get("from") or {}).get("emailAddress") or {}
    if not header("From") and sender:
        name, address = sender.get("name", ""), sender.get("address", "")
        value = f"{name} <{address}>" if name else address
        if value:
            headers.append({"name": "From", "value": value})
    if not header("To"):
        tos = [
            ((r or {}).get("emailAddress") or {}).get("address", "")
            for r in (raw.get("toRecipients") or [])
        ]
        if any(tos):
            headers.append({"name": "To", "value": ", ".join(t for t in tos if t)})
    if not header("Subject"):
        headers.append({"name": "Subject", "value": str(raw.get("subject") or "")})
    if not header("Date") and raw.get("receivedDateTime"):
        headers.append({"name": "Date", "value": str(raw["receivedDateTime"])})

    body = raw.get("body") or {}
    content = str(body.get("content") or "")
    text = content if str(body.get("contentType") or "").lower() == "text" else html_to_text(content)
    if not text:
        text = str(raw.get("bodyPreview") or "")

    received = str(raw.get("receivedDateTime") or "")
    internal_ms = 0
    if received:
        try:
            internal_ms = int(datetime.fromisoformat(received.replace("Z", "+00:00")).timestamp() * 1000)
        except ValueError:
            internal_ms = 0

    labels = ["DRAFT"] if raw.get("isDraft") else []
    return {
        "id": str(raw.get("id") or ""),
        "threadId": str(raw.get("conversationId") or raw.get("id") or ""),
        "labelIds": labels,
        "internalDate": str(internal_ms),
        "snippet": str(raw.get("bodyPreview") or "")[:200],
        "payload": {"headers": headers, "mimeType": "text/plain", "parts": [], "_text": text},
    }


class GraphMailbox:
    """A mailbox over Microsoft Graph with the connector surface the mailroom calls."""

    def __init__(
        self,
        token: str | None = None,
        *,
        token_provider: Callable[[], str] | None = None,
        transport: graph_auth.Transport | None = None,
        state_path: Path | None = None,
    ) -> None:
        self._token = token
        self._token_provider = token_provider or graph_auth.access_token
        self._transport = transport or graph_auth._http_json  # noqa: SLF001 — the tested seam
        self._state_path = _state_path(state_path)
        self._state: dict[str, Any] = dict(load_json_safe(self._state_path, default={}) or {})

    # ── transport ──────────────────────────────────────────────────────────

    def _access(self) -> str:
        if self._token:
            return self._token
        return self._token_provider()

    def _call(self, method: str, url: str, *, params: dict[str, str] | None = None,
              extra_headers: dict[str, str] | None = None) -> dict[str, Any]:
        if url.startswith("/"):
            url = GRAPH + url
        if params:
            url = f"{url}?{urllib.parse.urlencode(params)}"
        headers = {"Authorization": f"Bearer {self._access()}", "Accept": "application/json"}
        headers.update(extra_headers or {})
        status, payload = self._transport(method, url, headers, None)
        if status in (401, 403):
            raise ConnectorAuthError(CONNECTOR_ID, f"Graph refused the token ({status})")
        if status == 404:
            raise ConnectorAPIError(CONNECTOR_ID, 404, str(payload.get("error", {}).get("message", url)))
        if status >= 400:
            message = (payload.get("error") or {}).get("message") or payload
            raise ConnectorAPIError(CONNECTOR_ID, status, str(message)[:300])
        return payload

    # ── profile & folders ──────────────────────────────────────────────────

    async def get_profile(self) -> dict[str, Any]:
        me = self._call("GET", "/me", params={"$select": "mail,userPrincipalName"})
        try:
            counted = self._call(
                "GET", "/me/messages",
                params={"$count": "true", "$top": "1", "$select": "id"},
                extra_headers={"ConsistencyLevel": "eventual"},
            )
        except ConnectorAPIError:
            counted = {}
        if not self._state.get("delta_link"):
            self._start_delta()
        return {
            "emailAddress": str(me.get("mail") or me.get("userPrincipalName") or ""),
            "historyId": self._cursor(),
            "messagesTotal": int(counted.get("@odata.count") or 0),
            "threadsTotal": 0,
        }

    def _cursor(self) -> str:
        link = str(self._state.get("delta_link") or "")
        return encode_cursor(link) if link else f"{CURSOR_PREFIX}0"

    def _remember_delta(self, link: str) -> None:
        if not link:
            return
        self._state["delta_link"] = link
        self._state["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(self._state, self._state_path)

    def _start_delta(self) -> None:
        """Open an inbox delta that begins now, so later passes can be incremental."""
        url = "/me/mailFolders('inbox')/messages/delta"
        params: dict[str, str] | None = {
            "$select": "id",
            "$filter": f"receivedDateTime ge {_iso(datetime.now(timezone.utc))}",
        }
        try:
            for _ in range(PAGE_LIMIT):
                payload = self._call("GET", url, params=params)
                if payload.get("@odata.deltaLink"):
                    self._remember_delta(str(payload["@odata.deltaLink"]))
                    return
                url, params = str(payload.get("@odata.nextLink") or ""), None
                if not url:
                    return
        except ConnectorAPIError:
            return  # no cursor yet: the watch keeps using its time window and retries

    # ── queries ────────────────────────────────────────────────────────────

    def _message_url(self, label_ids: list[str] | None, include_spam_trash: bool) -> str:
        labels = {str(x).upper() for x in (label_ids or [])}
        if "SPAM" in labels:
            return "/me/mailFolders('junkemail')/messages"
        if "TRASH" in labels:
            return "/me/mailFolders('deleteditems')/messages"
        if labels & {"INBOX"} and not include_spam_trash:
            return "/me/mailFolders('inbox')/messages"
        return "/me/messages"

    async def iter_message_ids(
        self,
        query: str = "",
        *,
        limit: int | None = None,
        label_ids: list[str] | None = None,
        include_spam_trash: bool = False,
    ) -> list[dict[str, str]]:
        url = self._message_url(label_ids, include_spam_trash)
        term_kind, term = _search_term(query or "")
        newer = re.search(r"newer_than:(\d+)([dwmy])", query or "")
        params: dict[str, str] = {
            "$top": str(min(int(limit or 50), 100)),
            "$select": _SELECT,
        }
        since: datetime | None = None
        if newer:
            amount, unit = int(newer.group(1)), newer.group(2)
            days = {"d": amount, "w": amount * 7, "m": amount * 30, "y": amount * 365}[unit]
            since = datetime.now(timezone.utc) - timedelta(days=days)
        if term:
            params["$search"] = f'"{term_kind + ":" if term_kind else ""}{term}"'
        elif since is not None:
            params["$filter"] = f"receivedDateTime ge {_iso(since)}"
        wanted = int(limit) if limit is not None else 50
        query_params: dict[str, str] | None = params
        out: list[dict[str, str]] = []
        while url and len(out) < wanted:
            payload = self._call("GET", url, params=query_params)
            for raw in payload.get("value") or []:
                if raw.get("isDraft"):
                    continue
                if since is not None and term:
                    stamp = str(raw.get("receivedDateTime") or "")
                    try:
                        when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                    except ValueError:
                        when = None
                    if when is not None and when < since:
                        continue
                out.append({"id": str(raw.get("id")), "threadId": str(raw.get("conversationId") or "")})
                if len(out) >= wanted:
                    break
            url, query_params = str(payload.get("@odata.nextLink") or ""), None
        return out

    async def list_message_ids(self, query: str = "", *, max_results: int = 500,
                               page_token: str | None = None, label_ids: list[str] | None = None,
                               include_spam_trash: bool = False) -> tuple[list[dict[str, str]], str | None]:
        return await self.iter_message_ids(
            query, limit=max_results, label_ids=label_ids, include_spam_trash=include_spam_trash
        ), None

    async def list_history(
        self,
        start_history_id: str,
        *,
        label_id: str | None = None,
        history_types: tuple[str, ...] = ("messageAdded",),
        page_token: str | None = None,
    ) -> dict[str, Any]:
        """Messages added since the delta link; an unknown/expired link is a 404."""
        link = decode_cursor(start_history_id)
        added: list[dict[str, Any]] = []
        latest = link
        for _ in range(PAGE_LIMIT):
            try:
                payload = self._call("GET", link)
            except ConnectorAPIError as exc:
                if exc.status_code not in (404, 410):
                    raise
                if link == self._state.get("delta_link"):  # expired: the next pass starts a new one
                    self._state["delta_link"] = ""
                    atomic_write_json(self._state, self._state_path)
                raise ConnectorAPIError(CONNECTOR_ID, 404, "the Graph delta link expired") from exc
            for raw in payload.get("value") or []:
                if raw.get("isDraft") or raw.get("@removed"):
                    continue
                labels = ["DRAFT"] if raw.get("isDraft") else []
                if label_id and label_id not in labels and label_id != "INBOX":
                    continue
                added.append(
                    {
                        "message": {
                            "id": str(raw.get("id")),
                            "threadId": str(raw.get("conversationId") or ""),
                            "labelIds": labels,
                        }
                    }
                )
            next_link = str(payload.get("@odata.nextLink") or "")
            delta = str(payload.get("@odata.deltaLink") or "")
            if next_link:
                latest = link = next_link
                continue
            if delta:
                latest = delta
                self._remember_delta(delta)
            break
        return {"history": [{"id": start_history_id, "messagesAdded": added}] if added else [],
                "historyId": encode_cursor(latest)}

    # ── messages ───────────────────────────────────────────────────────────

    def _get_message_sync(self, message_id: str) -> dict[str, Any]:
        raw = self._call(
            "GET",
            f"/me/messages/{urllib.parse.quote(str(message_id))}",
            params={"$select": _SELECT},
        )
        return to_gmail_message(raw)

    async def get_message(self, message_id: str, *, format: str = "metadata",
                          headers: tuple[str, ...] | None = None) -> dict[str, Any]:
        return self._get_message_sync(message_id)

    async def get_many(self, message_ids: list[str], *, format: str = "metadata",
                       headers: tuple[str, ...] | None = None) -> list[dict[str, Any]]:
        return [self._get_message_sync(mid) for mid in message_ids if mid]

    async def get_thread(self, thread_id: str, *, format: str = "metadata",
                         headers: tuple[str, ...] | None = None) -> dict[str, Any]:
        payload = self._call(
            "GET", "/me/messages",
            params={"$filter": f"conversationId eq '{thread_id}'", "$select": _SELECT, "$top": "50"},
        )
        messages = [to_gmail_message(raw) for raw in payload.get("value") or []]
        return {"id": thread_id, "messages": messages}

    async def get_threads(self, thread_ids: list[str], *, format: str = "metadata",
                          headers: tuple[str, ...] | None = None) -> list[dict[str, Any]]:
        return [await self.get_thread(tid, format=format) for tid in thread_ids]

    @staticmethod
    def _extract_body(payload: dict[str, Any]) -> str:
        return str(payload.get("_text") or "")

    def close(self) -> None:
        """Nothing to close: tokens are per-call."""

    def __repr__(self) -> str:  # never show the token
        return f"GraphMailbox(state={self._state_path.name!r})"
