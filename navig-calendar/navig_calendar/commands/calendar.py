"""
Calendar Commands

List, view, and manage calendar events from configured providers.
"""

import asyncio
import json
from datetime import datetime, timedelta

import typer

from navig_sdk import console as ch
from navig_sdk.host import coerce_bool, command_name

# The command a user types here: `navig calendar` inside navig, `navig-calendar` on its own.
CMD = command_name("calendar")


def _calendar_config() -> dict:
    """``proactive.calendar`` from navig's config — navig's own reader inside navig, the same
    config.yaml read directly on its own (read-only)."""
    try:
        from navig.config import get_config_manager
    except ImportError:
        from navig_sdk import files
        from navig_sdk.host import config_dir

        config = files.safe_load_yaml(config_dir() / "config.yaml") or {}
    else:
        # `get_global_config()`, NOT `_load_global_config()`: the latter returns the
        # PYDANTIC-VALIDATED view, which does not declare `proactive` -- so this was ALWAYS
        # {} and the command reported the calendar as disabled no matter what the operator
        # configured. Found by core/tests/quality/test_validated_config_view_keys.py.
        config = get_config_manager().get_global_config() or {}
    node = config.get("proactive", {}) if isinstance(config, dict) else {}
    node = node.get("calendar", {}) if isinstance(node, dict) else {}
    return node if isinstance(node, dict) else {}

calendar_app = typer.Typer(help="Calendar operations")


@calendar_app.command("list")
def list_events(
    hours: int = typer.Option(24, "--hours", "-h", help="Hours to look ahead"),
    limit: int = typer.Option(10, "--limit", "-n", help="Max number of events"),
    json_output: bool = typer.Option(False, "--json", help="Output as JSON"),
    ics: str | None = typer.Option(
        None, "--ics", help="Read this ICS feed URL directly (e.g. Google's private address), ignoring config."
    ),
):
    """
    List upcoming calendar events.

    Fetches events from your configured calendar provider, or from an ICS feed given with --ics.
    """

    async def _fetch():
        from navig_calendar.ics import CalDAVProvider, ICSCalendarProvider
        from navig_sdk.pim import MockCalendar

        calendar_cfg = _calendar_config()

        if ics:
            provider = ICSCalendarProvider(url=ics)
        elif not coerce_bool(calendar_cfg.get("enabled"), default=False):
            if not json_output:
                ch.warning("Calendar not configured. Using mock data.")
            provider = MockCalendar()
        else:
            provider_type = calendar_cfg.get("provider", "mock")

            if provider_type == "google":
                # Google Calendar rides navig's OAuth connector framework: navig-only. On its
                # own, the front door turns the missing navig module into one line; Google's
                # private ICS address works standalone with --ics.
                from navig.agent.proactive import GoogleCalendar

                creds_path = calendar_cfg.get("credentials_path")
                provider = GoogleCalendar(credentials_path=creds_path)
            elif provider_type == "ics":
                url = calendar_cfg.get("url")
                provider = ICSCalendarProvider(url=url)
            elif provider_type == "caldav":
                url = calendar_cfg.get("url")
                username = calendar_cfg.get("username")
                password = calendar_cfg.get("password")
                provider = CalDAVProvider(url=url, username=username, password=password)
            else:
                provider = MockCalendar()

        # tz-aware bounds so a CalDAV/ICS date-search over a real feed gets an absolute
        # window (a naive "now" would be read as UTC by the server and skew the range).
        start = datetime.now().astimezone()
        end = start + timedelta(hours=hours)
        events = await provider.list_events(start, end)
        failure = getattr(provider, "last_error", None)
        if failure:
            # A feed that could not be read is not "no upcoming events".
            ch.error("Could not read the calendar", failure)
            raise typer.Exit(1)

        # Providers differ — Google sorts, but ICS returns file order and CalDAV server
        # order — so "upcoming"/`-n` must sort by start here to really show the SOONEST.
        # Coerce naive → local-aware so a feed mixing floating and tz-aware times sorts
        # without a TypeError.
        events.sort(key=lambda e: e.start if e.start.tzinfo is not None else e.start.astimezone())
        return events[:limit]

    events = asyncio.run(_fetch())

    if json_output:
        # Convert to JSON-serializable format
        events_data = [
            {
                "id": e.id,
                "title": e.title,
                "start": e.start.isoformat(),
                "end": e.end.isoformat() if e.end else None,
                "all_day": bool(getattr(e, "all_day", False)),
                "location": e.location,
                "description": e.description,
            }
            for e in events
        ]
        print(json.dumps(events_data, indent=2))
    else:
        if not events:
            ch.info("No upcoming events")
            return

        ch.info(f"Upcoming Events (next {hours} hours)")
        ch.console.print()

        for event in events:
            # An all-day entry has no time of day; printing its midnight would invent one.
            time_str = (
                event.start.strftime("%a %b %d") + ", all day"
                if getattr(event, "all_day", False)
                else event.start.strftime("%a %b %d, %I:%M %p")
            )
            ch.console.print(f"  [cyan]•[/cyan] {event.title}")
            ch.console.print(f"    [dim]{time_str}[/dim]")
            if event.location:
                ch.console.print(f"    [dim]📍 {event.location}[/dim]")
            ch.console.print()


