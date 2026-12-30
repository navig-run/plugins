"""`navig distribution testers` — the tester directory, read and written by hand."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.table import Table

from navig import console_helper as ch

from .. import testers as directory
from .distribution import _emit, distribution_app

testers_app = typer.Typer(help="The tester directory: identities, memberships, opt-outs.",
                          no_args_is_help=True)
distribution_app.add_typer(testers_app, name="testers")

CMD = "navig distribution testers"


def _fail(exc: BaseException) -> None:
    """Report a failure and end the command non-zero.

    Printing an error and returning would exit 0: a script that pipes this CLI would
    believe a failed import worked. The exit lives here so no call site can forget it.
    """
    ch.error(str(exc))
    raise typer.Exit(1)


def _row_line(row: dict[str, Any]) -> str:
    parts = []
    for member in row.get("memberships") or []:
        state = member["state"].replace("_", " ")
        parts.append(f"{member['project_id']}/{member['platform']} {state}")
    return " · ".join(parts) or "no campaign yet"


@testers_app.command("list")
def testers_list(
    project: Annotated[str, typer.Option("--project", help="Only this campaign")] = "",
    platform: Annotated[str, typer.Option("--platform", help="android | ios")] = "",
    state: Annotated[str, typer.Option("--state", help="Onboarding state")] = "",
    suppressed: Annotated[bool, typer.Option("--suppressed", help="Only opted out")] = False,
    query: Annotated[str, typer.Option("--query", help="Name, @username or id")] = "",
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """List testers, filtered by campaign, platform, state, or suppression."""
    try:
        rows = directory.list_testers(project_id=project or None, platform=platform or None,
                                     state=state or None,
                                     suppressed=True if suppressed else None,
                                     query=query or None)
    except directory.TesterError as exc:
        _fail(exc)
        return
    if _emit(rows, as_json):
        return
    if not rows:
        ch.info("no testers match — add one with testers add, or import the legacy leads")
        return
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Id", no_wrap=True)
    table.add_column("Tester", style="bold", no_wrap=True)
    table.add_column("Campaigns", overflow="fold")
    table.add_column("Opt-out", no_wrap=True)
    table.add_column("Last contact", no_wrap=True)
    for row in rows:
        table.add_row(str(row["id"]), str(row.get("display_name") or row.get("username") or "—"),
                      _row_line(row),
                      "[red]yes[/red]" if row.get("suppressed") else "—",
                      str(row.get("last_interaction") or "")[:16].replace("T", " "))
    ch.console.print(table)
    counts = directory.directory_counts()
    ch.console.print(f"\n  [dim]{len(rows)} shown · {counts['testers']} in the directory · "
                     f"{counts['suppressed']} opted out[/dim]")


@testers_app.command("show")
def testers_show(
    tester: Annotated[str, typer.Argument(help="Id, Telegram id or @username")],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """One tester: memberships, verification evidence, and the trail of changes."""
    try:
        detail = directory.tester_detail(tester)
    except directory.TesterError as exc:
        _fail(exc)
        return
    if _emit(detail, as_json):
        return
    ch.console.print(f"[bold]{detail.get('display_name')}[/bold] · {detail['id']}")
    ch.console.print(f"  telegram [cyan]{detail.get('telegram_id') or '—'}[/cyan] · "
                     f"@{detail.get('username') or '—'} · lang {detail.get('language') or '—'}")
    if detail.get("suppressed"):
        ch.console.print(f"  [red]opted out[/red] ({detail.get('suppress_scope')}) "
                         f"{detail.get('suppress_reason')}")
    for member in detail["memberships"]:
        ch.console.print(f"\n  [bold]{member['project_id']}/{member['platform']}[/bold] · "
                         f"{member['state'].replace('_', ' ')}")
        ch.console.print(f"    invitation {member['invitation_state']} · opt-in "
                         f"{member['optin_state']} · install {member['install_state']}")
        if member.get("verified_at"):
            ch.console.print(f"    verified {member['verified_at']} by {member.get('verified_by')}")
        if member.get("blocking_issue"):
            ch.console.print(f"    [yellow]blocked:[/yellow] {member['blocking_issue']}")
    if detail["events"]:
        ch.console.print("\n  [dim]recent changes[/dim]")
        for event in detail["events"][:8]:
            arrow = f"{event['from_value']} → {event['to_value']}" if event["from_value"] else event["to_value"]
            ch.console.print(f"    [dim]{event['at'][:16].replace('T', ' ')}[/dim] "
                             f"{event['kind']} {arrow} [dim]({event['source']})[/dim]")


@testers_app.command("add")
def testers_add(
    project: Annotated[str, typer.Option("--project", help="Campaign to enrol in")],
    telegram_id: Annotated[str, typer.Option("--telegram-id", help="Telegram peer id")] = "",
    username: Annotated[str, typer.Option("--username", help="@username")] = "",
    name: Annotated[str, typer.Option("--name", help="Display name")] = "",
    language: Annotated[str, typer.Option("--language", help="Preferred language")] = "",
    platform: Annotated[str, typer.Option("--platform", help="android | ios")] = "android",
    state: Annotated[str, typer.Option("--state", help="Starting onboarding state")] = "applicant",
    source: Annotated[str, typer.Option("--source", help="Where they came from")] = "operator",
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Create or update an identity and enrol it in a campaign."""
    try:
        person = directory.upsert_tester(telegram_id=telegram_id or None,
                                         username=username or None,
                                         display_name=name or None,
                                         language=language or None,
                                         source=source)
        member = directory.add_membership(person["id"], project, platform=platform,
                                          state=state, source=source)
        if state != "applicant":
            directory.set_state(member["id"], state, source=source)
    except directory.TesterError as exc:
        _fail(exc)
        return
    if _emit({"tester": person, "membership": member}, as_json):
        return
    ch.success(f"{person['id']} · {project}/{platform} · {state}")
    ch.console.print(f"  [dim]detail with[/dim] [cyan]{CMD} show {person['id']}[/cyan]")


