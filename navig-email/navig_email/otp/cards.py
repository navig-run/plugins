"""One-time codes as their own Telegram card — the moment an OTP is actually decided.

Before this the verdict reached nothing the operator could act on: a resolved code became
one line inside a digest, and a space with no rules sent no digest at all, so a code that
the gate only half-trusted vanished while a refused one produced silence.

Two kinds of card fix that, and both end somewhere:

* **hold** (`autofill` / `present`) — the masked code, who sent it, the flow and the alias
  it was addressed to, with **Use it** (the same browser fill `navig email otp fill` runs)
  and **Ignore** (close the flow, keep the code unused);
* **refusal** — the gate's reason on one line, with **Ignore**.

The code is written in the operator's own Telegram chat only, and that message is deleted when the
code runs out (:mod:`navig_email.code_card`). The card carries a `mr:` token that resolves
server-side against `cb_tokens`, so a forwarded card is inert outside the operator's chat
and the code can only be spent by a press the operator makes.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Callable, Iterable

from navig_sdk.files import atomic_write_json, load_json_safe

from navig_email import tg

logger = logging.getLogger("navig_email")

__all__ = ["ACTIONS", "title", "body", "keyboard", "card", "send", "deliver", "act"]

_PENDING_FILE = "pending_otp_cards.json"
#: What a card is built from. The code itself is never written here.
_CARD_FIELDS = (
    "decision", "reason", "flow_id", "alias", "masked", "sender_domain", "target_domain",
    "message_id", "url",
)

#: Callback actions this module answers; `tg.SINGLE_USE` keeps them one-press.
ACTIONS = frozenset({"otp.use", "otp.drop"})

_DECISIONS = ("autofill", "present", "refuse")
#: Flow states a code can no longer be used from.
_CLOSED = ("dropped", "filled", "expired")


def _esc(value: Any) -> str:
    """HTML-escape for Telegram, falling back to plain text when core is absent."""
    try:
        from navig_email._compat import escape_html

        return escape_html(str(value))
    except Exception:  # noqa: BLE001 - a card without markup is better than no card
        return str(value)


#: The gate's reasons in the operator's words. An unused code is not an incident: these say
#: what did not line up, nothing more. An unlisted reason is shown as written.
_PLAIN = {
    "the sender did not authenticate": "The sender of this mail could not be verified.",
    "sender domain imitates the expected domain":
        "The sender's address does not match the site you are signing in to.",
    "the page is not the flow's target domain":
        "The page open for this login is on a different site.",
    "the message is outside the flow's window":
        "The mail arrived outside the time window of this login attempt.",
    "this code was already entered": "This code was already used once.",
    "too many attempts for this flow": "This login attempt reached its try limit.",
}


def title(outcome: Any) -> str:
    """The one bold line at the top: what arrived, from where."""
    target = str(getattr(outcome, "target_domain", "") or getattr(outcome, "sender_domain", "") or "a login")
    if getattr(outcome, "decision", "") == "refuse":
        return f"ℹ️ <b>Code for {_esc(target)} not used</b>"
    return f"🔐 <b>Code for {_esc(target)}</b>"


def available(outcome: Any, *, space: str = "") -> tuple[str, ...]:
    """The presses this card can actually honour. Text and buttons both come from here."""
    try:
        from navig_email.plugin import buttons_supported

        if not buttons_supported():
            return ()
    except Exception:  # noqa: BLE001 - older core: cards without buttons still inform
        pass
    flow_id = str(getattr(outcome, "flow_id", "") or "")
    if not flow_id or (space and not _flow_open(flow_id, space)):
        return ()
    if getattr(outcome, "decision", "") in ("autofill", "present"):
        return ("otp.use", "otp.drop")
    return ("otp.drop",)


def _flow_open(flow_id: str, space: str) -> bool:
    try:
        from navig_email.space import paths_for
        from . import service

        with service.registry_for(paths_for(space)) as registry:
            flow = registry.flow(flow_id)
        return (
            flow is not None
            and flow.status not in _CLOSED
            and flow.expires_at >= datetime.now(timezone.utc)
        )
    except Exception:  # noqa: BLE001 - a flow we cannot read is not one to promise
        logger.debug("otp flow %s unreadable", flow_id, exc_info=True)
        return False


def body(outcome: Any, *, space: str = "", actions: tuple[str, ...] | None = None) -> str:
    """The details: masked code, sender, flow, alias, and why it was held or not used."""
    if actions is None:
        actions = available(outcome, space=space)
    lines: list[str] = []
    masked = str(getattr(outcome, "masked", "") or "")
    sender = str(getattr(outcome, "sender_domain", "") or "")
    if masked:
        head = f"<code>{_esc(masked)}</code>"
        if sender:
            head += f" · from {_esc(sender)}"
        lines.append(head)
    elif sender:
        lines.append(f"from {_esc(sender)}")

    alias = str(getattr(outcome, "alias", "") or "")
    flow_id = str(getattr(outcome, "flow_id", "") or "")
    if alias or flow_id:
        bit = " → ".join(part for part in (f"<code>{_esc(flow_id)}</code>", _esc(alias)) if part)
        lines.append(bit)

    reason = str(getattr(outcome, "reason", "") or "")
    decision = str(getattr(outcome, "decision", "") or "")
    if reason:
        if decision == "present":
            lines.append(f"<i>held — {_esc(reason)}</i>")
        elif decision == "refuse":
            lines.append(f"<i>{_esc(_PLAIN.get(reason, reason))}</i>")

    if "otp.use" in actions:
        lines.append("Use it to fill and submit the login — or ignore it and the code is never touched.")
    return "\n".join(lines[:5])


def keyboard(
    outcome: Any, *, space: str = "", actions: tuple[str, ...] | None = None
) -> list[list[dict[str, str]]] | None:
    """The buttons, or None when this card cannot take a press."""
    if actions is None:
        actions = available(outcome, space=space)
    if not actions:
        return None
    args = {"flow": str(getattr(outcome, "flow_id", "")), "space": space}
    labels = {"otp.use": "✅ Use it", "otp.drop": "🙈 Ignore"}
    row = [tg.button(labels[action], action, args) for action in actions]
    url = str(getattr(outcome, "url", "") or "")
    if url.startswith("https://"):
        row.append({"text": "Open mail", "url": url})
    return [row]


def card(outcome: Any, *, space: str = "") -> tuple[str, list[list[dict[str, str]]] | None]:
    """Text and buttons for one outcome, from one reading of what can be done."""
    actions = available(outcome, space=space)
    head = title(outcome)
    detail = body(outcome, space=space, actions=actions)
    text = f"{head}\n{detail}" if detail else head
    return text, keyboard(outcome, space=space, actions=actions)


def without_carded(items: list[dict[str, Any]], outcomes: Iterable[Any]) -> list[dict[str, Any]]:
    """Priority items that get no code card of their own.

    A mail whose code has a card must not also arrive as a priority notice. Cards are one
    per flow (the last mail wins), so matching is by source mail and flow, never sender.
    """
    by_flow = {
        str(o.flow_id): str(getattr(o, "message_id", ""))
        for o in outcomes
        if str(getattr(o, "decision", "")) in _DECISIONS and getattr(o, "flow_id", "")
    }
    carded = {mail for mail in by_flow.values() if mail}
    return [item for item in items if str(item.get("id") or "") not in carded]


def _tell(outcome: Any, text: str, keyboard: Any) -> bool:
    """Telegram shows the code, and loses the message when the code runs out; every other place
    gets the masked card. A card retried from disk has no code, so it stays masked."""
    from navig_email import code_card, notify_compat

    code = str(getattr(outcome, "code", "") or "")
    masked = str(getattr(outcome, "masked", "") or "")
    shown = {"code": code, "date": ""}
    if not (code and masked and getattr(outcome, "decision", "") != "refuse" and code_card.may_show(shown)):
        return notify_compat.notify(text, kind="mail_otp", keyboard=keyboard)
    sent = notify_compat.publish(text, kind="mail_otp", keyboard=keyboard,
                                 telegram=text.replace(_esc(masked), _esc(code), 1))
    if sent.message_id:
        code_card.remember(sent, code_card.valid_until(shown)[0])
    return sent.ok


def send(
    outcomes: Iterable[Any],
    *,
    space: str = "",
    notify: Callable[..., Any] | None = None,
    failed: list[Any] | None = None,
) -> int:
    """Send one card per decided code; returns how many were actually delivered.

    *notify* is injectable so a test never touches Telegram: it takes ``(text, keyboard=…)``
    and returns truthy when the message left the building. Cards that did not are appended
    to *failed*.
    """
    # Only a code tied to an open flow has something to fill and buttons to press. Without
    # one the card had no code, no buttons and still said "Use it" — and the priority lane
    # has already announced the mail itself.
    cards = [
        o
        for o in outcomes
        if str(getattr(o, "decision", "")) in _DECISIONS and getattr(o, "flow_id", "")
    ]
    if not cards:
        return 0
    if notify is None:
        try:
            from navig.messaging.notify_operator import notify_operator  # noqa: F401 — presence
        except ImportError:
            logger.info("otp cards: navig is not installed, keeping %d code(s) in the mailroom", len(cards))
            return 0
        tell = _tell
    else:
        def tell(_outcome: Any, text: str, keyboard: Any) -> Any:
            return notify(text, keyboard=keyboard)
    sent = 0
    for outcome in cards:
        text, mark = card(outcome, space=space)
        try:
            if tell(outcome, text, mark):
                sent += 1
                continue
        except Exception:  # noqa: BLE001 - one bad card must not stop the pass
            logger.debug("otp card failed for %s", getattr(outcome, "flow_id", ""), exc_info=True)
        if failed is not None:
            failed.append(outcome)
    return sent


def deliver(
    outcomes: Iterable[Any], *, paths: Any, notify: Callable[..., Any] | None = None,
    announced: list[str] | None = None,
) -> int:
    """:func:`send`, plus a retry of every card an earlier pass could not deliver.

    A pending card lives only as long as its flow can still be used. The mails that have a card
    are added to *announced*.
    """
    from . import service

    path = paths.state_dir / _PENDING_FILE
    stored = load_json_safe(path, default={})
    queue: dict[str, Any] = {
        str(item.get("flow_id")): SimpleNamespace(**item)
        for item in (stored.get("cards") or [] if isinstance(stored, dict) else [])
        if isinstance(item, dict) and item.get("flow_id")
    }
    had_pending = bool(queue)
    if queue:
        now = datetime.now(timezone.utc)
        with service.registry_for(paths) as registry:
            for flow_id in list(queue):
                flow = registry.flow(flow_id)
                if flow is None or flow.status in _CLOSED or flow.expires_at < now:
                    del queue[flow_id]
    for outcome in outcomes:
        if str(getattr(outcome, "decision", "")) in _DECISIONS and getattr(outcome, "flow_id", ""):
            queue[outcome.flow_id] = outcome
    if announced is not None:
        announced += [str(getattr(o, "message_id", "") or "") for o in queue.values()]
    failed: list[Any] = []
    sent = send(queue.values(), space=str(paths.space_root), notify=notify, failed=failed)
    if failed or had_pending:
        paths.state_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_json(
            {"cards": [{k: getattr(o, k, "") for k in _CARD_FIELDS} for o in failed]}, path
        )
    return sent


async def act(action: str, args: dict[str, Any]) -> str:
    """Answer one press. Returns the line the callback query shows."""
    from navig_email.space import paths_for
    from . import fill, service

    name = str(args.get("space") or "")
    try:
        paths = paths_for(name)
    except Exception:  # noqa: BLE001 - a stale card must answer, not traceback
        return "That space is gone — open the flow again."
    flow_id = str(args.get("flow") or "")
    if not flow_id:
        return "That card is out of date."

    registry = service.registry_for(paths)
    try:
        flow = registry.flow(flow_id)
        if flow is None:
            return "That flow is gone."
        if action == "otp.drop":
            registry.record_outcome(
                flow.id,
                "dropped",
                reason="ignored from Telegram",
                decision=flow.decision or "present",
            )
            return "Ignored — the code stays unused."
        if flow.status in _CLOSED:
            return f"That flow is already {flow.status} — nothing was entered."
    finally:
        close = getattr(registry, "close", None)
        if callable(close):
            close()

    if not fill.available():
        registry = service.registry_for(paths)
        try:
            registry.record_outcome(
                flow.id,
                "ready",
                reason="accepted from Telegram; navig-browser is not installed here",
                decision="present",
            )
        finally:
            close = getattr(registry, "close", None)
            if callable(close):
                close()
        return "Accepted — no browser here. Run `navig email otp fill` where navig-browser is installed."

    result = await asyncio.to_thread(fill.fill_for_paths, paths, flow_id, submit=True)
    if result.get("success"):
        return "Entered and confirmed."
    detail = str(result.get("error") or "")
    return "Not confirmed" + (f": {detail}" if detail else " — check the page.")
