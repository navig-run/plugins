"""``navig distribution telegram`` — the outreach queue, reviewed by a human.

House style, same as ``commands/distribution.py``: Rich tables with a semantic
glyph, a per-row next step where it helps, and ``--json`` on everything a script
might parse. The library module (``telegram_outreach``) never prints; this file
never touches a transport directly.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

import typer
from navig import console_helper as ch
from rich.table import Table

from .. import telegram_outreach as outreach

telegram_app = typer.Typer(
    name="telegram",
    help="Telegram outreach: draft, review, approve and post to groups and channels.",
    no_args_is_help=True,
)

CMD = "navig distribution telegram"

_GLYPH = {
    "draft": "[yellow]● draft[/yellow]",
    "sent_for_review": "[cyan]● in review[/cyan]",
    "approved": "[green]● approved[/green]",
    "rejected": "[red]○ rejected[/red]",
    "posted": "[green]● posted[/green]",
    "failed": "[red]✗ failed[/red]",
}


def _emit(data: Any, as_json: bool) -> bool:
    if as_json:
        ch.emit_json(data)
        return True
    return False


def _fail(exc: BaseException) -> None:
    ch.error(str(exc))
    raise typer.Exit(code=1)


def _preview(text: str, limit: int = 90) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


# ── accounts ────────────────────────────────────────────────────────────────

@telegram_app.command("accounts")
def telegram_accounts(
    add: Annotated[str, typer.Option("--add", help="Register or update this account name")] = "",
    session_path: Annotated[
        str, typer.Option("--session-path", help="Telethon session file (default: vault)")
    ] = "",
    api_id: Annotated[int | None, typer.Option("--api-id", help="Telegram api_id")] = None,
    api_hash: Annotated[str, typer.Option("--api-hash", help="Telegram api_hash",
                                          hide_input=True)] = "",
    daily_limit: Annotated[int, typer.Option("--daily-limit")] = outreach.DEFAULT_DAILY_LIMIT,
    spacing_min: Annotated[int, typer.Option("--spacing-min",
                                             help="Minimum minutes between posts")] = 5,
    spacing_max: Annotated[int, typer.Option("--spacing-max",
                                             help="Maximum minutes between posts")] = 10,
    warmup: Annotated[bool, typer.Option("--warmup/--no-warmup",
                                         help="Cap a new account at 2 posts/day")] = True,
    enable: Annotated[str, typer.Option("--enable", help="Enable this account by name")] = "",
    disable: Annotated[str, typer.Option("--disable", help="Disable this account by name")] = "",
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """List the account registry, or add / enable / disable one account."""
    try:
        cfg = outreach.load_config()
        if add:
            outreach.add_account(
                add, session_path=session_path, api_id=api_id, api_hash=api_hash or None,
                daily_limit=daily_limit, spacing_min_minutes=spacing_min,
                spacing_max_minutes=spacing_max, warmup=warmup, config=cfg,
            )
        if enable:
            outreach.set_account_enabled(enable, True, config=cfg)
        if disable:
            outreach.set_account_enabled(disable, False, config=cfg)
        quota = outreach.quota_today(config=cfg)
    except (outreach.OutreachError, outreach.TelegramError) as exc:
        _fail(exc)
        return
    used = {row["account"]: row for row in quota["accounts"]}
    accounts = outreach.list_accounts(config=cfg)

    if _emit({"accounts": accounts, "quota": quota["accounts"]}, as_json):
        return
    ch.header("Telegram accounts", str(outreach.config_path()))
    if not accounts:
        ch.info("no account yet — the vault session is the default")
        ch.console.print(f"  [dim]Add one with[/dim] [cyan]{CMD} accounts --add owner[/cyan]")
        return
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Account", style="bold", no_wrap=True)
    table.add_column("Session", no_wrap=True)
    table.add_column("Credentials", no_wrap=True)
    table.add_column("Daily", no_wrap=True)
    table.add_column("Spacing", no_wrap=True)
    table.add_column("Warmup", no_wrap=True)
    table.add_column("Today", no_wrap=True)
    table.add_column("State", no_wrap=True)
    for account in accounts:
        credentials = outreach.resolve_credentials(account)
        session = "[dim]vault[/dim]" if not account.get("session_path") else "[cyan]file[/cyan]"
        source = credentials.get("source") or "[red]missing[/red]"
        quota_row = used.get(account.get("name")) or {}
        table.add_row(
            str(account.get("name")),
            session,
            str(source),
            str(account.get("daily_limit")),
            f"{account.get('spacing_min_minutes')}–{account.get('spacing_max_minutes')} min",
            "[green]● on[/green]" if account.get("warmup") else "[dim]○ off[/dim]",
            f"{quota_row.get('used', 0)}/{quota_row.get('limit', account.get('daily_limit'))}",
            "[green]● enabled[/green]" if account.get("enabled", True)
            else "[red]○ disabled[/red]",
        )
    ch.console.print(table)
    ch.console.print(f"\n  [dim]Update with[/dim] [cyan]{CMD} accounts --add <name>[/cyan]")
    ch.dim("  the vault session is reused unless --session-path is set")


# ── targets ─────────────────────────────────────────────────────────────────

@telegram_app.command("target-add")
def telegram_target_add(
    project: Annotated[str, typer.Option("--project", help="Project id")],
    target: Annotated[str, typer.Option("--target", help="@username, chat id or site URL")],
    kind: Annotated[str, typer.Option("--kind",
                                      help="telegram_group | telegram_channel | telegram_user | website")]
    = "telegram_group",
    title: Annotated[str, typer.Option("--title", help="Operator-facing name")] = "",
    language: Annotated[str, typer.Option("--language", help="ru | en")] = "ru",
    rules: Annotated[str, typer.Option("--rules", help="The chat's own posting rules")] = "",
    daily_limit: Annotated[int | None, typer.Option("--daily-limit",
                                                    help="Override the account limit")] = None,
    cooldown_days: Annotated[int, typer.Option("--cooldown-days")] = 30,
    consent: Annotated[str, typer.Option("--consent",
                                         help="A lead's consent: opted_in | declined | unknown")]
    = "unknown",
    consent_source: Annotated[str, typer.Option("--consent-source",
                                                help="Where the opt-in is written down")]
    = "",
    disable: Annotated[bool, typer.Option("--disable", help="Register it disabled")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Register a destination for a project (re-adding updates it).

    A ``telegram_user`` target is a person, and it may only receive a message once
    an opt-in has been recorded with ``--consent opted_in --consent-source``.
    """
    try:
        row = outreach.add_target(
            project, target, kind=kind, title=title, language=language, rules_note=rules,
            daily_limit=daily_limit, cooldown_days=cooldown_days, enabled=not disable,
            consent=consent, consent_source=consent_source,
        )

    except outreach.OutreachError as exc:
        _fail(exc)
        return
    if _emit(row, as_json):
        return
    ch.success(f"target {row['id']} · {row['target']} ({row['kind']}, {row['language']})")
    ch.console.print(f"  [dim]Draft for it with[/dim] [cyan]{CMD} draft --project {project} "
                     f"--target {row['id']} --body \"…\"[/cyan]")