@testers_app.command("set-state")
def testers_set_state(
    membership: Annotated[str, typer.Argument(help="Membership id (mem-…)")],
    state: Annotated[str, typer.Argument(help="Onboarding state")],
    source: Annotated[str, typer.Option("--source", help="Who says so, and how")] = "operator",
    detail: Annotated[str, typer.Option("--detail", help="Note kept with the change")] = "",
    verified: Annotated[bool, typer.Option("--verified",
                                          help="The source independently verified it")] = False,
) -> None:
    """Move a membership's onboarding state, recording provenance.

    `accepted` and `installed` need `--verified`; without it the refusal is the
    point — record the tester's own words with `set-field ... self_reported`.
    """
    try:
        row = directory.set_state(membership, state, source=source, detail=detail,
                                  evidence={"verified": True} if verified else None)
    except directory.TesterError as exc:
        _fail(exc)
        return
    ch.success(f"{row['id']} → {row['state']}")


@testers_app.command("set-field")
def testers_set_field(
    membership: Annotated[str, typer.Argument(help="Membership id")],
    field: Annotated[str, typer.Argument(help="invitation_state | optin_state | install_state | "
                                            "participation | product | track | blocking_issue | "
                                            "feedback_status | next_action")],
    value: Annotated[str, typer.Argument(help="New value")],
    source: Annotated[str, typer.Option("--source")] = "operator",
    detail: Annotated[str, typer.Option("--detail")] = "",
    verified: Annotated[bool, typer.Option("--verified")] = False,
) -> None:
    """Set one membership field (a 'verified' value requires --verified)."""
    try:
        row = directory.set_field(membership, field, value, source=source, detail=detail,
                                  evidence={"verified": True} if verified else None)
    except directory.TesterError as exc:
        _fail(exc)
        return
    ch.success(f"{row['id']} · {field} = {row[field]}")


@testers_app.command("link-email")
def testers_link_email(
    tester: Annotated[str, typer.Argument(help="Id, Telegram id or @username")],
    email: Annotated[str, typer.Option("--email", help="Address to attach to this identity")],
    source: Annotated[str, typer.Option("--source", help="Where the link came from")] = "manual",
) -> None:
    """Attach an email to one identity: an explicit merge, never a guess."""
    try:
        row = directory.link_email(tester, email, source=source)
    except directory.TesterError as exc:
        _fail(exc)
        raise typer.Exit(1) from exc
    ch.success(f"{row['id']} · email {row.get('email')}")


@testers_app.command("suppress")
def testers_suppress(
    tester: Annotated[str, typer.Argument(help="Id, Telegram id or @username")],
    scope: Annotated[str, typer.Option("--scope", help="all | campaign | product | channel")] = "all",
    reason: Annotated[str, typer.Option("--reason", help="What they asked for")] = "",
    undo: Annotated[bool, typer.Option("--undo", help="Lift the suppression")] = False,
) -> None:
    """Stop (or resume) outreach to a person. Stopping needs no approval."""
    try:
        if undo:
            row = directory.unsuppress(tester, reason=reason)
        else:
            row = directory.suppress(tester, scope=scope, reason=reason)
    except directory.TesterError as exc:
        _fail(exc)
        return
    state = "opted out" if row.get("suppressed") else "reachable again"
    ch.success(f"{row['display_name']} · {state}")


