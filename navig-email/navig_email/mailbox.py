"""Search the connected mailboxes and queue a new email, for the NAVIG OS Email app.

Works on every backend the mailroom reads (Gmail OAuth, Gmail app password, Microsoft Graph).
Nothing here sends: a new email waits in the outbox for approval, like every other one.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from navig_email.store import MailroomStore

logger = logging.getLogger("navig_email")

MAX_LIMIT = 50
#: The desktop app gives a request 15 seconds; a mailbox slower than this is reported, not awaited.
SEARCH_TIMEOUT = 12.0


class MailboxError(RuntimeError):
    """A refusal a person can read."""


def _row(raw: dict[str, Any], account: str) -> dict[str, Any]:
    """One message as the list shows it. Mail with a code or a security link shows no preview."""
    from navig_email import messages, notice, priority
    from navig_email.mail_notify import gmail_thread_url

    mail = messages.shape(raw)
    sensitive = bool(priority.classify(mail))
    subject = notice._redact(mail["subject"], priority._code_of(mail)) if sensitive else mail["subject"]
    # Only Gmail ids open in Gmail's web page.
    url = gmail_thread_url(account, mail["thread_id"]) if _is_gmail(account) else ""
    return {
        "message": mail["id"], "thread": mail["thread_id"], "account": account,
        "from": mail["from"], "to": mail["to"], "subject": subject[:300],
        "snippet": "" if sensitive else mail["snippet"][:200],
        "date": mail["date"], "unread": "UNREAD" in mail["labels"],
        "in_inbox": "INBOX" in mail["labels"], "sensitive": sensitive, "url": url,
    }


def _is_gmail(account: str) -> bool:
    from navig_email import gmail, imap_account

    return gmail.oauth_connected(account) or imap_account.load(account) is not None


async def _search_one(account: str, query: str, limit: int) -> list[dict[str, Any]]:
    from navig_email import account as accounts

    connector = await accounts.connector(account)
    try:
        ids = await connector.iter_message_ids(query, limit=limit)
        raw = await connector.get_many([e["id"] for e in ids])
        return await asyncio.to_thread(lambda: [_row(m, account) for m in raw])
    finally:
        close = getattr(connector, "close", None)
        if callable(close):
            # Gmail allows few open connections per account. Logging out talks to the server
            # and waits for a running command, so it must not hold up the answer.
            asyncio.get_running_loop().run_in_executor(None, _quiet_close, close)


def _quiet_close(close: Any) -> None:
    try:
        close()
    except Exception:  # noqa: BLE001 — the search is over either way
        logger.debug("mailbox close failed", exc_info=True)


async def search(query: str, account: str = "", limit: int = 25) -> dict[str, Any]:
    """Newest matches in *account*, or in every connected mailbox.

    ``{results, accounts, errors}``. A mailbox that fails is named in ``errors`` and the others
    still answer; when none answers, that is an error and never an empty list.
    """
    from navig_email import account as accounts

    linked = await asyncio.to_thread(accounts.linked_accounts)
    if not linked:
        raise MailboxError("No mailbox is connected.")
    known = {a.lower(): a for a in linked}
    wanted = account.strip().lower()
    if wanted and wanted not in known:
        raise MailboxError(f"{account} is not a connected mailbox.")
    targets = [known[wanted]] if wanted else linked
    limit = max(1, min(MAX_LIMIT, limit))

    async def one(name: str) -> list[dict[str, Any]] | str:
        try:
            return await asyncio.wait_for(_search_one(name, query.strip(), limit), SEARCH_TIMEOUT)
        except asyncio.TimeoutError:
            return "did not answer in time"
        except Exception as exc:  # noqa: BLE001 — one dead mailbox must not hide the others
            logger.warning("mail search failed for one mailbox: %s", type(exc).__name__)
            return str(exc) or type(exc).__name__

    answers = await asyncio.gather(*(one(name) for name in targets))
    results: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    for name, answer in zip(targets, answers, strict=True):
        if isinstance(answer, str):
            errors.append({"account": name, "error": answer})
        else:
            results += answer
    if errors and len(errors) == len(targets):
        raise MailboxError("; ".join(f"{e['account']}: {e['error']}" for e in errors))
    results.sort(key=lambda r: r["date"], reverse=True)
    return {"results": results[:limit], "accounts": linked, "errors": errors}


def compose(
    *, account: str, to: str, subject: str, body: str, cc: str = "", actor: str = "user",
    store: MailroomStore | None = None,
) -> dict[str, Any]:
    """Queue a new email. It waits for approval; :mod:`navig_email.outbox` sends it."""
    from navig_email import account as accounts, outbox as ob
    from navig_email.overview import resolve_space

    linked = {a.lower(): a for a in accounts.linked_accounts()}
    sender = (account.strip() or accounts.connected_email()).lower()
    if sender not in linked:
        raise MailboxError(f"{account} is not a connected mailbox." if account else "No mailbox is connected.")
    try:
        paths = resolve_space(None)
    except ValueError:
        paths = None
    job = ob.create(account=sender, to=to, cc=cc, subject=subject, body=body, origin="user",
                    paths=paths, actor=actor, store=store)
    return ob.submit(job["job_id"], actor=actor, store=store)
