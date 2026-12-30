"""`navig distribution vacation` — what vacation mode has taken in and what it wants."""

from __future__ import annotations

import json
from datetime import date
from typing import Annotated, Any

import typer
from rich.table import Table

from navig import console_helper as ch

from .. import vacation as mode
from .distribution import _emit, distribution_app

vacation_app = typer.Typer(
    help="Vacation mode: intake every message, draft the replies, send nothing unsaid.",
    no_args_is_help=True,
)
distribution_app.add_typer(vacation_app, name="vacation")

CMD = "navig distribution vacation"


def _fail(exc: BaseException) -> None:
    """Report a failure and end the command non-zero.

    Printing an error and returning would exit 0: a script that pipes this CLI would
    believe a failed import worked. The exit lives here so no call site can forget it.
    """
    ch.error(str(exc))
    raise typer.Exit(1)


@vacation_app.command("status")
def vacation_status(
    json_output: Annotated[bool, typer.Option("--json", help="Machine-readable output")] = False,
) -> None:
    """Whether it is on, whether it is quiet, and how much of today's allowance is left."""
    cfg = mode.config()
    usage = mode.usage()
    pending = len(mode.inbox(limit=500))
    payload = {"config": cfg, "usage": usage, "pending": pending}
    if json_output:
        _emit(payload, json_output)
        return
    ch.header("Vacation mode")
    ch.info(f"{'on' if cfg['enabled'] else 'off'} · digest at {cfg['digest_at']} · "
            f"quiet {cfg['quiet_hours']['start']}–{cfg['quiet_hours']['end']} "
            f"({cfg['quiet_hours']['timezone']})")
    ch.info(f"today: {usage['sent']}/{usage['cap']} answered · "
            f"{'quiet now' if usage['quiet'] else 'awake'} · {pending} waiting")
    if not cfg["enabled"]:
        ch.info(f"turn it on with: {CMD} enable")


@vacation_app.command("enable")
def vacation_enable() -> None:
    """Turn intake on. Drafting starts immediately; nothing is sent without approval."""
    cfg = mode.save_config(enabled=True)
    ch.success(f"vacation mode on · daily cap {cfg['daily_cap']}")


@vacation_app.command("disable")
def vacation_disable() -> None:
    """Stop drafting. Messages already stored stay stored."""
    mode.save_config(enabled=False)
    ch.success("vacation mode off")


@vacation_app.command("quiet")
def vacation_quiet(
    start: Annotated[str, typer.Option("--start", help="HH:MM, local to --timezone")] = "",
    end: Annotated[str, typer.Option("--end", help="HH:MM, may wrap midnight")] = "",
    timezone_name: Annotated[str, typer.Option("--timezone", help="IANA zone")] = "",
) -> None:
    """Set the hours in which nothing is sent at all."""
    try:
        cfg = mode.save_config(quiet_start=start or None, quiet_end=end or None,
                               timezone_name=timezone_name or None)
    except Exception as exc:  # ValueError, ZoneInfoNotFoundError
        _fail(exc)
        raise typer.Exit(1)
    quiet = cfg["quiet_hours"]
    ch.success(f"quiet {quiet['start']}–{quiet['end']} ({quiet['timezone']})")


@vacation_app.command("cap")
def vacation_cap(
    daily: Annotated[int, typer.Option("--daily", help="Messages answered per day")] = 20,
) -> None:
    """Bound how many conversations a day can consume."""
    try:
        cfg = mode.save_config(daily_cap=daily)
    except Exception as exc:
        _fail(exc)
        raise typer.Exit(1)
    ch.success(f"daily cap {cfg['daily_cap']}")


