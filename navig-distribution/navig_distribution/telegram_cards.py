"""Telegram outreach review as in-place cards — Open / Approve / Reject / Back / Close.

The review used to be a plain-text message in the owner's Saved Messages: it had no
buttons, and approving meant switching to a terminal. It is now a card the operator can
decide from the chat where the draft already arrives:

* **summary** — target, state and a preview, with **Open** and **Close**;
* **detail** — the fully rendered words plus **Approve**, **Reject**, **Back**, **Close**;
* **Approve** — records the yes, then runs :func:`post_approved` (which re-runs the
  fail-closed gate) and edits the SAME message into the result: the posted link, or the
  gate's blockers verbatim;
* **Reject** — a button cannot ask for a reason, so it edits the card to a prompt; the
  operator's next message becomes the note and the card shows the rejection. A slash
  command cancels the prompt instead of becoming a reason (``navig.telegram.cards``);
* **Close** — collapses the card.

Approve carries a fingerprint of the words the card showed. A draft edited since (or a
button sent before the fingerprint existed) is not approved: the card redraws with the
current words and a new Approve.

The safety model is untouched: nothing posts without Approve, and every post still goes
through the gate inside ``post_approved``.

Cards are sent through the **bot** (the operator's DM). The outreach itself still uses
the owner's own Telethon session in ``telegram_outreach`` — a bot cannot post into a
group it was not added to.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import re
import socket
from html import escape as _escape
from pathlib import Path
from typing import Any

from . import telegram_outreach as outreach
from .vacation_send import text_tag

logger = logging.getLogger(__name__)

#: The card prefix registered with core's framework.
PREFIX = "dist"

#: The account the operator reviews with; ``post_approved`` falls back to the first
#: enabled account when this install has no account by that name.
APPROVE_ACCOUNT = "serial"

REVIEW_STATES = ("draft", "rejected", "failed", "sent_for_review")

#: A transport failure that does not say whether the message went out.
_AMBIGUOUS = re.compile(r"timed?[ -]?out|timeout|connection (?:reset|aborted|closed)|disconnected", re.I)


# ── screens ─────────────────────────────────────────────────────────────────


def _target_label(target: dict[str, Any]) -> str:
    return str(
        target.get("title") or target.get("target") or target.get("id") or "target"
    )


def _account_name(config: dict[str, Any] | None = None) -> str:
    """The account a review belongs to: ``serial`` when present, else the first enabled."""
    cfg = config
    if cfg is None:
        try:
            cfg = outreach.load_config()
        except Exception:  # noqa: BLE001 — a card must still render without a store
            return APPROVE_ACCOUNT
    try:
        if outreach.find_account(cfg, APPROVE_ACCOUNT) is not None:
            return APPROVE_ACCOUNT
        for row in cfg.get("accounts") or []:
            if row.get("enabled", True):
                return str(row.get("name") or APPROVE_ACCOUNT)
    except Exception:  # a broken store names no account; the default still does
        logger.debug("account lookup failed; falling back to %s", APPROVE_ACCOUNT, exc_info=True)
    return APPROVE_ACCOUNT


def _preview(text: str, limit: int = 90) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


#: What a state means for the person looking at the card, said before anything else.
_STATUS = {
    "draft": "Awaiting approval — nothing is posted",
    "sent_for_review": "Awaiting approval — nothing is posted",
    "approved": "Approved — not posted yet",
    "rejected": "Rejected — nothing was posted",
    "failed": "Posting failed — check the chat before trying again",
    "posted": "Posted",
}
_DECIDABLE = ("draft", "sent_for_review", "approved")


def _status(draft: dict[str, Any]) -> str:
    state = str(draft.get("state") or "draft")
    return _STATUS.get(state, state.replace("_", " "))


def _review_body(draft: dict[str, Any], target: dict[str, Any], account: str) -> str:
    state = str(draft.get("state") or "draft")
    return (
        f"{_status(draft)}\n"
        f"{draft.get('id')} · {target.get('kind')} · {target.get('language')}\n"
        f"Target: {_target_label(target)} ({target.get('target')})\n"
        f"Account: {account}\n"
        f"State: {state.replace('_', ' ')}"
    )


def _esc(text: Any) -> str:
    return _escape(str(text or ""), quote=False)


def _sheet_rows(
    draft: dict[str, Any], target: dict[str, Any], account: str
) -> list[tuple[str, str]]:
    """The facts a reviewer needs, as label/value pairs the rich sheet can tabulate."""
    rows = [
        ("Target", f"{_target_label(target)} ({target.get('target')})"),
        ("Account", account),
        ("State", str(draft.get("state") or "draft").replace("_", " ")),
    ]
    if draft.get("variant_key"):
        rows.append(("Variant", str(draft["variant_key"])))
    return rows


def _paragraphs(text: str) -> list[str]:
    blocks = [block.strip() for block in str(text or "").split("\n\n")]
    return [block for block in blocks if block]


def _quote(text: str) -> str:
    """The words under review, as a quote — one block, line breaks kept as ``<br/>``."""
    body = "<br/>".join(_esc(part) for part in _paragraphs(text))
    return f"<blockquote>{body or _esc(text)}</blockquote>"


def _rich_sheet(
    draft: dict[str, Any],
    target: dict[str, Any],
    account: str,
    *,
    preview: str = "",
    letter: str = "",
    command: str = "",
) -> str:
    """The rich body: the id on its own line, a table of facts, then the words.

    The plain ``body`` stays the fallback for clients without rich messages; the
    projection never invents a field, it re-uses exactly what the flat body shows.
    """
    head = f"{draft.get('id')} · {target.get('kind')} · {target.get('language')}"
    table = "<table bordered striped>" + "".join(
        f"<tr><th>{_esc(label)}</th><td>{_esc(value)}</td></tr>"
        for label, value in _sheet_rows(draft, target, account)
    )
    out = [f"<p><b>{_esc(_status(draft))}</b></p>",
           f"<p><code>{_esc(head)}</code></p>", f"{table}</table>"]
    if preview:
        out.append(_quote(preview))
    if letter:
        out.append(_quote(letter))
    if command:
        out.append(
            "<p>Approve in NAVIG:</p>"
            f'<pre><code class="language-bash">{_esc(command)}</code></pre>'
        )
    return "".join(out)


def _screen(**fields: Any) -> Any:
    """A ``Screen`` on a core that knows ``rich_body``, and the same screen on one that does not."""
    from navig.telegram.cards import Screen

    try:
        return Screen(**fields)
    except TypeError:
        fields.pop("rich_body", None)
        return Screen(**fields)


def summary_screen(
    draft: dict[str, Any], target: dict[str, Any], *, account: str = ""
) -> Any:
    """What the operator sees first: enough to know which draft this is, and Open."""
    account = account or _account_name()
    body = _review_body(draft, target, account)
    if draft.get("variant_key"):
        body += f"\nVariant: {draft['variant_key']}"
    preview = _preview(str(draft.get("body") or ""))
    body += f"\nPreview: {preview}"
    return _screen(
        title=f"Outreach draft · {_target_label(target)}",
        body=body,
        kind="summary",
        rich_body=_rich_sheet(draft, target, account, preview=preview),
    )


def detail_screen(
    draft: dict[str, Any], target: dict[str, Any], *, account: str = "", notice: str = ""
) -> Any:
    """The expanded card: the rendered words exactly as they would post, plus decisions."""
    from navig.telegram.cards import CardButton, DETAIL, encode

    account = account or _account_name()
    rendered = outreach._rendered(draft, target)
    command = f"navig distribution telegram approve {draft.get('id')}"
    body = f"{_review_body(draft, target, account)}\n\n{rendered}\n\nApprove in NAVIG: {command}"
    decidable = str(draft.get("state") or "draft") in _DECIDABLE
    if decidable:
        warning = (
            f"Approve and post sends these words to {_target_label(target)} now, "
            f"from account {account}. It cannot be unsent."
        )
        body += f"\n\n{warning}"
    rows = () if not decidable else (
        (
            # The press says which words were on screen, not only which draft.
            CardButton(
                "Approve and post",
                action="approve",
                callback_data=encode(PREFIX, "approve", f"{draft.get('id')}:{text_tag(rendered)}"),
            ),
            CardButton("Reject", action="reject"),
        ),
    )
    rich = _rich_sheet(draft, target, account, letter=rendered, command=command)
    if decidable:
        rich += f"<p><b>{_esc(warning)}</b></p>"
    if notice:
        body = f"{notice}\n\n{body}"
        rich = f"<p><b>{_esc(notice)}</b></p>{rich}"
    return _screen(
        title=f"Outreach draft · {_target_label(target)}",
        body=body,
        kind=DETAIL,
        rows=rows,
        rich_body=rich,
    )


# ── loading ─────────────────────────────────────────────────────────────────


def _load(config: dict[str, Any] | None, path: str | Path | None) -> dict[str, Any]:
    cfg, _resolved = outreach._load(config, path)
    return cfg


def _draft_and_target(
    key: str, *, config: dict[str, Any] | None = None, path: str | Path | None = None
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any]]:
    cfg = _load(config, path)
    draft = outreach.find_draft(cfg, key)
    target = outreach.find_target(cfg, draft["target_id"]) if draft else None
    return draft, target, cfg

def _queue_facts() -> str:
    """Where the answering process looked: the queue file and the machine."""
    try:
        where = str(outreach.config_path(None))
    except Exception:  # noqa: BLE001 — a card must still render without a store
        where = "this machine's queue"
    return f"{where} on {socket.gethostname()}"


def _missing_draft_screen(key: str, draft: dict[str, Any] | None) -> Any:
    """A card whose buttons are answered by a process that cannot see the draft.

    The card is sent by the machine that holds the queue, but its buttons are
    answered wherever the bot runs. When those are different machines the
    lookup finds nothing — and calling that "no longer in the queue" hid the one
    fact an operator needs: which file, on which host, was searched.
    """
    from navig.telegram.cards import result_screen

    facts = _queue_facts()
    if draft is None:
        return result_screen(
            "This card answers on another machine",
            (
                f"Draft {key} is not in {facts}. "
                f"Approve it where it lives: navig distribution telegram approve {key}"
            ),
        )
    return result_screen(
        "The room for this draft is gone",
        (
            f"Draft {key} is in {facts}, but its target "
            f"{draft.get('target_id')} is not in the registry."
        ),
    )


# ── sending the summary ─────────────────────────────────────────────────────


def _run(coro: Any) -> Any:
    """Run one coroutine from sync code (CLI), or from a thread when a loop is live."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        return pool.submit(asyncio.run, coro).result(timeout=60)
    finally:
        pool.shutdown(wait=False)


