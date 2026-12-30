"""The NAVIG Social bridge — delegate transport, never duplicate it.

Distribution owns *where* a project should be published and *what* the copy is.
For a destination that is a network NAVIG Social already publishes to, that
network's account connection, OAuth token, publisher and receipt ledger are the
only implementation — this module calls them.

If navig-social is not installed, the bridge says so and the caller refuses
rather than inventing a second transport.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
from typing import Any

logger = logging.getLogger(__name__)

#: Distribution channel platform → NAVIG Social provider.
PROVIDERS = {
    "reddit": "reddit",
    "telegram": "telegram",
    "discord": "discord",
    "instagram": "instagram",
    "facebook": "facebook",
    # Mirrors service.social_provider_for's code-community → devto mapping —
    # without it the service dispatched to Social and the bridge refused.
    "code-community": "devto",
}

#: Providers that publish to the account itself (no per-post target needed).
ACCOUNT_ONLY = {"devto", "twitter", "linkedin", "facebook", "instagram", "threads", "pinterest"}


def availability() -> dict[str, Any]:
    """Is the Social layer importable, and which providers does it carry?"""
    try:
        from navig_social.social.publishers import BUILTIN_PUBLISHERS  # noqa: F401
        from navig_social.social.registry import get_publisher_registry

        registry = get_publisher_registry()
        return {"available": True, "providers": registry.names(), "error": None}
    except Exception as exc:  # noqa: BLE001 — absence is a state, not a crash
        return {"available": False, "providers": [], "error": str(exc)}


def _run_sync(coro):
    """Run a coroutine from sync code, whether or not a loop is already running.

    The deck handlers ARE async, but the service layer is deliberately sync so the
    CLI and the tests can drive it. A publisher call is the one place that needs an
    event loop; running it in a dedicated thread keeps the caller's loop intact.
    The executor is not a ``with`` block (its exit joins the worker and would
    defeat the timeout), and the coroutine is bounded with ``asyncio.wait_for``.
    """
    def bounded():
        return asyncio.run(asyncio.wait_for(coro, timeout=120))

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return bounded()
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        return pool.submit(bounded).result(timeout=140)
    finally:
        pool.shutdown(wait=False)


def _norm(selector: str) -> str:
    return selector.strip().lstrip("@").casefold()


def _bind_account(provider: str, publisher: Any, account_ref: str) -> tuple[str, str | None]:
    """``(target, refusal)`` for the identity's account. Fails closed.

    Social's multi-account convention: target ``"@<account-id>"`` selects that
    connected account (``base._with_account`` → ``split_target``); ``""`` is the
    default. A single-account network can only post as its default token, so an
    identity bound to any other account is refused rather than misattributed.
    """
    if not account_ref:
        return "", None
    from navig_social.social import accounts

    try:
        # Never falls back to the default for a non-empty selector.
        resolved = accounts.resolve_account(provider, account_ref)
    except ValueError as exc:
        return "", str(exc)
    if accounts.is_default(provider, resolved):
        return "", None
    if getattr(publisher, "multi_account", False):
        return f"@{resolved}", None
    return "", (f"{provider} publishes only as its default account, and the approved "
                f"identity's account {account_ref!r} is not it — make that account the "
                f"default in NAVIG Social, or approve an identity bound to the default")


def publish_to_social(*, content: dict[str, Any], body: str, channel: dict[str, Any],
                      identity: dict[str, Any], destination: str) -> dict[str, Any]:
    """Publish through NAVIG Social and return a normalised receipt."""
    provider = PROVIDERS.get(str(channel.get("platform") or ""))
    if not provider:
        return {"ok": False, "error": f"no NAVIG Social provider for '{channel.get('platform')}'",
                "provider": None}
    try:
        from navig_social.social.registry import get_publisher_registry
        from navig_social.social.types import PostContent
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "provider": provider,
                "error": f"navig-social is not installed: {exc}"}

    registry = get_publisher_registry()
    publisher = registry.get(provider)
    if publisher is None:
        return {"ok": False, "provider": provider,
                "error": f"navig-social has no '{provider}' publisher"}

    # The approval names an identity; the post must go out as that identity's
    # account or not at all — never through whichever token happens to be default.
    # A project's own channel names its account and target itself; an identity that
    # names a DIFFERENT account is a contradiction, never a coin toss.
    channel_account = str(channel.get("social_account") or "")
    identity_account = str((identity or {}).get("account_ref") or "")
    if channel_account and identity_account and _norm(channel_account) != _norm(identity_account):
        return {"ok": False, "provider": provider, "blocked": True,
                "error": (f"the channel posts as {channel_account!r} but the approved identity "
                          f"is bound to {identity_account!r}"),
                "identity_account": identity_account}
    account_ref = channel_account or identity_account
    target, refusal = _bind_account(provider, publisher, account_ref)
    if refusal:
        return {"ok": False, "provider": provider, "blocked": True, "error": refusal,
                "identity_account": account_ref or None}
    if not target and channel.get("social_target") and not getattr(publisher, "multi_account", False):
        target = str(channel["social_target"])
    if provider == "reddit" and not target:
        target = str((channel.get("meta") or {}).get("subreddit")
                     or (content.get("meta") or {}).get("subreddit") or "")
        if not target:
            return {"ok": False, "provider": provider,
                    "error": "reddit needs a subreddit target; set meta.subreddit on the content",
                    "identity_account": account_ref or None}

    post = PostContent(
        body=body,
        media=list((content.get("meta") or {}).get("media") or []),
        link=str((content.get("meta") or {}).get("canonical_url") or ""),
        hashtags=list((content.get("meta") or {}).get("tags") or []),
        per_network={},
    )
    rendered = post.render(provider)

    async def _call():
        return await publisher.publish(target, rendered)

    try:
        receipt = _run_sync(_call())
    except Exception as exc:  # noqa: BLE001 — a transport failure is a receipt, not a raise
        logger.warning("distribution: social publish failed (%s)", exc)
        return {"ok": False, "provider": provider, "error": str(exc)[:400]}

    ok = bool(getattr(receipt, "ok", False))
    url = getattr(receipt, "url", None)
    error = getattr(receipt, "error", None)
    return {
        "ok": ok,
        "provider": provider,
        "target": target,
        "identity_account": account_ref or None,
        "id": getattr(receipt, "id", None),
        "url": url,
        "error": error,
        "requires_auth": bool(getattr(receipt, "requires_auth", False)),
    }


def mirror_receipt(publication: dict[str, Any], receipt: dict[str, Any]) -> None:
    """Write the receipt into NAVIG Social's ledger so there is ONE transport truth."""
    try:
        from navig_social.social.receipts import record_receipts

        record_receipts([{
            "campaign": str(publication.get("campaign_id") or ""),
            "network": str(receipt.get("provider") or ""),
            "target": str(receipt.get("target") or ""),
            "post_id": receipt.get("id"),
            "url": receipt.get("url"),
            "ok": bool(receipt.get("ok")),
            "error": receipt.get("error"),
            "content_id": str(publication.get("content_id") or ""),
            "content_version": publication.get("content_version"),
            "source": "distribution",
            "idempotency_key": f"distribution:{publication.get('id')}",
        }])
    except Exception as exc:  # noqa: BLE001 — the ledger is best-effort
        logger.debug("distribution: could not mirror the receipt into Social (%s)", exc)


def connected_accounts() -> list[dict[str, Any]]:
    """The Social accounts an identity can publish through, with honest status."""
    rows: list[dict[str, Any]] = []
    try:
        from navig_social.social import accounts
        from navig_social.social.publishers import BUILTIN_PUBLISHERS
    except Exception:  # noqa: BLE001
        return rows
    for publisher in BUILTIN_PUBLISHERS:
        name = getattr(publisher, "name", None)
        if not name:
            continue
        try:
            linked = accounts.list_accounts(name)
        except Exception:  # noqa: BLE001
            linked = []
        rows.append({
            "provider": name,
            "label": getattr(publisher, "label", name),
            "connected": bool(linked),
            "accounts": [{"id": a.get("id"), "label": a.get("label")} for a in linked],
            "supports_media": bool(getattr(publisher, "supports_media", False)),
        })
    return rows