@vacation_app.command("intake")
def vacation_intake(
    text: Annotated[str, typer.Option("--text", help="The message body")],
    sender: Annotated[str, typer.Option("--sender", help="Display name")] = "",
    chat: Annotated[str, typer.Option("--chat", help="Platform chat id")] = "",
    identity: Annotated[str, typer.Option("--identity", help="Directory identity (telegram id)")] = "",
    account: Annotated[str, typer.Option("--account", help="Our account it arrived on")] = "",
    intent: Annotated[str, typer.Option("--intent", help="Override the classification")] = "",
    json_output: Annotated[bool, typer.Option("--json", help="Machine-readable output")] = False,
) -> None:
    """Store one inbound message and draft the reply it deserves."""
    try:
        row = mode.intake(text, sender=sender, chat_id=chat, identity=identity,
                          account=account, intent=intent or None)
    except Exception as exc:
        _fail(exc)
        raise typer.Exit(1)
    if json_output:
        _emit(row, json_output)
        return
    ch.success(f"{row['id']} · {row['intent']} ({row['confidence']:.2f}) · {row['state']}")
    if row["draft_text"]:
        ch.info(row["draft_text"])


@vacation_app.command("queue")
def vacation_queue(
    limit: Annotated[int, typer.Option("--limit", help="Rows to show")] = 20,
    json_output: Annotated[bool, typer.Option("--json", help="Machine-readable output")] = False,
) -> None:
    """Messages waiting for a decision, oldest first."""
    rows = mode.inbox(limit=limit)
    if json_output:
        _emit(rows, json_output)
        return
    if not rows:
        ch.info("nothing waiting")
        return
    table = Table(show_header=True, header_style="bold")
    for column in ("id", "intent", "from", "waiting since", "state"):
        table.add_column(column)
    for row in rows:
        table.add_row(row["id"], row["intent"], row["sender"] or row["chat_id"] or "—",
                      row["received_at"][:16].replace("T", " "), row["state"])
    ch.console.print(table)
    ch.info(f"{len(rows)} in the queue · {CMD} show <id> for the draft")


@vacation_app.command("show")
def vacation_show(
    message_id: Annotated[str, typer.Argument(help="Intake message id")],
    json_output: Annotated[bool, typer.Option("--json", help="Machine-readable output")] = False,
) -> None:
    """One message with the draft that is waiting for it."""
    row = get_store_read(message_id)
    if json_output:
        _emit(row, json_output)
        return
    ch.header(f"{row['intent']} · {row['state']}")
    ch.info(f"from {row['sender'] or row['chat_id']} · {row['received_at']}")
    ch.console.print(row["text"])
    if row["draft_text"]:
        ch.info("draft (not sent):")
        ch.console.print(row["draft_text"])
    if row["note"]:
        ch.info(f"note: {row['note']}")


def get_store_read(message_id: str) -> dict[str, Any]:
    from ..store import get_store

    row = get_store()._read_one("SELECT * FROM intake_messages WHERE id = ?", (message_id,))
    if row is None:
        ch.error(f"no intake message {message_id!r}")
        raise typer.Exit(1)
    return dict(row)


@vacation_app.command("send")
def vacation_send_cmd(
    message_id: Annotated[str, typer.Argument(help="Intake message id")],
    by: Annotated[str, typer.Option("--by", help="Who approved it")] = "cli",
    expect_chat: Annotated[str, typer.Option(
        "--expect-chat", help="Whom you mean to reach; a mismatch refuses before sending")] = "",
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Print what would leave, send nothing")] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Machine-readable output")] = False,
) -> None:
    """Deliver one approved draft through the campaign gate. A refusal sends nothing."""
    from .. import vacation_send

    if dry_run:
        row = get_store_read(message_id)
        if row["state"] != "drafted":
            _fail(RuntimeError(f"message is {row['state']}, not waiting for approval"))
            raise typer.Exit(1)
        if json_output:
            _emit({"id": message_id, "to": row["chat_id"], "body": row["draft_text"]}, json_output)
            return
        ch.header(f"would send to {row['sender'] or row['chat_id']}")
        ch.console.print(row["draft_text"])
        return
    try:
        result = vacation_send.deliver(message_id, by=by, expect_chat_id=expect_chat)
    except Exception as exc:
        _fail(exc)
        raise typer.Exit(1)
    if json_output:
        _emit(result, json_output)
        return
    ch.success(f"{message_id} sent · message {result.get('message_id')}")