async def _send(chat_id: str, screen: Any, context: Any) -> dict[str, Any]:
    from navig.telegram.cards import send_card

    return await send_card(chat_id, screen, context)


def _resolve_chat(chat: str | int | None) -> str:
    if chat is not None and str(chat).strip():
        return str(chat).strip()
    try:
        from navig.messaging.notify_operator import resolve_operator_chat_id

        resolved = resolve_operator_chat_id()
    except Exception:  # noqa: BLE001 — no bot configured is reported, never guessed
        resolved = None
    if not resolved:
        raise outreach.OutreachError(
            "no Telegram chat for the review card — set telegram.allowed_users "
            "(the bot's DM) and make sure the bot token is configured"
        )
    return str(resolved)


def send_review_cards(
    *,
    draft: str = "",
    chat: str | int | None = None,
    account: str | None = None,
    limit: int = 0,
    dry_run: bool = False,
    sender: Any = None,
    config: dict[str, Any] | None = None,
    path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Send (or re-send) the review cards. Nothing is approved and nothing is posted.

    *sender* is injectable for tests: an async ``(chat_id, screen, context) -> dict``.
    Each receipt has the same shape ``send_for_review`` returned (``ok``, ``chat``,
    ``message_id``, ``text``, ``draft``) plus ``keyboard``.
    """
    from navig.telegram.cards import Context, render

    cfg = _load(config, path)
    if draft:
        row = outreach.find_draft(cfg, draft)
        if row is None:
            raise outreach.OutreachError(f"no draft matches '{draft}'")
        if str(row.get("state")) in {"approved", "posted"}:
            raise outreach.OutreachError(
                f"draft '{row['id']}' is already {row['state']}; it cannot go back for review"
            )
        rows = [row]
    else:
        rows = [
            row for row in cfg.get("drafts") or [] if row.get("state") in REVIEW_STATES
        ]
    if limit:
        rows = rows[:limit]
    if not rows:
        return []

    chat_id = _resolve_chat(chat) if not dry_run else str(chat or "me")
    send = sender or _send
    receipts: list[dict[str, Any]] = []
    for row in rows:
        target = outreach.find_target(cfg, row.get("target_id") or "")
        if target is None:
            receipts.append(
                {
                    "ok": False,
                    "chat": chat_id,
                    "message_id": None,
                    "text": "",
                    "draft": dict(row),
                    "error": f"draft '{row.get('id')}' names a target that no longer exists",
                }
            )
            continue
        account_name = account or _account_name(cfg)
        screen = summary_screen(row, target, account=account_name)
        context = Context(PREFIX, str(row["id"]))
        text, keyboard = render(screen, context)
        if dry_run:
            receipts.append(
                {
                    "ok": True,
                    "dry_run": True,
                    "chat": chat_id,
                    "message_id": None,
                    "text": text,
                    "keyboard": keyboard,
                    "draft": dict(row),
                }
            )
            continue
        try:
            sent = _run(send(chat_id, screen, context))
        except Exception as exc:  # noqa: BLE001 — one refused card must not hide the rest
            receipts.append(
                {
                    "ok": False,
                    "chat": chat_id,
                    "message_id": None,
                    "text": text,
                    "draft": dict(row),
                    "error": str(exc),
                }
            )
            continue
        message_id = (sent or {}).get("message_id")
        row.update(
            state="sent_for_review",
            review_chat=str(chat_id),
            review_message_id=message_id,
            updated_at=outreach._iso(outreach._now()),
        )
        receipts.append(
            {
                "ok": True,
                "chat": chat_id,
                "message_id": message_id,
                "text": text,
                "keyboard": keyboard,
                "draft": dict(row),
            }
        )
    if not dry_run and any(receipt.get("ok") for receipt in receipts):
        outreach._save(cfg, outreach.config_path(path))
    return receipts


# ── decisions ───────────────────────────────────────────────────────────────


def _blocker_lines(result: dict[str, Any]) -> list[str]:
    gate = result.get("gate") or {}
    lines = [
        f"✗ {item.get('check')}: {item.get('detail')}"
        for item in gate.get("blockers") or []
    ]
    if not lines and result.get("error"):
        lines.append(str(result["error"]))
    return lines


def result_after_post(
    result: dict[str, Any], draft_id: str, target: dict[str, Any]
) -> Any:
    """The result card: the posted link, the manual package, or the gate's words verbatim."""
    from navig.telegram.cards import result_screen

    label = _target_label(target)
    if result.get("published"):
        post = result.get("post") or {}
        link = post.get("message_url") or post.get("canonical_url") or ""
        body = f"{label} ({target.get('target')})\nDraft {draft_id}"
        if link:
            body += f"\n{link}"
        if post.get("posted_at"):
            body += f"\nPosted {str(post['posted_at'])[:19].replace('T', ' ')} UTC"
        return result_screen("✓ Posted", body)
    if result.get("manual"):
        package = result.get("package") or {}
        body = (
            f"{label} ({target.get('target')})\n\n{package.get('instructions') or ''}"
        )
        if result.get("record_with"):
            body += f"\n\n{result['record_with']}"
        return result_screen("Manual destination — nothing was sent", body.strip())
    if result.get("dry_run"):
        would = result.get("would_send") or {}
        return result_screen(
            "Dry run — nothing was sent",
            f"Would post to {would.get('target')} as {would.get('account')}.",
        )
    lines = _blocker_lines(result)
    if not result.get("blocked") and _AMBIGUOUS.search(str(result.get("error") or "")):
        return result_screen(
            "Outcome unknown — check the chat first",
            f"{label} ({target.get('target')})\nDraft {draft_id}\n"
            "The connection dropped while sending, so the message may already be there. "
            "Check the chat before sending a new review card.",
        )
    if result.get("blocked"):
        return result_screen("Not posted — the gate blocked it", "\n".join(lines))
    return result_screen(
        "Not posted", "\n".join(lines) or "The transport refused the post."
    )


def _approve(key: str, shown: str) -> Any:
    """Record the yes, then post through the gate. Blocking work, run in a thread.

    *shown* is the fingerprint of the words the pressed card displayed.
    """
    from navig.telegram.cards import result_screen

    draft, target, cfg = _draft_and_target(key)
    if draft is None or target is None:
        return _missing_draft_screen(key, draft)
    if str(draft.get("state")) == "posted":
        return result_screen("Already posted", f"Draft {key} is already posted.")
    if str(draft.get("state")) in ("rejected", "failed"):
        # An old button must not undo a rejection or blindly repeat a send.
        return result_screen(
            _status(draft),
            f"Draft {key} is {draft['state']}. Nothing was posted by this press. "
            f"Send a new review card to decide again.",
        )
    account = _account_name(cfg)
    if shown != text_tag(outreach._rendered(draft, target)):
        return detail_screen(
            draft,
            target,
            account=account,
            notice=(
                "Not approved: this card does not show the current words. "
                "Read them below and press Approve again."
            ),
        )
    try:
        outreach.approve(key)
        result = outreach.post_approved(key, account=account)
    except (outreach.OutreachError, outreach.TelegramError) as exc:
        return result_screen("Approval failed", str(exc))
    return result_after_post(result, key, target)


def _reject(key: str, note: str) -> Any:
    from navig.telegram.cards import result_screen

    if not note.strip():
        return result_screen(
            "Reject this draft?", "No reason was given — reply with one line."
        )
    try:
        outreach.reject(key, note=note.strip())
    except outreach.OutreachError as exc:
        return result_screen("Could not reject it", str(exc))
    return result_screen(
        "✓ Rejected", f"Draft {key}\nNote: {note.strip()}\nNothing was sent."
    )


async def handle(action: Any) -> Any:
    """The registered ``dist`` card handler."""
    from navig.telegram.cards import await_text_reply, result_screen

    # An Approve press adds ":<tag>" to the key, and a card redrawn from that press
    # hands the same key to its Back button.
    key, _, shown = action.key.partition(":")
    if action.action == "reason":
        return _reject(key, action.text)

    draft, target, cfg = _draft_and_target(key)
    if draft is None or target is None:
        return _missing_draft_screen(key, draft)
    account = _account_name(cfg)

    if action.action in ("open", "view"):
        return detail_screen(draft, target, account=account)
    if action.action == "back":
        return summary_screen(draft, target, account=account)
    if action.action == "approve":
        return await asyncio.to_thread(_approve, key, shown)
    if action.action == "reject":
        await_text_reply(action, "reason")
        return result_screen(
            "Reject this draft?",
            "Reply with the reason — it is recorded with the rejection. Nothing is sent.\n"
            "Any other button, or a slash command, cancels this.",
        )
    return result_screen("This card is out of date", "Open the draft again in NAVIG.")


__all__ = [
    "APPROVE_ACCOUNT",
    "PREFIX",
    "detail_screen",
    "handle",
    "result_after_post",
    "send_review_cards",
    "summary_screen",
]
