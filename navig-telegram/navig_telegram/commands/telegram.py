"""
Telegram management commands.

Provides:
- session management
- status checks
- direct send/resolve helper for gateway smoke tests
"""

import json
import logging
from datetime import datetime

import typer

from navig import console_helper as ch

logger = logging.getLogger(__name__)

telegram_app = typer.Typer(help="Telegram bot management")
sessions_app = typer.Typer(help="Session management")
telegram_app.add_typer(sessions_app, name="sessions")

# Attach the MTProto user-account "Telegram Manager" commands (login/dialogs/history/
# search/move/forward/dedupe/rename/links) onto the same `telegram` command group.
from navig_telegram.commands._telegram_mtproto import register as _register_mtproto  # noqa: E402

_register_mtproto(telegram_app)


# The transport lives in `navig.telegram.api` — core (checkins, habit, body, gateway,
# notify_operator) sends through that module, so the CLI can live here without core
# following it. Only the PUBLIC names are imported: a plugin must never reach into core's
# private symbols (test_plugins_do_not_import_core_privates enforces that). The private
# spellings are aliased locally, because this module's own commands and dotted-path patches
# in the core tests still use them.
from navig.telegram.api import (  # noqa: F401  (re-exported for command-module callers)
    api_call,
    load_telegram_token,
    resolve_chat_id,
    telegram_send,
)

_api_call = api_call
_load_telegram_token = load_telegram_token
_resolve_chat_id = resolve_chat_id


@telegram_app.command("send")
def send_message(
    target: str = typer.Argument(..., help="Target chat id or @username"),
    message: str = typer.Option(..., "--message", "-m", help="Message to send"),
    parse_mode: str = typer.Option("Markdown", "--parse-mode", help="Telegram parse mode"),
    resolve_only: bool = typer.Option(False, "--resolve-only", help="Resolve target without sending"),
    kind: str = typer.Option(
        None, "--kind",
        help="File it as this notification type (see `navig notify types`): kept in the Feed "
             "and sent to Telegram only while that type's Telegram switch is on",
    ),
):
    """Send a Telegram message using the configured bot token.

    A message to the operator's own chat is a NAVIG message: it is also kept in the Feed
    (NAVIG OS). With ``--kind`` it follows that type's switches; without, it is sent
    exactly as before and only a copy is recorded.
    """
    if not resolve_only and _to_feed(target, kind):
        _send_via_feed(target, message, parse_mode, kind)
        return
    try:
        chat_id = telegram_send(
            target=target,
            message=message,
            parse_mode=parse_mode,
            resolve_only=resolve_only,
        )
    except RuntimeError as exc:
        ch.error(str(exc))
        raise typer.Exit(1) from None
    except Exception as exc:  # noqa: BLE001
        ch.error(f"Telegram send failed: {exc}")
        raise typer.Exit(1) from None

    if resolve_only:
        ch.success(f"Resolved: {target} -> {chat_id}")
    else:
        ch.success(f"Message sent to {chat_id}")


def _feed_api():
    """``(publish_sync, split_title, feed, operator_chat)`` on a core with the Feed, else None."""
    try:
        from navig.messaging.notify_operator import resolve_operator_chat_id
        from navig.notify import feed
        from navig.notify.publish import publish_sync, split_title
    except ImportError:
        return None
    try:
        operator = str(resolve_operator_chat_id() or "").strip()
    except Exception:  # noqa: BLE001
        operator = ""
    return publish_sync, split_title, feed, operator


def _to_feed(target: str, kind: str | None) -> bool:
    api = _feed_api()
    if api is None:
        return False
    return bool(kind) or (bool(api[3]) and str(target).strip() == api[3])