@testers_app.command("import-legacy")
def testers_import_legacy(
    path: Annotated[str, typer.Option("--path", help="~/campaign/leads.json")],
    project: Annotated[str, typer.Option("--project", help="Campaign the leads joined")] = "gaze",
) -> None:
    """Import the outpost runner's adopted leads as identities (idempotent)."""
    source = Path(path).expanduser()
    if not source.exists():
        ch.error(f"no such file: {source}")
        raise typer.Exit(2)
    try:
        rows = json.loads(source.read_text(encoding="utf-8"))
    except ValueError as exc:
        ch.error(f"{source} is not JSON: {exc}")
        raise typer.Exit(2) from exc
    # The runner writes {"adopted": {chat_id: row}}; the directory knows that shape.
    try:
        counts = directory.import_legacy_leads(rows, source=f"legacy {source}", project_id=project)
    except directory.TesterError as exc:
        _fail(exc)
        return
    ch.success(f"imported {counts['created']} new, refreshed {counts['updated']}")


# ── roster verification ─────────────────────────────────────────────────────

def _roster_entries(payload: Any) -> list[dict[str, Any]]:
    """Accept the shapes a reader actually writes: a bare list, or a wrapper key."""
    if isinstance(payload, dict):
        for key in ("entries", "members", "testers", "identities", "roster"):
            if isinstance(payload.get(key), list):
                payload = payload[key]
                break
        else:
            raise directory.TesterError(
                "the roster JSON has no list — expected a list, or {entries|members|testers: [...]}")
    if not isinstance(payload, list):
        raise directory.TesterError("the roster must be a JSON list of people")
    out: list[dict[str, Any]] = []
    for item in payload:
        if isinstance(item, str):
            out.append({"identity": item, "status": "opted_in"})
        elif isinstance(item, dict):
            out.append(item)
        else:
            raise directory.TesterError(f"a roster line must be a string or an object: {item!r}")
    return out