@vacation_app.command("edit")
def vacation_edit(
    message_id: Annotated[str, typer.Argument(help="Intake message id")],
    text: Annotated[str, typer.Option("--text", help="The words that should leave")],
) -> None:
    """Replace a draft's words; the edited text needs its own press before it sends."""
    try:
        row = mode.edit(message_id, text)
    except Exception as exc:
        _fail(exc)
        raise typer.Exit(1)
    ch.success(f"{row['id']} edited · {row['state']}")
    ch.console.print(row["draft_text"])


@vacation_app.command("sent")
def vacation_sent(
    message_id: Annotated[str, typer.Argument(help="Intake message id")],
    detail: Annotated[str, typer.Option("--detail", help="What was actually sent")] = "",
) -> None:
    """Record that the approved reply went out (the sender calls this, a human may too)."""
    try:
        mode.mark_sent(message_id, detail=detail)
    except Exception as exc:
        _fail(exc)
        raise typer.Exit(1)
    ch.success(f"{message_id} answered")


@vacation_app.command("hand")
def vacation_hand(
    message_id: Annotated[str, typer.Argument(help="Intake message id")],
    reason: Annotated[str, typer.Option("--reason", help="Why a human must answer")],
) -> None:
    """Park a message on the owner's desk instead of answering it."""
    try:
        mode.hand_to_owner(message_id, reason=reason)
    except Exception as exc:
        _fail(exc)
        raise typer.Exit(1)
    ch.success(f"{message_id} → needs owner · {reason}")


@vacation_app.command("digest")
def vacation_digest(
    day: Annotated[str, typer.Option("--day", help="YYYY-MM-DD, defaults to today in the vacation timezone")] = "",
    send: Annotated[bool, typer.Option("--send", help="Also write it into your own Saved Messages")] = False,
    force: Annotated[bool, typer.Option("--force", help="Send even when nothing changed or it is quiet")] = False,
    account: Annotated[str, typer.Option("--account", help="Campaign Telegram session to send through")] = "",
    json_output: Annotated[bool, typer.Option("--json", help="Machine-readable output")] = False,
) -> None:
    """What happened today, by intent and by state, from stored rows only."""
    report = mode.digest(day or None)
    if json_output:
        _emit(report, json_output)
        return
    ch.header(f"Vacation digest · {report['day']}")
    ch.info(f"received {report['received']} · pending {report['pending_owner']}")
    for intent, count in report["by_intent"].items():
        ch.info(f"  {intent}: {count}")
    usage = report["usage"]
    ch.info(f"answered today {usage['sent']}/{usage['cap']}")
    if send:
        import asyncio
        import hashlib

        from .. import telegram_sync

        text = _digest_text(report)
        if not force:
            if not report["config"].get("enabled"):
                ch.info("vacation mode is off — no digest is written; use --force to send anyway")
                return
            if mode.quiet_now():
                ch.info("quiet hours now — no digest is written; use --force to send anyway")
                return
            previous = mode.last_digest()
            if previous.get("fingerprint") == hashlib.sha256(text.encode("utf-8")).hexdigest():
                ch.info(f"nothing changed since {str(previous.get('at'))[:16]} — no digest written")
                return
        fingerprint = hashlib.sha256(text.encode("utf-8")).hexdigest()
        box: dict = {}

        def _to_saved_messages() -> bool:
            try:
                box["sent"] = asyncio.run(telegram_sync.send_to_me(text, account=account))
            except Exception as exc:  # noqa: BLE001 — reported below, like before
                box["error"] = exc
                return False
            return True

        try:  # a core with the Feed: filed in NAVIG OS, Telegram per `vacation_digest`'s switch
            from navig.notify.publish import publish_sync, split_title
        except ImportError:  # an older core: Saved Messages only, as before
            publish_sync = None
        if publish_sync is None:
            _to_saved_messages()
            outcome: dict = {"channels": [{"channel": "telegram", "ok": "sent" in box}]}
        else:
            title, body = split_title(text)
            outcome = publish_sync(
                "vacation_digest", title or "Vacation digest", body,
                telegram=_to_saved_messages, dedupe=f"vacation:{report['day']}:{fingerprint[:16]}",
            )
        tg = next((c for c in outcome.get("channels", []) if c["channel"] == "telegram"), None)
        if tg is not None and not tg["ok"]:
            _fail(box.get("error") or RuntimeError("the digest was not written to Saved Messages"))
            raise typer.Exit(1)
        mode.remember_digest(fingerprint, day=report["day"])
        if tg is None:
            ch.success("digest filed in NAVIG OS (Telegram is off for vacation_digest)")
        else:
            ch.success(f"digest written to your own messages · {(box.get('sent') or {}).get('message_id')}")


