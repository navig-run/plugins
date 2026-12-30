"""Publishing through NAVIG Social — the only transport this pipeline has.

The pipeline freezes a post and the owner approves it; NAVIG holds the accounts
and does the actual send. So there is no direct Bot API path here at all: if the
Studio API cannot be reached or cannot answer, the result is an explicit
``degraded`` state, nothing is sent, and the next run heals it (a publish replays
its receipt instead of sending twice).

Every function returns a structured answer and NEVER raises — an exception from
the network must not look like "published".

Answer shapes:
  publish → {"ok": True, "message_id", "url", "replayed"}
          | {"ok": False, "reason", "code"}          # NAVIG refused, hard
          | {"degraded": reason, "attempted": bool}  # no answer at all
            attempted=False → nothing was ever sent
            attempted=True  → a publish went out and its answer was lost
"""
from __future__ import annotations

import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from .workspace import BroadcastWorkspace

log = logging.getLogger(__name__)

STUDIO = "/api/deck/studio"
DEFAULT_TIMEOUT = 15.0


# ── connection ──────────────────────────────────────────────────────────────
def enabled() -> bool:
    """``NAVIG_BROADCAST_TRANSPORT=off`` (or NAVIG_BRIDGE=off) disables publishing."""
    for name in ("NAVIG_BROADCAST_TRANSPORT", "NAVIG_BRIDGE"):
        if (os.environ.get(name) or "").strip().lower() in ("off", "0", "false", "no"):
            return False
    return True


def _base() -> str:
    env = (os.environ.get("NAVIG_GATEWAY_URL") or "").strip()
    if env:
        return env.rstrip("/")
    try:
        from navig.gateway_client import gateway_base_url

        return gateway_base_url().rstrip("/")
    except Exception as exc:  # noqa: BLE001 — no gateway helper → degraded, never a crash
        return f"degraded:gateway_client:{exc}"


def _headers() -> dict[str, str]:
    env = (os.environ.get("NAVIG_GATEWAY_TOKEN") or "").strip()
    if env:
        return {"Authorization": f"Bearer {env}", "Content-Type": "application/json"}
    try:
        from navig.gateway_client import gateway_request_headers

        return dict(gateway_request_headers())
    except Exception as exc:  # noqa: BLE001
        return {"X-broadcast-error": f"headers:{exc}"}


def _http(method: str, path: str, payload: dict | None = None,
          headers: dict | None = None,
          timeout: float = DEFAULT_TIMEOUT) -> tuple[int | None, dict | None, str | None]:
    """One HTTP call → (status, json, error). NEVER raises."""
    base = _base()
    if base.startswith("degraded:"):
        return None, None, base
    url = f"{base}{path}"
    hdrs = dict(headers or _headers())
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    if data is not None:
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read().decode("utf-8", "replace")
            try:
                return r.status, (json.loads(body) if body else {}), None
            except json.JSONDecodeError:
                return r.status, None, f"non-json response ({len(body)} bytes)"
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(raw), None
        except json.JSONDecodeError:
            return exc.code, None, f"http {exc.code}: {raw[:200]}"
    except Exception as exc:  # noqa: BLE001 — timeout, refused, dns, …
        return None, None, str(exc)


# ── target resolution ───────────────────────────────────────────────────────
def _catalog_rooms() -> list[dict]:
    """NAVIG's own Telegram catalog — the authority on where it can post."""
    try:
        from navig.store.telegram_catalog import get_telegram_catalog

        rooms = get_telegram_catalog().list_rooms()
        return [r for r in rooms
                if r.get("type") in ("channel", "supergroup", "group")]
    except Exception:  # noqa: BLE001 — no store (a test host): fall through to HTTP
        log.debug("broadcast: telegram catalog unavailable", exc_info=True)
        return []


