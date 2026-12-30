"""Deliver one approved vacation draft through the campaign gate.

Vacation mode drafts; this module is the only thing that sends, and it sends
through ``telegram_outreach`` so the message passes the same gate as every other
campaign post: a consenting ``telegram_user`` target, an approval bound to the
rendered words, an idempotency key, and the account's quota and spacing rules.

Nothing here decides that a message may go out. The owner's press on the approval
card does that; this module only refuses to continue when a pre-send check fails.
"""

from __future__ import annotations

import hashlib
from typing import Any

from . import telegram_outreach as outreach
from . import testers, vacation
from .store import DistributionStore, get_store


class DeliveryRefused(RuntimeError):
    """A pre-send check said no. Nothing was transmitted."""


def text_tag(text: Any) -> str:
    """A short fingerprint of a draft's words, small enough for a button's callback."""
    return hashlib.sha256(str(text or "").strip().encode("utf-8")).hexdigest()[:8]


def _consent(row: dict[str, Any], store: DistributionStore) -> tuple[str, str]:
    """Consent is taken from the directory, never inferred from the chat id."""
    found = testers.find_tester(row.get("identity") or "", store=store) if row.get("identity") else None
    if found is None:
        return "unknown", ""
    detail = testers.tester_detail(found["id"], store=store)
    members = detail.get("memberships") or []
    if not members:
        return "unknown", ""
    member = members[0]
    if member.get("optin_state") == "self_reported":
        return "opted_in", "the person asked to test (self-reported)"
    if member.get("optin_state") == "verified":
        return "opted_in", "roster reading verified the enrolment"
    return "unknown", ""


def ensure_target(row: dict[str, Any], *, store: DistributionStore,
                  project_id: str = "", config: dict[str, Any] | None = None) -> dict[str, Any]:
    """The person's own target row, created once with the consent they actually gave.

    A handle is preferred over a numeric id: an id identifies whoever holds it
    today, and the gate refuses a numbered lead without a name for that reason.
    """
    chat_id = str(row.get("chat_id") or "")
    if not chat_id:
        raise DeliveryRefused("this message has no chat id to answer")
    project = project_id or str(row.get("project_id") or "gaze")
    found = testers.find_tester(row["identity"], store=store) if row.get("identity") else None
    username = str((found or {}).get("username") or "").lstrip("@")
    destination = f"@{username}" if username else chat_id
    consent, source = _consent(row, store)
    existing = None
    for target in outreach.list_targets(config, project_id=project):
        if str(target.get("target")) in {chat_id, destination}:
            existing = target
            break
    if existing is not None:
        if str(existing.get("kind")) != "telegram_user":
            raise DeliveryRefused(f"{chat_id} is registered as {existing.get('kind')}, not a person")
        consent_now = str(existing.get("consent") or "unknown")
        if str(existing.get("consent_source") or "") == outreach.INFERRED_INVITE_CONSENT:
            consent_now = "unknown"  # never was consent: the directory decides again
        needs_kind = str(existing.get("campaign_kind") or "") != "testing"
        if needs_kind or (consent_now == "unknown" and consent == "opted_in"):
            # A target added before the kind became a rule still has to earn it: the
            # row is re-added with the kind the gate now demands, keeping its consent.
            existing = outreach.add_target(
                project, destination, kind="telegram_user",
                title=row.get("sender") or chat_id,
                consent=(consent if consent_now == "unknown" else consent_now),
                consent_source=(source if consent_now == "unknown"
                                else str(existing.get("consent_source") or "")),
                campaign_kind="testing", config=config)
        return existing
    return outreach.add_target(project, destination, kind="telegram_user",
                               title=row.get("sender") or chat_id,
                               consent=consent, consent_source=source,
                               campaign_kind="testing", config=config)


#: Who may authorise a send. A scheduler, a retry worker or an agent is not a person,
#: so an automated caller has to name itself and be refused rather than quietly send.
APPROVERS = frozenset({"telegram card", "cli", "operator", "owner"})


