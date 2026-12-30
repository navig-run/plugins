"""The priority lane: one-time codes and account-recovery mail, surfaced immediately.

Everything else can wait for the next briefing; a code cannot, and a password reset is the one
message where a delay costs an account. This module classifies a message for the lane and
delivers it as its own Telegram message with buttons — independent of the rule batch, so a code
never rides behind a newsletter digest and never waits for a quiet-hours slot.

The lane does **not** forward: every box already receives the forwarded copy, so forwarding
again would loop. It labels (when configured), notifies, and hands the code to the OTP registry
via the normal watch scan.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from navig_email.otp import extractor
from navig_email.otp.regexes import SECURITY_SUBJECT
from navig_email.safety import authentication

logger = logging.getLogger("navig_email")

#: Recovery/security subjects that matter even when no parseable code is present.
_RECOVERY = re.compile(
    r"(?:reset (?:your |my )?password|password reset|recover(?:y)? (?:your|my)? ?account|"
    r"account recovery|verification code|one[- ]time (?:code|password|passcode)|"
    r"security code|two[- ]factor|2fa|confirm your (?:email|identity)|"
    r"code de v[ée]rification|mot de passe|r[ée]initialisation|"
    r"код подтверждения|восстановлени\w*|сброс\w* парол\w*)",
    re.IGNORECASE,
)


LABELS = {"otp": "One-time code", "recovery": "Account recovery", "security": "Security alert"}
#: One message per alert keeps every button row attached to its own mail.
MAX_MESSAGES = 6


def _content_key(msg: dict[str, Any]) -> str:
    """Same alert delivered to two addresses (or twice) has one key."""
    import hashlib
    import re as _re

    sender = str(msg.get("from") or "").rsplit("@", 1)[-1].strip(" >").lower()
    subject = _re.sub(r"\s+", " ", str(msg.get("subject") or "")).strip().lower()
    body = _re.sub(r"\s+", " ", str(msg.get("body") or msg.get("snippet") or ""))[:120].lower()
    return hashlib.sha256(f"{sender}|{subject}|{body}".encode("utf-8")).hexdigest()[:24]


def enabled(paths: Any) -> bool:
    block = (paths.config.get("mailroom") or {}).get("priority") or {}
    return bool(block.get("enabled", True)) if isinstance(block, dict) else True


def label_name(paths: Any) -> str:
    block = (paths.config.get("mailroom") or {}).get("priority") or {}
    if isinstance(block, dict):
        return str(block.get("label") or "").strip()
    return ""


def classify(msg: dict[str, Any]) -> str:
    """``"otp"``, ``"security"``, ``"recovery"`` or ``""`` for one shaped message.

    A parseable code wins: it is the actionable case (fill it). Then provider security
    notices (a new app password, a sign-in) — those are the "someone may be in my account"
    class and deserve their own label. A reset link with no code is last.
    """
    try:
        extraction = extractor.extract(msg)
    except Exception:  # noqa: BLE001 — a broken message must not break the watch
        extraction = None
    subject = str(msg.get("subject") or "")
    if extraction is not None and extraction.decision in ("autofill", "present"):
        # A sign-in alert links to "secure your account"; a link alone is not a code to enter.
        if extraction.kind == "code" or not SECURITY_SUBJECT.search(subject):
            return "otp"
    # The SUBJECT says what a mail is; the body is footers and articles. Matched over the
    # body, an Amazon shipping notice ("we will never ask for your password or one-time
    # password") and a newsletter that used the word "credentials" both arrived as
    # "Account recovery" and took the Priority label (2026-12-03). safety.hard_exclusions
    # is the never-auto-reply net — deliberately broad — and is not evidence of an alert.
    if SECURITY_SUBJECT.search(subject):
        return "security"
    return "recovery" if _RECOVERY.search(subject) else ""


def _code_of(msg: dict[str, Any]) -> str:
    try:
        extraction = extractor.extract(msg)
    except Exception:  # noqa: BLE001 — a broken message must not break the watch
        return ""
    return extraction.value if extraction.kind == "code" else ""


def lane_items(messages: list[dict[str, Any]], *, paths: Any, account: str = "") -> list[dict[str, Any]]:
    """Priority items, one per distinct alert (copies collapsed, counted)."""
    items: list[dict[str, Any]] = []
    seen: dict[str, dict[str, Any]] = {}
    for msg in messages:
        kind = classify(msg)
        if not kind:
            continue
        key = _content_key(msg)
        if key in seen:
            seen[key]["copies"] = int(seen[key].get("copies") or 1) + 1
            seen[key]["copy_ids"].append(str(msg.get("id") or ""))
            continue
        item = {
            "id": msg.get("id", ""),
            "thread_id": msg.get("thread_id", ""),
            "from": msg.get("from", ""),
            "subject": msg.get("subject", ""),
            "snippet": msg.get("snippet", ""),
            "body": msg.get("body", ""),
            "date": msg.get("date", ""),
            "url": msg.get("url", ""),
            "rule": LABELS.get(kind, "Priority"),
            "identity": msg.get("identity", ""),
            "identity_label": msg.get("identity_label", ""),
            "mailbox": msg.get("mailbox", account),
            "priority": kind,
            "copies": 1,
            "copy_ids": [],
            "account": account,
            "auth": authentication(msg),
        }
        if kind == "otp":
            # The extractor's own winner, so the notice reveals the code it judged — not
            # whichever digit run a renderer finds first.
            item["code"] = _code_of(msg)
        seen[key] = item
        items.append(item)
    return items


async def deliver(
    items: list[dict[str, Any]], *, failed: list[str] | None = None, handled: list[str] | None = None
) -> bool:
    """One Telegram message per alert, so every button row belongs to its own mail.

    A batch card with four alerts had three ambiguous rows of Open/Reply/Hide; a code or a
    security alert is important enough to get its own message and its own buttons.

    The message ids of alerts that could not be delivered are appended to *failed*; those of every
    alert this lane took care of, copies included, to *handled*, so no rule announces them again.
    """
    if not items:
        return False
    from navig_email import code_card, message_actions, notice

    try:
        from navig.messaging.notify_operator import notify_operator  # noqa: F401 — presence check
    except ImportError:
        logger.info("priority lane: navig not installed, keeping the item in the mailroom only")
        return False
    from navig_email.notify_compat import notify

    sent = False
    for item in items[:MAX_MESSAGES]:
        delivered = False
        try:
            if str(item.get("priority") or "") == "otp":
                # A one-time code is its own kind, so its channels (Pushover, say) can
                # differ from the rest of the priority lane's.
                delivered = code_card.deliver(item, kind="mail_otp")
            else:
                text, keyboard = notice.render([item])
                delivered = bool(notify(text, kind="mail_priority", keyboard=keyboard,
                                        actions=message_actions.feed_actions([item])))
        except Exception:  # noqa: BLE001 — one failed alert must not drop the rest
            logger.debug("priority lane delivery failed", exc_info=True)
        sent = delivered or sent
        if not delivered and failed is not None:
            failed.append(str(item.get("id") or ""))
        if handled is not None:
            handled += [str(item.get("id") or ""), *(item.get("copy_ids") or [])]
    return sent


async def apply_label(connector: Any, messages: list[dict[str, Any]], *, paths: Any) -> int:
    """Add the configured priority label to the lane's messages (no-op when unset)."""
    name = label_name(paths)
    if not name:
        return 0
    try:
        label_id = await connector.ensure_label(name)
    except Exception:  # noqa: BLE001
        return 0
    applied = 0
    for msg in messages:
        try:
            result = await connector.modify_message(str(msg.get("id")), add=[label_id])
        except Exception:  # noqa: BLE001
            continue
        if getattr(result, "success", False):
            applied += 1
    return applied