@calendar_app.command("auth")
def authenticate(
    provider: str = typer.Argument("google", help="Provider to authenticate: google"),
):
    """
    Authenticate with a calendar provider.

    Opens OAuth flow for cloud providers like Google Calendar.
    """

    async def _auth():
        if provider == "google":
            from navig.agent.proactive import GoogleCalendar

            ch.info("Google Calendar Authentication")
            ch.console.print("This will open your browser to authorize NAVIG.")
            ch.console.print()

            creds_path = "~/.navig/credentials/google_calendar.json"
            cal = GoogleCalendar(credentials_path=creds_path)

            # This should trigger the OAuth flow (tz-aware bounds, like `list`).
            start = datetime.now().astimezone()
            end = start + timedelta(days=1)
            await cal.list_events(start, end)

            ch.success("✓ Authentication successful!")
            ch.info(f"Credentials saved to {creds_path}")
        else:
            ch.error(f"Unknown provider: {provider}", "Supported: google")
            raise typer.Exit(1)

    asyncio.run(_auth())


@calendar_app.command("add")
def add_event(
    title: str = typer.Argument(..., help="Event title"),
    start: str = typer.Option(None, "--start", "-s", help="Start time (ISO format, e.g. 2026-07-20T14:30)"),
    duration: int = typer.Option(60, "--duration", "-d", min=1, help="Duration in minutes"),
    location: str | None = typer.Option(None, "--location", "-l", help="Location"),
):
    """
    Add a new calendar event.

    Requires a calendar provider that supports write operations (CalDAV).
    """
    # Parse + validate the start time UP FRONT — a bad value must fail fast with a
    # clean message, not a traceback deep inside the async provider call.
    if start:
        try:
            start_dt = datetime.fromisoformat(start)
        except ValueError as exc:
            ch.error("Invalid --start time", f"{start!r} is not ISO format (e.g. 2026-07-20T14:30)")
            raise typer.Exit(2) from exc
    else:
        start_dt = datetime.now()
    # Pin a naive (floating) time to the user's LOCAL instant. Otherwise icalendar
    # serializes a naive datetime as a *floating* DTSTART (no Z/TZID) that renders at a
    # different wall-clock for every viewer's timezone — the event would drift off the
    # time the user actually meant. An explicit offset in --start is preserved as-is.
    if start_dt.tzinfo is None:
        start_dt = start_dt.astimezone()
    end_dt = start_dt + timedelta(minutes=duration)

    async def _add():
        from navig_calendar.ics import CalDAVProvider

        calendar_cfg = _calendar_config()

        provider_type = calendar_cfg.get("provider", "mock")

        if provider_type != "caldav":
            ch.error("Adding events requires CalDAV provider")
            ch.info("Configure with: navig proactive setup --calendar caldav"
                    if CMD.startswith("navig ")  # inside navig; `navig-calendar` has no setup
                    else "Set proactive.calendar.provider: caldav (+ url, username, password) in ~/.navig/config.yaml")
            raise typer.Exit(1)

        url = calendar_cfg.get("url")
        username = calendar_cfg.get("username")
        password = calendar_cfg.get("password")

        provider = CalDAVProvider(url=url, username=username, password=password)

        from navig_sdk.pim import CalendarEvent

        event = CalendarEvent(
            id="",  # Will be generated
            title=title,
            start=start_dt,
            end=end_dt,
            location=location or "",
            description="",
        )

        # The provider API is create_event (the abstract method on CalendarProvider that
        # every provider implements) — there is no add_event, so the old call raised
        # AttributeError and `navig calendar add` never worked with a real CalDAV server.
        await provider.create_event(event)
        ch.success(f"✓ Event added: {title}")

    asyncio.run(_add())