def resolve_target(ws: BroadcastWorkspace) -> str | None:
    """The numeric chat id for ``ws.channel`` — or None, never a guess.

    Order: an explicitly declared target, then NAVIG's catalog by username, then
    by title, then the Studio API's target list. An id NAVIG does not know would
    fail at publish time anyway, so an unknown channel is refused here.
    """
    explicit = str(ws.config.get("telegram_target") or "").strip() or \
        (os.environ.get("NAVIG_TG_TARGET") or "").strip()
    if explicit:
        return explicit
    want = ws.channel.lstrip("@").lower()
    rooms = _catalog_rooms()
    for match in (lambda r: str(r.get("username") or "").lower() == want,
                  lambda r: want in str(r.get("title") or "").lower()):
        for room in rooms:
            if match(room):
                return str(room.get("chat_id"))
    status, data, _ = _http("GET", f"{STUDIO}/networks")
    if status == 200 and isinstance(data, dict):
        for net in (data.get("data") or {}).get("networks") or []:
            if net.get("network") != "telegram":
                continue
            for t in net.get("targets") or []:
                if want in str(t.get("display") or "").lower():
                    return str(t.get("target"))
    return None


# ── payload builders ────────────────────────────────────────────────────────
def _canonical_run_at(ws: BroadcastWorkspace, local_naive: str) -> str:
    """'2026-11-30T10:00' in the channel's zone → '2026-11-30T08:00:00Z'."""
    dt = datetime.fromisoformat(local_naive)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ws.tz)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _slot_day_end_expires(ws: BroadcastWorkspace, day: str) -> str:
    dt = datetime.fromisoformat(f"{day}T23:59:59").replace(tzinfo=ws.tz)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_submit(ws: BroadcastWorkspace, current: dict, manifest: dict,
                 target: str) -> dict:
    """The POST /studio/posts body for a frozen post and its contract."""
    slot = current.get("slot") or {}
    method = current.get("method", "sendMessage")
    caption = current.get("caption") or current.get("text") or ""
    body = ((manifest.get("captions") or {}).get("canonical")) or _plain(caption)
    content: dict = {
        "contract": manifest,
        "content_id": manifest.get("content_id"),
        "content_hash": manifest.get("content_hash"),
        "body": body,
        # the owner approved in this pipeline; NAVIG's own gate is a second lock
        "approval_policy": "auto",
    }
    platforms = (manifest.get("captions") or {}).get("platforms") or {}
    if platforms:
        content["per_network"] = {net: {"body": cap} for net, cap in platforms.items()}
    if method != "sendMessage":
        path = current.get("file")
        kind = ("video" if (current.get("field") == "video"
                            or str(path).endswith(".mp4")) else "photo")
        content["media"] = [{"path": str(path), "kind": kind,
                             "filename": Path(str(path)).name}]
    return {
        "external": {
            "content_id": manifest.get("content_id"),
            "project_id": manifest.get("project_id"),
            "campaign_id": manifest.get("campaign_id"),
            "content_hash": manifest.get("content_hash"),
            "version": manifest.get("version", 1),
            "approval_policy": "auto",
        },
        "body": body,
        "targets": [{"network": "telegram", "target": target}],
        "content": content,
        "status": "draft",
        "schedule_kind": "once",
        "run_at": _canonical_run_at(ws, slot["at"]) if slot.get("at") else None,
        "expires_at": _slot_day_end_expires(ws, slot["day"]) if slot.get("day") else None,
        "campaign": manifest.get("campaign_id"),
    }


def _plain(html: str) -> str:
    return (html or "").replace("<b>", "").replace("</b>", "")


# ── operations ──────────────────────────────────────────────────────────────
def submit(ws: BroadcastWorkspace, current: dict | None = None,
           manifest: dict | None = None, *, dry: bool = False) -> dict:
    """Idempotent submit of the frozen post → {ok, acceptance, post_id, …}."""
    if not enabled():
        return {"degraded": "transport disabled (NAVIG_BROADCAST_TRANSPORT=off)"}
    current = current if current is not None else _read_pending(ws)
    if not current:
        return {"degraded": "no frozen post"}
    if manifest is None:
        from .contract import from_frozen

        try:
            manifest = from_frozen(ws, current)
        except Exception as exc:  # noqa: BLE001
            return {"degraded": f"contract build failed: {exc}"}
    target = resolve_target(ws)
    if not target:
        return {"degraded": f"{ws.channel} is not a target NAVIG can post to "
                            "(connect it, or declare broadcast.telegram_target)"}
    payload = build_submit(ws, current, manifest, target)
    if dry:
        return {"dry_run": True, "payload": payload}
    status, data, err = _http("POST", f"{STUDIO}/posts", payload)
    if status in (200, 201) and isinstance(data, dict) and data.get("ok"):
        envelope = data.get("data") or {}
        out = {"ok": True, "acceptance": envelope.get("acceptance"),
               "post_id": envelope.get("post_id"), "envelope": envelope}
        warnings = (envelope.get("validation") or {}).get("warnings")
        if warnings:
            out["warnings"] = warnings
        return out
    return {"degraded": err or f"http {status}: {json.dumps(data)[:300]}"}