def _send_via_feed(target: str, message: str, parse_mode: str, kind: str | None) -> None:
    publish_sync, split_title, feed, _operator = _feed_api()
    title, body = split_title(message)
    box: dict = {}

    def _telegram() -> bool:
        box["chat"] = telegram_send(target=target, message=message, parse_mode=parse_mode)
        return True

    if kind:
        from navig.notify.types import TYPE_KEYS

        if kind not in TYPE_KEYS:
            ch.error(f"Unknown notification type {kind!r}.", "Run `navig notify types` to see them.")
            raise typer.Exit(1)
        res = publish_sync(kind, title or kind, body, telegram=_telegram)
        tg = next((c for c in res.get("channels", []) if c["channel"] == "telegram"), None)
        if tg is None:
            ch.success(f"Filed in NAVIG OS (Telegram is off for {kind}).")
            return
        if not tg["ok"]:
            ch.error(f"Telegram send failed: {tg.get('detail', '')}")
            raise typer.Exit(1)
        ch.success(f"Message sent to {box.get('chat')} and filed in NAVIG OS")
        return

    # No --kind: exactly the old send (no switch can stop it), plus a copy in the Feed.
    try:
        _telegram()
    except RuntimeError as exc:
        ch.error(str(exc))
        raise typer.Exit(1) from None
    except Exception as exc:  # noqa: BLE001
        ch.error(f"Telegram send failed: {exc}")
        raise typer.Exit(1) from None
    try:
        feed.append("custom", title or "Message", body,
                    data={"delivered": [{"channel": "telegram", "ok": True}]})
    except Exception:  # noqa: BLE001 — the message went out; the copy is a bonus
        pass
    ch.success(f"Message sent to {box.get('chat')}")


@telegram_app.command("briefings")
def telegram_briefings(
    state: str = typer.Argument(None, help="on | off (omit to show the status)"),
    morning: bool = typer.Option(False, "--morning", help="Only the morning card"),
    evening: bool = typer.Option(False, "--evening", help="Only the evening card"),
    at: str = typer.Option(None, "--time", help="Send time HH:MM (with --morning or --evening)"),
    days: str = typer.Option(None, "--days", help="weekdays | daily | 0,1,2… (Monday = 0)"),
    json_out: bool = typer.Option(False, "--json", help="Print machine-readable output"),
):
    """The morning and evening briefing cards: on/off, time, days.

      navig telegram briefings                          # status
      navig telegram briefings off                      # both cards off
      navig telegram briefings on --evening             # just the evening card
      navig telegram briefings --morning --time 07:30
      navig telegram briefings --days daily

    The Briefings Telegram extension (/extensions) switches both off at once; these
    switches pick one card. Changes apply within a minute, without a restart.
    """
    from navig.config import get_config_manager
    from navig.core.coerce import coerce_bool
    from navig.telegram import briefing_cards as bc

    kinds = [k for k, picked in (("morning", morning), ("evening", evening)) if picked] or list(bc.KINDS)
    cm = get_config_manager()
    changed = False
    if at is not None:
        if len(kinds) != 1:
            ch.error("--time needs --morning or --evening")
            raise typer.Exit(1)
        parsed = bc.parse_time(at, None)
        if parsed is None:
            ch.error(f"Bad --time '{at}'", "Expected HH:MM, e.g. 07:30")
            raise typer.Exit(1)
        cm.set_global(f"briefings.{kinds[0]}.time", parsed.strftime("%H:%M"))
        changed = True
    if days is not None:
        cm.set_global("briefings.days", days.strip())
        changed = True
    if state is not None:
        if state.strip().lower() not in ("on", "off", "true", "false", "1", "0", "yes", "no"):
            ch.error("state must be on or off")
            raise typer.Exit(1)
        on = coerce_bool(state, default=True)
        for kind in kinds:
            cm.set_global(f"briefings.{kind}.enabled", on)
        changed = True

    st = bc.status()
    if json_out:
        print(json.dumps(st))
        return
    if changed:
        ch.success("Briefings updated.")
    day_names = {0: "Mon", 1: "Tue", 2: "Wed", 3: "Thu", 4: "Fri", 5: "Sat", 6: "Sun"}
    table = ch.Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Card", no_wrap=True)
    table.add_column("State", no_wrap=True)
    table.add_column("Time", no_wrap=True)
    table.add_column("Days")
    for kind in bc.KINDS:
        table.add_row(
            kind,
            "[green]● on[/green]" if st[kind]["enabled"] else "[dim]○ off[/dim]",
            st[kind]["time"],
            " ".join(day_names[d] for d in st["days"]),
        )
    ch.console.print(table)
    if not st["extension"]:
        ch.dim("The Briefings extension is off — turn it on: navig telegram extensions enable briefings")