def deliver(message_id: str, *, by: str = "telegram card", project_id: str = "",
            expect_chat_id: str = "", expect_text_tag: str | None = None,
            store: DistributionStore | None = None,
            config: dict[str, Any] | None = None,
            client: Any = None) -> dict[str, Any]:
    """Send one drafted intake message, or refuse and say why.

    ``expect_text_tag`` is :func:`text_tag` of the words the approver was shown; a
    draft edited since is refused rather than approved unseen.

    ``client`` is the test seam and is never passed by the card or the CLI; in
    production the transport is resolved from the account row.

    ``expect_chat_id`` is the caller saying out loud whom it intends to reach. It exists
    because a script that enumerates the queue can address the wrong person without ever
    reading the row — a mismatch is refused before anything is sent (2026-10-27: a
    self-test script picked the oldest draft and posted it to a real tester).
    """
    approver = str(by or "").strip().lower()
    if approver not in APPROVERS:
        raise DeliveryRefused(
            f"{by!r} is not an approver: a person presses Send, a scheduler never does. "
            f"Expected one of {sorted(APPROVERS)}")
    store = store or get_store()
    if config is None:
        # One config for the whole delivery: the draft we inspect and the draft we
        # create must come from the same file, or a re-press creates a duplicate.
        config = outreach.load_config()
    found_row = store._read_one("SELECT * FROM intake_messages WHERE id = ?", (message_id,))
    row = dict(found_row) if found_row is not None else None
    if row is None:
        raise DeliveryRefused(f"no intake message {message_id!r}")
    if expect_chat_id and str(row["chat_id"]) != str(expect_chat_id):
        raise DeliveryRefused(
            f"this message belongs to chat {row['chat_id']}, not {expect_chat_id}: "
            f"nothing was sent")
    if row["state"] != "drafted":
        raise DeliveryRefused(f"message is {row['state']}, not waiting for approval")
    body = str(row["draft_text"] or "").strip()
    if not body:
        raise DeliveryRefused("there is no draft to send")
    if expect_text_tag is not None and expect_text_tag != text_tag(row["draft_text"]):
        raise DeliveryRefused("the draft changed since that card was drawn — open the "
                              "message again and read the new words")
    # Re-check the opt-out immediately before sending: it may have arrived while
    # the card was on screen, and a stale card must never override a fresh "stop".
    found = testers.find_tester(row["identity"], store=store) if row["identity"] else None
    if found is not None and testers.is_suppressed(found):
        store._write("UPDATE intake_messages SET state = 'suppressed', draft_text = '', "
                     "note = 'opted out between approval and send' WHERE id = ?", (message_id,))
        raise DeliveryRefused("the person opted out while the approval was pending")

    target = ensure_target(row, store=store, project_id=project_id, config=config)
    draft_id = f"vac-{message_id}"
    existing = outreach.find_draft(config, draft_id)
    if existing is not None and str(existing.get("state")) == "posted":
        raise DeliveryRefused(f"{message_id} was already sent (post {existing.get('post_id')})")
    if existing is not None:
        # A previous press approved these words and the gate refused, or the text was
        # edited since. The stale row is dropped and rebuilt, so the approval that goes
        # out belongs to the words the owner is reading now.
        config["drafts"] = [d for d in (config.get("drafts") or [])
                            if str(d.get("id")) != draft_id]
        outreach._write_json(outreach.config_path(), config)
    draft = outreach.create_draft(str(target.get("project_id") or project_id or "gaze"),
                                  target["id"], body, draft_id=draft_id,
                                  config=config)
    outreach.approve(draft["id"], note=f"approved in the /testing card · {row['intent']}",
                     by=by, config=config)
    post = outreach.post_approved(draft["id"], client=client, config=config)
    if not post.get("ok"):
        # The gate refused (quota, spacing, approval, consent, destination). The
        # draft is approved but unsent; the refusal is what the operator must see.
        raise DeliveryRefused(post.get("error") or "the campaign gate refused this message")
    vacation.mark_sent(message_id, detail=f"posted {post.get('id')} to {row['chat_id']}",
                       store=store)
    return {"state": "sent", "draft": draft["id"], "post": post.get("id"),
            "chat_id": row["chat_id"]}