def _digest_text(report: dict[str, Any]) -> str:
    """The day in one message: what needs the owner, the mail, then the app testers.

    Vacation mail and tester counts are separate sections: one is replies waiting for a
    press, the other is whether an app may re-apply, and mixing them reported activity
    instead of progress.
    """
    try:
        day = f"{date.fromisoformat(str(report['day'])):%a %d %b}"
    except ValueError:
        day = str(report["day"])
    lines = [f"Vacation digest · {day}"]
    fresh = int(report.get("by_state", {}).get("drafted", 0))
    if fresh:
        noun = "reply awaits" if fresh == 1 else "replies await"
        lines.append(f"{fresh} new {noun} your approval")
    else:
        lines.append("No new replies to approve")
    waiting = report.get("waiting") or {}
    parts = []
    if waiting.get("drafted"):
        parts.append(f"{waiting['drafted']} to approve")
    if waiting.get("needs_owner"):
        parts.append(f"{waiting['needs_owner']} for a person to read")
    if waiting.get("ageing"):
        since = f" (oldest since {waiting['oldest_day']})" if waiting.get("oldest_day") else ""
        parts.append(f"{waiting['ageing']} older than 2 days{since}")
    lines.append("Waiting: " + (" · ".join(parts) or "nothing"))
    usage = report["usage"]
    lines += ["", "Vacation mail",
              f"received {report['received']} · answered {usage['sent']}/{usage['cap']}"
              f"{' · quiet hours now' if usage.get('quiet') else ''}"]
    for intent, count in sorted(report["by_intent"].items(), key=lambda kv: -kv[1]):
        lines.append(f"  {intent}: {count}")
    if report.get("floors"):
        lines += ["", "App testers", *report["floors"]]
    lines += ["", "Nothing was sent to anyone without your press."]
    return "\n".join(lines)


@vacation_app.command("recover")
def vacation_recover() -> None:
    """Turn a send interrupted by a restart into a question, never a second message."""
    report = mode.recover()
    ch.success(f"recovered {report['recovered']} interrupted · "
               f"{report['stale_drafts']} drafts older than a week")


@vacation_app.command("config")
def vacation_config(
    json_output: Annotated[bool, typer.Option("--json", help="Machine-readable output")] = False,
) -> None:
    """The stored configuration, including defaults that were never written."""
    cfg = mode.config()
    if json_output:
        _emit(cfg, json_output)
        return
    ch.console.print(json.dumps(cfg, indent=2))