@telegram_app.command("tidy")
def telegram_tidy(
    now: bool = typer.Option(False, "--now", help="Sweep now instead of waiting for the night"),
    dry_run: bool = typer.Option(False, "--dry-run", help="With --now: count, delete nothing"),
    kinds: bool = typer.Option(False, "--kinds", help="Per-kind table: what is swept, what is kept"),
    keep: list[str] = typer.Option(None, "--keep", help="Never sweep this kind (repeatable)"),
    sweep_kind: list[str] = typer.Option(None, "--sweep", help="Sweep this kind again (repeatable)"),
    hour: int = typer.Option(None, "--hour", min=0, max=23, help="Run after this hour (local)"),
    on: bool = typer.Option(None, "--on/--off", help="Turn the daily tidy on or off"),
    system: bool = typer.Option(
        None,
        "--system/--no-system",
        help="Sweep SYSTEM cards (approval, config health, briefing, status, spaces, OCR) daily",
    ),
    system_hour: int = typer.Option(
        None, "--system-hour", min=0, max=23, help="System-card sweep hour (local)"
    ),
    json_out: bool = typer.Option(False, "--json", help="Print machine-readable output"),
):
    """Clear yesterday's routine messages from the bot's chat, every night.

    Check-in cards, reminders, sparks, greetings, briefings and receipts are removed
    after telegram.daily_clean.hour, so each morning starts clean. Alerts and AI
    answers stay. Only message ids (and their kind) are kept — never their text.

    SYSTEM cards (approval prompts, config-health notices, System Briefing,
    /status, /plans, OCR bubbles) have their OWN switch, telegram.system_cleanup,
    ON by default: they leave the chat the next morning even while the routine
    tidy below stays off. Your own messages and the agent's replies are never
    touched by either switch.

      navig telegram tidy                       # status
      navig telegram tidy --kinds               # what each kind is, and whether it is swept
      navig telegram tidy --keep greeting       # leave greetings in the chat
      navig telegram tidy --sweep greeting      # sweep them again
      navig telegram tidy --hour 6 --on         # run after 06:00
      navig telegram tidy --system/--no-system  # system cards on/off
      navig telegram tidy --system-hour 4       # system cards leave after 04:00
      navig telegram tidy --now [--dry-run]     # sweep right away
    """
    import asyncio
    from collections import Counter

    from navig.telegram import chat_tidy
    from navig.telegram.deletions import DirectBotChannel

    changed = False
    try:
        for k in keep or []:
            chat_tidy.set_keep(k.strip().lower(), True)
            changed = True
        for k in sweep_kind or []:
            chat_tidy.set_keep(k.strip().lower(), False)
            changed = True
    except ValueError as exc:
        ch.error(str(exc))
        raise typer.Exit(1) from exc
    if hour is not None:
        chat_tidy.set_hour(hour)
        changed = True
    if on is not None:
        chat_tidy.set_enabled(on)
        changed = True
    if system is not None:
        chat_tidy.set_system_enabled(system)
        changed = True
    if system_hour is not None:
        chat_tidy.set_system_hour(system_hour)
        changed = True

    cfg = chat_tidy.settings(fresh=True)
    if not now:
        entries = chat_tidy.read_ledger(chat_tidy.ledger_path())
        days = Counter(datetime.fromtimestamp(e["t"]).date().isoformat() for e in entries)
        by_kind = chat_tidy.pending_by_kind(entries)
        if json_out:
            print(json.dumps(
                {**cfg, "last_sweep": chat_tidy.last_sweep_day(), "pending": dict(days),
                 "pending_by_kind": by_kind,
                 "kinds": {k: {"label": label, "kept": k in cfg["keep_kinds"]}
                           for k, label in chat_tidy.KINDS.items()}},
                # routine_types / keep_kinds are frozensets — json cannot encode a set.
                default=lambda o: sorted(o) if isinstance(o, (set, frozenset)) else str(o),
            ))
            return
        if changed:
            ch.success("Daily tidy updated.")
        if kinds or keep or sweep_kind:
            table = ch.Table(box=None, show_header=True, padding=(0, 2))
            table.add_column("Kind", no_wrap=True)
            table.add_column("Tomorrow", no_wrap=True)
            table.add_column("Waiting", no_wrap=True, justify="right")
            table.add_column("What it is")
            for k, label in chat_tidy.KINDS.items():
                kept = k in cfg["keep_kinds"]
                table.add_row(
                    k,
                    "[yellow]kept[/yellow]" if kept else "[green]swept[/green]",
                    str(by_kind.get(k, 0)) if by_kind.get(k) else "[dim]—[/dim]",
                    label,
                )
            ch.console.print(table)
            ch.dim("\nkeep one with  navig telegram tidy --keep <kind>  ·  "
                   "alerts and AI answers are never swept")
            return
        table = ch.Table(box=None, show_header=False, padding=(0, 2))
        table.add_column("key", style="dim", no_wrap=True)
        table.add_column("value")
        state = "[green]● on[/green]" if cfg["enabled"] else "[dim]○ off[/dim]"
        table.add_row("Daily tidy", state)
        table.add_row("Runs after", f"{cfg['hour']:02d}:00 local")
        table.add_row("Clears", "routine only" if cfg["scope"] == "routine" else "every bot message")
        table.add_row("Keeps", ", ".join(sorted(cfg["keep_kinds"])) or "[dim]nothing — every kind is swept[/dim]")
        sys_state = "[green]● on[/green]" if cfg["system_enabled"] else "[dim]○ off[/dim]"
        table.add_row("System cards", f"{sys_state} · after {cfg['system_hour']:02d}:00")
        table.add_row(
            "",
            "approval · config health · briefing · status · spaces · OCR",
        )
        table.add_row("Last sweep", chat_tidy.last_sweep_day() or "never")
        pending = ", ".join(f"{d}: {n}" for d, n in sorted(days.items())) or "nothing recorded"
        table.add_row("Recorded", pending)
        ch.console.print(table)
        if not cfg["enabled"]:
            ch.info("Turn routine tidy on: navig telegram tidy --on")
        else:
            ch.dim("per kind: navig telegram tidy --kinds")
        if not cfg["system_enabled"]:
            ch.info("System cards stay in the chat: navig telegram tidy --system to sweep them daily")
        return

    bot = DirectBotChannel.resolve()
    if bot is None:
        ch.error("Telegram bot token missing. Configure with: navig init")
        raise typer.Exit(1)
    res = asyncio.run(chat_tidy.sweep(bot._api_call, dry_run=dry_run))
    if json_out:
        print(json.dumps(res.__dict__))
    if res.busy:
        ch.error("Another sweep is running (or the ledger is busy) — try again in a moment")
        raise typer.Exit(1)
    if not dry_run and not res.failed:
        chat_tidy.mark_swept(datetime.now().date().isoformat())
    if json_out:
        raise typer.Exit(1 if res.failed else 0)
    verb = "Would delete" if dry_run else "Deleted"
    ch.success(f"{verb} {res.deleted} message(s) · kept {res.kept} from today")
    if res.spared:
        ch.dim(f"{res.spared} left in the chat — kinds you keep ({', '.join(sorted(cfg['keep_kinds']))})")
    if res.expired:
        ch.warning(f"{res.expired} older than 48 h — Telegram no longer lets a bot remove those")
    if res.failed:
        ch.error(f"{res.failed} could not be deleted — kept for the next sweep")
        raise typer.Exit(1)


