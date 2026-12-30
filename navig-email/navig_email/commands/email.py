"""navig email — the Gmail side of the mailroom.

House style: Rich tables plus a ``--json`` twin. This module is CLI only; every
decision lives in the sibling modules (rules, watch, stats, replied, followup), so
the verbs stay readable and the logic stays testable without a terminal.

Everything reads through navig's Gmail OAuth connector (``navig connector connect
gmail``). No model is consulted unless a command says ``--llm`` or ``--draft``, and
those print the provider and refuse a cloud one without ``--allow-cloud``.
"""

from __future__ import annotations

import json as _json
from datetime import date
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.table import Table

from navig_sdk import console as ch

from navig_sdk.host import command_name  # noqa: E402

# The command a user types here: `navig email` inside navig, `navig-email` on its own.
CMD = command_name("email")

email_app = typer.Typer(
    help="📧 Gmail mailroom: list/search/read, labels, rules → watch, stats, digests, "
         "spam-reply ledger. Local-first; models only on explicit opt-in.",
    no_args_is_help=True,
)
labels_app = typer.Typer(help="Gmail labels.", no_args_is_help=True)
rules_app = typer.Typer(help="Mailroom rules (mailroom/rules.yaml).", no_args_is_help=True)
edge_app = typer.Typer(
    help="The Cloudflare edge Worker on the domain's aliases (support@…): stats, events, send-as, deploy.",
    no_args_is_help=True,
)
email_app.add_typer(labels_app, name="labels")
email_app.add_typer(rules_app, name="rules")
email_app.add_typer(edge_app, name="edge")
imap_app = typer.Typer(help="Gmail with an app password (IMAP) — works without navig.", no_args_is_help=True)
email_app.add_typer(imap_app, name="imap")

from navig_email.commands.outbox import outbox_app  # noqa: E402 — a sibling group, one file each

email_app.add_typer(outbox_app, name="outbox")
from navig_email.commands.policy import policy_app  # noqa: E402

email_app.add_typer(policy_app, name="policy")
from navig_email.commands.brief import brief_app  # noqa: E402

email_app.add_typer(brief_app, name="brief")
from navig_email.commands.organize import organize_app  # noqa: E402
from navig_email.commands.attachments import attachments_app  # noqa: E402

email_app.add_typer(organize_app, name="organize")
email_app.add_typer(attachments_app, name="attachments")
from navig_email.commands.otp import otp_app  # noqa: E402

email_app.add_typer(otp_app, name="otp")
from navig_email.commands.graph import graph_app  # noqa: E402

email_app.add_typer(graph_app, name="graph")

_SPACE_HELP = "Space name or absolute path (holds mailroom/ and .navig/email/)."


@email_app.callback()
def _email_group(
    account: Annotated[
        str | None,
        typer.Option("--account", "-A", help="Which linked Gmail account (email). Default: the first one linked."),
    ] = None,
) -> None:
    """Gmail mailroom. `navig email --account other@gmail.com <command>` selects a linked account."""
    from navig_email import account as acct

    acct.use(account)


# ── helpers ───────────────────────────────────────────────────────────────


def _paths(space: str):
    from navig_email.space import paths_for

    try:
        return paths_for(space)
    except ValueError as exc:
        ch.error(str(exc))
        raise typer.Exit(2) from exc


def _connector():
    from navig_email import account

    try:
        return account.run(account.connector())
    except account.NotConnected as exc:
        ch.error(str(exc))
        raise typer.Exit(1) from exc


def _run(coro):
    from navig_email import account

    try:
        return account.run(coro)
    except account.NotConnected as exc:
        ch.error(str(exc))
        raise typer.Exit(1) from exc


def _rules(paths):
    from navig_email.rules_file import load_rules

    try:
        return load_rules(paths)
    except ValueError as exc:
        ch.error(str(exc))
        raise typer.Exit(2) from exc


def _print_json(payload: Any) -> None:
    ch.console.print_json(_json.dumps(payload, default=str))


def _folder_query(folder: str | None, query: str | None) -> str:
    parts = []
    if folder and folder != "all":
        parts.append(f"in:{folder}")
    if query:
        parts.append(query)
    return " ".join(parts) or "newer_than:7d"


def _messages_table(rows: list[dict[str, Any]], title: str) -> Table:
    from navig_email import messages as M

    t = Table(title=title)
    for col in ("Date", "De", "Objet", "Labels", "Id"):
        t.add_column(col, overflow="fold")
    for r in rows:
        labels = ",".join(x for x in r.get("labels", []) if x not in ("CATEGORY_PERSONAL",))
        t.add_row(r.get("date", "")[:16], (M.display_name(r.get("from", "")) or "?")[:32],
                  (r.get("subject") or "(sans objet)")[:70], labels[:40], r.get("id", ""))
    return t


async def _fetch_shaped(c, query: str, limit: int, *, spam: bool) -> list[dict[str, Any]]:
    from navig_email import messages as M

    entries = await c.iter_message_ids(query, limit=limit, include_spam_trash=spam)
    raw = await c.get_many([e["id"] for e in entries], format="metadata")
    return [M.shape(m) for m in raw]


def _ai_defaults(paths, model: str | None, allow_cloud: bool) -> tuple[str | None, bool]:
    """Fill --model / --allow-cloud from the space's ``mailroom.ai`` when not given.

    The pin matters: without an explicit model the mode router decides, and its fast-chat
    bypass routes `chat` to a cloud provider whenever such a key exists.
    """
    if paths is None:
        return model, allow_cloud
    return (model or paths.ai_model or None), (allow_cloud or paths.ai_allow_cloud)


def _telegram(text: str, *, card=None) -> bool:
    """Stats, digests and "replied" summaries: today's, tidied from the DM tomorrow.

    ``card`` sends the same notice as a rich card when the core has the card kit
    (and falls back to ``text`` when it does not).
    """
    from navig_email.notify_compat import notify

    with _tidy_scope("digest"):
        return notify(text, kind="mail_digest", card=card)


def _tidy_scope(kind: str):
    """``chat_tidy.routine(kind)`` — or nothing, on a core too old to have it.

    This plugin runs against published cores where ``routine()`` takes no kind, or
    does not exist; recording for the overnight tidy is never worth a failed send."""
    import contextlib

    try:
        from navig.telegram import chat_tidy
    except ImportError:
        return contextlib.nullcontext()
    try:
        return chat_tidy.routine(kind)
    except TypeError:
        return chat_tidy.routine()


# ── status / connect ──────────────────────────────────────────────────────


