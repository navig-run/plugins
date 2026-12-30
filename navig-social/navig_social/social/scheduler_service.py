"""
ScheduledPostService — fires due Studio posts and reschedules recurring ones.

Always-on background loop (started beside the cron service in the gateway). Every
~20s it pulls due posts from :class:`ScheduledPostStore`, publishes them through
:class:`PublishDispatcher`, writes per-target receipts + a status
(``published``/``partial``/``failed``), and for ``recurring`` posts computes the
next ``run_at`` via the existing :class:`CronParser`.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class ScheduledPostService:
    def __init__(self, gateway: Any | None = None, *, poll_interval: int = 20) -> None:
        self.gateway = gateway
        self.poll_interval = poll_interval
        self._task: asyncio.Task | None = None
        self._running = False

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._loop())
        logger.info("Scheduled-post service started (poll=%ss)", self.poll_interval)

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _loop(self) -> None:
        while self._running:
            try:
                await self.tick()
            except asyncio.CancelledError:
                break
            except Exception as exc:  # noqa: BLE001
                logger.error("scheduled-post tick error: %s", exc)
            await asyncio.sleep(self.poll_interval)

    async def tick(self) -> int:
        """Publish all due posts. Returns the number processed."""
        from navig.store.scheduled_posts import get_scheduled_posts

        store = get_scheduled_posts()
        due = store.due(_now_iso())
        for post in due:
            await self.run_post(store, post)
        return len(due)

    async def run_post(self, store: Any, post: dict[str, Any],
                       *, idempotency_key: str | None = None) -> dict[str, Any]:
        """Publish one post, persist receipts + status, reschedule if recurring.

        Two gates run BEFORE anything is sent (SOCIAL-CONTRACT §4 step 8):
        approval — a post whose content demands ``approval_policy="required"``
        publishes only when ``approved_hash == content_hash`` (the exact reviewed
        version; an edit invalidates it), else it stays scheduled with
        ``last_error="awaiting approval"``; and idempotency — a replayed key on
        an already-published post returns the stored result, never a second
        publish. ``auto`` policy (the default, YouTube's behaviour) bypasses the
        approval gate untouched.
        """
        from navig_social.social.types import PostContent

        key = idempotency_key or (
            f"{post.get('content_hash') or post['id']}:{post.get('run_at') or ''}")
        if (key and post.get("idempotency_key") == key
                and post.get("status") in ("published", "partial")):
            return {"id": post["id"], "status": "replayed",
                    "receipts": post.get("receipts") or [], "replayed": True}
        if hasattr(store, "approval_ok") and not store.approval_ok(post):
            # Stay 'scheduled' so the operator can approve and the next tick
            # retries — but say why, once (no updated_at churn every 20s).
            if post.get("last_error") != "awaiting approval":
                store.update(post["id"], last_error="awaiting approval")
            return {"id": post["id"], "status": "awaiting_approval",
                    "approval_state": post.get("approval_state") or "none",
                    "content_hash": post.get("content_hash")}

        if hasattr(store, "claim_publish"):
            # The checks above read a snapshot; the claim is the atomic one. Two concurrent
            # publishes of one post (same key or not) send once — the loser re-reads.
            if not store.claim_publish(post["id"], key):
                fresh = store.get(post["id"]) or post
                if (fresh.get("idempotency_key") == key
                        and fresh.get("status") in ("published", "partial")):
                    return {"id": post["id"], "status": "replayed",
                            "receipts": fresh.get("receipts") or [], "replayed": True}
                return {"id": post["id"], "status": "in_progress",
                        "post_status": fresh.get("status")}
        else:  # a core older than claim_publish
            store.update(post["id"], status="publishing")
        content = PostContent.from_dict(post.get("content") or {})
        targets = post.get("targets") or []

        # A publish crash (network, adapter bug) must NOT leave the post wedged in
        # 'publishing' forever — due() only re-selects 'scheduled', so it would never
        # retry. Treat a crash as a total failure and fall through to the normal
        # status/reschedule handling below.
        crash_error: str | None = None
        try:
            receipts = await self._dispatcher().publish(content, targets)
        except Exception as exc:  # noqa: BLE001 — degrade, never wedge the queue
            logger.error("scheduled-post %s publish crashed: %s", post["id"], exc)
            receipts = []
            crash_error = str(exc)

        rdicts = [r.to_dict() for r in receipts]
        ok = sum(1 for r in receipts if r.ok)
        if receipts and ok == len(receipts):
            status = "published"
        elif ok:
            status = "partial"
        else:
            status = "failed"
        errors = "; ".join(r.error for r in receipts if r.error) or crash_error or None
        self._record_ledger(post, rdicts, key)

        if post.get("schedule_kind") == "recurring" and post.get("cron_expr"):
            next_at = self._next_run(post["cron_expr"])
            store.update(post["id"], status="scheduled", run_at=next_at,
                         receipts=rdicts, last_error=errors,
                         idempotency_key=key)
        else:
            store.update(post["id"], status=status, receipts=rdicts,
                         last_error=errors, idempotency_key=key)

        await self._emit(post["id"], status)
        return {"id": post["id"], "status": status, "receipts": rdicts}

    @staticmethod
    def _record_ledger(post: dict[str, Any], rdicts: list[dict[str, Any]], key: str) -> None:
        """Mirror this publish into the campaign receipt ledger (source=studio).

        Without it a Studio publish lived only in the post's ``receipts_json`` and
        was invisible to ``navig social receipts`` / the receipts route / campaign
        reports. Only successful rows carry an idempotency key: a key taken by a
        failed attempt would make the unique index swallow the later successful
        retry. ``record_receipts`` is best-effort and never raises.
        """
        if not rdicts:
            return
        from navig_social.social.receipts import record_receipts

        rows = []
        for r in rdicts:
            network = r.get("network") or ""
            target = r.get("target") or ""
            ok = bool(r.get("ok"))
            rows.append({
                "campaign": post.get("campaign") or "",
                "network": network, "target": target,
                "post_id": r.get("id"), "url": r.get("url"),
                "ok": ok, "error": r.get("error"),
                "content_id": post.get("content_id"),
                "content_version": post.get("version"),
                "source": "studio",
                "idempotency_key": f"studio:{key}:{network}:{target}" if ok else None,
            })
        record_receipts(rows)

    def _dispatcher(self):
        tg = None
        gw = self.gateway
        if gw is not None and hasattr(gw, "channels"):
            tg = gw.channels.get("telegram")
        from navig_social.social.dispatcher import PublishDispatcher

        return PublishDispatcher(telegram_channel=tg)

    @staticmethod
    def _next_run(cron_expr: str) -> str:
        try:
            from navig.scheduler.cron_service import CronParser

            base = datetime.now(timezone.utc).replace(tzinfo=None)
            return CronParser.calculate_next(cron_expr, from_time=base).strftime("%Y-%m-%dT%H:%M:%SZ")
        except Exception as exc:  # noqa: BLE001
            logger.warning("could not compute next run for %r: %s", cron_expr, exc)
            # Fall back to +1h so a broken expression doesn't wedge the queue.
            from datetime import timedelta

            return (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")

    async def _emit(self, post_id: int, status: str) -> None:
        try:
            from navig.gateway.system_events import get_system_events

            queue = get_system_events()
            if queue is not None:
                await queue.emit("studio_post_update", {"id": post_id, "status": status})
        except Exception:  # noqa: BLE001
            pass