def _session_manager(*, timeout_days: int | None = None):
    """Return the Telegram session manager, or exit non-zero saying why.

    Five commands carried this import guard verbatim, and every one printed
    "Session management not available" and exited 0 — so a script could not tell
    "no sessions" from "the module that manages them is missing".
    """
    try:
        from navig.gateway.channels.telegram_sessions import (
            SessionManager,
            get_session_manager,
        )
    except ImportError as exc:
        ch.error("Cannot manage sessions: the Telegram session module is unavailable")
        ch.info("  This build may be missing the gateway channels package.")
        raise typer.Exit(1) from exc

    if timeout_days is not None:
        return SessionManager(session_timeout_days=timeout_days)
    return get_session_manager()


def _require_session(manager, session_key: str):
    """Return the named session, or exit non-zero.

    The lookup loop was copy-pasted, and both copies reported "Session not found"
    at exit 0 — the same shape `navig vault disable` had.
    """
    for session in manager.list_sessions():
        if session.session_key == session_key:
            return session
    ch.error(f"Session not found: {session_key}")
    ch.info("  List them with: navig telegram sessions list")
    raise typer.Exit(1)


@sessions_app.command("list")
def list_sessions(
    json_output: bool = typer.Option(False, "--json", help="Output as JSON"),
):
    """List all active Telegram sessions."""
    manager = _session_manager()
    sessions = manager.list_sessions()

    if json_output:
        data = [s.to_dict() for s in sessions]
        ch.raw_print(json.dumps(data, indent=2, default=str))
        return

    if not sessions:
        ch.info("No active sessions")
        return

    table = ch.Table(title="Telegram Sessions")
    table.add_column("Type", style="cyan")
    table.add_column("User/Group", style="yellow")
    table.add_column("Username", style="green")
    table.add_column("Messages", style="magenta")
    table.add_column("Last Active", style="white")

    for session in sessions:
        session_type = "Group" if session.is_group else "DM"
        identifier = str(session.chat_id if session.is_group else session.user_id)

        try:
            last = datetime.fromisoformat(session.last_active)
            last_str = last.strftime("%Y-%m-%d %H:%M")
        except Exception:
            last_str = session.last_active[:16]

        table.add_row(
            session_type,
            identifier,
            session.username or "-",
            str(session.message_count),
            last_str,
        )

    ch.console.print(table)
    ch.dim(f"\nTotal: {len(sessions)} sessions")