@email_app.command("status")
def cmd_status(
    space: Annotated[str | None, typer.Option("--space", help=_SPACE_HELP)] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Connected account, mailbox size, rules loaded, last watch."""
    from navig_email import account

    payload: dict[str, Any] = {"connected": account.is_connected(), "account": account.connected_email(),
                               "linked": account.linked_accounts()}
    if payload["connected"]:
        try:
            c = account.run(account.connector())
            payload["profile"] = account.run(account.profile(c))
        except Exception as exc:  # noqa: BLE001 — status must report, not crash
            payload["profile_error"] = str(exc)
    if space:
        from navig_email import state as S

        paths = _paths(space)
        st = S.load(paths)
        payload["space"] = str(paths.space_root)
        payload["rules"] = len(_rules(paths))
        payload["rules_file"] = str(paths.rules_yaml)
        payload["watch"] = {"seeded": st["seeded"], "history_id": st["history_id"],
                            "last_watch": st["last_watch"], "last_error": st["last_error"]}
    if as_json:
        _print_json(payload)
        return
    if not payload["connected"]:
        from navig_sdk.host import navig_available

        ch.error("Gmail: not connected. "
                 + ("Run `navig connector connect gmail` (OAuth), or " if navig_available() else "Run ")
                 + f"`{CMD} imap connect you@gmail.com` with a Gmail app password.")
        raise typer.Exit(1)
    ch.success(f"Gmail connected: {payload['account'] or '?'}"
               + (f" (linked: {', '.join(payload['linked'])})" if len(payload["linked"]) > 1 else ""))
    prof = payload.get("profile") or {}
    if prof:
        ch.kv("Messages", prof.get("messages_total"))
        ch.kv("Threads", prof.get("threads_total"))
    if space:
        ch.kv("Rules", f"{payload['rules']} ({payload['rules_file']})")
        w = payload["watch"]
        ch.kv("Watch", f"seeded={w['seeded']} last={w['last_watch'] or '—'}"
                       + (f" error={w['last_error']}" if w["last_error"] else ""))


@email_app.command("connect")
def cmd_connect() -> None:
    """Link a Gmail account: OAuth inside navig, a Gmail app password on its own."""
    from navig_sdk.host import navig_available

    if not navig_available():
        ch.info("On its own, navig-email signs in to Gmail with an app password:")
        ch.dim(f"  {CMD} imap connect you@gmail.com   (Google Account → Security → App passwords)")
        return
    from navig.commands.connector_cmd import connector_connect

    connector_connect("gmail")


# ── imap: Gmail with an app password (works with or without navig) ─────────


_APP_PASSWORD_STEPS = """\
1. Open  https://myaccount.google.com/security
2. Turn ON 2-Step Verification — Google only offers app passwords when it is on.
3. Open  https://myaccount.google.com/apppasswords
4. Name it "navig-email" and click  Create.
5. Copy the 16-character password Google shows once and paste it here.

It is a per-app password, not your Google password: revoke it any time from the same
page. Spaces are ignored; the vault keeps it encrypted and no command ever prints it."""


@imap_app.command(
    "connect",
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
)
def imap_connect(
    ctx: typer.Context,
    user: Annotated[str, typer.Argument(help="Your Gmail address, e.g. you@gmail.com.")],
    password: Annotated[str | None, typer.Option(
        "--password", help="The 16-char app password. Prompted (hidden) when omitted.")] = None,
    guide: Annotated[bool, typer.Option(
        "--guide", help="Show how to create a Gmail app password, then exit.")] = False,
) -> None:
    """Sign in to Gmail over IMAP with an app password, and keep it in the encrypted vault.

    A Gmail *app password* is a 16-character password for one app. Your normal Google
    password will not work here — Google disabled that. You need 2-Step Verification on,
    then create one at myaccount.google.com/apppasswords. Run with ``--guide`` for the
    steps, or just run it: the steps are printed before the prompt, and again if Google
    refuses the sign-in.
    """
    from navig_email import imap_account
    from navig_email.errors import ConnectorAPIError, ConnectorAuthError
    from navig_email.imap import GmailImap

    if guide:
        ch.panel(_APP_PASSWORD_STEPS, title="Gmail app password — how to get one")
        ch.dim(f"Then: {CMD} imap connect {user}")
        return
    if password is None:
        ch.panel(_APP_PASSWORD_STEPS, title="Gmail app password — how to get one")
    secret = password or typer.prompt("Gmail app password (hidden)", hide_input=True)
    if ctx.args:
        # An unquoted paste arrives as extra arguments; join it back.
        secret = " ".join([secret, *ctx.args])
    code = "".join(ch for ch in secret if ch not in " -\u00a0")
    gm = GmailImap(user, code)
    try:
        prof = _run(gm.get_profile())  # prove it works BEFORE saving anything
    except (ConnectorAuthError, ConnectorAPIError, OSError) as exc:
        ch.error("Gmail refused that app password", str(exc))
        ch.panel(_APP_PASSWORD_STEPS, title="Most likely: 2-Step Verification is off, or the password is not an app password")
        ch.dim("Revoke a leaked one at https://myaccount.google.com/apppasswords — nothing was saved.")
        raise typer.Exit(1) from exc
    finally:
        gm.close()
    imap_account.save(user, secret)
    ch.success(f"Gmail connected over IMAP: {user}", f"{prof.get('messagesTotal', 0)} messages in All Mail")
    accounts = imap_account.accounts()
    if len(accounts) > 1:
        ch.info(f"{len(accounts)} accounts stored", " · ".join(accounts))
        ch.dim(f"Pick the default with: {CMD} imap use {user}")
    ch.dim(f"Next: {CMD} status · {CMD} otp open <site> --space <space>")


@imap_app.command("status")
def imap_status(as_json: Annotated[bool, typer.Option("--json")] = False) -> None:
    """Every mailbox connected over IMAP, the default, and where each lives (never a password)."""
    from navig_email import imap_account

    accounts = imap_account.accounts()
    default = imap_account.default_account()
    payload = {
        "configured": bool(accounts),
        "default": default,
        "accounts": [{"account": a, "default": a == default, "source": imap_account.source(a)} for a in accounts],
    }
    if as_json:
        _print_json(payload)
        return
    if not accounts:
        ch.warning("No Gmail app password stored", f"Run: {CMD} imap connect you@gmail.com")
        raise typer.Exit(1)
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Mailbox", no_wrap=True)
    table.add_column("Default", no_wrap=True)
    table.add_column("Where", no_wrap=True)
    for row in payload["accounts"]:
        table.add_row(row["account"], "[green]●[/green]" if row["default"] else "[dim]—[/dim]", row["source"])
    ch.console.print(table)
    ch.dim(f"{len(accounts)} account(s) · switch with: {CMD} --account <email> <command>")


@imap_app.command("use")
def imap_use(
    user: Annotated[str, typer.Argument(help="The mailbox commands should use by default.")],
) -> None:
    """Make one connected mailbox the default (no --account needed)."""
    from navig_email import imap_account

    if imap_account.set_default(user):
        ch.success(f"Default mailbox: {user}")
    else:
        ch.error(f"{user} is not connected over IMAP", f"Add it with: {CMD} imap connect {user}")
        raise typer.Exit(1)


@imap_app.command("disconnect")
def imap_disconnect(
    user: Annotated[str | None, typer.Argument(help="Which mailbox to forget (default: the default one).")] = None,
) -> None:
    """Forget one stored app password (the mailbox itself is untouched)."""
    from navig_email import imap_account

    removed = imap_account.remove(user)
    if removed:
        ch.success(f"Removed {removed} stored app password(s).", f"still connected: {', '.join(imap_account.accounts()) or 'none'}")
    else:
        ch.info("Nothing matched.", "List them with `" + CMD + " imap status`")


# ── read ──────────────────────────────────────────────────────────────────


@email_app.command("list")
def cmd_list(
    folder: Annotated[str, typer.Option("--folder", "-f", help="inbox | spam | sent | trash | all")] = "inbox",
    query: Annotated[str | None, typer.Option("--query", "-q", help="Extra Gmail search terms.")] = None,
    limit: Annotated[int, typer.Option("--limit", "-n")] = 20,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """List messages of a folder (newest first)."""
    c = _connector()
    q = _folder_query(folder, query)
    rows = _run(_fetch_shaped(c, q, limit, spam=folder in ("spam", "trash", "all")))
    if as_json:
        _print_json(rows)
        return
    if not rows:
        ch.info(f"No messages for `{q}`.")
        return
    ch.console.print(_messages_table(rows, f"{len(rows)} message(s) — {q}"))


@email_app.command("search")
def cmd_search(
    query: Annotated[str, typer.Argument(help="Gmail search syntax, e.g. 'from:caf.fr newer_than:30d'.")],
    limit: Annotated[int, typer.Option("--limit", "-n")] = 20,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Search with Gmail's own syntax (spam and trash included)."""
    c = _connector()
    rows = _run(_fetch_shaped(c, query, limit, spam=True))
    if as_json:
        _print_json(rows)
        return
    if not rows:
        ch.info(f"No messages for `{query}`.")
        return
    ch.console.print(_messages_table(rows, f"{len(rows)} message(s) — {query}"))


@email_app.command("read")
def cmd_read(
    message_id: Annotated[str, typer.Argument(help="Message id (from list/search).")],
    thread: Annotated[bool, typer.Option("--thread", help="Whole thread.")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Read one message (or its whole thread), body included."""
    from navig_email import messages as M

    c = _connector()

    async def _go():
        if thread:
            first = await c.get_message(message_id, format="minimal")
            t = await c.get_thread(first.get("threadId", ""), format="full")
            return [M.shape(m, body=c._extract_body(m.get("payload") or {})) for m in t.get("messages") or []]
        m = await c.get_message(message_id, format="full")
        return [M.shape(m, body=c._extract_body(m.get("payload") or {}))]

    rows = _run(_go())
    if as_json:
        _print_json(rows)
        return
    for r in rows:
        ch.console.rule(f"{r['date'][:16]} · {r['from']}")
        ch.kv("Objet", r["subject"])
        ch.kv("À", r["to"])
        ch.kv("Labels", ", ".join(r["labels"]))
        ch.console.print()
        ch.console.print((r["body"] or r["snippet"] or "").strip()[:6000])
        ch.console.print()


# ── labels / tag ──────────────────────────────────────────────────────────


@labels_app.command("list")
def labels_list(as_json: Annotated[bool, typer.Option("--json")] = False) -> None:
    """Every label with its counts."""
    c = _connector()
    labels = _run(c.list_labels())
    rows = sorted(labels, key=lambda x: (x.get("type", ""), str(x.get("name", "")).lower()))
    if as_json:
        _print_json(rows)
        return
    t = Table(title=f"{len(rows)} label(s)")
    for col in ("Name", "Id", "Type"):
        t.add_column(col)
    for lbl in rows:
        t.add_row(str(lbl.get("name", "")), str(lbl.get("id", "")), str(lbl.get("type", "")))
    ch.console.print(t)


@labels_app.command("ensure")
def labels_ensure(name: Annotated[str, typer.Argument(help="Label name, nested with '/'.")]) -> None:
    """Create a label (and its parents) if missing; print its id."""
    c = _connector()
    lid = _run(c.ensure_label(name))
    ch.success(f"{name} → {lid}")


@email_app.command("tag")
def cmd_tag(
    message_id: Annotated[str | None, typer.Argument(help="Message id, or use --query.")] = None,
    query: Annotated[str | None, typer.Option("--query", "-q", help="Tag every message matching this search.")] = None,
    add: Annotated[list[str] | None, typer.Option("--add", "-a", help="Label to add (repeatable).")] = None,
    remove: Annotated[list[str] | None, typer.Option("--remove", "-r", help="Label to remove (repeatable).")] = None,
    limit: Annotated[int, typer.Option("--limit", "-n")] = 100,
    yes: Annotated[bool, typer.Option("--yes", help="Required with --query.")] = False,
) -> None:
    """Add/remove labels on one message or on a search result."""
    if not (message_id or query) or (message_id and query):
        ch.error("give a message id OR --query")
        raise typer.Exit(2)
    if not (add or remove):
        ch.error("nothing to do: --add or --remove")
        raise typer.Exit(2)
    if query and not yes:
        ch.error("--query changes many messages: add --yes")
        raise typer.Exit(2)
    c = _connector()

    async def _go():
        add_ids = [await c.ensure_label(n) for n in (add or [])]
        rem_ids = [await c.ensure_label(n) for n in (remove or [])]
        ids = [message_id] if message_id else [e["id"] for e in await c.iter_message_ids(query, limit=limit, include_spam_trash=True)]
        ok = 0
        for mid in ids:
            res = await c.modify_message(mid, add=add_ids or None, remove=rem_ids or None)
            ok += 1 if res.success else 0
        return ok, len(ids)

    ok, total = _run(_go())
    if ok != total:
        ch.error(f"tagged {ok}/{total}")
        raise typer.Exit(1)
    ch.success(f"tagged {ok} message(s)")


# ── rules ─────────────────────────────────────────────────────────────────


@rules_app.command("list")
def rules_list(
    space: Annotated[str, typer.Option("--space", help=_SPACE_HELP)],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """The rules the watch applies (space file + enabled daemon rules)."""
    from navig_email import rules as R

    paths = _paths(space)
    rules = _rules(paths)
    if as_json:
        _print_json(rules)
        return
    t = Table(title=f"{len(rules)} rule(s) — {paths.rules_yaml}")
    for col in ("Id", "Conditions", "Actions", "Source"):
        t.add_column(col, overflow="fold")
    for r in rules:
        n = R.normalize(r)
        conds = "; ".join(f"{k}={n[k]}" for k in R.CONDITION_KEYS if n.get(k) not in (None, "", []))
        t.add_row(str(n.get("id")), conds, ", ".join(str(a) for a in R.actions_for(n)) or "—", n.get("source", "space"))
    ch.console.print(t)


@rules_app.command("check")
def rules_check(
    space: Annotated[str, typer.Option("--space", help=_SPACE_HELP)],
    message_id: Annotated[str | None, typer.Argument(help="Optional: which rules match this message.")] = None,
) -> None:
    """Validate the rules file; with a message id, show which rules would fire."""
    from navig_email import messages as M, rules as R
    from navig_email.rules_file import check_rules

    paths = _paths(space)
    problems = check_rules(paths)
    for p in problems:
        ch.warning(p)
    if not message_id:
        if problems:
            ch.error(f"{len(problems)} problem(s) in {paths.rules_yaml}")
            raise typer.Exit(1)
        ch.success(f"{paths.rules_yaml}: OK")
        return
    c = _connector()
    m = _run(c.get_message(message_id, format="full"))
    msg = M.shape(m, body=c._extract_body(m.get("payload") or {}))
    hits = R.all_matches(msg, _rules(paths))
    if not hits:
        ch.info("no rule matches this message")
        return
    for r in hits:
        ch.success(f"{r.get('id')} → {', '.join(str(a) for a in R.actions_for(r))}")


@rules_app.command("apply")
def rules_apply(
    space: Annotated[str, typer.Option("--space", help=_SPACE_HELP)],
    query: Annotated[str, typer.Option("--query", "-q", help="Messages to run the rules over.")] = "newer_than:7d",
    limit: Annotated[int, typer.Option("--limit", "-n")] = 200,
    yes: Annotated[bool, typer.Option("--yes")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Run the rules over existing mail (backfill labels). Notifications are NOT sent here."""
    from navig_email import actions as A, messages as M, rules as R

    paths = _paths(space)
    rules = _rules(paths)
    if not (yes or dry_run):
        ch.error("this changes labels: add --yes (or --dry-run)")
        raise typer.Exit(2)
    c = _connector()

    async def _go():
        fmt = "full" if R.needs_body(rules) else "metadata"
        entries = await c.iter_message_ids(query, limit=limit, include_spam_trash=True)
        raw = await c.get_many([e["id"] for e in entries], format=fmt)
        out = A.Outcome()
        labels = A.LabelCache(c)
        matched = 0
        for m in raw:
            msg = M.shape(m, body=c._extract_body(m.get("payload") or {}) if fmt == "full" else "")
            hits = R.all_matches(msg, rules)
            matched += bool(hits)
            for rule in hits:
                acts = [a for a in R.actions_for(rule) if a.kind != "notify"]
                await A.apply(c, msg, rule, acts, labels=labels, dry_run=dry_run, out=out)
        return len(raw), matched, out

    scanned, matched, out = _run(_go())
    payload = {"dry_run": dry_run, "scanned": scanned, "matched": matched, "labelled": out.labelled,
               "starred": out.starred, "archived": out.archived, "marked_read": out.marked_read,
               "ran": out.ran, "errors": out.errors, "planned": out.planned if dry_run else []}
    if as_json:
        _print_json(payload)
    else:
        verb = "Would change" if dry_run else "Changed"
        ch.success(f"{scanned} scanned · {matched} matched · {verb} {out.changes}")
        for p in (out.planned if dry_run else [])[:50]:
            ch.dim(p)
        for e in out.errors[:20]:
            ch.warning(e)
    if out.errors:
        raise typer.Exit(1)


# ── watch ─────────────────────────────────────────────────────────────────


@email_app.command("watch")
def cmd_watch(
    space: Annotated[str, typer.Option("--space", help=_SPACE_HELP)],
    all_accounts: Annotated[bool, typer.Option(
        "--all", help="Pass over every connected mailbox (cross-mailbox duplicates skipped).")] = False,
    yes: Annotated[bool, typer.Option("--yes", help="Apply actions and send notifications.")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Report what would happen; touch nothing.")] = False,
    every: Annotated[int, typer.Option(
        "--every", help="Keep running: minutes between passes (0 = one pass). Survives a cron-free box.")] = 0,
    status: Annotated[bool, typer.Option(
        "--status", help="Report whether the watcher is alive (fresh / stale / never); exit 1 when it is not.")] = False,
    supervise: Annotated[bool, typer.Option(
        "--supervise", help="Start the watcher only if --status is not fresh. Meant for a periodic task.")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """One incremental pass over new mail: rules → labels / Telegram / run. For cron (every 5 min).

    Also the surface that answers the question nothing used to answer: is this running at all?
    `--status` reads the heartbeat every pass writes, and `--supervise` revives a dead watcher.
    """
    from navig_email import watch as W

    if status:
        _watch_status(space, every=every or 5, as_json=as_json)
        return
    if supervise:
        _watch_supervise(space, all_accounts=all_accounts, yes=yes, dry_run=dry_run, every=every or 5)
        return
    if every:
        _watch_forever(space, all_accounts=all_accounts, yes=yes, dry_run=dry_run, every=every)
        return

    paths = _paths(space)
    rules = _rules(paths)
    if not (yes or dry_run):
        ch.error("watch changes labels and sends notifications: add --yes (or --dry-run)")
        raise typer.Exit(2)
    if all_accounts:
        _watch_all(W, paths, rules, dry_run=dry_run, as_json=as_json)
        return
    res = _run(W.run(paths, rules, dry_run=dry_run))
    o = res.outcome
    payload = {"account": res.account, "seeded": res.seeded, "source": res.source,
               "candidates": res.candidates, "new": res.new,
               "matched": res.matched, "duplicates": res.duplicates, "priority": res.priority,
               "otp": res.otp, "cards": res.cards, "labelled": o.labelled, "starred": o.starred,
               "archived": o.archived,
               "marked_read": o.marked_read, "ran": o.ran, "notifications": len(o.notifications),
               "notified": res.notified, "cursor_advanced": res.cursor_advanced, "dry_run": dry_run,
               "tasks": res.tasks, "errors": o.errors, "planned": o.planned if dry_run else []}
    if as_json:
        _print_json(payload)
    elif res.seeded:
        ch.success(f"Seeded: {res.candidates} recent message(s) marked as seen, cursor set. "
                   "Next pass notifies on new mail only.")
    else:
        ch.success(f"{res.source}: {res.candidates} candidate(s), {res.new} new, {res.matched} matched · "
                   f"labels {o.labelled} · notifications {len(o.notifications)}"
                   f" · cards {res.cards}"
                   + (f" ({'sent' if res.notified else 'FAILED'})" if res.notified is not None else ""))
        for p in (o.planned if dry_run else [])[:50]:
            ch.dim(p)
        for e in o.errors[:20]:
            ch.warning(e)
    if o.errors or res.notified is False:
        raise typer.Exit(1)


def _watch_all(W: Any, paths: Any, rules: list[dict[str, Any]], *, dry_run: bool, as_json: bool) -> None:
    """``watch --all``: one line per mailbox, and the duplicates/priority counts that matter."""
    results = _run(W.run_all(paths, rules, dry_run=dry_run))
    payload = {
        "dry_run": dry_run,
        "accounts": [
            {
                "account": r.account, "seeded": r.seeded, "source": r.source,
                "candidates": r.candidates, "new": r.new, "matched": r.matched,
                "duplicates": r.duplicates, "priority": r.priority, "otp": r.otp,
                "cards": r.cards, "notified": r.notified, "errors": r.outcome.errors,
            }
            for r in results
        ],
    }
    if as_json:
        _print_json(payload)
        return
    table = Table(box=None, show_header=True, padding=(0, 2))
    for column in ("Mailbox", "New", "Matched", "Dupes", "Priority", "Codes", "Cards", "Sent"):
        table.add_column(column, no_wrap=True)
    for row in payload["accounts"]:
        codes = sum(row["otp"].values()) if row["otp"] else 0
        table.add_row(
            row["account"] or "—", str(row["new"]), str(row["matched"]), str(row["duplicates"]),
            str(row["priority"]), str(codes), str(row.get("cards", 0)),
            "yes" if row["notified"] else ("—" if row["notified"] is None else "FAILED"),
        )
    if payload["accounts"]:
        ch.console.print(table)
    errors = [e for row in payload["accounts"] for e in row["errors"]]
    for error in errors[:10]:
        ch.warning(error)
    if errors:
        raise typer.Exit(1)


def _watch_status(space: str, *, every: int, as_json: bool) -> None:
    """Fresh / stale / never, from the heartbeat the loop writes, and exit 1 unless fresh."""
    from navig_email import heartbeat

    paths = _paths(space)
    verdict = heartbeat.verdict(heartbeat.read(paths), interval_min=every)
    payload = {"space": str(paths.space_root), **verdict, "interval_min": every,
               "heartbeat": str(heartbeat.path(paths))}
    if as_json:
        _print_json(payload)
    else:
        colour = {"fresh": "green", "stale": "red", "never": "yellow"}.get(verdict["state"], "dim")
        table = Table(box=None, show_header=True, padding=(0, 2))
        table.add_column("State", no_wrap=True)
        table.add_column("Passes", no_wrap=True)
        table.add_column("Last error", max_width=44, overflow="ellipsis")
        table.add_row(f"[{colour}]{verdict['state']}[/{colour}]", str(verdict["passes"]),
                      verdict["error"] or "[dim]—[/dim]")
        ch.console.print(table)
        ch.dim(verdict["detail"])
        if verdict["state"] != "fresh":
            ch.warning(f"Start it: {CMD} watch --space {space} --all --yes --every {every} "
                       "(or run --supervise from a task)")
    if verdict["state"] != "fresh":
        raise typer.Exit(1)


def _watch_supervise(space: str, *, all_accounts: bool, yes: bool, dry_run: bool, every: int) -> None:
    """Start a detached watcher only when the heartbeat says the old one is gone.

    Idempotent by construction: the decision comes from the heartbeat, not from counting
    processes, so a periodic task never starts a second loop.
    """
    import subprocess
    import sys

    from navig_email import heartbeat

    paths = _paths(space)
    beat = heartbeat.read(paths)
    verdict = heartbeat.verdict(beat, interval_min=every)
    if verdict["state"] == "fresh":
        ch.info(f"Watcher is running (pid {verdict['pid']}), last pass "
                f"{int((verdict['age_seconds'] or 0) // 60)} min ago — nothing to do")
        return

    args = [sys.executable, "-m", "navig", "email", "watch", "--space", space,
            "--every", str(every), "--yes"]
    if all_accounts:
        args.insert(6, "--all")
    if dry_run:
        args.append("--dry-run")
    kwargs: dict[str, object] = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
                                 "stderr": subprocess.DEVNULL, "close_fds": True}
    if sys.platform == "win32":
        kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
    child = subprocess.Popen(args, **kwargs)  # noqa: S603 - our own interpreter, fixed argv
    ch.success(f"Watcher revived as pid {child.pid} (was: {verdict['detail']})")

def _watch_forever(space: str, *, all_accounts: bool, yes: bool, dry_run: bool, every: int) -> None:
    """`watch --every N`: pass, sleep, repeat — a mailroom that needs no cron and no daemon.

    One long-lived process, because the pipeline is the thing that must *not* depend on the
    NAVIG daemon being installed (this workstation is a client of the outpost brain, so there
    is no local service to hook). A failed pass is reported and the loop survives it: one
    refusing mailbox must not stop the other four.
    """
    import time

    if not (yes or dry_run):
        ch.error("watch changes labels and sends notifications: add --yes (or --dry-run)")
        raise typer.Exit(2)
    from navig_email import heartbeat

    interval = max(60, int(every) * 60)
    paths = _paths(space)
    started_at = heartbeat.write(paths, passes=0).read_text(encoding="utf-8")
    passes = 0
    ch.info(f"Mailroom watch every {every} min", "Ctrl-C to stop · one line per pass")
    while True:
        started = time.monotonic()
        error = ""
        try:
            cmd_watch(space=space, all_accounts=all_accounts, yes=yes, dry_run=dry_run,
                      every=0, as_json=False)
        except typer.Exit as exc:  # a red pass is one line, not the end of the loop
            if exc.exit_code not in (0, None):
                error = f"pass finished with exit {exc.exit_code}"
                ch.warning(f"{error} — continuing")
        except Exception as exc:  # noqa: BLE001 - the loop must outlive a bad pass
            error = f"pass failed: {exc}"
            ch.warning(error)
        passes += 1
        # The heartbeat is the only evidence a dead watcher leaves behind: it is written after
        # every pass (and after every failure) with the pid, so `--status` can tell "down" from
        # "stuck" and a supervisor can revive it.
        heartbeat.write(paths, passes=passes, started_at=started_at, error=error)
        time.sleep(max(0.0, interval - (time.monotonic() - started)))


@email_app.command("identities")
def cmd_identities(
    space: Annotated[str, typer.Option("--space", help=_SPACE_HELP)],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Which address belongs to which identity (mailroom.identities in the space config)."""
    from navig_email import identity, imap_account

    paths = _paths(space)
    table = identity.mapping(paths)
    rows = [
        {"identity": name, "label": identity.label_for(paths, name), "addresses": addresses}
        for name, addresses in table.items()
    ]
    if as_json:
        _print_json({"identities": rows, "accounts": imap_account.accounts()})
        return
    if not rows:
        ch.warning("No identities configured", "Add mailroom.identities to the space config.")
        return
    view = Table(box=None, show_header=True, padding=(0, 2))
    view.add_column("Identity", no_wrap=True)
    view.add_column("Label", no_wrap=True)
    view.add_column("Addresses")
    for row in rows:
        view.add_row(row["identity"], row["label"], ", ".join(row["addresses"]))
    ch.console.print(view)
    ch.dim("Connected: " + (", ".join(imap_account.accounts()) or "none"))


@email_app.command("sync", hidden=True)
def cmd_sync(
    space: Annotated[str, typer.Option("--space", help=_SPACE_HELP)],
    yes: Annotated[bool, typer.Option("--yes")] = False,
) -> None:
    """Alias of `watch`."""
    cmd_watch(space=space, yes=yes, dry_run=not yes, as_json=False)


# ── stats / digest ────────────────────────────────────────────────────────


def _period(period: str, since: str | None, until: str | None):
    from navig_email import stats as ST

    try:
        s = date.fromisoformat(since) if since else None
        u = date.fromisoformat(until) if until else None
        return ST.period_bounds(period, since=s, until=u)
    except ValueError as exc:
        ch.error(str(exc))
        raise typer.Exit(2) from exc


@email_app.command("stats")
def cmd_stats(
    space: Annotated[str, typer.Option("--space", help=_SPACE_HELP)],
    period: Annotated[str, typer.Option("--period", "-p", help="day | week | month")] = "week",
    since: Annotated[str | None, typer.Option("--since", help="YYYY-MM-DD (overrides --period)")] = None,
    until: Annotated[str | None, typer.Option("--until", help="YYYY-MM-DD")] = None,
    send: Annotated[bool, typer.Option("--send", help="Telegram summary.")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Counts for the period (received/sent/spam/unread, per label & rule, top senders, per day)."""
    from navig_email import account, stats as ST

    paths = _paths(space)
    per = _period(period, since, until)
    c = _connector()
    st = _run(ST.compute(c, per, rule_list=_rules(paths)))
    paths.reports_dir.mkdir(parents=True, exist_ok=True)
    report = paths.reports_dir / f"stats-{per.name}-{per.since.isoformat()}.md"
    md = ST.render_markdown(st, account=account.connected_email())
    tg = ST.telegram_text(st)
    # The edge Worker's own counters (the aliases routed through it), when configured.
    try:
        from navig_email import edge as E

        edge_st = E.stats(
            paths, days=max(1, (per.until - per.since).days), since=per.since, until=per.until
        )
        st["edge"] = edge_st
        md += "\n" + E.stats_markdown(edge_st, url=E.edge_url(paths))
        tg += "\n" + E.stats_telegram(edge_st)
    except Exception as exc:  # noqa: BLE001 — the edge is optional; the report must still land
        st["edge_error"] = str(exc)[:200]
    report.write_text(md, encoding="utf-8")
    st["report"] = str(report)
    sent = _telegram(tg) if send else None
    st["telegram"] = sent
    if as_json:
        _print_json(st)
    else:
        cnt = st["counts"]
        ch.success(f"{per.label}: reçus {cnt['received']} · réception {cnt['inbox']} (non lus {cnt['unread']}) · "
                   f"envoyés {cnt['sent']} · spam {cnt['spam']}")
        for k, v in {**st["rules"], **st["labels"]}.items():
            ch.kv(k, v)
        for addr, n in st["top_senders"][:5]:
            ch.dim(f"  {addr}: {n}")
        ch.dim(f"Rapport → {report}")
        if sent is not None:
            ch.dim("Telegram: sent." if sent else "Telegram: FAILED")
    if sent is False:
        raise typer.Exit(1)


@email_app.command("digest")
def cmd_digest(
    space: Annotated[str, typer.Option("--space", help=_SPACE_HELP)],
    period: Annotated[str, typer.Option("--period", "-p", help="day | week | month")] = "week",
    llm: Annotated[bool, typer.Option("--llm", help="Add a prose brief (opt-in model call).")] = False,
    model: Annotated[str | None, typer.Option("--model", help="provider:model, e.g. ollama:llama3")] = None,
    allow_cloud: Annotated[bool, typer.Option("--allow-cloud", help="Permit a non-local provider.")] = False,
    focus: Annotated[str, typer.Option("--focus", help="What the prose should prioritise.")] = "",
    send: Annotated[bool, typer.Option("--send")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Template digest for the period; `--llm` adds prose through the guarded model door."""
    from navig_email import account, digest as D, llm_guard, stats as ST

    paths = _paths(space)
    per = _period(period, None, None)
    c = _connector()
    st = _run(ST.compute(c, per, rule_list=_rules(paths)))
    prose, provider = "", ""
    if llm:
        model, allow_cloud = _ai_defaults(paths, model, allow_cloud)
        try:
            prose, provider = _run(D.prose_summary(c, per, model=model, allow_cloud=allow_cloud, focus=focus))
        except llm_guard.CloudRefused as exc:
            ch.error(str(exc))
            raise typer.Exit(1) from exc
        ch.info(f"Modèle : {provider or '—'}")
    paths.reports_dir.mkdir(parents=True, exist_ok=True)
    report = paths.reports_dir / f"digest-{per.name}-{per.since.isoformat()}.md"
    report.write_text(D.render_markdown(st, account=account.connected_email(), prose=prose, provider=provider),
                      encoding="utf-8")
    sent = (
        _telegram(D.telegram_text(st, prose=prose), card=D.card(st, prose=prose))
        if send
        else None
    )
    if as_json:
        _print_json({"period": st["period"], "counts": st["counts"], "rules": st["rules"], "labels": st["labels"],
                     "prose": prose, "provider": provider, "report": str(report), "telegram": sent})
    else:
        ch.console.print(report.read_text(encoding="utf-8"))
        ch.dim(f"Rapport → {report}")
        if sent is not None:
            ch.dim("Telegram: sent." if sent else "Telegram: FAILED")
    if sent is False:
        raise typer.Exit(1)


# ── send ──────────────────────────────────────────────────────────────────


@email_app.command("send")
def cmd_send(
    to: Annotated[str, typer.Option("--to", "-t", help="Recipient(s), comma-separated.")],
    subject: Annotated[str, typer.Option("--subject", "-s")],
    body: Annotated[str | None, typer.Option("--body", "-b", help="Body (else stdin).")] = None,
    reply_to: Annotated[str | None, typer.Option("--reply-to", help="Message id to reply to (threads it).")] = None,
    draft: Annotated[bool, typer.Option("--draft", help="Save as a Gmail draft instead of sending.")] = False,
    via: Annotated[str, typer.Option("--via", help="gmail (connector) | cloudflare (edge Worker, send AS support@<domain>)")] = "gmail",
    from_addr: Annotated[str | None, typer.Option("--from", help="Sender: an alias of the account (needs --space), or the cloudflare @domain sender (default support@).")] = None,
    in_reply_to: Annotated[str | None, typer.Option("--in-reply-to", help="cloudflare only: Message-ID to thread on.")] = None,
    space: Annotated[str | None, typer.Option("--space", help=_SPACE_HELP)] = None,
    schedule: Annotated[str | None, typer.Option("--schedule", help="Queue instead of sending now: 15m, 1h, or a time (local). Cancellable in `outbox`.")] = None,
    attach: Annotated[list[str] | None, typer.Option("--attach", help="File to attach — repeatable. 20 MB in total.")] = None,
    yes: Annotated[bool, typer.Option("--yes", help="Required to actually send.")] = False,
) -> None:
    """Send (or draft) a message — through Gmail, or AS the domain via the Cloudflare edge.

    Every real send goes through the outbox: one recorded job, its own Message-ID, and a
    "did it go out?" answer that is checked against Sent rather than guessed.
    """
    from navig_email import account

    text = body
    if text is None:
        import sys

        text = sys.stdin.read()
    if not text.strip():
        ch.error("empty body")
        raise typer.Exit(2)
    if via not in ("gmail", "cloudflare"):
        ch.error("--via must be gmail or cloudflare")
        raise typer.Exit(2)
    paths = _paths(space) if space else None
    files = [str(p) for p in (attach or [])]
    for name in files:
        if not Path(name).expanduser().is_file():
            ch.error(f"no such file: {name}")
            raise typer.Exit(2)
    if files and via == "cloudflare":
        ch.error("the cloudflare edge sends text only: drop --attach or use --via gmail")
        raise typer.Exit(2)
    if via == "cloudflare":
        from navig_email import edge as E

        if draft:
            ch.error("--draft is a Gmail feature; the edge sends immediately")
            raise typer.Exit(2)
        if not yes:
            ch.error("this sends mail AS the domain: add --yes")
            raise typer.Exit(2)
        try:
            domain = str(E.edge_config(paths).get("domain") or "")
        except Exception:  # noqa: BLE001 — the send itself reports a missing edge
            domain = ""
        sender = from_addr or (f"support@{domain}" if domain else "")
        _send_via_outbox(
            provider="edge", account=sender or "edge", from_addr=sender, to=to, subject=subject, body=text,
            in_reply_to=in_reply_to or "", paths=paths, schedule=schedule, attachments=files,
        )
        return
    if not account.is_connected():
        # Legacy path: app-password SMTP configured with `navig email setup`. It can only
        # send right now, so a draft or a schedule must be refused, never sent at once.
        if draft:
            ch.error("--draft needs Gmail connected (`navig connector connect gmail`); SMTP sends immediately")
            raise typer.Exit(2)
        if schedule:
            ch.error("--schedule needs Gmail connected (`navig connector connect gmail`); SMTP sends immediately")
            raise typer.Exit(2)
        if files:
            ch.error("--attach needs Gmail connected (`navig connector connect gmail`); SMTP sends text only")
            raise typer.Exit(2)
        if not yes:
            ch.error("this sends mail: add --yes")
            raise typer.Exit(2)
        return _legacy_send(to, subject, text)
    if not (draft or yes):
        ch.error("this sends mail: add --yes (or --draft to save a draft)")
        raise typer.Exit(2)
    if draft and files:
        ch.error("a Gmail draft cannot carry files yet: drop --attach, or send with --yes")
        raise typer.Exit(2)
    c = _connector()

    async def _original():
        """Thread id + Message-ID + References of the message being answered."""
        if not reply_to:
            return "", "", ""
        orig = await c.get_message(reply_to, format="metadata", headers=["Message-ID", "References"])
        hdr = {h.get("name", "").lower(): h.get("value", "") for h in (orig.get("payload") or {}).get("headers") or []}
        mid = hdr.get("message-id", "")
        return str(orig.get("threadId") or ""), mid, " ".join(x for x in (hdr.get("references", ""), mid) if x)

    thread_id, orig_mid, refs = _run(_original())
    if draft:
        res = _run(c.create_draft(to=to, subject=subject, body=text, thread_id=thread_id or None,
                                  in_reply_to=orig_mid or None, references=refs or None))
        ch.success(f"Draft saved: {res.get('id', '?')}")
        return
    my_email = account.connected_email() or _run(account.profile(c))["email"]
    _send_via_outbox(
        provider="gmail", account=my_email, from_addr=from_addr or my_email, to=to, subject=subject, body=text,
        thread_id=thread_id, reply_to_msg=reply_to or "", in_reply_to=orig_mid, references=refs, paths=paths,
        schedule=schedule, attachments=files,
    )


def _send_via_outbox(*, provider: str, account: str, from_addr: str, to: str, subject: str, body: str,
                     paths=None, schedule: str | None = None, thread_id: str = "", reply_to_msg: str = "",
                     in_reply_to: str = "", references: str = "",
                     attachments: list[str] | None = None) -> None:
    """A person's ``send --yes``: record it, approve it (they just did), then send now or later."""
    from navig_email import account as acct, mail_notify, outbox as ob
    from navig_email.commands.outbox import _report_outcome

    try:
        job = ob.create(
            account=account, to=to, subject=subject, body=body, from_addr=from_addr, provider=provider,
            thread_id=thread_id, reply_to_msg=reply_to_msg, in_reply_to=in_reply_to, references=references,
            attachments=attachments or None, paths=paths, origin="user", actor="user:cli",
        )
        when = ob.parse_when(schedule) if schedule else ob.now_utc()
        job = ob.approve(job["job_id"], content_hash_seen=job["content_hash"], send_at=when, actor="user:cli")
    except ob.OutboxError as exc:
        ch.error(str(exc))
        raise typer.Exit(1) from exc
    if schedule:
        ch.success(f"Queued {job['job_id'][:8]} — sends at {job['not_before'][:16].replace('T', ' ')} UTC "
                   "while this computer is online. Not sent yet.")
        ch.dim(f"Cancel: `{CMD} outbox cancel {job['job_id'][:8]}`")
        return

    async def _go():
        await ob.tick(only=job["job_id"])
        await mail_notify.drain()

    acct.run(_go())
    _report_outcome(ob.require(job["job_id"]))


def _legacy_send(to: str, subject: str, body: str) -> None:
    """App-password SMTP send (pre-OAuth path), kept for installs without the connector."""
    import os

    from navig.agent.proactive import GmailProvider, IMAPEmailProvider
    from navig.config import get_config_manager
    from navig.core.coerce import coerce_bool
    from navig_email import account

    cfg = (get_config_manager().get_global_config() or {}).get("proactive", {}).get("email", {})
    if not coerce_bool(cfg.get("enabled"), default=False):
        ch.error("Gmail is not connected and no SMTP account is configured.")
        ch.info(f"Connect with `navig connector connect gmail` (recommended) or `{CMD} setup`.")
        raise typer.Exit(1)
    provider_type = cfg.get("provider", "mock")
    email_addr = cfg.get("address")
    password = cfg.get("password") or os.environ.get("EMAIL_PASSWORD")
    if not email_addr or not password:
        ch.error("No email address / app-password available for sending.")
        raise typer.Exit(1)
    if provider_type == "gmail":
        provider = GmailProvider(email_address=email_addr, app_password=password)
    elif provider_type == "imap":
        provider = IMAPEmailProvider(
            email_address=email_addr, password=password, imap_host=cfg.get("imap_host"),
            smtp_host=cfg.get("smtp_host"), imap_port=int(cfg.get("imap_port", 993)),
            smtp_port=int(cfg.get("smtp_port", 465)),
            # Passed only when set, so an older core without the option keeps working.
            **({"smtp_security": cfg["smtp_security"]} if cfg.get("smtp_security") else {}),
        )
    else:
        ch.error(f"Sending not supported for provider: {provider_type}")
        raise typer.Exit(1)
    recipients = [x.strip() for x in to.split(",") if x.strip()]
    try:
        sent = account.run(provider.send_email(recipients, subject, body))
    except Exception as exc:  # noqa: BLE001
        ch.error(f"Send failed: {exc}")
        raise typer.Exit(1) from None
    if not sent:
        ch.error("Send did not complete")
        raise typer.Exit(1)
    ch.success(f"Email sent to {', '.join(recipients)}")


@email_app.command("setup", hidden=True)
def setup_email(
    provider: Annotated[str, typer.Argument(help="Provider: gmail, outlook, imap")] = "gmail",
) -> None:
    """Legacy: configure an app-password SMTP account. Prefer `navig email connect`."""
    from navig.config import get_config_manager
    from navig.core.yaml_io import atomic_write_yaml, load_yaml_for_update

    cm = get_config_manager()
    global_config_file = cm.global_config_dir / "config.yaml"
    config = load_yaml_for_update(global_config_file)
    config.setdefault("proactive", {}).setdefault("email", {})
    email_cfg = config["proactive"]["email"]
    ch.info(f"{provider.title()} Email Setup")
    email_cfg["address"] = typer.prompt("Email address")
    email_cfg["enabled"] = True
    email_cfg["provider"] = provider
    email_cfg["password"] = "${EMAIL_PASSWORD}"
    if provider == "imap":
        email_cfg["imap_host"] = typer.prompt("IMAP host (e.g., imap.gmail.com)")
        email_cfg["smtp_host"] = typer.prompt("SMTP host (e.g., smtp.gmail.com)")
    atomic_write_yaml(config, global_config_file)
    ch.success("✓ Email configured!")
    ch.warning("Set your password: export EMAIL_PASSWORD='your-password'")


# ── edge (Cloudflare Worker on the domain aliases) ────────────────────────


def _edge_paths(space: str | None):
    return _paths(space) if space else None


def _edge_fail(exc: Exception) -> None:
    ch.error(str(exc))
    raise typer.Exit(1) from exc


@edge_app.command("status")
def edge_status(
    space: Annotated[str | None, typer.Option("--space", help=_SPACE_HELP)] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Is the Worker up, and does it have Email Sending?"""
    from navig_email import edge as E

    paths = _edge_paths(space)
    try:
        url = E.edge_url(paths)
        h = E.health(paths)
    except Exception as exc:  # noqa: BLE001
        _edge_fail(exc)
        return
    payload = {"url": url, **h}
    if paths is not None:
        from navig_email import edge as EE

        payload["accounts_yaml_notify"] = EE.notify_aliases(paths)
    if as_json:
        _print_json(payload)
        return
    ch.success(f"{h.get('worker', 'edge')} up at {url} · sending={'yes' if h.get('sending') else 'no'}")
    if h.get("notify_aliases"):
        ch.kv("notify (live)", ", ".join(h["notify_aliases"]))
    wanted = payload.get("accounts_yaml_notify") or []
    if wanted and sorted(wanted) != sorted(h.get("notify_aliases") or []):
        ch.warning(f"accounts.yaml disagrees with the deployed list — run `{CMD} edge deploy --space …`")
    ch.kv("read-only token", "yes" if h.get("read_token") else "no (reads use the full token)")


@edge_app.command("stats")
def edge_stats(
    space: Annotated[str | None, typer.Option("--space", help=_SPACE_HELP)] = None,
    days: Annotated[int, typer.Option("--days", "-d")] = 7,
    send: Annotated[bool, typer.Option("--send", help="Telegram summary.")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Counts by alias / tag / day / sender domain for mail that entered at the edge."""
    from navig_email import edge as E

    paths = _edge_paths(space)
    try:
        st = E.stats(paths, days=days)
    except Exception as exc:  # noqa: BLE001
        _edge_fail(exc)
        return
    sent = _telegram(E.stats_telegram(st)) if send else None
    if as_json:
        _print_json({**st, "telegram": sent})
    else:
        ch.success(f"{st.get('total', 0)} message(s) in {days} day(s) · forwarded {st.get('forwarded', 0)} · notified {st.get('notified', 0)}")
        for a, n in sorted((st.get("by_alias") or {}).items(), key=lambda kv: -kv[1]):
            ch.kv(f"{a}@", n)
        for t, n in sorted((st.get("by_tag") or {}).items(), key=lambda kv: -kv[1]):
            ch.dim(f"  #{t}: {n}")
        if sent is not None:
            ch.dim("Telegram: sent." if sent else "Telegram: FAILED")
    if sent is False:
        raise typer.Exit(1)


@edge_app.command("events")
def edge_events(
    space: Annotated[str | None, typer.Option("--space", help=_SPACE_HELP)] = None,
    limit: Annotated[int, typer.Option("--limit", "-n")] = 20,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Recent messages the edge handled (metadata only — never bodies)."""
    from navig_email import edge as E

    paths = _edge_paths(space)
    try:
        rows = E.events(paths, limit=limit)
    except Exception as exc:  # noqa: BLE001
        _edge_fail(exc)
        return
    if as_json:
        _print_json(rows)
        return
    if not rows:
        ch.info("no events yet")
        return
    t = Table(title=f"{len(rows)} edge event(s)")
    for col in ("When", "Alias", "From", "Subject", "Tags", "Fwd", "TG"):
        t.add_column(col, overflow="fold")
    for r in rows:
        t.add_row(str(r.get("ts", ""))[:16], f"{r.get('alias')}@", (r.get("from_name") or r.get("from_addr") or "?")[:28],
                  (r.get("subject") or "")[:50], r.get("tags") or "", "✓" if r.get("forwarded") else "✗",
                  "✓" if r.get("notified") else "—")
    ch.console.print(t)


@edge_app.command("send")
def edge_send(
    to: Annotated[str, typer.Option("--to", "-t")],
    subject: Annotated[str, typer.Option("--subject", "-s")],
    body: Annotated[str | None, typer.Option("--body", "-b", help="Body (else stdin).")] = None,
    from_addr: Annotated[str | None, typer.Option("--from", help="@domain sender (default support@).")] = None,
    from_name: Annotated[str | None, typer.Option("--from-name")] = None,
    reply_to: Annotated[str | None, typer.Option("--reply-to")] = None,
    in_reply_to: Annotated[str | None, typer.Option("--in-reply-to", help="Message-ID to thread on.")] = None,
    space: Annotated[str | None, typer.Option("--space", help=_SPACE_HELP)] = None,
    yes: Annotated[bool, typer.Option("--yes", help="Required to actually send.")] = False,
) -> None:
    """Send AS support@<domain> (or another @domain address) through Cloudflare Email Sending."""
    from navig_email import edge as E

    text = body
    if text is None:
        import sys

        text = sys.stdin.read()
    if not text.strip():
        ch.error("empty body")
        raise typer.Exit(2)
    if not yes:
        ch.error("this sends mail AS the domain: add --yes")
        raise typer.Exit(2)
    paths = _edge_paths(space)
    try:
        res = E.send(paths, to=to, subject=subject, text=text, from_addr=from_addr, from_name=from_name,
                     reply_to=reply_to, in_reply_to=in_reply_to)
    except Exception as exc:  # noqa: BLE001
        _edge_fail(exc)
        return
    ch.success(f"Sent to {to}")
    ch.dim(_json.dumps(res.get("result", {}), default=str)[:300])


@edge_app.command("deploy")
def edge_deploy(
    space: Annotated[str | None, typer.Option("--space", help=_SPACE_HELP)] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Build only, upload nothing.")] = False,
) -> None:
    """Deploy the Worker from the plugin's edge_worker/ folder (uses wrangler's own login).

    With --space, the notify list and the forward address come from that space's
    mailroom/accounts.yaml, so `aliases[].notify` is the single source of truth. Without an
    address there, the one the live Worker already forwards to is kept.
    """
    from navig_email import edge as E

    paths = _edge_paths(space)
    try:
        code, out, overrides = E.deploy(dry_run=dry_run, paths=paths)
    except Exception as exc:  # noqa: BLE001
        _edge_fail(exc)
        return
    for key, value in overrides.items():
        ch.kv(key, value)
    if "NOTIFY_ALIASES" not in overrides and space:
        ch.warning("no aliases with `notify: true` in accounts.yaml — the Worker keeps its baked-in list")
    for line in out.strip().splitlines()[-12:]:
        ch.dim(line)
    if code != 0:
        ch.error(f"wrangler deploy exited {code}")
        raise typer.Exit(1)
    ch.success("edge deployed" + (" (dry run)" if dry_run else ""))


@edge_app.command("secrets")
def edge_secrets(
    space: Annotated[str | None, typer.Option("--space", help=_SPACE_HELP)] = None,
    rotate_read: Annotated[bool, typer.Option("--rotate-read", help="Mint a NEW read-only token.")] = False,
    telegram: Annotated[bool, typer.Option("--telegram/--no-telegram", help="Also push the bot token + chat id.")] = True,
) -> None:
    """Push the Worker's secrets from navig's own vault/config. Nothing is ever printed.

    EDGE_TOKEN (full: reads + send-as) and EDGE_READ_TOKEN (reads only) live in the vault as
    `mailroom/edge_token` and `mailroom/edge_read_token`; missing ones are minted here.
    """
    import secrets as _secrets

    from navig_email import edge as E

    pushed: list[str] = []
    # Minted tokens are vaulted only AFTER the Worker accepts them: storing first and then
    # failing the upload left the vault holding a token the Worker rejects (every read 401s).
    minted: list[tuple[str, str, str]] = []
    try:
        full = E._vault_secret(E.TOKEN_LABEL)
        if not full:
            full = _secrets.token_hex(32)
            minted.append((E.TOKEN_LABEL, full, "minted"))
        read = "" if rotate_read else E._vault_secret(E.READ_TOKEN_LABEL)
        if not read:
            read = _secrets.token_hex(32)
            minted.append((E.READ_TOKEN_LABEL, read, "rotated" if rotate_read else "minted"))
        wanted: list[tuple[str, str]] = [("EDGE_TOKEN", full), ("EDGE_READ_TOKEN", read)]
        if telegram:
            from navig.commands.telegram import load_telegram_token
            from navig.messaging.notify_operator import resolve_operator_chat_id

            bot = (load_telegram_token() or "").strip()
            chat = (resolve_operator_chat_id() or "").strip()
            if not bot or not chat:
                ch.warning("Telegram bot token / chat id not resolvable — skipping those two")
            else:
                wanted += [("TELEGRAM_BOT_TOKEN", bot), ("TELEGRAM_CHAT_ID", chat)]
        code, out = E.put_worker_secrets(dict(wanted), paths=_edge_paths(space))
        if code != 0:
            tail = out.strip().splitlines()[-1] if out.strip() else ""
            ch.error(f"wrangler secret bulk exited {code}: {tail}")
            raise typer.Exit(1)
        for label, value, verb in minted:
            E.put_secret(label, value)
            ch.dim(f"{verb} {label}")
        pushed = [name for name, _ in wanted]
    except typer.Exit:
        raise
    except Exception as exc:  # noqa: BLE001
        _edge_fail(exc)
        return
    ch.success(f"pushed {len(pushed)} secret(s): {', '.join(pushed)}")


# ── replied / followup (the spam corpus) ──────────────────────────────────


@email_app.command("replied")
def cmd_replied(
    space: Annotated[str, typer.Option("--space", help=_SPACE_HELP)],
    folder: Annotated[str, typer.Option("--in", help="Folder the originals were in.")] = "spam",
    since: Annotated[str, typer.Option("--since", help="YYYY-MM-DD — how far back to read Sent.")] = "2024-01-01",
    ledger_name: Annotated[str, typer.Option("--ledger", help="Ledger / corpus name.")] = "piratebay",
    label: Annotated[str, typer.Option("--label", help="Gmail label for these threads.")] = "Cybesis/PirateBay",
    apply_labels: Annotated[bool, typer.Option("--apply-labels", help="Apply the label in Gmail.")] = False,
    include_likely: Annotated[bool, typer.Option("--include-likely", help="Also label the 'likely' tier.")] = False,
    send: Annotated[bool, typer.Option("--send", help="Telegram stats digest.")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Find every Sent reply to mail that sat in a folder (spam): ledger, corpus, label, stats."""
    from navig_email import account, ledger as L, replied as RP

    paths = _paths(space)
    try:
        since_d = date.fromisoformat(since)
    except ValueError as exc:
        ch.error(f"--since: {exc}")
        raise typer.Exit(2) from exc
    c = _connector()
    my_email = account.connected_email() or _run(account.profile(c))["email"]

    async def _go():
        found = await RP.find(c, since=since_d, folder=folder, my_email=my_email)
        labelled = 0
        if apply_labels and found:
            lid = await c.ensure_label(label)
            for rt in found:
                if rt.tier == RP.TIER_CONFIRMED or include_likely:
                    res = await c.modify_thread(rt.thread_id, add=[lid])
                    if res.success:
                        rt.labels_applied = sorted(set(rt.labels_applied) | {label})
                        labelled += 1
        return found, labelled

    found, labelled = _run(_go())
    rows = [rt.to_row() for rt in found]
    ledger_path = paths.ledger(ledger_name)
    added, updated = L.upsert(ledger_path, rows, key="thread_id") if rows else (0, 0)
    all_rows = L.read_jsonl(ledger_path)
    corpus = RP.write_corpus(all_rows, paths.corpus_dir(ledger_name) / "corpus.md",
                             title=f"{ledger_name} — corpus")
    st = RP.compute_stats(all_rows)
    paths.reports_dir.mkdir(parents=True, exist_ok=True)
    report = paths.reports_dir / f"{ledger_name}-stats.md"
    report.write_text(RP.stats_markdown(st, ledger_name=ledger_name), encoding="utf-8")
    sent = _telegram(RP.telegram_text(st, ledger_name=ledger_name)) if send else None

    payload = {"found": len(found), "confirmed": sum(1 for r in found if r.tier == RP.TIER_CONFIRMED),
               "likely": sum(1 for r in found if r.tier == RP.TIER_LIKELY),
               "answered_back": sum(1 for r in found if r.answered_back), "labelled": labelled,
               "ledger": str(ledger_path), "ledger_added": added, "ledger_updated": updated,
               "corpus": str(corpus), "report": str(report), "stats": st, "telegram": sent}
    if as_json:
        _print_json(payload)
    else:
        ch.success(f"{len(found)} thread(s) where you replied to `{folder}` mail since {since}: "
                   f"{payload['confirmed']} confirmed, {payload['likely']} likely, "
                   f"{payload['answered_back']} answered back"
                   + (f", {labelled} labelled `{label}`" if apply_labels else ""))
        t = Table(title=f"{ledger_name}")
        for col in ("Date", "Tier", "Sender", "Subject", "Answered"):
            t.add_column(col, overflow="fold")
        for rt in found[:60]:
            t.add_row(rt.my_reply_at[:10], rt.tier, (rt.sender_name or rt.sender)[:30], rt.subject[:50],
                      f"oui ({rt.answer_at[:10]})" if rt.answered_back else "—")
        ch.console.print(t)
        ch.dim(f"Ledger → {ledger_path} (+{added}, ~{updated}) · corpus → {corpus} · stats → {report}")
        if sent is not None:
            ch.dim("Telegram: sent." if sent else "Telegram: FAILED")
    if sent is False:
        raise typer.Exit(1)


@email_app.command("followup")
def cmd_followup(
    space: Annotated[str, typer.Option("--space", help=_SPACE_HELP)],
    ledger_name: Annotated[str, typer.Option("--ledger")] = "piratebay",
    style: Annotated[Path | None, typer.Option("--style", help="Style prompt file (default: space config mailroom.style).")] = None,
    draft: Annotated[bool, typer.Option("--draft", help="Create Gmail drafts (never sends).")] = False,
    only_answered: Annotated[bool, typer.Option("--only-answered/--all", help="Only threads where they answered back.")] = True,
    model: Annotated[str | None, typer.Option("--model", help="provider:model, e.g. ollama:llama3")] = None,
    allow_cloud: Annotated[bool, typer.Option("--allow-cloud")] = False,
    limit: Annotated[int | None, typer.Option("--limit")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Generate previews, save no drafts.")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Draft follow-ups in the space's style for ledger threads (opt-in model; drafts only)."""
    from navig_email import account, followup as F, ledger as L, llm_guard

    paths = _paths(space)
    if not (draft or dry_run):
        ch.error("say what to do: --draft (Gmail drafts) or --dry-run (previews)")
        raise typer.Exit(2)
    style_path = style or paths.style_path
    if not style_path or not Path(style_path).exists():
        ch.error("no style prompt: pass --style <file> or set mailroom.style in the space config")
        raise typer.Exit(2)
    style_text = Path(style_path).read_text(encoding="utf-8")
    rows = L.read_jsonl(paths.ledger(ledger_name))
    if not rows:
        ch.info(f"ledger {ledger_name} is empty — run `{CMD} replied` first")
        return
    c = _connector()
    my_email = account.connected_email() or _run(account.profile(c))["email"]
    model, allow_cloud = _ai_defaults(paths, model, allow_cloud)
    try:
        res = _run(F.draft_followups(c, rows, style_text=style_text, my_email=my_email,
                                     only_answered=only_answered, model=model, allow_cloud=allow_cloud,
                                     limit=limit, dry_run=dry_run))
    except llm_guard.CloudRefused as exc:
        ch.error(str(exc))
        raise typer.Exit(1) from exc
    if not dry_run and res.drafted:
        L.upsert(paths.ledger(ledger_name), res.drafted, key="thread_id")
    payload = {"provider": res.provider, "drafted": len(res.drafted), "skipped": res.skipped,
               "errors": res.errors, "dry_run": dry_run,
               "previews": [{"thread_id": r.get("thread_id"), "sender": r.get("sender"),
                             "preview": r.get("draft_preview", "")} for r in res.drafted] if dry_run else []}
    if as_json:
        _print_json(payload)
    else:
        ch.info(f"Modèle : {res.provider}")
        verb = "Previewed" if dry_run else "Drafted"
        ch.success(f"{verb} {len(res.drafted)} · skipped {res.skipped}")
        for r in res.drafted[:10] if dry_run else []:
            ch.console.rule(f"{r.get('sender')} · {r.get('subject')}")
            ch.console.print(r.get("draft_preview", ""))
        for e in res.errors[:20]:
            ch.warning(e)
    if res.errors:
        raise typer.Exit(1)


@email_app.command("styles")
def cmd_styles(
    space: Annotated[str, typer.Option("--space", help=_SPACE_HELP)],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """The writing styles available to `reply` (the space's own shadow the built-in ones)."""
    from navig_email import voice as V

    paths = _paths(space)
    table = V.available_styles(paths)
    builtin = V.BUILTIN_STYLES_DIR
    rows = [
        {
            "name": name,
            "source": "space" if builtin not in f.parents else "built-in",
            "file": str(f),
            "first_line": f.read_text(encoding="utf-8").strip().splitlines()[0][:90]
            if f.read_text(encoding="utf-8").strip()
            else "",
        }
        for name, f in sorted(table.items())
    ]
    idents = V.identities(paths)
    if as_json:
        _print_json({"styles": rows, "identities": sorted(idents)})
        return
    if not rows:
        ch.warning("no styles found")
        return
    for r in rows:
        ch.console.print(f"  [bold]{r['name']:<14}[/bold] ({r['source']}) {r['first_line']}")
    if idents:
        ch.info("identities: " + ", ".join(sorted(idents)))
    else:
        ch.info(f"no identities — create {paths.base / V.IDENTITIES_FILE} to give replies context")


@email_app.command("reply")
def cmd_reply(
    thread: Annotated[str, typer.Argument(help="Thread id (or a message id in that thread).")],
    space: Annotated[str, typer.Option("--space", help=_SPACE_HELP)],
    style: Annotated[str, typer.Option("--style", help="A name from `email styles`.")] = "plain",
    say: Annotated[str, typer.Option("--say", help="What the reply must get across.")] = "",
    identity: Annotated[str, typer.Option("--identity", help="Force an identity (default: matched from the alias/account).")] = "",
    model: Annotated[str | None, typer.Option("--model", help="provider:model, e.g. ollama:qwen2.5:7b-instruct")] = None,
    allow_cloud: Annotated[bool, typer.Option("--allow-cloud")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Print the reply, save no draft.")] = False,
    queue: Annotated[bool, typer.Option("--queue", help="Put the reply in the outbox for approval instead of Gmail Drafts.")] = False,
    send_in: Annotated[str | None, typer.Option("--send-in", help="With --queue --yes: approve now and send after this delay (5m, 15m, 1h…).")] = None,
    yes: Annotated[bool, typer.Option("--yes", help="With --queue: approve the generated text as shown.")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Draft a reply to one thread in a chosen style — to Drafts, or the outbox with --queue."""
    from navig_email import account, compose as C, llm_guard, voice as V

    paths = _paths(space)
    try:
        V.load_style(style, paths)
    except V.VoiceError as exc:
        ch.error(str(exc))
        raise typer.Exit(2) from exc

    # Without this the mode router decides, and its fast-chat bypass can send the thread to a
    # cloud provider even though the space pinned a local model.
    model, allow_cloud = _ai_defaults(paths, model, allow_cloud)
    c = _connector()
    my_email = account.connected_email() or _run(account.profile(c))["email"]
    try:
        out = _run(
            C.draft_reply(
                c,
                thread,
                paths=paths,
                my_email=my_email,
                style=style,
                identity_name=identity,
                say=say,
                model=model,
                allow_cloud=allow_cloud,
                account=my_email,
                save=not (dry_run or queue),
                fallback_model=str(paths.ai.get("fallback_model") or "") or None,
            )
        )
    except V.VoiceError as exc:
        ch.error(str(exc))
        raise typer.Exit(2) from exc
    except llm_guard.CloudRefused as exc:
        ch.error(str(exc))
        raise typer.Exit(1) from exc

    job = None
    if queue and not dry_run and not out.errors and out.text:
        job = _queue_reply(out, paths=paths, my_email=my_email, send_in=send_in, approve=yes)
    payload = {
        "thread_id": out.thread_id, "style": out.style, "identity": out.identity,
        "provider": out.provider, "to": out.to, "subject": out.subject,
        "draft_id": out.draft_id, "draft_saved": out.draft_saved, "dry_run": dry_run, "text": out.text,
        "errors": out.errors, "quality": out.quality, "attempts": out.attempts,
        "job_id": job["job_id"] if job else "", "job_state": job["state"] if job else "",
    }
    if as_json:
        _print_json(payload)
    else:
        ch.info(f"Model: {out.provider} · style: {out.style} · identity: {out.identity or '—'}")
        if out.text:
            ch.console.rule(f"{out.to} · {out.subject}")
            ch.console.print(out.text)
        soft = [i["message"] for i in (out.quality.get("issues") or []) if i.get("severity") == "soft"]
        if soft:
            ch.warning("Check before approving: " + "; ".join(soft))
        if job and job["state"] == "SCHEDULED":
            ch.success(f"Approved {job['job_id'][:8]} — sends at {job['not_before'][:16].replace('T', ' ')} UTC "
                       f"while this computer is online. Cancel: `{CMD} outbox cancel {job['job_id'][:8]}`")
        elif job:
            ch.success(f"Queued {job['job_id'][:8]} for approval — nothing was sent. "
                       f"`{CMD} outbox approve {job['job_id'][:8]} --version {job['content_hash'][:12]}`")
        elif out.draft_saved:
            ref = f" ({out.draft_id})" if out.draft_id else ""
            ch.success(f"Draft saved in the thread{ref} — nothing was sent.")
        elif dry_run:
            ch.info("Dry run — no draft saved.")
        for e in out.errors:
            ch.warning(e)
    if out.errors:
        raise typer.Exit(1)


def _queue_reply(out, *, paths, my_email: str, send_in: str | None, approve: bool):
    """A generated reply into the outbox: the sender is the alias the mail was addressed to
    (when it is this account's), the identity's name signs it, and it waits for approval
    unless the person said ``--yes`` (then it is scheduled after ``--send-in``, default 15m)."""
    from navig_email import outbox as ob, senders, voice as V

    ident = None
    if out.identity:
        try:
            ident = V.identities(paths).get(out.identity)
        except V.VoiceError:
            ident = None
    subject = out.subject if out.subject.lower().startswith("re:") else f"Re: {out.subject}"
    try:
        job = ob.create(
            account=my_email,
            to=out.to_addr,
            subject=subject,
            body=out.text,
            from_addr=senders.pick_sender(paths, my_email, alias_hint=out.alias, to_header=out.to_header),
            from_name=(ident.display if ident else ""),
            identity=out.identity,
            thread_id=out.thread_id,
            reply_to_msg=out.reply_to_msg,
            in_reply_to=out.in_reply_to,
            references=out.references,
            style=out.style,
            model=out.provider,
            quality=out.quality,
            paths=paths,
            origin="user",
            actor="user:cli",
        )
        job = ob.submit(job["job_id"], actor="user:cli")
        if approve:
            when = ob.parse_when(send_in) if send_in else None
            job = ob.approve(job["job_id"], content_hash_seen=job["content_hash"], send_at=when, actor="user:cli")
    except ob.OutboxError as exc:
        ch.error(str(exc))
        raise typer.Exit(1) from exc
    return job