@vacation_app.command("sync")
def vacation_sync(
    days: Annotated[int, typer.Option("--days", help="How far back to read")] = 7,
    account: Annotated[str, typer.Option("--account", help="Named Telegram account")] = "",
    everyone: Annotated[bool, typer.Option(
        "--everyone", help="Also read chats the campaign knows nothing about (audit only)")] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Machine-readable output")] = False,
) -> None:
    """Read recent personal messages from the campaign's own contacts (never sends).

    The account is a real person's Telegram: family and login codes are not campaign
    data, so only chats the directory already knows are stored. ``--everyone`` exists
    for a one-off audit, not for a schedule.
    """
    import asyncio

    from ..telegram_sync import fetch_recent

    # The switch is the contract: `vacation disable` means a scheduled pass reads nobody's
    # Telegram and drafts nothing. Checked before the fetch, so the account is not opened.
    if not everyone and not mode.config()["enabled"]:
        if not _emit({"skipped": "vacation mode is off", "seen": 0, "stored": 0}, json_output):
            ch.info("vacation mode is off — nothing read (navig distribution vacation enable)")
        return
    try:
        messages = asyncio.run(fetch_recent(days=days, account=account))
    except Exception as exc:  # telethon missing, not logged in, network
        _fail(exc)
        raise typer.Exit(1)
    report = mode.sync(messages, account=account, contacts_only=not everyone)
    if json_output:
        _emit(report, json_output)
        return
    ch.success(f"read {report['seen']} · stored {report['stored']} · "
               f"duplicate {report['duplicate']} · drafted {report['drafted']} · "
               f"not a contact {report['not_a_contact']}")
    if report["unknown"]:
        ch.info(f"{report['unknown']} from an unknown sender — parked, not drafted")
    if report["suppressed"]:
        ch.info(f"{report['suppressed']} from someone who opted out — stored, never answered")
    if report["not_a_contact"]:
        ch.info(f"{report['not_a_contact']} message(s) in chats the campaign knows nothing "
                f"about were left alone")


#: The only verbs a scheduled job may run: reading and reporting. Nothing that dispatches.
AUTOMATION_VERBS = ("sync", "digest")


def _install_jobs_plan(*, every: int, digest_at: str, timeout: int, account: str,
                       navig: str) -> list[dict[str, Any]]:
    """The jobs the scheduler will run — built in one place so they can be inspected.

    A scheduled job is exactly the thing that must never be able to message a tester: the
    only verbs here read the intake and write a digest into the owner's own messages.
    """
    account_flag = f" --account {account}" if account else ""
    jobs = [{
        "name": "distribution-vacation-sync",
        "schedule": f"*/{every} * * * *",
        "command": f"{navig} distribution vacation sync --days 2{account_flag}",
    }]
    if digest_at:
        hour, _, minute = digest_at.partition(":")
        jobs.append({
            "name": "distribution-vacation-digest",
            "schedule": f"{int(minute)} {int(hour)} * * *",
            "command": f"{navig} distribution vacation digest --send{account_flag}",
        })
    for job in jobs:
        job["timeout_seconds"] = timeout
    return jobs


@vacation_app.command("install-jobs")
def vacation_install_jobs(
    every: Annotated[int, typer.Option("--every", help="Minutes between intakes")] = 10,
    digest_at: Annotated[str, typer.Option("--digest-at", help="HH:MM local, empty disables it")] = "",
    timeout: Annotated[int, typer.Option("--timeout", help="Seconds each job may run")] = 300,
    account: Annotated[str, typer.Option("--account", help="Campaign Telegram session to read")] = "",
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Print the jobs, create nothing")] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Machine-readable output")] = False,
) -> None:
    """Let the existing scheduler run the intake, so a closed laptop changes nothing."""
    if every < 1 or every > 1440:
        _fail(ValueError("--every must be between 1 and 1440 minutes"))
        raise typer.Exit(1)
    # The scheduler runs a shell command with its own PATH, which may not contain
    # the runtime's `navig`. Prefer the binary beside the interpreter we run from.
    import shutil
    import sys
    from pathlib import Path

    beside_python = Path(sys.executable).parent / ("navig.exe" if sys.platform == "win32" else "navig")
    navig = str(beside_python) if beside_python.exists() else (shutil.which("navig") or "navig")
    if digest_at:
        hour, _, minute = digest_at.partition(":")
        if not (hour.isdigit() and minute.isdigit() and int(hour) < 24 and int(minute) < 60):
            _fail(ValueError("--digest-at must look like 09:00"))
            raise typer.Exit(1)
    jobs = _install_jobs_plan(every=every, digest_at=digest_at, timeout=timeout,
                              account=account, navig=navig)
    if json_output and dry_run:
        _emit({"created": False, "jobs": jobs}, json_output)
        return
    if not dry_run:
        from navig.scheduler import habit_store

        for job in jobs:
            habit_store.create_job(job["name"], job["schedule"], job["command"],
                                   enabled=True, timeout_seconds=job["timeout_seconds"],
                                   replace=True)
    for job in jobs:
        ch.info(f"{job['name']} · {job['schedule']} · {job['command']}")
    if dry_run:
        ch.success(f"would create {len(jobs)} job(s); nothing was written")
        return
    ch.success(f"{len(jobs)} job(s) in the scheduler — they keep running with this machine off")