@sessions_app.command("show")
def show_session(
    session_key: str = typer.Argument(..., help="Session key (e.g., telegram:user:123)"),
    messages: int = typer.Option(10, "--messages", "-n", help="Number of messages to show"),
):
    """Show details of a specific session."""
    manager = _session_manager()
    session = _require_session(manager, session_key)

    ch.info(f"Session: {session.session_key}")
    ch.console.print()
    ch.console.print(f"  User ID: {session.user_id}")
    ch.console.print(f"  Chat ID: {session.chat_id}")
    ch.console.print(f"  Username: {session.username or '-'}")
    ch.console.print(f"  Type: {'Group' if session.is_group else 'DM'}")
    ch.console.print(f"  Created: {session.created_at[:16]}")
    ch.console.print(f"  Last Active: {session.last_active[:16]}")
    ch.console.print(f"  Message Count: {session.message_count}")
    ch.console.print()

    # Show recent messages
    if session.messages:
        ch.info(f"Recent Messages (last {messages}):")
        for msg in session.messages[-messages:]:
            role_icon = "👤" if msg.role == "user" else "🤖"
            content = msg.content[:80] + "..." if len(msg.content) > 80 else msg.content
            ch.console.print(f"  {role_icon} {content}")


@sessions_app.command("clear")
def clear_session(
    session_key: str = typer.Argument(..., help="Session key to clear"),
    force: bool = typer.Option(False, "--force", "-f", help="Skip confirmation"),
):
    """Clear a session's message history."""
    manager = _session_manager()
    session = _require_session(manager, session_key)

    if not force:
        confirm = typer.confirm(
            f"Clear {session.message_count} messages from {session.session_key}?"
        )
        if not confirm:
            return

    manager.clear_session(session.chat_id, session.user_id, session.is_group)
    ch.success(f"Session cleared: {session_key}")


@sessions_app.command("delete")
def delete_session(
    session_key: str = typer.Argument(..., help="Session key to delete"),
    force: bool = typer.Option(False, "--force", "-f", help="Skip confirmation"),
):
    """Delete a session completely."""
    manager = _session_manager()

    if not force:
        confirm = typer.confirm(f"Delete session {session_key}? This cannot be undone.")
        if not confirm:
            return

    if not manager.delete_session(session_key):
        # It used to print "✓ Session deleted" for a key that never existed —
        # the manager no-ops silently on an unknown key.
        ch.error(f"Session not found: {session_key}")
        ch.info("  List them with: navig telegram sessions list")
        raise typer.Exit(1)
    ch.success(f"Session deleted: {session_key}")