@testers_app.command("verify")
def testers_verify(
    roster: Annotated[str, typer.Option("--roster", help="JSON file holding the platform's tester list")],
    source: Annotated[str, typer.Option("--source",
                                        help="play_group · play_console · testflight")] = "play_group",
    platform: Annotated[str | None, typer.Option("--platform",
                                                 help="android or ios (default: what the source speaks for)")] = None,
    project: Annotated[str, typer.Option("--project", help="Campaign the people belong to")] = "gaze",
    taken_at: Annotated[str | None, typer.Option("--taken-at",
                                                 help="ISO-8601 moment the roster was read")] = None,
    note: Annotated[str, typer.Option("--note", help="Where the roster came from")] = "",
    apply: Annotated[bool, typer.Option("--apply",
                                        help="Apply the reading: mark matched memberships verified")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Record a platform roster, and (with --apply) mark what it proves.

    Recording is safe and reversible; applying only ever marks a membership
    ``verified`` when the roster names that person as opted in *and* they already
    have a membership in this campaign. Everyone else is reported, not invented.
    """
    from .. import verify as roster_verification  # noqa: PLC0415 — keeps CLI cold start cheap

    path = Path(roster).expanduser()
    if not path.exists():
        ch.error(f"no such roster file: {path}")
        raise typer.Exit(2)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        entries = _roster_entries(payload)
        resolved_platform = platform or roster_verification.PLATFORM_BY_SOURCE.get(source, "android")
        summary = roster_verification.record_snapshot(
            resolved_platform, source, entries, taken_at=taken_at, project_id=project,
            note=note or str(path))
        result = roster_verification.apply_snapshot(summary["id"], store=None) if apply else None
    except (directory.TesterError, roster_verification.VerifyError) as exc:
        _fail(exc)
        raise typer.Exit(1) from exc
    except ValueError as exc:
        ch.error(f"{path} is not JSON: {exc}")
        raise typer.Exit(1) from exc

    payload = {"snapshot": summary, "applied": result}
    if _emit(payload, as_json):
        return
    counts = ", ".join(f"{count} {status}" for status, count in sorted(summary["counts"].items()))
    ch.success(f"recorded {summary['entries']} people from {summary['source']} "
               f"as of {summary['taken_at']} ({counts})")
    if not apply:
        ch.info("nothing was marked verified — re-run with --apply to use this reading")
        return
    assert result is not None
    ch.info(f"verified {len(result['verified'])} · invitations {len(result['invitations'])} · "
            f"unmatched {len(result['unmatched'])} · skipped {len(result['skipped'])}")
    for name in result["unmatched"][:10]:
        ch.info(f"  unmatched (no identity in the directory): {name}")
    for row in result["skipped"][:10]:
        ch.info(f"  {row['identity']}: {row['why']}")


@testers_app.command("import-journal")
def testers_import_journal(
    path: Annotated[str, typer.Option("--path", help="~/campaign/sends.jsonl")],
) -> None:
    """Import the outpost runner's send journal as history (idempotent)."""
    source_file = Path(path).expanduser()
    if not source_file.exists():
        ch.error(f"no such file: {source_file}")
        raise typer.Exit(2)
    rows = []
    for line in source_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            rows.append(entry)
    counts = directory.import_journal(rows, source=f"legacy {source_file}")
    ch.success(f"recorded {counts['events']} send(s) · {counts['skipped']} already known · "
               f"{counts['unmatched']} for an unknown chat")
    ch.info("a journal line proves a message was sent, never that the person consented")


@testers_app.command("reading")
def testers_reading(
    people: Annotated[int, typer.Option("--people", help="How many the console says are opted in")],
    source: Annotated[str, typer.Option("--source")] = "play_console_summary",
    platform: Annotated[str, typer.Option("--platform")] = "android",
    project: Annotated[str, typer.Option("--project")] = "gaze",
    taken_at: Annotated[str, typer.Option("--taken-at", help="ISO-8601 moment the console was read")] = "",
    note: Annotated[str, typer.Option("--note", help="What the console screen said")] = "",
    notify: Annotated[bool, typer.Option(
        "--notify", help="Send a drop alert into your own Saved Messages")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Record a console's own count when it publishes a number and no list."""
    from .. import verify as roster_verification  # noqa: PLC0415

    try:
        summary = roster_verification.record_reading(
            platform, source, people=people, taken_at=taken_at or None,
            project_id=project, note=note)
    except roster_verification.VerifyError as exc:
        _fail(exc)
        raise typer.Exit(1) from exc
    if _emit(summary, as_json):
        return
    ch.success(f"recorded {summary['people']} opted in from {summary['source']} "
               f"as of {summary['taken_at']}")
    ch.info("an aggregate reading proves the floor, never a person - it names nobody")
    drop = summary.get("drop")
    if drop:
        ch.error(f"the floor dropped: {drop['from']} -> {drop['to']} "
                 f"({drop['lost']} lost). Play's 14-day run restarts from the new date")
        ch.info("check the console, then re-read it to record the moment")
        if notify:
            import asyncio

            from .. import telegram_sync

            alert = (f"GAZE floor dropped: {drop['from']} -> {drop['to']} opted in "
                     f"({drop['lost']} lost). Play's 14-day run restarts from today; "
                     f"read the console and re-apply once it holds again.")
            try:
                asyncio.run(telegram_sync.send_to_me(alert))
                ch.success("drop alert written to your own messages")
            except Exception as exc:  # noqa: BLE001 — a failed alert must not lose the reading
                ch.error(f"the drop was recorded but the alert failed: {exc}")
                raise typer.Exit(1) from exc


@testers_app.command("continuity")
def testers_continuity(
    project: Annotated[str, typer.Option("--project", help="Campaign")] = "gaze",
    platform: Annotated[str, typer.Option("--platform", help="android or ios")] = "android",
    required: Annotated[int, typer.Option("--required", help="The platform's tester floor")] = 12,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """How long the opted-in floor has held, counted only from real readings."""
    from .. import verify as roster_verification  # noqa: PLC0415

    streak = roster_verification.continuity(platform, project_id=project, required=required)
    if _emit(streak, as_json):
        return
    if streak["readings"] == 0:
        ch.warning(streak["note"])
        return
    met = "[green]met[/]" if streak["floor_met"] else "[red]not met[/]"
    ch.info(f"{project}/{platform}: {streak['people']} opted in (floor {required}: {met})")
    ch.info(f"continuous since {streak['continuous_since']} — {streak['days']} days "
            f"across {streak['readings']} readings")
    for brk in streak["breaks"][:5]:
        reason = brk.get("reason") or ("dropped: " + ", ".join(brk.get("lost") or []) or "unknown")
        ch.info(f"  break at {brk['at']} — {reason}")