@telegram_app.command("targets")
def telegram_targets(
    project: Annotated[str, typer.Option("--project", help="Only this project")] = "",
    enable: Annotated[str, typer.Option("--enable", help="Enable this target id")] = "",
    disable: Annotated[str, typer.Option("--disable", help="Disable this target id")] = "",
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """List the destination registry, or enable / disable one target."""
    try:
        cfg = outreach.load_config()
        if enable:
            outreach.set_target_enabled(enable, True, config=cfg)
        if disable:
            outreach.set_target_enabled(disable, False, config=cfg)
        rows = outreach.list_targets(config=cfg, project_id=project or None)
    except (outreach.OutreachError, outreach.TelegramError) as exc:
        _fail(exc)
        return
    if _emit(rows, as_json):
        return
    if not rows:
        ch.info("no targets yet — add a group, a channel or a website")
        ch.console.print(f"  [dim]{CMD} target-add --project <id> --target @group[/dim]")
        return
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Id", no_wrap=True)
    table.add_column("Project", no_wrap=True)
    table.add_column("Target", style="bold", no_wrap=True)
    table.add_column("Kind", no_wrap=True)
    table.add_column("Lang", no_wrap=True)
    table.add_column("Limits", no_wrap=True)
    table.add_column("State", no_wrap=True)
    table.add_column("Notes", overflow="fold")
    for row in rows:
        note = row.get("last_error") or row.get("rules_note") or ""
        limit = row.get("daily_limit") or "acct"
        table.add_row(
            str(row.get("id")),
            str(row.get("project_id")),
            str(row.get("title") or row.get("target")),
            str(row.get("kind")),
            str(row.get("language")),
            f"{limit}/day · {row.get('cooldown_days')}d",
            "[green]● enabled[/green]" if row.get("enabled", True)
            else "[red]○ disabled[/red]",
            _preview(str(note), 110),
        )
    ch.console.print(table)
    ch.console.print(f"\n  [dim]{len(rows)} target(s) · a positive numeric id is a user chat "
                     "and is refused by the gate[/dim]")


@telegram_app.command("leads")
def telegram_leads(
    project: Annotated[str, typer.Option("--project", help="Only this project")] = "",
    pending: Annotated[bool, typer.Option("--pending",
                                          help="Only people who may still be written to")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """The people side of the queue: each lead, its consent, and the last message.

    A lead without a recorded opt-in is refused by the gate, so list first and
    record consent with ``target-add --consent opted_in --consent-source``.
    """
    try:
        rows = outreach.list_leads(project_id=project or None)
    except (outreach.OutreachError, outreach.TelegramError) as exc:
        _fail(exc)
        return
    if pending:
        rows = [row for row in rows if row.get("consent") == "opted_in"
                and row.get("enabled", True)]
    if _emit(rows, as_json):
        return
    if not rows:
        ch.info("no leads yet — a lead is a person: target-add --kind telegram_user --target @name")
        return
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Id", no_wrap=True)
    table.add_column("Lead", style="bold", no_wrap=True)
    table.add_column("Consent", no_wrap=True)
    table.add_column("Evidence", overflow="fold")
    table.add_column("Posts", no_wrap=True)
    table.add_column("Last", no_wrap=True)
    styled = {"opted_in": "[green]opted in[/green]", "declined": "[red]declined[/red]",
              "unknown": "[yellow]unknown[/yellow]"}
    for row in rows:
        last = str(row.get("last_post_at") or "")[:16].replace("T", " ")
        table.add_row(
            str(row.get("id")),
            str(row.get("title") or row.get("target")),
            styled.get(str(row.get("consent")), str(row.get("consent"))),
            _preview(str(row.get("consent_source") or "—"), 60),
            str(row.get("posts") or 0),
            last or "—",
        )
    ch.console.print(table)
    waiting = sum(1 for row in rows if row.get("consent") != "opted_in")
    ch.console.print(f"\n  [dim]{len(rows)} lead(s) · {waiting} without a recorded opt-in · "
                     "one message a day at most[/dim]")


# ── drafts ──────────────────────────────────────────────────────────────────

@telegram_app.command("draft")
def telegram_draft(
    target: Annotated[str, typer.Option("--target", help="Target id or @username")],
    project: Annotated[str, typer.Option("--project", help="Project id (default: the target's)")]
    = "",
    body: Annotated[str, typer.Option("--body", help="The message")] = "",
    body_file: Annotated[str, typer.Option("--body-file", help="Read the body from a file")] = "",
    variant: Annotated[
        list[str] | None, typer.Option("--variant", help="Repeatable; one is chosen stably")
    ] = None,
    variant_key: Annotated[str, typer.Option("--variant-key",
                                             help="Key for stable variant selection")] = "",
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Queue one message for one target. Nothing is sent."""
    try:
        cfg = outreach.load_config()
        target_row = outreach.find_target(cfg, target)
        if target_row is None:
            raise outreach.OutreachError(f"no target matches '{target}'")
        text = body
        if body_file:
            text = Path(body_file).read_text(encoding="utf-8")
        key = variant_key or f"{project or target_row.get('project_id')}|{target_row['id']}"
        chosen = outreach.select_variant(variant, key)
        if variant:
            text = chosen
        draft = outreach.create_draft(
            project or str(target_row.get("project_id")), target_row["id"], text,
            variant_key=key if variant else "", config=cfg,
        )
    except (outreach.OutreachError, OSError) as exc:
        _fail(exc)
        return
    if _emit(draft, as_json):
        return
    ch.success(f"draft {draft['id']} queued for {target_row.get('target')}")
    ch.console.print(f"  [dim]Send it to your Telegram for review with[/dim] "
                     f"[cyan]{CMD} review --draft {draft['id']}[/cyan]")


@telegram_app.command("drafts")
def telegram_drafts(
    project: Annotated[str, typer.Option("--project")] = "",
    state: Annotated[str, typer.Option("--state", help=" | ".join(outreach.DRAFT_STATES))] = "",
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """The draft queue, with each draft's next step."""
    try:
        rows = outreach.list_drafts(project_id=project or None, state=state or None)
    except outreach.OutreachError as exc:
        _fail(exc)
        return
    if _emit(rows, as_json):
        return
    if not rows:
        ch.info("the draft queue is empty")
        return
    targets = {row["id"]: row for row in outreach.list_targets()}
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Id", no_wrap=True)
    table.add_column("Project", no_wrap=True)
    table.add_column("Target", no_wrap=True)
    table.add_column("State", no_wrap=True)
    table.add_column("Updated", no_wrap=True)
    table.add_column("Preview", overflow="fold")
    for row in rows:
        target = targets.get(str(row.get("target_id"))) or {}
        table.add_row(
            str(row.get("id")),
            str(row.get("project_id")),
            str(target.get("title") or target.get("target") or row.get("target_id")),
            _GLYPH.get(str(row.get("state")), str(row.get("state"))),
            str(row.get("updated_at") or "")[:16].replace("T", " "),
            _preview(str(row.get("body"))),
        )
    ch.console.print(table)
    ch.console.print(f"\n  [dim]Next:[/dim] [cyan]{CMD} review[/cyan] [dim]·[/dim] "
                     f"[cyan]{CMD} approve <id>[/cyan] [dim]·[/dim] "
                     f"[cyan]{CMD} post <id>[/cyan]")


# ── review / approval ───────────────────────────────────────────────────────

@telegram_app.command("review")
def telegram_review(
    draft: Annotated[str, typer.Option("--draft", help="Only this draft id")] = "",
    account: Annotated[str, typer.Option("--account", help="Account the card names")] = "",
    chat: Annotated[str, typer.Option("--chat", help="Review chat (default: the bot's DM)")] = "",
    limit: Annotated[int, typer.Option("--limit", help="Max drafts this run")] = 0,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show the cards, send nothing")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Send the queue to your own Telegram as cards: Open / Approve / Reject / Close."""
    try:
        from .. import telegram_cards

        receipts = telegram_cards.send_review_cards(
            draft=draft, chat=chat or None, account=account or None,
            limit=limit, dry_run=dry_run,
        )
    except (outreach.OutreachError, outreach.TelegramError) as exc:
        _fail(exc)
        return
    failed = [receipt for receipt in receipts if not receipt.get("ok")]
    if _emit(receipts, as_json):
        if failed and not any(receipt.get("ok") for receipt in receipts):
            raise typer.Exit(code=1)
        return
    if not receipts:
        ch.success("nothing waiting for review")
        return
    ch.header("Sent as cards" if not dry_run else "Review preview (dry run)")
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Draft", no_wrap=True)
    table.add_column("Chat", no_wrap=True)
    table.add_column("Message", no_wrap=True)
    table.add_column("Text", overflow="fold")
    for receipt in receipts:
        table.add_row(
            str(receipt.get("draft", {}).get("id")),
            str(receipt.get("chat")),
            str(receipt.get("message_id") or "—"),
            _preview(str(receipt.get("text")), 120),
        )
    ch.console.print(table)
    for receipt in failed:
        ch.error(f"{receipt.get('draft', {}).get('id')}: {receipt.get('error')}")
    if dry_run:
        ch.info("dry run: nothing was sent and no draft changed state")
        return
    ch.console.print(
        "\n  [dim]Decide in Telegram:[/dim] Open → Approve / Reject (Close collapses the card)"
    )
    ch.console.print(f"  [dim]Or from here:[/dim] [cyan]{CMD} approve "
                     f"{receipts[0]['draft']['id']}[/cyan]")
    if failed and not any(receipt.get("ok") for receipt in receipts):
        raise typer.Exit(code=1)


@telegram_app.command("approve")
def telegram_approve(
    draft_id: Annotated[str, typer.Argument(help="Draft id (a unique prefix works)")],
    note: Annotated[str, typer.Option("--note")] = "",
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Record your yes in NAVIG, bound to the exact rendered words."""
    try:
        row = outreach.approve(draft_id, note=note)
    except outreach.OutreachError as exc:
        _fail(exc)
        return
    if _emit(row, as_json):
        return
    ch.success(f"approved {row['id']} · {str(row.get('approved_hash'))[:12]}…")
    ch.console.print(f"  [dim]Post it with[/dim] [cyan]{CMD} post {row['id']}[/cyan]")


@telegram_app.command("reject")
def telegram_reject(
    draft_id: Annotated[str, typer.Argument(help="Draft id")],
    note: Annotated[str, typer.Option("--note", help="Why it was rejected")] = "",
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Record a rejection and its reason. Nothing is sent."""
    try:
        row = outreach.reject(draft_id, note=note)
    except outreach.OutreachError as exc:
        _fail(exc)
        return
    if _emit(row, as_json):
        return
    ch.success(f"rejected {row['id']}" + (f" · {note}" if note else ""))
    ch.console.print(f"  [dim]Rewrite it with[/dim] [cyan]{CMD} draft[/cyan]")


# ── posting ─────────────────────────────────────────────────────────────────

@telegram_app.command("post")
def telegram_post(
    draft_id: Annotated[str, typer.Argument(help="An approved draft id")],
    account: Annotated[str, typer.Option("--account")] = "",
    url: Annotated[str, typer.Option("--url",
                                     help="For a manual/website target: the public URL")] = "",
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Run the gate, send nothing, record nothing")
    ] = False,
    schedule: Annotated[str, typer.Option(
        "--schedule",
        help="Schedule in Telegram instead of sending now: 2026-12-01T12:00 (local time) "
             "or with an offset. It waits in the chat's Scheduled list.")] = "",
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Run the gate, send, then journal. Refuses anything the gate blocks."""
    try:
        result = outreach.post_approved(draft_id, account=account or None, dry_run=dry_run,
                                        url=url, schedule=schedule or None)
    except (outreach.OutreachError, outreach.TelegramError) as exc:
        _fail(exc)
        return
    if _emit(result, as_json):
        if not result.get("ok"):
            raise typer.Exit(code=1)
        return
    report = result.get("gate") or {}
    block_lines = [f"{item['check']}: {item['detail']}" for item in report.get("blockers") or []]
    if result.get("dry_run"):
        ch.header("Dry run — nothing sent, nothing recorded")
        for line in block_lines:
            ch.console.print(f"  [red]✗[/red] {line}")
        for item in report.get("warnings") or []:
            ch.console.print(f"  [yellow]·[/yellow] {item['detail']}")
        would = result.get("would_send") or {}
        ch.console.print(f"\n  [dim]to[/dim] {would.get('target')} "
                         f"[dim]as[/dim] {would.get('account')}")
        if would.get("scheduled_for"):
            ch.console.print(f"  [dim]scheduled for[/dim] {would['scheduled_for']}")
        ch.console.print(f"\n{would.get('text')}")
        return
    if result.get("manual"):
        package = result.get("package") or {}
        ch.header("Manual destination — nothing was sent")
        ch.console.print(package.get("body") or "")
        if package.get("instructions"):
            ch.console.print(f"\n  [dim]{package['instructions']}[/dim]")
        return
    if not result.get("ok"):
        ch.error(result.get("error") or "not posted")
        for line in block_lines:
            ch.console.print(f"  [red]✗[/red] {line}")
        for item in report.get("warnings") or []:
            ch.console.print(f"  [yellow]·[/yellow] {item['detail']}")
        raise typer.Exit(code=1)
    post = result.get("post") or {}
    if result.get("scheduled"):
        ch.success(f"scheduled for {post.get('posted_at')} · {post.get('chat_id')}")
        ch.console.print(f"  [dim]{post.get('id')} · waits in the chat's Scheduled list; "
                         "edit or delete it there until it goes out[/dim]")
        return
    ch.success(f"posted · {post.get('message_url') or post.get('chat_id')}")
    ch.console.print(f"  [dim]{post.get('id')} · {post.get('posted_at')}[/dim]")
    ch.console.print(f"  [dim]Verify it later with[/dim] [cyan]{CMD} verify "
                     f"--draft {draft_id}[/cyan]")


@telegram_app.command("verify")
def telegram_verify(
    draft: Annotated[str, typer.Option("--draft", help="Only this draft's posts")] = "",
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Ask Telegram whether each journalled message is still live."""
    try:
        result = outreach.verify_posts(draft_id=draft or None)
    except (outreach.OutreachError, outreach.TelegramError) as exc:
        _fail(exc)
        return
    if _emit(result, as_json):
        return
    if not result["checked"]:
        ch.info("nothing posted yet — there is nothing to verify")
        return
    if result["deleted"]:
        ch.warning(f"{result['deleted']} of {result['checked']} post(s) were deleted")
        for post in result["posts"]:
            ch.console.print(f"  [red]✗[/red] {post.get('message_url') or post.get('chat_id')}")
    else:
        ch.success(f"all {result['checked']} post(s) are still live")
    for error in result.get("errors") or []:
        ch.warning(f"{error.get('account')}: {error.get('error')}")


# ── status / log ────────────────────────────────────────────────────────────

@telegram_app.command("status")
def telegram_status(
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Queue, quota and target health in one view."""
    try:
        data = outreach.status()
    except outreach.OutreachError as exc:
        _fail(exc)
        return
    if _emit(data, as_json):
        return
    ch.header("Telegram outreach", data["config_path"])
    ch.console.print(
        f"  {data['enabled_accounts']}/{data['accounts']} accounts · "
        f"{data['enabled_targets']}/{data['targets']} targets · "
        f"{data['drafts']} drafts · {data['posts']} posts "
        f"({data['posts_today']} today, {data['deleted_posts']} deleted)"
    )
    if data["quota"]:
        table = Table(box=None, show_header=True, padding=(0, 2))
        table.add_column("Account", style="bold", no_wrap=True)
        table.add_column("State", no_wrap=True)
        table.add_column("Warmup", no_wrap=True)
        table.add_column("Today", no_wrap=True)
        table.add_column("Remaining", no_wrap=True)
        for row in data["quota"]:
            table.add_row(
                str(row["account"]),
                "[green]● enabled[/green]" if row["enabled"] else "[red]○ disabled[/red]",
                "[yellow]● warmup[/yellow]" if row["warmup"] else "[dim]○ past[/dim]",
                f"{row['used']}/{row['limit']}",
                str(row["remaining"]),
            )
        ch.console.print(table)
    if data["drafts_by_state"]:
        states = ", ".join(f"{key}={value}" for key, value in data["drafts_by_state"].items())
        ch.console.print(f"\n  [dim]queue:[/dim] {states}")
    if data["targets_by_kind"]:
        kinds = ", ".join(f"{key}={value}" for key, value in data["targets_by_kind"].items())
        ch.console.print(f"  [dim]targets:[/dim] {kinds}")
    for row in data["target_errors"]:
        ch.warning(f"{row['target']}: {row['error']}")
    ch.console.print(f"\n  [dim]Next:[/dim] {data['next_step']}")
    ch.console.print(f"  [dim]Review chat:[/dim] {data['review_chat']} "
                     f"[dim]· dry run:[/dim] {'on' if data['dry_run'] else 'off'}")


@telegram_app.command("log")
def telegram_log(
    project: Annotated[str, typer.Option("--project")] = "",
    status: Annotated[str, typer.Option("--status", help="posted | deleted | error")] = "",
    limit: Annotated[int, typer.Option("--limit")] = 50,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """The post journal: what went out, where, and whether it is still live."""
    try:
        rows = outreach.list_posts(project_id=project or None, status=status or None)
    except outreach.OutreachError as exc:
        _fail(exc)
        return
    rows = sorted(rows, key=lambda row: str(row.get("posted_at") or ""), reverse=True)[:limit]
    if _emit(rows, as_json):
        return
    if not rows:
        ch.info("nothing has been posted yet")
        return
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("When", no_wrap=True)
    table.add_column("Project", no_wrap=True)
    table.add_column("Account", no_wrap=True)
    table.add_column("Chat", no_wrap=True)
    table.add_column("Message", no_wrap=True)
    table.add_column("Status", no_wrap=True)
    table.add_column("Link / error", overflow="fold")
    for row in rows:
        state = str(row.get("status"))
        glyph = {"posted": "[green]● live[/green]",
                 "deleted": "[red]✗ deleted[/red]",
                 "error": "[red]✗ error[/red]"}.get(state, state)
        table.add_row(
            str(row.get("posted_at") or "")[:16].replace("T", " "),
            str(row.get("project_id")),
            str(row.get("account")),
            str(row.get("chat_id")),
            str(row.get("message_id") or "—"),
            glyph,
            _preview(str(row.get("message_url") or row.get("canonical_url")
                         or row.get("error") or ""), 110),
        )
    ch.console.print(table)
    ch.console.print(f"\n  [dim]{len(rows)} post(s) ·[/dim] [cyan]{CMD} verify[/cyan] "
                     "[dim]re-checks them on Telegram[/dim]")