@sessions_app.command("prune")
def prune_sessions(
    days: int = typer.Option(7, "--days", "-d", help="Days of inactivity threshold"),
    force: bool = typer.Option(False, "--force", "-f", help="Skip confirmation"),
):
    """Remove inactive sessions."""
    manager = _session_manager(timeout_days=days)
    sessions = manager.list_sessions()

    # Count sessions that would be pruned
    from datetime import timedelta

    cutoff = datetime.now() - timedelta(days=days)
    to_prune = []

    for s in sessions:
        try:
            last = datetime.fromisoformat(s.last_active)
            if last < cutoff:
                to_prune.append(s)
        except Exception:  # noqa: BLE001
            # In cases of deeply corrupted or legacy metadata, forcefully
            # prune the session to prevent permanent retention leaks.
            to_prune.append(s)

    if not to_prune:
        ch.info(f"No sessions inactive for more than {days} days")
        return

    ch.info(f"Found {len(to_prune)} inactive sessions:")
    for s in to_prune[:5]:
        ch.console.print(f"  - {s.session_key} (last: {s.last_active[:10]})")
    if len(to_prune) > 5:
        ch.console.print(f"  ... and {len(to_prune) - 5} more")

    if not force:
        confirm = typer.confirm("Delete these sessions?")
        if not confirm:
            return

    removed = manager.prune_inactive()
    ch.success(f"Removed {removed} inactive sessions")


@telegram_app.command("status")
def telegram_status():
    """Show Telegram bot status."""
    from navig.config import get_config_manager
    from navig.messaging.secrets import resolve_telegram_bot_token, resolve_telegram_uid

    cm = get_config_manager()
    config = cm._load_global_config()

    tg_config = config.get("telegram", {})

    ch.info("Telegram Bot Status")
    ch.console.print()

    # Use the full resolution chain: vault → env → ~/.navig/.env → config.yaml
    token = resolve_telegram_bot_token(config)
    if token:
        # Show a masked hint so the user can verify it's the right token
        hint = token[:6] + "..." + token[-4:] if len(token) > 12 else "***"
        ch.console.print(f"  [green]✓[/green] Bot token configured ({hint})")
    else:
        ch.console.print("  [red]✗[/red] Bot token missing")
        ch.dim("    Configure with: navig init")
        # The user account is independent of the bot: render it anyway.
        ch.console.print()
        if not _render_user_account_status():
            raise typer.Exit(1)
        return

    uid = resolve_telegram_uid(config)
    if uid:
        ch.console.print(f"  [green]✓[/green] Owner UID configured ({uid})")
    else:
        ch.console.print("  [dim]○ Owner UID not set[/dim]")
        ch.dim("    Configure with: navig vault set telegram.user_id <your-uid>")

    allowed = tg_config.get("allowed_users", [])
    ch.console.print(f"  Users: {len(allowed)} allowed")

    groups = tg_config.get("allowed_groups", [])
    ch.console.print(f"  Groups: {len(groups)} allowed")

    # Session stats
    try:
        from navig.gateway.channels.telegram_sessions import get_session_manager

        manager = get_session_manager()
        sessions = manager.list_sessions()
        ch.console.print(f"  Sessions: {len(sessions)} active")
    except Exception as exc:  # noqa: BLE001
        logger.debug("Telegram session status unavailable: %s", exc)

    ch.console.print()
    account_ok = _render_user_account_status()
    ch.console.print()
    ch.info("Start bot with: navig gateway start")
    if not account_ok:
        raise typer.Exit(1)


def _render_user_account_status() -> bool:
    """The MTProto half of `navig telegram status`.

    Two transports share this command name; the bot half used to be the only one
    that rendered, because Typer keeps the last registration and the MTProto
    command was registered first. That left the user-account state invisible —
    including the case where the vault engine is missing and every credential
    reads as unset, which then looks like "you never logged in".

    Returns False only for a session that exists but is not authorized — a broken
    state scripts must see as a non-zero exit. Unconfigured is not a failure.
    """
    from navig.telegram import status as tgstatus

    st = tgstatus.collect()
    ch.info("Telegram User Account (MTProto)")
    ch.console.print()
    ok, bad, dim = "[green]✓[/green]", "[red]✗[/red]", "[dim]○[/dim]"

    ch.console.print(f"  {ok if st['telethon'] else bad} telethon "
                     f"{'installed' if st['telethon'] else 'NOT installed'}")

    if st["vault_error"]:
        ch.console.print(f"  {bad} vault engine unavailable — {st['vault_error']}")
        ch.dim("    Credentials are probably intact; install the engine rather "
               "than re-running `navig telegram setup`.")
        return True

    if not st["credentials"]:
        ch.console.print(f"  {dim} api credentials not set")
        ch.dim("    Configure with: navig telegram setup")
        return True
    ch.console.print(f"  {ok} api credentials configured")

    if not st["logged_in"]:
        ch.console.print(f"  {dim} not logged in")
        ch.dim("    Log in with: navig telegram login <phone>")
        return True

    me = tgstatus.probe_account()
    if me:
        ch.console.print(f"  {ok} logged in as "
                         f"{me.get('username') or me.get('name')} (id {me['id']})")
        return True

    # A session that exists but is not authorized is broken, and every
    # command downstream fails on it — so say so rather than showing a tick.
    ch.console.print(f"  {bad} session present but NOT authorized — re-login")
    return False