@calendar_app.command("sync")
def sync_calendar():
    """
    Nothing to sync: events are read live from your provider on every `list`.
    """
    # This printed "Syncing calendar..." then "✓ Calendar synced" and did nothing: there
    # is no cache to refresh. A success line over work that never happened tells the user
    # to trust a state nothing produced — so it now says what is actually true.
    ch.info("Nothing to sync — navig-calendar keeps no cache; every `list` reads your calendar live.")
    ch.info(f"To keep a file's entries in NAVIG (a snapshot, not a live feed): {CMD} import <file.ics>")


def _read_file(file: str) -> tuple[bytes, str]:
    """The bytes of a file the user typed, resolved against where THEY ran the command."""
    from pathlib import Path

    try:
        from navig.platform.paths import resolve_user_path
    except ImportError:

        def resolve_user_path(given):  # type: ignore[misc]  # standalone: the shell's own cwd
            return Path(given).expanduser().resolve()

    resolved = resolve_user_path(file)
    if not resolved.is_file():
        ch.error("File not found", str(resolved))
        raise typer.Exit(1)
    return resolved.read_bytes(), resolved.name


def _table(columns: list[tuple[str, dict]]):
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    for name, options in columns:
        table.add_column(name, **options)
    return table


@calendar_app.command("inspect")
def inspect_file(
    file: str = typer.Argument(..., help="An .ics file to read"),
    json_output: bool = typer.Option(False, "--json", help="Output as JSON"),
):
    """
    Read an ICS file and report what it contains. Changes nothing.

    Works on its own, without navig: counts, date span, anything that could not be read,
    and what was ignored (alarms and attachments are never acted on).
    """
    from navig_calendar.snapshot import SnapshotError, parse_ics

    data, name = _read_file(file)
    try:
        parsed = parse_ics(data)
    except SnapshotError as exc:
        ch.error("Could not read the calendar", str(exc))
        raise typer.Exit(1) from exc
    span = parsed.span
    summary = {
        "file": name,
        "name": parsed.name,
        "entries": len(parsed.events),
        "all_day": sum(1 for e in parsed.events if e.all_day),
        "timed": sum(1 for e in parsed.events if not e.all_day),
        "recurring": sum(1 for e in parsed.events if e.rrule or e.rdates),
        "private": sum(1 for e in parsed.events if e.klass != "PUBLIC"),
        "first": span[0] if span else None,
        "last": span[1] if span else None,
        "timezone": parsed.timezone,
        "issues": [i.to_dict() for i in parsed.issues],
        "ignored": parsed.ignored,
    }
    if json_output:
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return
    table = _table([("Field", {"no_wrap": True, "style": "dim"}), ("Value", {})])
    table.add_row("Calendar", parsed.name or "[dim]○ unnamed[/dim]")
    table.add_row("Entries", f"{summary['entries']}  ({summary['all_day']} all-day · {summary['timed']} timed · {summary['recurring']} repeating)")
    table.add_row("Span", f"{summary['first']} → {summary['last']}" if span else "[dim]○ —[/dim]")
    table.add_row("Private", str(summary["private"]))
    if parsed.ignored:
        table.add_row("Ignored", ", ".join(f"{v} {k}" for k, v in parsed.ignored.items()))
    table.add_row(
        "Problems",
        f"[red]✗ {len(parsed.issues)}[/red]" if parsed.issues else "[green]● none[/green]",
    )
    ch.console.print(table)
    for issue in parsed.issues[:10]:
        ch.warning(f"#{issue.index} {issue.title or issue.uid}: {issue.detail}")
    ch.info(f"Next step: {CMD} import {name}")