@vacation_app.command("doctor")
def vacation_doctor(
    json_output: Annotated[bool, typer.Option("--json", help="Machine-readable output")] = False,
) -> None:
    """Check the whole unattended stack and say plainly what is broken.

    Written for the week when nobody is watching: every check answers "can this still
    do its job?", and a failure here is meant to be actionable without reading code.
    """
    from datetime import datetime, timedelta, timezone
    from pathlib import Path

    checks: list[dict[str, Any]] = []

    def record(name: str, ok: bool, detail: str) -> None:
        checks.append({"check": name, "ok": bool(ok), "detail": detail})

    # 1. the command a person types
    try:
        from navig.gateway.channels import telegram_commands as commands_module
        from navig.gateway.channels.telegram import TelegramChannel

        entry = next((e for e in commands_module._iter_unique_registry()
                      if e.command == "testing"), None)
        record("slash_command", entry is not None,
               "registered" if entry else "the /testing registry entry is missing")
        shim = hasattr(TelegramChannel, "_handle_testing")
        record("handler_reachable", shim,
               "TelegramChannel._handle_testing present" if shim else
               "no shim on TelegramChannel: a typed /testing falls through to the AI branch")
    except Exception as exc:  # noqa: BLE001
        record("slash_command", False, f"{type(exc).__name__}: {exc}")

    # 2. the buttons
    try:
        from navig.telegram import cards

        from .. import plugin as plugin_module
        from ..testing_center import PREFIX as card_prefix

        plugin_module.register()
        registered = card_prefix in (cards._REGISTRY or {})
        record("card_prefix", registered,
               f"{card_prefix!r} registered" if registered
               else f"{card_prefix!r} missing from the card registry")
        enabled = cards._module_enabled("distribution")
        record("module_switch", enabled,
               "distribution module enabled" if enabled else
               "the distribution module is switched off, every press would be refused")
    except Exception as exc:  # noqa: BLE001
        record("card_prefix", False, f"{type(exc).__name__}: {exc}")

    # 3. the store
    from ..store import get_store

    store = get_store()
    try:
        integrity = store._read_one("PRAGMA integrity_check")
        ok = str(integrity[0] if integrity else "") == "ok"
        record("database", ok, "integrity ok" if ok else f"integrity: {integrity[0] if integrity else '?'}")
    except Exception as exc:  # noqa: BLE001
        record("database", False, f"{type(exc).__name__}: {exc}")

    try:
        counts = store._read_all("SELECT state, COUNT(*) AS n FROM intake_messages GROUP BY state")
        states = {row["state"]: int(row["n"]) for row in counts}
        waiting = states.get("drafted", 0) + states.get("needs_owner", 0)
        record("intake", True, f"{waiting} waiting ({states.get('drafted', 0)} drafted, "
                               f"{states.get('needs_owner', 0)} for a person)")
    except Exception as exc:  # noqa: BLE001
        record("intake", False, f"{type(exc).__name__}: {exc}")

    # 4. the scheduler: jobs the daemon really loads
    jobs_file = Path.home() / ".navig" / "scheduler" / "cron_jobs.json"
    try:
        import json

        raw = json.loads(jobs_file.read_text(encoding="utf-8"))
        rows = raw if isinstance(raw, list) else raw.get("jobs", [])
        names = {str(job.get("name")): job for job in rows}
        for needed, label in (("distribution-vacation-sync-indecline", "sync"),
                              ("distribution-vacation-digest", "digest"),
                              ("distribution-backup", "backup")):
            job = names.get(needed)
            record(f"job_{label}", job is not None,
                   f"next {job.get('next_run')}" if job else f"{needed} is not scheduled")
        sync = names.get("distribution-vacation-sync-indecline") or {}
        last = sync.get("last_run")
        if last is not None:
            try:
                moment = (datetime.fromtimestamp(float(last), timezone.utc)
                          if isinstance(last, (int, float))
                          else datetime.fromisoformat(str(last)))
                if moment.tzinfo is None:
                    # The scheduler writes its times without an offset; they are local to
                    # the box. Reading them as UTC made the age negative ("last ran -52 min
                    # ago"), which is the kind of number a person stops trusting.
                    moment = moment.astimezone()
                age = datetime.now(timezone.utc) - moment
                fresh = age < timedelta(hours=1)
                record("sync_fresh", fresh,
                       f"last ran {age.total_seconds() / 60:.0f} min ago" if fresh
                       else f"last ran {age.total_seconds() / 3600:.1f} h ago — the intake may be stalled")
            except (TypeError, ValueError):
                record("sync_fresh", True, f"last_run unreadable ({str(last)[:19]})")
    except Exception as exc:  # noqa: BLE001
        record("job_sync", False, f"cannot read {jobs_file}: {type(exc).__name__}")

    # 5. the backups
    try:
        backups = sorted((Path.home() / ".scratch" / "backups").glob("distribution-*.db"))
        newest = max(backups, key=lambda p: p.stat().st_mtime) if backups else None
        if newest is None:
            record("backup", False, "no backup file yet")
        else:
            age_h = (datetime.now().timestamp() - newest.stat().st_mtime) / 3600
            record("backup", age_h < 48, f"newest is {newest.name} ({age_h:.1f} h old)")
    except Exception as exc:  # noqa: BLE001
        record("backup", False, f"{type(exc).__name__}: {exc}")

    # 5b. /tmp on outpost is a 5 GB tmpfs quota: when it fills, the health probe cannot
    # write its cookie jar and the box reports a phantom outage instead of "disk full".
    try:
        import getpass

        total = 0
        for entry in Path("/tmp").glob("**/*"):
            try:
                stat = entry.stat()
            except OSError:
                continue
            if stat.st_uid == __import__("os").getuid() and stat.st_size:
                total += stat.st_size
        gigabytes = total / 1e9
        record("tmp_quota", gigabytes < 4.0,
               f"{gigabytes:.2f} GB of /tmp held by {getpass.getuser()} (5 GB quota)" if gigabytes
               else "nothing in /tmp")
    except Exception:  # noqa: BLE001 — not every box has this layout
        record("tmp_quota", True, "not applicable on this machine")

    # 6. the floors, as recorded readings. A floor that is not met is a campaign FACT,
    # not a broken stack, so it is reported without failing the doctor.
    met = 0
    total = 0
    for line in mode.digest_floors(store=store):
        total += 1
        parts = line.split(":", 1)
        detail = parts[1].strip() if len(parts) > 1 else line
        if "floor met" in detail:
            met += 1
        record(f"floor_{parts[0].strip().replace(' ', '_').lower()}", True, detail)

    if json_output:
        _emit({"ok": all(c["ok"] for c in checks), "checks": checks}, json_output)
        return
    failed = [c for c in checks if not c["ok"]]
    for check in checks:
        mark = "ok  " if check["ok"] else "FAIL"
        ch.console.print(f"[{'green' if check['ok'] else 'red'}]{mark}[/] "
                         f"{check['check']:<20} {check['detail']}")
    ch.info(f"floors met: {met}/{total}")
    if failed:
        ch.error(f"{len(failed)} check(s) failed")
        raise typer.Exit(1)
    ch.success(f"all {len(checks)} checks passed")


@vacation_app.command("triage")
def vacation_triage(
    hours: Annotated[int, typer.Option("--older-than", help="Age in hours")] = 48,
    json_output: Annotated[bool, typer.Option("--json", help="Machine-readable output")] = False,
) -> None:
    """Park drafts older than the window: history is not a conversation to answer."""
    report = mode.triage(hours=hours)
    if json_output:
        _emit(report, json_output)
        return
    ch.success(f"{report['moved']} draft(s) moved to your desk "
               f"(older than {report['hours']}h, before {report['before'][:16]})")