# ── Extensions: switch bot features on and off ───────────────────────────────
# Scoped to `navig telegram` rather than `navig store` on purpose: the store hub
# lists ~46 INSTALLABLES (plugins, skills, MCP, connectors) and "what does my bot
# do" is a different question at a different scope. `navig modules` is deprecated
# in favour of the store, so it is not the home either. Same underlying key
# (`modules.overrides`) as every other surface, so nothing can diverge.

extensions_app = typer.Typer(help="Turn Telegram bot features on or off")
telegram_app.add_typer(extensions_app, name="extensions")


def _ext_resolve(name: str):
    """Resolve id, label or an owned command name to an extension.

    Accepting all three is not a nicety: ids carry a ``tg:`` prefix, and someone
    reading "Habits" in the table will type ``habits``.
    """
    from navig.gateway.channels import telegram_extensions as tx

    needle = name.strip().lower().lstrip("/")
    ext = tx.get(needle)
    if ext is not None:
        return ext
    for candidate in tx.all_extensions():
        # The list shows the label in the operator's language, so accept that too.
        labels = {candidate.label.lower(), tx.ext_label(candidate).lower()}
        if needle in labels or needle in candidate.commands:
            return candidate
    return None


def _ext_not_found(name: str) -> None:
    from navig.gateway.channels import telegram_extensions as tx

    ch.error(f"No extension matches '{name}'.")
    ch.dim("Known: " + ", ".join(e.id for e in tx.all_extensions()))
    raise typer.Exit(1)


@extensions_app.command("list")
def telegram_extensions_list(
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
) -> None:
    """Show every Telegram extension and whether it is on."""
    from navig.gateway.channels.telegram_extensions import list_extensions

    payload = list_extensions()
    if as_json:
        ch.emit_json(payload)
        return

    rows = payload["extensions"]
    counts = payload["counts"]

    table = ch.Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Extension", style="bold", no_wrap=True)
    table.add_column("State", no_wrap=True)
    table.add_column("Commands", style="dim", no_wrap=True)
    # Exactly one wrappable column, so a narrow terminal degrades here instead of
    # truncating the short columns that carry the answer.
    table.add_column("What it does")

    for ext in rows:
        if ext["enabled"]:
            state = "[green]● on[/green]"
        else:
            state = "[dim]○ off[/dim]"
        if ext.get("running") is False:
            state = "[yellow]◐ all commands off[/yellow]"
        # Two, not three: at the real 120-col PowerShell width a third command
        # pushed the one wrappable column down to ~29 chars and every
        # description wrapped to three lines.
        cmds = ext["commands"]
        shown = " ".join(f"/{c}" for c in cmds[:2])
        if len(cmds) > 2:
            shown += f"  +{len(cmds) - 2}"
        table.add_row(
            f"{ext['label']}  [dim]{ext['key']}[/dim]",
            state,
            shown or "[dim]—[/dim]",
            ext["description"],
        )

    ch.console.print(table)
    ch.console.print()
    first_off = next((e["key"] for e in rows if not e["enabled"]), None)
    verb = "enable" if first_off else "disable"
    example = first_off or (rows[0]["key"] if rows else "habits")
    ch.dim(
        f"{counts['on']} of {counts['total']} on  ·  flip one: "
        f"navig telegram extensions {verb} {example}  ·  on your phone: /extensions"
    )