def _need_navig() -> None:
    from navig_sdk.host import navig_available

    if not navig_available():
        ch.error(
            "This needs NAVIG",
            "Importing keeps entries in your NAVIG brain. Install navig, or use "
            f"`{CMD} inspect <file>` to read a file on its own.",
        )
        raise typer.Exit(1)


@calendar_app.command("import")
def import_file(
    file: str = typer.Argument(..., help="An .ics file to import"),
    calendar: str | None = typer.Option(None, "--calendar", "-c", help="Target calendar id, or 'new'"),
    name: str | None = typer.Option(None, "--name", help="Name for a new calendar"),
    goals: bool = typer.Option(False, "--goals", help="Treat these entries as goals I can act on"),
    remove_missing: bool = typer.Option(False, "--remove-missing", help="Also remove entries the file no longer has"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Commit after the preview"),
    json_output: bool = typer.Option(False, "--json", help="Output as JSON"),
):
    """
    Import an ICS file as a snapshot: preview first, commit with --yes.

    Without --yes nothing is written. Importing the same file again changes nothing, and a
    re-import keeps every status, note and move you made.
    """
    _need_navig()
    from navig_calendar import agenda, identity

    data, filename = _read_file(file)
    principal = identity.principal_for_cli()
    try:
        preview = agenda.preview_import(principal, data, filename, calendar_id=calendar)
    except agenda.CalendarError as exc:
        ch.error("Could not read the calendar", str(exc))
        raise typer.Exit(1) from exc
    counts = preview["counts"]
    result: dict = {"preview": preview, "committed": None}
    if not json_output:
        table = _table([("Field", {"no_wrap": True, "style": "dim"}), ("Value", {})])
        target = preview["target"]
        where = "a new calendar" if not target["calendar_id"] else f"existing ({target['reason'].replace('_', ' ')})"
        table.add_row("Calendar", f"{target['name']}  [dim]{where}[/dim]")
        span = preview["span"]
        table.add_row("Span", f"{span['first']} → {span['last']}" if span else "[dim]○ —[/dim]")
        table.add_row("New", f"[green]● {counts['new']}[/green]" if counts["new"] else "[dim]○ 0[/dim]")
        table.add_row("Updated", str(counts["updated"]))
        table.add_row("Unchanged", str(counts["unchanged"]))
        table.add_row("Not in file", f"{counts['to_remove']}  [dim]{'will be removed' if remove_missing else 'kept'}[/dim]")
        table.add_row("Problems", f"[red]✗ {counts['errors']}[/red]" if counts["errors"] else "[green]● none[/green]")
        ch.console.print(table)
        for issue in preview["issues"][:10]:
            ch.warning(f"#{issue['index']} {issue['title'] or issue['uid']}: {issue['detail']}")
    if yes:
        try:
            batch = agenda.commit_import(
                principal, preview["token"], name=name, actionable=goals or None, remove_missing=remove_missing
            )
        except agenda.CalendarError as exc:
            ch.error("Import failed — nothing was written", str(exc))
            raise typer.Exit(1) from exc
        result["committed"] = batch
        if not json_output:
            ch.success(f"✓ Imported — undo with: {CMD} undo {batch['batch_id']}")
    elif not json_output:
        ch.info(f"Nothing written yet. Next step: {CMD} import {filename} --yes")
    if json_output:
        print(json.dumps(result, indent=2, ensure_ascii=False))


@calendar_app.command("undo")
def undo_import(
    batch: str = typer.Argument(..., help="The import id printed by `import --yes`"),
):
    """
    Undo one import: what it added goes, what it changed returns to what it was.
    """
    _need_navig()
    from navig_calendar import agenda, identity

    try:
        agenda.rollback_import(identity.principal_for_cli(), batch)
    except agenda.CalendarError as exc:
        ch.error("Could not undo the import", str(exc))
        raise typer.Exit(1) from exc
    ch.success("✓ Import undone")


@calendar_app.command("agenda")
def show_agenda(
    days: int = typer.Option(1, "--days", "-d", min=1, max=366, help="How many days from the start"),
    start: str | None = typer.Option(None, "--from", help="First day (YYYY-MM-DD); today by default"),
    json_output: bool = typer.Option(False, "--json", help="Output as JSON"),
):
    """
    The imported agenda, by day — the same entries NAVIG OS and Telegram show.
    """
    _need_navig()
    from datetime import date

    from navig_calendar import agenda, identity

    principal = identity.principal_for_cli()
    try:
        first = date.fromisoformat(start) if start else datetime.now(agenda.user_zone(principal)).date()
        items = agenda.occurrences(principal, first, first + timedelta(days=days - 1))
    except (ValueError, agenda.CalendarError) as exc:
        ch.error("Could not read the agenda", str(exc))
        raise typer.Exit(1) from exc
    if json_output:
        print(json.dumps(items, indent=2, ensure_ascii=False))
        return
    if not items:
        ch.info("Nothing planned.")
        ch.info(f"Next step: {CMD} import <file.ics>")
        return
    table = _table(
        [("Day", {"no_wrap": True}), ("Time", {"no_wrap": True}), ("Calendar", {"no_wrap": True}),
         ("Entry", {}), ("Status", {"no_wrap": True})]
    )
    glyph = {"done": "[green]● done[/green]", "blocked": "[red]✗ blocked[/red]", "planned": "[dim]○ planned[/dim]"}
    for item in items:
        when = datetime.fromisoformat(item["start"]).strftime("%H:%M") if item.get("start") else "all day"
        table.add_row(item["date"], when, item["calendar"], item["title"], glyph.get(item["status"], item["status"]))
    ch.console.print(table)
    ch.info("Next step: open Calendar in NAVIG OS, or send /today to your bot.")


@calendar_app.command("calendars")
def list_calendars(json_output: bool = typer.Option(False, "--json", help="Output as JSON")):
    """
    The calendars kept in NAVIG, and whether each one is treated as goals.
    """
    _need_navig()
    from navig_calendar import agenda, identity

    rows = agenda.calendars(identity.principal_for_cli())
    if json_output:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return
    if not rows:
        ch.info("No calendars yet.")
        ch.info(f"Next step: {CMD} import <file.ics>")
        return
    table = _table(
        [("Id", {"no_wrap": True, "style": "dim"}), ("Name", {}), ("Entries", {"no_wrap": True, "justify": "right"}),
         ("Goals", {"no_wrap": True}), ("Notify", {"no_wrap": True}), ("Source", {"no_wrap": True})]
    )
    for row in rows:
        table.add_row(
            row["id"], row["name"], str(row["events"]),
            "[green]● yes[/green]" if row["actionable"] else "[dim]○ no[/dim]",
            "[green]● on[/green]" if row["notify"] else "[dim]○ off[/dim]",
            row["source_name"] or row["kind"],
        )
    ch.console.print(table)
    ch.info(f"Next step: {CMD} agenda --days 7")
