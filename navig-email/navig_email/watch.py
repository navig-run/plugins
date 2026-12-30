"""``navig email watch`` — one incremental pass over new mail, rules applied.

Cursor first, window second. Gmail's ``history.list`` gives every message added
since the last ``historyId`` — cheap, exact, and it never re-reads the mailbox. When
the cursor is too old (Gmail answers 404) the pass falls back to a time-window search
minus the ids it has already seen. The very first pass only *seeds*: it records the
cursor and the current window as seen and notifies nobody — a fresh install must not
announce two years of backlog.

Delivery integrity (same class as the daemon's monitor): Telegram lines are sent
once per pass; if that send fails, the cursor is NOT advanced, so the next pass
retries instead of dropping the alert. A message Gmail did not return (a transient
fetch error) is likewise left unseen and the cursor is NOT advanced, so the next
pass fetches it again instead of dropping it.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from navig_email.errors import ConnectorAPIError, ConnectorAuthError

from . import account, actions, edge, identity, messages, rules as R, state as S, tasks_bridge
from .space import MailroomPaths

logger = logging.getLogger("navig_email")

SEED_WINDOW = "2d"
WINDOW_LIMIT = 500


@dataclass
class WatchResult:
    account: str = ""
    seeded: bool = False
    source: str = ""  # history | window
    candidates: int = 0  # ids Gmail reported since the cursor
    new: int = 0  # not seen before
    matched: int = 0  # messages with ≥1 rule hit
    outcome: actions.Outcome = field(default_factory=actions.Outcome)
    notified: bool | None = None
    dry_run: bool = False
    cursor_advanced: bool = False
    #: Auto-reply policy outcomes this pass: {ignore|review|draft|scheduled|pending_approval: n}.
    auto: dict[str, int] = field(default_factory=dict)
    #: One-time-code outcomes this pass: {autofill|present|refuse|ignore: n}.
    otp: dict[str, int] = field(default_factory=dict)
    #: Messages that were forwarded copies of one already processed (cross-mailbox dedupe).
    duplicates: int = 0
    #: Messages sent through the OTP / account-recovery priority lane.
    priority: int = 0
    #: Codes relayed by SMS this pass, so the phone can offer them above the keyboard.
    sms: int = 0
    #: One-time-code cards delivered to Telegram this pass (one per decided code).
    cards: int = 0
    #: navig-tasks bridge report: {status, messages, fired, skipped, reason?}.
    tasks: dict[str, Any] = field(default_factory=dict)


def _relay_sms(outcomes: list[Any]) -> int:
    """Forward a resolved code by SMS — only when the pipeline would have filled it.

    The text is what makes the code enterable without a copy: iOS and Android read it above
    the keyboard, on a lock screen, without opening mail. A code still expires and is still
    single-use — the relay only moves it faster, and a failed send never fails the pass (the
    Telegram card already carries it).

    Only ``autofill`` is relayed. A text buzzes the phone and cannot be taken back, so a
    merely plausible number ("present") stays in the card where it can be read in context;
    otherwise a CI run id or a booking reference becomes an interruption.
    """
    from navig_email import sms

    if not sms.configured():
        return 0
    sent = 0
    for outcome in outcomes:
        if not outcome.code or outcome.decision != "autofill":
            continue
        ok, _detail = sms.send_code(
            outcome.code, site=outcome.target_domain, sender=outcome.sender_domain
        )
        if ok:
            sent += 1
    return sent


async def _spam_ids(connector, *, window: str = "2d", limit: int = 100) -> list[str]:
    """Ids that arrived in Spam. Forwarded OTP mail lands there when SPF breaks.

    The history cursor only covers All Mail, which excludes Spam and Trash, so a
    forwarded code could sit unseen for a whole pass. This sweep is the fix; a
    backend that cannot answer the folder simply contributes nothing.
    """
    try:
        entries = await connector.iter_message_ids(
            f"newer_than:{window}", label_ids=["SPAM"], limit=limit
        )
    except (ConnectorAPIError, NotImplementedError, AttributeError):
        return []
    return [str(e.get("id") or "") for e in entries if e.get("id")]


async def _history_ids(connector, start: str) -> tuple[list[str], str]:
    ids: list[str] = []
    seen: set[str] = set()
    latest = start
    token: str | None = None
    while True:
        data = await connector.list_history(
            start, history_types=("messageAdded",), page_token=token
        )
        for h in data.get("history") or []:
            for added in h.get("messagesAdded") or []:
                m = added.get("message") or {}
                mid = str(m.get("id", ""))
                if mid and mid not in seen and "DRAFT" not in (m.get("labelIds") or []):
                    seen.add(mid)
                    ids.append(mid)
        latest = str(data.get("historyId") or latest)
        token = data.get("nextPageToken")
        if not token:
            break
    return ids, latest


def _forget_expired_buttons() -> None:
    """Take expired one-time codes out of the chat and the button store; never fails a pass."""
    from navig_email import code_card, grouping, tg

    for step in (code_card.expire, tg.purge_expired, grouping.forget_closed):
        try:
            step()
        except Exception:  # noqa: BLE001 — housekeeping must not stop the mail
            logger.debug("mail housekeeping failed", exc_info=True)


async def run(
    paths: MailroomPaths,
    rule_list: list[dict[str, Any]],
    *,
    dry_run: bool = False,
    notify_title: str = "Courrier électronique",
) -> WatchResult:
    res = WatchResult(dry_run=dry_run)
    aliases = edge.announced_aliases(paths)
    if not dry_run:
        _forget_expired_buttons()
    c = await account.connector()
    prof = await account.profile(c)
    res.account = prof["email"]
    st = S.load(paths, prof["email"])

    # A different account than the one the state was built for: start over.
    if st.get("account") and prof["email"] and st["account"] != prof["email"]:
        st = S.load(paths, prof["email"])  # defaults
        st["seeded"] = False

    if not st.get("seeded") or not st.get("history_id"):
        entries = await c.iter_message_ids(
            f"newer_than:{SEED_WINDOW}", limit=WINDOW_LIMIT, include_spam_trash=True
        )
        if not dry_run:
            S.remember(st, [e["id"] for e in entries])
            st.update(
                history_id=prof["history_id"],
                seeded=True,
                account=prof["email"],
                last_watch=S.now_iso(),
                last_error="",
            )
            S.save(paths, st, prof["email"])
        res.seeded = True
        res.candidates = len(entries)
        return res

    try:
        ids, latest = await _history_ids(c, st["history_id"])
        res.source = "history"
    except ConnectorAPIError as exc:
        if exc.status_code not in (400, 404):
            raise
        entries = await c.iter_message_ids(
            f"newer_than:{SEED_WINDOW}", limit=WINDOW_LIMIT, include_spam_trash=True
        )
        ids, latest = [e["id"] for e in entries], prof["history_id"]
        res.source = "window"

    res.candidates = len(ids)
    # Spam is outside the All-Mail history cursor, and forwarded authentication mail is
    # exactly what SPF-breaking forwarders push there. Merge it into the same pass.
    spam = await _spam_ids(c)
    if spam:
        known = set(ids)
        ids = ids + [i for i in spam if i not in known]
    seen = set(st.get("seen_ids") or [])
    fresh = [i for i in ids if i not in seen]
    res.new = len(fresh)

    from navig_email import policy as P

    pols = P.enabled_for(prof["email"]) if prof["email"] else []
    from navig_email.otp import service as otp_service

    otp_on = otp_service.enabled(paths)
    fmt = "full" if (R.needs_body(rule_list) or pols or otp_on) else "metadata"
    raw = await c.get_many(fresh, format=fmt) if fresh else []
    labels = actions.LabelCache(c, st.get("label_ids"))
    out = res.outcome
    handled: list[str] = []
    with_notify: set[str] = set()
    shaped: list[dict[str, Any]] = []
    bridge_labels: dict[str, list[str]] = {}
    #: id → Message-ID of the mail this pass is processing; claimed only once it succeeded.
    message_ids: dict[str, str] = {}
    undelivered: list[str] = []
    #: Mail the priority lane announced: a rule that matches it as well must not repeat it.
    announced: list[str] = []

    returned = {str(m.get("id", "")) for m in raw}
    missing = [i for i in fresh if i not in returned]
    if missing:
        out.errors.append(f"{len(missing)} message(s) could not be fetched — retried next pass")

    for m in raw:
        body = c._extract_body(m.get("payload") or {}) if fmt == "full" else ""
        msg = messages.shape(m, body=body)
        # Our own outgoing copy is not mail we received. It shares the Message-ID with the
        # delivered copy, so claiming it would leave the real delivery looking like a
        # duplicate in another box — and the pipeline would read a code out of mail we
        # just sent ourselves.
        if {str(x).upper() for x in (msg.get("labels") or [])} & {"SENT", "DRAFT"}:
            handled.append(msg["id"])
            continue
        # Everything is forwarded to every box: one Message-ID is one piece of mail, however
        # many copies arrive. The first copy is processed; the rest are only marked seen.
        mail_id = str(msg.get("message_id") or "").strip().lower()
        if mail_id and (mail_id in message_ids.values() or S.seen_message(paths, mail_id)):
            res.duplicates += 1
            handled.append(msg["id"])
            continue
        message_ids[msg["id"]] = mail_id
        msg["identity"] = identity.primary(msg, paths=paths, account=prof["email"])
        msg["identity_label"] = identity.label_for(paths, msg["identity"]) if msg["identity"] else ""
        msg["mailbox"] = prof["email"]
        # Open must land in the account that owns the message: without authuser the browser
        # opens the default Google account and shows "no message".
        try:
            from navig_email.mail_notify import gmail_thread_url

            thread = str(msg.get("thread_id") or msg.get("id") or "")
            if thread:
                msg["url"] = gmail_thread_url(prof["email"], thread)
        except Exception:  # noqa: BLE001 — a bad URL must not stop the pass
            pass
        shaped.append(msg)
        matched = R.all_matches(msg, rule_list)
        if matched:
            res.matched += 1
        before = len(out.notifications)
        effective_labels = list(msg.get("labels") or [])
        for rule in matched:
            try:
                acts = R.actions_for(rule)
            except ValueError as exc:
                out.errors.append(f"rule {rule.get('id')}: {exc}")
                continue
            await actions.apply(
                c, msg, rule, acts, labels=labels, dry_run=dry_run, out=out
            )
            if not dry_run:
                effective_labels = _labels_after(effective_labels, acts, labels)
        if len(out.notifications) == before and msg.get("alias") in aliases:
            actions.announce_alias(msg, out=out)
        # A trigger may match on the label a rule just applied; the shaped message
        # still holds the labels it arrived with, so carry the effective set over.
        bridge_labels[msg["id"]] = effective_labels
        if len(out.notifications) > before:
            with_notify.add(msg["id"])
        handled.append(msg["id"])

    outcomes: list[Any] = []
    if otp_on and shaped:
        # Resolved before the priority lane so a mail whose code gets its own card is not
        # announced a second time.
        outcomes = otp_service.scan(shaped, paths=paths, dry_run=dry_run)

    if shaped:
        # The priority lane: codes and account-recovery mail get their own immediate message,
        # never queued behind a digest or a quiet-hours batch.
        from navig_email import learn, priority

        if priority.enabled(paths):
            lane = [msg for msg in shaped if priority.classify(msg)]
            res.priority = len(lane)
            if lane and not dry_run:
                from navig_email.otp import cards as otp_cards

                alerts = otp_cards.without_carded(
                    priority.lane_items(lane, paths=paths, account=prof["email"]), outcomes
                )
                await learn.enrich(alerts[: priority.MAX_MESSAGES], paths=paths)
                await priority.deliver(
                    alerts,
                    failed=undelivered,
                    handled=announced,
                )
                await priority.apply_label(c, lane, paths=paths)

    if otp_on and shaped:
        # One-time codes are resolved *after* the rules so a rule may still move the mail,
        # and before auto-replies so a code is never answered as if it were a person.
        res.otp = otp_service.counts(outcomes)
        for outcome in outcomes:
            if outcome.decision == "present" and outcome.masked:
                out.planned.append(
                    f"code {outcome.masked} from {outcome.sender_domain or 'unknown sender'}"
                    f" linked to {outcome.target_domain or 'no open flow'} (held for confirmation)"
                )
            elif outcome.decision == "refuse":
                out.planned.append(
                    f"code refused ({outcome.reason}) from {outcome.sender_domain or 'unknown sender'}"
                )

        if not dry_run and otp_service.settings(paths)["sms"]:
            res.sms = _relay_sms(outcomes)


    # A decided code gets its own card, not a line inside a digest: a space with no rules
    # sends no digest at all, which is how a held code used to vanish. Runs even with no new
    # mail, to retry the cards an earlier pass could not deliver.
    if otp_on and not dry_run:
        from navig_email.otp import cards as otp_cards

        res.cards = otp_cards.deliver(outcomes, paths=paths, announced=announced)

    if pols and shaped:
        # Auto-reply policies run after the rules, on each message as it arrived (its labels
        # before the rules changed them). Nothing here sends: replies become outbox jobs.
        from navig_email import autoreply

        auto = await autoreply.process(
            c, shaped, paths=paths, account=prof["email"], model=paths.ai_model or None,
            allow_cloud=paths.ai_allow_cloud, fallback_model=str(paths.ai.get("fallback_model") or "") or None,
            dry_run=dry_run,
        )
        res.auto = auto.counts()
        for r in auto.results:
            if r.error:
                out.errors.append(f"auto-reply {r.message_id[:8]}: {r.error}")
            elif r.decision.outcome != "ignore":
                out.planned.append(
                    f"auto-reply {r.decision.outcome} ({r.decision.policy_id}) → {r.job_state or 'dry run'}: "
                    + r.decision.note()
                )

    from navig_email import learn, notice

    if not dry_run and shaped:
        # The one bridge into navig-tasks. In-process by default (the tasks store is
        # shared SQLite), a report on every path, and a tasks fault never fails mail.
        try:
            res.tasks = await tasks_bridge.publish(
                [
                    {**item, "labels": bridge_labels.get(item["id"], item.get("labels") or [])}
                    for item in shaped
                ]
            )
        except Exception as exc:  # noqa: BLE001 — defensive: publish already reports errors
            res.tasks = {"status": "error", "reason": f"{type(exc).__name__}: {exc}"}

    batches = _batches([i for i in out.items if i.get("id") not in announced]) if not dry_run else []
    if out.items:
        # Mail its sender's filter silenced is done: a failed send must not bring it back.
        with_notify &= {i["id"] for batch, _quiet in batches for i in batch}
    for batch, _quiet in batches:
        await learn.enrich(batch[: notice.LISTED], paths=paths)
    if not batches and not dry_run and out.notifications and not out.items:
        batches = [([], False)]
    if batches:
        try:
            from navig.messaging.notify_operator import notify_operator  # noqa: F401 — presence check
        except ImportError:
            # Standalone: there is no Telegram bot to deliver through. Same outcome as a
            # failed delivery — the alerts are kept for a pass that can send them — and
            # every label/action above has already been applied.
            res.notified = False
            out.errors.append(
                "Telegram alerts need navig (pip install navig) — alerts kept for the next pass"
            )
        else:
            for batch, quiet in batches:
                if _deliver(batch, quiet, out, notify_title):
                    with_notify.difference_update(i["id"] for i in batch)
                else:
                    res.notified = False
            if res.notified is None:
                res.notified = True
                with_notify.clear()
            else:
                out.errors.append(
                    "Telegram delivery failed — alerts kept for the next pass"
                )
        if not res.notified:
            # Only the undelivered ones come back; the rest were announced and must not repeat.
            handled = [h for h in handled if h not in with_notify]

    if undelivered:
        out.errors.append(f"{len(undelivered)} priority alert(s) not delivered — retried next pass")
        handled = [h for h in handled if h not in undelivered]

    if not dry_run:
        for done in handled:
            if message_ids.get(done):
                S.claim_message(paths, message_ids[done])
        S.remember(st, handled)
        if res.notified is not False and not missing and not undelivered:
            st["history_id"] = latest
            res.cursor_advanced = True
        st["label_ids"] = labels.ids
        st["last_watch"] = S.now_iso()
        st["last_error"] = "; ".join(out.errors[:3])
        S.save(paths, st, prof["email"])
    return res


def _batches(items: list[dict[str, Any]]) -> list[tuple[list[dict[str, Any]], bool]]:
    """``[(messages, feed only)]``: a card per email, one per sender of routine mail, or one list
    when too many different ones arrive together.

    A sender filtered to "nothing" is dropped here, before anything is written. A code or security
    mail ignores the filter. One email matched by two rules is one card.
    """
    from navig_email import filters, grouping, notice
    from navig_email.messages import address

    loud: list[dict[str, Any]] = []
    quiet: list[dict[str, Any]] = []
    known: set[str] = set()
    for item in items:
        if item.get("id") in known:
            continue
        known.add(str(item.get("id")))
        mode = filters.ALL if notice._sensitive(item) else filters.mode(str(item.get("from") or ""))
        if mode == filters.ALL and item.get("quiet"):
            mode = filters.FEED
        if mode == filters.ALL:
            loud.append(item)
        elif mode == filters.FEED:
            quiet.append(item)
    out: list[tuple[list[dict[str, Any]], bool]] = []
    for group, feed_only in ((loud, False), (quiet, True)):
        routine: dict[str, list[dict[str, Any]]] = {}
        single: list[dict[str, Any]] = []
        for item in group:
            if grouping.supported() and grouping.routine(item):
                routine.setdefault(address(str(item.get("from") or "")), []).append(item)
            else:
                single.append(item)
        if len(single) > notice.MAX_BLOCKS:
            out.append((single, feed_only))
        else:
            out.extend(([item], feed_only) for item in single)
        out.extend((mails[at:at + grouping.KEEP], feed_only)
                   for mails in routine.values() for at in range(0, len(mails), grouping.KEEP))
    return out


def _deliver(batch: list[dict[str, Any]], quiet: bool, out: actions.Outcome, title: str) -> bool:
    """Announce one batch; an empty one is the plain-text list of a rule without items."""
    from navig_email import grouping, message_actions, notice, notify_compat
    from navig_email.messages import address

    if not batch:
        text = actions.notification_text(out.notifications, title=title)
        return notify_compat.notify(text, kind="mail_priority")
    try:
        if grouping.supported() and len({address(str(i.get("from") or "")) for i in batch}) == 1:
            return grouping.deliver(batch, quiet=quiet)
        text, keyboard = notice.render(batch)
        feed = message_actions.feed_actions(batch)
        if quiet:
            return notify_compat.feed_only(text, kind="mail_priority", actions=feed)
        return notify_compat.notify(text, kind="mail_priority", keyboard=keyboard, actions=feed)
    except Exception:  # noqa: BLE001 — one bad card must not make the pass repeat the sent ones
        logger.warning("mail card not delivered", exc_info=True)
        return False


async def run_all(
    paths: MailroomPaths,
    rule_list: list[dict[str, Any]],
    *,
    dry_run: bool = False,
    notify_title: str = "Courrier électronique",
    accounts: list[str] | None = None,
) -> list[WatchResult]:
    """One pass over every connected mailbox, each with its own cursor.

    Cross-mailbox duplicates are skipped by :func:`navig_email.state.claim_message`, so a mail
    forwarded to five boxes is handled once — one notification, one code, one label.
    """
    targets = accounts or account.linked_accounts()
    previous = account.CURRENT
    results: list[WatchResult] = []
    try:
        for address in targets:
            account.use(address)
            try:
                result = await run(paths, rule_list, dry_run=dry_run, notify_title=notify_title)
            except (account.NotConnected, ConnectorAPIError, ConnectorAuthError, OSError) as exc:
                # One bad credential must not stop the other mailboxes: report it per account
                # and keep going.
                results.append(
                    WatchResult(
                        account=address,
                        dry_run=dry_run,
                        outcome=actions.Outcome(errors=[f"{address}: {type(exc).__name__}: {exc}"]),
                    )
                )
                continue
            results.append(result)
    finally:
        account.use(previous)
    return results

def _labels_after(
    current: list[str], acts: list[Any], labels: actions.LabelCache
) -> list[str]:
    """The message's label id set once a rule's actions have been applied.

    Includes the human label name as well as its id: a trigger written by a person
    says ``label: Newsletters``, while Gmail stores ``Label_123``.
    """
    out = list(current)
    for act in acts:
        if act.kind == "label":
            name = str(act.arg or "").strip()
            for value in (name, labels.ids.get(name) or ""):
                if value and value not in out:
                    out.append(value)
        elif act.kind == "star" and "STARRED" not in out:
            out.append("STARRED")
        elif act.kind == "archive":
            out = [item for item in out if item != "INBOX"]
        elif act.kind == "mark_read":
            out = [item for item in out if item != "UNREAD"]
    return out