@extensions_app.command("enable")
def telegram_extensions_enable(
    name: str = typer.Argument(..., help="Extension id, label or one of its commands"),
) -> None:
    """Switch a Telegram extension on."""
    _ext_set(name, True)


@extensions_app.command("disable")
def telegram_extensions_disable(
    name: str = typer.Argument(..., help="Extension id, label or one of its commands"),
) -> None:
    """Switch a Telegram extension off."""
    _ext_set(name, False)


def _ext_apply_via_daemon(module_id: str, enabled: bool) -> bool:
    """Toggle through the running daemon so the change is LIVE. False if it isn't up.

    `navig.core.Config` loads once per process, so a write from this CLI would not
    reach a daemon that is already running — its in-memory config never re-reads.
    Handing the toggle to the daemon instead makes it take effect immediately AND
    lets it re-publish the "/" autocomplete. Same resolution order as
    `navig.scheduler.habit_store` (gateway HTTP while the daemon runs → local
    write when it does not); returns False on ANY failure so the caller falls back.
    """
    try:
        import json as _json
        import urllib.request
        from pathlib import Path

        from navig.platform.paths import config_dir

        gw = Path(config_dir()) / "gateway.json"
        if not gw.exists():
            return False
        base = str(_json.loads(gw.read_text(encoding="utf-8")).get("url", "")).rstrip("/")
        if not base:
            return False
        req = urllib.request.Request(
            f"{base}/api/deck/social/telegram/extensions",
            data=_json.dumps({"id": module_id, "enabled": enabled}).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=2.5) as resp:  # noqa: S310 — loopback URL from our own handshake file
            body = _json.loads(resp.read().decode("utf-8"))
        return bool(isinstance(body, dict) and body.get("ok"))
    except Exception:  # noqa: BLE001
        return False


def _ext_set(name: str, enabled: bool) -> None:
    from navig.modules.registry import get_registry

    ext = _ext_resolve(name)
    if ext is None:
        _ext_not_found(name)
        return

    live = _ext_apply_via_daemon(ext.module_id, enabled)
    if not live and not get_registry().set_enabled(ext.module_id, enabled):
        ch.error(f"Could not change {ext.label}.")
        raise typer.Exit(1)

    if enabled:
        ch.success(f"{ext.label} on")
        if ext.commands:
            ch.dim("  " + " ".join(f"/{c}" for c in sorted(ext.commands)) + " are back.")
    else:
        ch.success(f"{ext.label} off")
        if ext.commands:
            ch.dim(
                "  " + " ".join(f"/{c}" for c in sorted(ext.commands))
                + " are hidden from the bot."
            )
        for line in ext.about:
            ch.dim(f"  {line}")
    ch.dim(
        f"  Back on: navig telegram extensions {'disable' if enabled else 'enable'} "
        f"{ext.id}  ·  on your phone: /extensions"
    )
    # Say WHICH happened. "Applied" and "will apply on restart" are different
    # facts, and reporting the wrong one is how a toggle looks broken.
    if live:
        ch.dim("  Applied to the running bot now.")
    else:
        ch.dim("  Saved. The bot picks it up when the daemon next starts.")


@extensions_app.command("info")
def telegram_extensions_info(
    name: str = typer.Argument(..., help="Extension id, label or one of its commands"),
) -> None:
    """Show what one extension owns and what switching it off does."""
    from navig.gateway.channels.telegram_extensions import is_enabled

    ext = _ext_resolve(name)
    if ext is None:
        _ext_not_found(name)
        return

    on = is_enabled(ext.id)
    ch.info(f"{ext.label}  ({ext.module_id})")
    ch.console.print(f"  {ext.description}")
    ch.console.print()
    ch.console.print("  State      " + ("[green]● on[/green]" if on else "[dim]○ off[/dim]"))
    if ext.commands:
        ch.console.print("  Commands   " + " ".join(f"/{c}" for c in sorted(ext.commands)))
    if ext.callback_prefixes:
        ch.console.print("  Buttons    " + " ".join(ext.callback_prefixes))
    if ext.reply_actions:
        ch.console.print("  Keywords   " + " ".join(sorted(ext.reply_actions)))
    if ext.about:
        ch.console.print()
        ch.console.print("  Switching it off")
        for line in ext.about:
            ch.console.print(f"    · {line}")