def publish(ws: BroadcastWorkspace, current: dict | None = None, *,
            idempotency_key: str | None = None, dry: bool = False,
            poll_seconds: float = 20.0) -> dict:
    """Publish the frozen post through NAVIG (never twice, never silently)."""
    if not enabled():
        return {"degraded": "transport disabled", "attempted": False}
    current = current if current is not None else _read_pending(ws)
    if not current:
        return {"degraded": "no frozen post", "attempted": False}
    content_id = current.get("content_id")
    if not content_id:
        return {"degraded": "the frozen post has no content_id", "attempted": False}
    key = idempotency_key or f"{content_id}:{current.get('content_hash', '')}:" \
                             f"v{current.get('version', 1)}"

    # 1) never double-send: ask NAVIG what it already did
    found = _find_post(content_id)
    if found.get("degraded"):
        return {**found, "attempted": False}
    post = found.get("post")
    if post:
        done = _telegram_receipt(post)
        if done and done.get("ok"):
            return {"ok": True, "replayed": True, "message_id": done.get("id"),
                    "url": done.get("url"), "post_id": post.get("id")}
        if post.get("status") == "publishing":
            settled = _poll_settled(post["id"], poll_seconds)
            if settled is not None:
                return settled
            return {"degraded": "publish in flight — outcome unknown, check again",
                    "attempted": True}
        if post.get("status") in ("published", "partial") and not done:
            return {"ok": False,
                    "reason": f"post is {post.get('status')} with no usable receipt: "
                              f"{post.get('last_error')}"}
    if not post:
        return {"degraded": "post not found in NAVIG — submit it first",
                "attempted": False}
    if dry:
        return {"dry_run": True, "post_id": post.get("id"), "key": key}

    # 2) publish with the idempotency key
    status, data, err = _http(
        "POST", f"{STUDIO}/posts/{post['id']}/publish", {"idempotency_key": key},
        headers={**_headers(), "Idempotency-Key": key})
    if status == 200 and isinstance(data, dict) and data.get("ok"):
        return _result_outcome(data.get("data") or {})
    if status in (409, 410):
        # A policy refusal is FINAL — the caller must not read it as "unknown".
        # NAVIG may answer the code only as an error slug, so fall back to it.
        body = data or {}
        return {"ok": False, "reason": body.get("error") or f"http {status}",
                "code": body.get("code") or body.get("error") or f"http_{status}"}
    if status is None or status >= 500:
        settled = _poll_settled(post["id"], poll_seconds)
        if settled is not None:
            return settled
        return {"degraded": err or f"http {status} — outcome unknown, check again",
                "attempted": True}
    return {"ok": False, "reason": err or json.dumps(data)[:300]}


def _result_outcome(result: dict) -> dict:
    status = result.get("status")
    receipts = result.get("receipts") or []
    if result.get("replayed") or status == "replayed":
        done = next((r for r in receipts if r.get("ok")), None)
        return {"ok": True, "replayed": True, "message_id": (done or {}).get("id"),
                "url": (done or {}).get("url")}
    if status == "awaiting_approval":
        return {"ok": False, "reason": "awaiting approval", "code": "approval_required"}
    receipt = _telegram_receipt({"receipts": receipts}) or {}
    if status in ("published", "partial") and receipt.get("ok"):
        return {"ok": True, "replayed": False, "message_id": receipt.get("id"),
                "url": receipt.get("url")}
    errors = "; ".join(r.get("error") or "" for r in receipts if not r.get("ok"))
    return {"ok": False, "reason": errors or f"status={status}"}


def _poll_settled(post_id: int, seconds: float) -> dict | None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        status, data, _ = _http("GET", f"{STUDIO}/posts/{post_id}")
        if status == 200 and isinstance(data, dict):
            post = (data.get("data") or {}).get("post") or {}
            state = post.get("status")
            if state in ("published", "partial"):
                receipt = _telegram_receipt(post) or {}
                return {"ok": True, "replayed": True, "message_id": receipt.get("id"),
                        "url": receipt.get("url"), "post_id": post_id}
            if state in ("failed", "expired"):
                return {"ok": False, "reason": post.get("last_error") or state}
            if state == "awaiting_approval":
                return {"ok": False, "reason": "awaiting approval",
                        "code": "approval_required"}
        elif status is None:
            break
        time.sleep(2)
    return None


def drop(ws: BroadcastWorkspace, content_id: str | None = None, *,
         dry: bool = False) -> dict:
    """Best-effort delete of a draft NAVIG still holds (skip / expire)."""
    if not enabled():
        return {"degraded": "transport disabled"}
    content_id = content_id or ((_read_pending(ws) or {}).get("content_id"))
    if not content_id:
        return {"ok": True, "note": "no content_id — nothing to drop"}
    found = _find_post(content_id)
    if found.get("degraded"):
        return found
    post = found.get("post")
    if not post:
        return {"ok": True, "note": "not present"}
    if post.get("status") not in ("draft", "scheduled"):
        return {"ok": False, "reason": f"post is {post.get('status')} — not a draft"}
    if dry:
        return {"dry_run": True, "post_id": post["id"]}
    status, data, err = _http("DELETE", f"{STUDIO}/posts/{post['id']}")
    if status == 200 and isinstance(data, dict) and data.get("ok"):
        return {"ok": True}
    return {"degraded": err or f"http {status}: {json.dumps(data)[:200]}"}


def status(content_id: str) -> dict:
    """NAVIG's envelope for one content id → {ok, …} or {degraded}."""
    if not enabled():
        return {"degraded": "transport disabled"}
    found = _find_post(content_id)
    if found.get("degraded"):
        return found
    post = found.get("post")
    if not post:
        return {"ok": False, "not_found": True, "content_id": content_id}
    return {"ok": True, "content_id": content_id, "post_id": post.get("id"),
            "status": post.get("status"), "version": post.get("version"),
            "content_hash": post.get("content_hash"),
            "approval": {"state": post.get("approval_state"),
                         "approved_hash": post.get("approved_hash")},
            "receipts": post.get("receipts") or [],
            "telegram": _telegram_receipt(post)}


def _find_post(content_id: str) -> dict:
    status, data, err = _http(
        "GET", f"{STUDIO}/posts?content_id={urllib.parse.quote(content_id)}")
    if status == 200 and isinstance(data, dict):
        posts = (data.get("data") or {}).get("posts") or []
        # Verify client-side: a daemon without the content_id filter returns every
        # post, and trusting posts[0] could publish SOMEONE ELSE'S row.
        for post in posts:
            if post.get("content_id") == content_id:
                return {"post": post}
        return {"post": None}
    if status is None:
        return {"degraded": err or "gateway unreachable"}
    return {"degraded": f"http {status}: {err or json.dumps(data)[:200]}"}


def _telegram_receipt(post: dict) -> dict | None:
    for receipt in post.get("receipts") or []:
        if receipt.get("network") == "telegram":
            return receipt
    return None


def _read_pending(ws: BroadcastWorkspace) -> dict | None:
    try:
        return json.loads(ws.pending_current.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def human(answer: dict) -> str:
    """One line an operator can act on."""
    if answer.get("dry_run"):
        return "dry run — nothing sent"
    if answer.get("degraded"):
        return f"not sent: {answer['degraded']}"
    if answer.get("acceptance"):
        return (f"accepted · post {answer.get('post_id')}"
                + (f" · warnings: {answer['warnings']}" if answer.get("warnings") else ""))
    if answer.get("message_id"):
        return (f"{'replayed' if answer.get('replayed') else 'sent'} → message "
                f"{answer['message_id']}" + (f" · {answer['url']}"
                                             if answer.get("url") else ""))
    if answer.get("ok"):
        return "ok"
    return f"failed: {answer.get('reason')}"
