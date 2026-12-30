"""``navig distribution`` — the operator's view of the distribution desk.

House style: Rich tables with a semantic glyph and a per-row ``Next step``, a
closing nudge, and ``--json`` on everything a script might parse.
"""

from __future__ import annotations

from typing import Annotated, Any

import typer
from rich.table import Table

from navig import console_helper as ch

from .. import policy, states
from ..service import (
    analytics,
    approve_publication,
    create_content,
    ensure_seeded,
    get_channel,
    list_channels,
    mark_published,
    overview,
    plan,
    prepare_publication,
    publish,
    regenerate_block,
    reject_publication,
    review_content,
    update_block,
    verify_publication,
)
from ..store import get_store
from .broadcast import broadcast_app
from .telegram import telegram_app

distribution_app = typer.Typer(
    name="distribution",
    help="Distribution: projects, channels, campaigns, content, approvals and the journal.",
    no_args_is_help=True,
)

CMD = "navig distribution"

_GLYPH = {
    "eligible": "[green]● eligible[/green]",
    "conditional": "[yellow]● conditional[/yellow]",
    "ineligible": "[dim]○ ineligible[/dim]",
}


def _emit(data: Any, as_json: bool) -> bool:
    if as_json:
        ch.emit_json(data)
        return True
    return False


def _store():
    store = get_store()
    ensure_seeded(store)
    return store


# ── status ──────────────────────────────────────────────────────────────────

@distribution_app.command("status")
def distribution_status(
    as_json: Annotated[bool, typer.Option("--json", help="Emit the summary as JSON.")] = False,
) -> None:
    """Cross-project health: channels, campaigns, publications and the policy."""
    store = _store()
    data = overview(store)
    if _emit(data, as_json):
        return

    ch.header("Distribution")
    totals = data["totals"]
    ch.console.print(
        f"  {totals['projects']} projects · {totals['channels']} channels · "
        f"{totals['campaigns']} campaigns · {totals['publications']} publications "
        f"({totals['published']} published, {totals['awaiting_approval']} awaiting approval)"
    )
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Project", style="bold", no_wrap=True)
    table.add_column("Stage", no_wrap=True)
    table.add_column("Ready", no_wrap=True)
    table.add_column("Channels", no_wrap=True)
    table.add_column("Eligible", no_wrap=True)
    table.add_column("Pubs", no_wrap=True)
    table.add_column("Readiness", overflow="fold")
    for project in data["projects"]:
        ready = project["readiness"]
        table.add_row(
            project["name"],
            project["stage"],
            "[green]● yes[/green]" if ready["ready"] else "[yellow]● no[/yellow]",
            str(project["channels"]),
            f"{project['eligible']} / {project['conditional']}",
            f"{project['published']}/{project['publications']}",
            "; ".join(item["detail"] for item in ready["missing"]) or "all checks pass",
        )
    ch.console.print(table)

    policy_data = data["policy"]
    auto = "enabled" if policy_data["auto_enabled"] else "disabled (allowlist is empty)"
    ch.console.print(
        f"\n  [dim]AUTO is {auto} · {len(policy_data['manualChannels'])} channels are manual-only · "
        f"max risk for automation: {policy_data['maxRiskForAuto']}[/dim]"
    )
    ch.console.print(f"  [dim]Rank a project's channels with[/dim] [cyan]{CMD} plan <project>[/cyan]")


# ── projects ────────────────────────────────────────────────────────────────

@distribution_app.command("projects")
def distribution_projects(
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """List the registered projects and what each still needs."""
    store = _store()
    rows = store.list_projects()
    if _emit(rows, as_json):
        return
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Id", no_wrap=True)
    table.add_column("Name", style="bold", no_wrap=True)
    table.add_column("Category", no_wrap=True)
    table.add_column("Stage", no_wrap=True)
    table.add_column("Languages", no_wrap=True)
    table.add_column("Status", no_wrap=True)
    for project in rows:
        table.add_row(project["id"], project["name"], project["category"], project["stage"],
                      ", ".join(project.get("languages") or []),
                      "[green]● active[/green]" if project["status"] == "active"
                      else f"[yellow]● {project['status']}[/yellow]")
    ch.console.print(table)


# ── plan ────────────────────────────────────────────────────────────────────

@distribution_app.command("plan")
def distribution_plan(
    project: Annotated[str, typer.Argument(help="Project id or slug")],
    limit: Annotated[int, typer.Option("--limit", help="How many destinations")] = 20,
    eligibility_filter: Annotated[str, typer.Option("--eligibility", help="eligible | conditional")] = "",
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """The best N places for this project, with the reasons and the mode."""
    store = _store()
    data = plan(project, limit=limit, eligibility_filter=eligibility_filter or None, store=store)
    if _emit(data, as_json):
        return
    ch.header(f"Plan · {data['project']['name']}")
    if not data["readiness"]["ready"]:
        ch.warning("this project is not ready: "
                   + "; ".join(item["detail"] for item in data["readiness"]["missing"]))
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("#", no_wrap=True)
    table.add_column("Channel", style="bold", no_wrap=True)
    table.add_column("Fit", no_wrap=True)
    table.add_column("Eligibility", no_wrap=True)
    table.add_column("Mode", no_wrap=True)
    table.add_column("Why", overflow="fold")
    table.add_column("Next step", no_wrap=True)
    for index, row in enumerate(data["rows"], 1):
        channel = row["channel"]
        table.add_row(
            str(index),
            channel.get("name") or row["channel_id"],
            f"{row['fit_score']} · {row['fit_band']}",
            _GLYPH.get(row["eligibility"], row["eligibility"]),
            row["mode"],
            "; ".join(row["reasons"][:2]),
            "draft" if row["eligibility"] != "ineligible" else "skip",
        )
    ch.console.print(table)
    ch.console.print(f"\n  [dim]{data['note']}[/dim]")
    ch.console.print(f"  [dim]Draft for one of them with[/dim] [cyan]{CMD} content new --project "
                     f"{project} --channel <id>[/cyan]")


# ── channels ────────────────────────────────────────────────────────────────

@distribution_app.command("channels")
def distribution_channels(
    project: Annotated[str, typer.Option("--project", help="Score channels for this project")] = "",
    query: Annotated[str, typer.Option("--query", help="Search name, id or fit text")] = "",
    eligibility_filter: Annotated[str, typer.Option("--eligibility")] = "",
    category: Annotated[str, typer.Option("--category")] = "",
    limit: Annotated[int, typer.Option("--limit")] = 40,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Search the channel database (project-scoped when --project is given)."""
    rows = list_channels(project_id=project or None, query=query or None,
                         eligibility_filter=eligibility_filter or None,
                         category=category or None, limit=limit, store=_store())
    if _emit(rows, as_json):
        return
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Id", no_wrap=True)
    table.add_column("Channel", style="bold", no_wrap=True)
    table.add_column("Category", no_wrap=True)
    table.add_column("Risk", no_wrap=True)
    table.add_column("Verified", no_wrap=True)
    if project:
        table.add_column("Fit", no_wrap=True)
        table.add_column("Mode", no_wrap=True)
    table.add_column("Notes", overflow="fold")
    for row in rows:
        eligibility = row.get("eligibility") or {}
        cells = [row["id"], row["name"], row["category"], row["risk"],
                 str(row.get("verified_at") or "[dim]never[/dim]")]
        if project:
            cells += [f"{eligibility.get('fit_score')} · {eligibility.get('eligibility')}",
                      str(eligibility.get("mode"))]
        cells.append((row.get("notes") or "")[:110])
        table.add_row(*cells)
    ch.console.print(table)
    ch.console.print(f"\n  [dim]{len(rows)} channel(s) · discovery adds records, never guesses[/dim]")


@distribution_app.command("channel")
def distribution_channel(
    channel_id: Annotated[str, typer.Argument(help="Channel id")],
    project: Annotated[str, typer.Option("--project")] = "",
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Everything recorded about one channel, with its evidence."""
    data = get_channel(channel_id, project or None, _store())
    if not data:
        ch.error(f"no channel with id '{channel_id}'")
        raise typer.Exit(code=1)
    if _emit(data, as_json):
        return
    ch.header(data["name"])
    for label, key in (("Platform", "platform"), ("Category", "category"),
                       ("Language", "language"), ("Country", "country"),
                       ("Risk", "risk"), ("Cost", "cost"),
                       ("Status", "status"), ("Verified", "verified_at"),
                       ("Confidence", "confidence"), ("Submit", "submit_url")):
        ch.console.print(f"  [dim]{label:12}[/dim] {data.get(key) or '—'}")
    if data.get("eligibility"):
        pc = data["eligibility"]
        ch.console.print(f"\n  [bold]Fit[/bold] {pc['fit_score']} ({pc['fit_band']}) · "
                         f"{pc['eligibility']} · mode {pc['mode']}")
        for reason in pc.get("reasons") or []:
            ch.console.print(f"    [dim]·[/dim] {reason}")
        for exclusion in pc.get("exclusions") or []:
            ch.console.print(f"    [red]✗[/red] {exclusion}")
    if data.get("sources"):
        ch.console.print("\n  [bold]Evidence[/bold]")
        for source in data["sources"]:
            ch.console.print(f"    [dim]{source['fetched_at']}[/dim] {source['url']}")


# ── content ─────────────────────────────────────────────────────────────────

campaign_app = typer.Typer(help="List, create, edit and retire campaigns.", no_args_is_help=True)
distribution_app.add_typer(campaign_app, name="campaign")


@campaign_app.command("list")
def campaign_list(
    project: Annotated[str, typer.Option("--project", help="Only this project's campaigns")] = "",
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Campaigns with their status and objective."""
    rows = _store().list_campaigns(project or None)
    if _emit({"campaigns": rows}, as_json):
        return
    if not rows:
        ch.info("no campaigns yet — create one with: navig distribution campaign new --project <id> --name <name>")
        return
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Campaign", no_wrap=True)
    table.add_column("Project", no_wrap=True)
    table.add_column("Status", no_wrap=True)
    table.add_column("Objective")
    for row in rows:
        status = str(row.get("status") or "")
        glyph = "[dim]○[/dim]" if status == "archived" else "[green]●[/green]" if status == "active" else "[yellow]●[/yellow]"
        table.add_row(row["id"], row["project_id"], f"{glyph} {status}", str(row.get("objective") or "—"))
    ch.console.print(table)
    ch.console.print(f"\n  [dim]Next:[/dim] [cyan]{CMD} campaign show <id>[/cyan]")


@campaign_app.command("show")
def campaign_show(
    campaign_id: Annotated[str, typer.Argument()],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """One campaign with its channels and documents."""
    from ..service import campaign_detail

    data = campaign_detail(campaign_id, _store())
    if _emit(data, as_json):
        return
    camp = data.get("campaign") or {}
    ch.header(f"Campaign · {camp.get('name')}")
    ch.console.print(f"  [dim]id[/dim] {camp.get('id')}   [dim]project[/dim] {camp.get('project_id')}   "
                     f"[dim]status[/dim] {camp.get('status')}")
    if camp.get("objective"):
        ch.console.print(f"  [dim]objective[/dim] {camp['objective']}")
    ch.console.print(f"  [dim]channels[/dim] {len(data.get('channels') or [])}   "
                     f"[dim]documents[/dim] {len(data.get('contents') or [])}")


@campaign_app.command("new")
def campaign_new(
    project: Annotated[str, typer.Option("--project", help="Project the campaign belongs to")],
    name: Annotated[str, typer.Option("--name")],
    objective: Annotated[str, typer.Option("--objective")] = "",
    kind: Annotated[str, typer.Option("--kind", help="general · testing · reply · outreach")] = "general",
    channel: Annotated[list[str] | None, typer.Option("--channel", help="Channel id (repeatable)")] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Create a campaign. A ``testing`` campaign is the only kind that may message a person."""
    from ..service import create_campaign

    try:
        data = create_campaign({"project_id": project, "name": name, "objective": objective,
                                "kind": kind,
                                **({"channel_ids": channel} if channel else {})}, _store())
    except (KeyError, ValueError) as exc:
        ch.error(str(exc))
        raise typer.Exit(code=1) from exc
    if _emit(data, as_json):
        return
    ch.success(f"created {(data.get('campaign') or {}).get('id')}")


@campaign_app.command("update")
def campaign_update(
    campaign_id: Annotated[str, typer.Argument()],
    name: Annotated[str, typer.Option("--name")] = "",
    objective: Annotated[str, typer.Option("--objective")] = "",
    status: Annotated[str, typer.Option("--status", help="proposed · active · paused · completed · archived")] = "",
    kind: Annotated[str, typer.Option("--kind", help="general · testing · reply · outreach")] = "",
    channel: Annotated[list[str] | None, typer.Option("--channel", help="Replace the channel set (repeatable)")] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Edit a campaign's name, objective, kind, status or channels."""
    from ..service import update_campaign

    patch = {k: v for k, v in (("name", name), ("objective", objective), ("status", status),
                               ("kind", kind)) if v}
    if channel:
        patch["channel_ids"] = channel
    if not patch:
        ch.error("nothing to change — pass --name, --objective, --status or --channel")
        raise typer.Exit(code=1)
    try:
        data = update_campaign(campaign_id, patch, store=_store())
    except (KeyError, ValueError) as exc:
        ch.error(str(exc).strip("'"))
        raise typer.Exit(code=1) from exc
    if _emit(data, as_json):
        return
    ch.success(f"updated {campaign_id}")


@campaign_app.command("delete")
def campaign_delete(
    campaign_id: Annotated[str, typer.Argument()],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Delete an unused campaign; one that documents or publications use is archived instead."""
    from ..service import delete_campaign

    try:
        data = delete_campaign(campaign_id, store=_store())
    except KeyError as exc:
        ch.error(str(exc).strip("'"))
        raise typer.Exit(code=1) from exc
    if _emit(data, as_json):
        return
    if data["deleted"]:
        ch.success(f"deleted {campaign_id}")
    else:
        refs = data["references"]
        ch.warning(f"archived {campaign_id} instead — {refs['contents']} document(s) and "
                   f"{refs['publications']} publication(s) still reference it")


content_app = typer.Typer(help="Draft, edit and review content.", no_args_is_help=True)
distribution_app.add_typer(content_app, name="content")


@content_app.command("new")
def content_new(
    project: Annotated[str, typer.Option("--project", help="Project id")],
    channel: Annotated[str, typer.Option("--channel", help="Destination channel id")] = "",
    campaign: Annotated[str, typer.Option("--campaign")] = "",
    title: Annotated[str, typer.Option("--title")] = "",
    locale: Annotated[str, typer.Option("--locale")] = "",
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Create a first draft scaffolded from the project's verified claims."""
    store = _store()
    content = create_content({
        "project_id": project, "channel_id": channel or None,
        "campaign_id": campaign or None, "title": title or None,
        "locale": locale or None,
    }, store)
    if _emit(content, as_json):
        return
    ch.success(f"draft {content['id']} · {len(content['blocks'])} blocks · v{content['version']}")
    ch.console.print(f"  [dim]Edit one block with[/dim] [cyan]{CMD} content block {content['id']} "
                     f"<block-id> --text '…'[/cyan]")


@content_app.command("show")
def content_show(
    content_id: Annotated[str, typer.Argument()],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Print a document block by block, with ids so a single block can be edited."""
    content = _store().get_content(content_id)
    if not content:
        ch.error(f"no content with id '{content_id}'")
        raise typer.Exit(code=1)
    if _emit(content, as_json):
        return
    ch.header(content["title"] or content_id)
    ch.console.print(f"  [dim]{content['status']} · v{content['version']} · "
                     f"{content['locale']} · {content['content_hash'][:12]}…[/dim]\n")
    for block in content["blocks"]:
        ch.console.print(f"  [dim]{block['id']}  {block['kind']}[/dim]")
        ch.console.print(f"    {block['text']}\n")


@distribution_app.command("adapters")
def distribution_adapters(
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Reviewed form maps on disk and whether each one is usable."""
    from .. import form_adapter

    rows = form_adapter.maps()
    if _emit(rows, as_json):
        return
    if not rows:
        ch.info("no reviewed form maps yet — every destination stays manual until one is written")
        ch.console.print("  [dim]A map is data/adapters/<channel-id>.json, written against the live form.[/dim]")
        return
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Map", style="bold", no_wrap=True)
    table.add_column("Channel", no_wrap=True)
    table.add_column("Reviewed", no_wrap=True)
    table.add_column("State", no_wrap=True)
    for row in rows:
        table.add_row(row["file"], str(row.get("channel_id") or "—"),
                      str(row.get("reviewed_at") or "—"),
                      "[green]● usable[/green]" if row["ok"] else "[red]✗ " + "; ".join(row["errors"])[:60] + "[/red]")
    ch.console.print(table)


@distribution_app.command("draft-map")
def distribution_draft_map(
    channel_id: Annotated[str, typer.Argument(help="The destination channel id")],
    profile: Annotated[str, typer.Option("--profile", help="Named automation browser profile (navig cdp profile list)")],
    out: Annotated[str, typer.Option("--out", help="Write the draft JSON here (default: print it)")] = "",
    url: Annotated[str, typer.Option("--url", help="The form page, when it is not the channel's own URL")] = "",
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Read a live form (read-only) and write a review draft — never a usable map."""
    import asyncio
    import datetime as _dt
    import json as _json

    from .. import form_adapter
    from ..cdp_operator import CdpFormOperator, OperatorError
    from ..service import _evidence_dir

    channel = _store().get_channel(channel_id)
    if not channel:
        ch.error(f"unknown channel '{channel_id}'")
        raise typer.Exit(code=1)
    policy_now = str(channel.get("automation_policy") or "unknown")
    if policy_now == "prohibited":
        ch.error(f"{channel_id} prohibits automated submission — a map would never be usable")
        raise typer.Exit(code=1)
    target = url or str(channel.get("url") or "")
    if not target:
        ch.error(f"{channel_id} has no URL; pass the form page with --url")
        raise typer.Exit(code=1)
    try:
        operator = CdpFormOperator.for_profile(profile, evidence_dir=_evidence_dir())

        async def _inspect() -> dict[str, Any]:
            await operator.navigate(target)
            await asyncio.sleep(1.5)  # let client-rendered forms mount
            return await operator.inspect_form()

        inspection = asyncio.run(asyncio.wait_for(_inspect(), timeout=60))
    except (OperatorError, TimeoutError) as exc:
        ch.error(f"could not read the form: {exc or 'timed out'}")
        raise typer.Exit(code=1) from exc
    draft = form_adapter.draft_map(channel=channel, inspection=inspection,
                                   inspected_at=_dt.date.today().isoformat())
    text = _json.dumps(draft, indent=2, ensure_ascii=False) + "\n"
    if out:
        from navig.platform.paths import resolve_user_path

        path = resolve_user_path(out)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    if _emit({"draft": draft, "path": str(path) if out else None}, as_json):
        return
    if not out:
        ch.console.print(text)
    summary = Table(box=None, show_header=True, padding=(0, 2))
    summary.add_column("Selector", no_wrap=True)
    summary.add_column("Type", no_wrap=True)
    summary.add_column("Suggested slot", no_wrap=True)
    summary.add_column("Label")
    for field in draft["fields"]:
        observed = field["observed"]
        summary.add_row(field["selector"][:48], str(observed.get("type") or ""),
                        field["suggested_slot"] or "[dim]—[/dim]", str(observed.get("label") or ""))
    ch.console.print(summary)
    ch.info(f"{len(draft['fields'])} fields · {len(draft['submit_candidates'])} submit candidate(s) · "
            f"automation policy {policy_now}")
    if draft["draft"]["challenge_seen"]:
        ch.warning("the page carries a challenge (CAPTCHA/anti-bot) — a run will stop there for a human")
    if policy_now != "allowed":
        ch.warning(f"automation policy is '{policy_now}': the map stays unusable until the site's "
                   "rules are confirmed and the channel's policy is 'allowed'")
    if out:
        ch.success(f"draft written · {path}")
    ch.console.print("  [dim]Next step: review it against the live form, then save it as "
                     f"data/adapters/{channel_id}.json and run[/dim] [cyan]{CMD} adapters[/cyan]")


@content_app.command("import")
def content_import(
    source: Annotated[str, typer.Option("--source", help="Article package root (e.g. marketing/launch-2026)")],
    project: Annotated[str, typer.Option("--project", help="Project the articles belong to")] = "navig",
    campaign: Annotated[str, typer.Option("--campaign", help="Campaign id to create once and attach every imported draft to")] = "",
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Report what would be imported")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Import a written article package and its platform adaptations as editable drafts."""
    from pathlib import Path

    from ..marketing import import_package

    result = import_package(_store(), Path(source), project_id=project,
                            apply=not dry_run, campaign=campaign or None)
    if _emit(result, as_json):
        return
    ch.header(f"Import · {source}")
    ch.console.print(
        f"  {result['found']} item(s) found · {result['created']} created · "
        f"{result['skipped']} already imported · {result['blocks']} blocks"
    )
    if result.get("campaign"):
        verb = "would attach to" if dry_run else "attached to"
        ch.console.print(
            f"  {result['adaptations']} platform adaptation(s) {verb} campaign "
            f"{result['campaign']}"
        )
    if dry_run:
        ch.info("dry run: nothing was written")
    else:
        ch.success("drafts are in the Studio, editable block by block")


@content_app.command("block")
def content_block(
    content_id: Annotated[str, typer.Argument()],
    block_id: Annotated[str, typer.Argument()],
    text: Annotated[str, typer.Option("--text", help="Replacement text for THIS block only")] = "",
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Replace exactly one block. Every save is a recoverable version."""
    if not text:
        ch.error("--text is required")
        raise typer.Exit(code=1)
    content = update_block(content_id, block_id, text=text, store=_store())
    if _emit(content, as_json):
        return
    ch.success(f"block {block_id} updated · v{content['version']} · {content['content_hash'][:12]}…")


@content_app.command("regenerate")
def content_regenerate(
    content_id: Annotated[str, typer.Argument()],
    block_id: Annotated[str, typer.Argument()],
    action: Annotated[str, typer.Option("--action", help="rewrite|shorten|expand|technical|mysterious|"
                                        "playful|direct|no-marketing|clarity|localize|three-alternatives")] = "rewrite",
    instruction: Annotated[str, typer.Option("--instruction", help="Custom instruction")] = "",
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Rewrite one block with the model. The rest of the article is untouched."""
    content = regenerate_block(content_id, block_id, action=action, instruction=instruction,
                              store=_store())
    if _emit(content, as_json):
        return
    ch.success(f"block {block_id} regenerated ({action}) · v{content['version']}")
    for index, alternative in enumerate(content.get("alternatives") or [], 1):
        ch.console.print(f"\n  [dim]alternative {index}[/dim]\n    {alternative}")


@content_app.command("review")
def content_review(
    content_id: Annotated[str, typer.Argument()],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Quality, canon and localisation review for one document."""
    report = review_content(content_id, _store())
    if _emit(report, as_json):
        return
    ch.header("Review")
    ch.console.print(f"  {report['word_count']} words · {report['char_count']} characters")
    failed = False
    for finding in report["quality"]["findings"]:
        line = f"{finding['rule']}: {finding['detail']}"
        if finding["severity"] == "error":
            failed = True
            ch.console.print(f"  [red]✗[/red] {line}")
        else:
            ch.console.print(f"  [yellow]·[/yellow] {line}")
    for finding in report["locale"]["findings"]:
        if finding["severity"] == "error":
            failed = True
            ch.console.print(f"  [red]✗[/red] {finding['detail']}")
        else:
            ch.console.print(f"  [yellow]·[/yellow] {finding['detail']}")
    for limit in report["limits"]:
        if not limit["ok"]:
            ch.console.print(f"  [yellow]·[/yellow] {limit['field']} is "
                             f"{limit['length']}/{limit['limit']} characters")
    if report["ok"]:
        ch.success("passes every check this app can make offline")
    if failed:
        raise typer.Exit(code=1)


# ── research ────────────────────────────────────────────────────────────────

research_app = typer.Typer(help="Validate, dedupe and import researched channels.",
                           no_args_is_help=True)
distribution_app.add_typer(research_app, name="research")


@research_app.command("validate")
def research_validate(
    file: Annotated[str, typer.Option("--file", help="JSON file: an array of channel records")],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Check records against the research contract before anything is imported."""
    from pathlib import Path

    from .. import research

    records = research.load(Path(file))
    errors = [{"index": index, "error": problem}
              for index, record in enumerate(records)
              for problem in research.validate(record, f"record[{index}]")]
    if _emit({"records": len(records), "valid": len(records) - len({e['index'] for e in errors}),
              "errors": errors}, as_json):
        return
    if errors:
        ch.error(f"{len(errors)} problem(s) in {len(records)} record(s)")
        for row in errors[:20]:
            ch.console.print(f"  [dim]·[/dim] {row['error']}")
    else:
        ch.success(f"all {len(records)} record(s) satisfy the contract")


@research_app.command("import")
def research_import(
    file: Annotated[str, typer.Option("--file", help="JSON file: an array of channel records")],
    project: Annotated[str, typer.Option("--project", help="Score only for this project")] = "",
    with_invalid: Annotated[bool, typer.Option("--with-invalid", help="Import the valid records even if some fail")] = False,
    apply: Annotated[bool, typer.Option("--apply", help="Write the records")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Import researched channels; refuses unless every record is valid."""
    from pathlib import Path

    from .. import research

    result = research.import_records(
        _store(), research.load(Path(file)), source=str(file),
        project_ids=[project] if project else None,
        skip_invalid=with_invalid, apply=apply)
    if _emit(result, as_json):
        return
    if result.get("errors"):
        ch.error(f"{len(result['errors'])} record problem(s)")
        for row in result["errors"][:10]:
            ch.console.print(f"  [dim]·[/dim] {row['error']}")
        if not result.get("applied"):
            return
    if result.get("dry_run"):
        ch.info(f"dry run: {result['would_import']} record(s) would be imported")
        return
    ch.success(f"{result.get('imported', 0)} channel(s) imported · "
               f"{len(result.get('merges') or [])} merged")


@research_app.command("stale")
def research_stale(
    days: Annotated[int, typer.Option("--days", help="Freshness window (default: the module's stale_days setting)")] = 0,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Channels whose verification is older than the window (or never happened)."""
    from .. import research

    if days <= 0:
        from .. import settings as module_settings

        days = int(module_settings.load()["stale_days"])
    rows = research.stale(_store(), days=days)
    if _emit(rows, as_json):
        return
    if not rows:
        ch.success("every verification is inside the freshness window")
        return
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Channel", style="bold", no_wrap=True)
    table.add_column("Status", no_wrap=True)
    table.add_column("Verified", no_wrap=True)
    table.add_column("Age", no_wrap=True)
    for row in rows[:40]:
        table.add_row(row["name"], row["status"], str(row["verified_at"] or "never"),
                      f"{row['age_days']}d" if row["age_days"] is not None else "—")
    ch.console.print(table)
    ch.console.print(f"\n  [dim]{len(rows)} channel(s) need a re-read before use[/dim]")


# ── publications ────────────────────────────────────────────────────────────

pub_app = typer.Typer(help="Prepare, approve, submit and record publications.",
                      no_args_is_help=True)
distribution_app.add_typer(pub_app, name="publish")
distribution_app.add_typer(telegram_app, name="telegram")
distribution_app.add_typer(broadcast_app, name="broadcast")


@pub_app.command("prepare")
def publish_prepare(
    project: Annotated[str, typer.Option("--project")],
    channel: Annotated[str, typer.Option("--channel")],
    content: Annotated[str, typer.Option("--content")],
    identity: Annotated[str, typer.Option("--identity")],
    is_update: Annotated[bool, typer.Option("--update", help="Re-listing an existing entry")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Run the gate and create the publication row (or return the existing one)."""
    result = prepare_publication({
        "project_id": project, "channel_id": channel, "content_id": content,
        "identity_id": identity, "is_update": is_update,
    }, _store())
    if _emit(result, as_json):
        return
    publication = result["publication"]
    ch.header(f"Publication · {publication['id']}")
    ch.console.print(f"  [dim]status[/dim] {publication['status']}   "
                     f"[dim]mode[/dim] {publication['mode']}   "
                     f"[dim]key[/dim] {publication['idempotency_key'][:12]}…")
    report = result.get("gate") or {}
    blocked = bool(report.get("blockers"))
    for blocker in report.get("blockers") or []:
        ch.console.print(f"  [red]✗[/red] {blocker['check']}: {blocker['detail']}")
    for warning in report.get("warnings") or []:
        ch.console.print(f"  [yellow]·[/yellow] {warning['check']}: {warning['detail']}")
    if publication["mode"] == policy.MANUAL and not blocked:
        ch.console.print(f"\n  [dim]Manual destination. Run[/dim] [cyan]{CMD} publish run "
                         f"{publication['id']}[/cyan] [dim]to build the package.[/dim]")
    elif publication["status"] == "NEEDS_APPROVAL":
        ch.console.print(f"\n  [dim]Approve it with[/dim] [cyan]{CMD} publish approve "
                         f"{publication['id']} --by <you>[/cyan]")
    if blocked or publication["status"] == "BLOCKED":
        raise typer.Exit(code=1)


@pub_app.command("approve")
def publish_approve(
    publication_id: Annotated[str, typer.Argument()],
    by: Annotated[str, typer.Option("--by", help="Who is approving")] = "operator",
    note: Annotated[str, typer.Option("--note")] = "",
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Bind an approval to the exact content hash, identity and destination."""
    result = approve_publication(publication_id, by=by, note=note or None, store=_store())
    if _emit(result, as_json):
        return
    ch.success(f"approved {publication_id} · {result['approval']['content_hash'][:12]}…")


@pub_app.command("reject")
def publish_reject(
    publication_id: Annotated[str, typer.Argument()],
    reason: Annotated[str, typer.Option("--reason")] = "",
    by: Annotated[str, typer.Option("--by")] = "operator",
) -> None:
    """Record a rejection with its reason."""
    reject_publication(publication_id, by=by, reason=reason, store=_store())
    ch.success(f"rejected {publication_id}")


@pub_app.command("run")
def publish_run(
    publication_id: Annotated[str, typer.Argument()],
    retry: Annotated[bool, typer.Option("--retry", help="Actually re-submit after an uncertain (RETRYABLE_ERROR) attempt — verify first")] = False,
    profile: Annotated[str, typer.Option("--profile", help="Named automation browser profile for a reviewed form destination (navig cdp profile list)")] = "",
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Execute the publication: manual package, delegated Social post, reviewed form, or a refusal."""
    try:
        from ..social_bridge import publish_to_social as _social
    except Exception:  # noqa: BLE001 — navig-social absent → honest refusal below
        _social = None
    operator = None
    if profile:
        from ..cdp_operator import CdpFormOperator, OperatorError
        from ..service import _evidence_dir

        try:
            operator = CdpFormOperator.for_profile(profile, evidence_dir=_evidence_dir())
        except OperatorError as exc:
            ch.error(str(exc))
            raise typer.Exit(code=1) from exc
    result = publish(publication_id, store=_store(), social_publish=_social, retry=retry,
                     form_operator=operator)
    if _emit(result, as_json):
        return
    if result.get("manual_package"):
        ch.header("Manual package — nothing was submitted")
        ch.console.print(result["manual_package"])
        ch.console.print(f"\n  [dim]Evidence written to[/dim] {result['evidence']}")
        ch.console.print(f"  [dim]After you submit it by hand, record it with[/dim] "
                         f"[cyan]{CMD} publish record {publication_id} --url <public-page>[/cyan]")
        return
    status = str((result.get("publication") or {}).get("status") or "")
    if result.get("published"):
        ch.success(f"published · {(result.get('publication') or {}).get('url')}")
    elif result.get("ok") and status == "SUBMITTED":
        ch.warning("submitted · the public URL is not verified yet — run "
                   f"[cyan]{CMD} publish verify {publication_id}[/cyan] once it is live")
    elif result.get("ok"):
        ch.success(f"accepted · status {status or 'unchanged'}")
    else:
        ch.error(result.get("error") or "not published")
        if result.get("hint"):
            ch.console.print(f"  [dim]{result['hint']}[/dim]")


@pub_app.command("record")
def publish_record(
    publication_id: Annotated[str, typer.Argument()],
    url: Annotated[str, typer.Option("--url", help="The PUBLIC page url, not the form")],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Record the operator's own submission and verify the public URL."""
    result = mark_published(publication_id, url=url, store=_store())
    if _emit(result, as_json):
        return
    check = result["verification"]
    if check["ok"]:
        ch.success(f"published and verified ({check['status']}) · {url}")
    else:
        ch.warning(f"recorded as needs-update: the url answered {check.get('status') or check.get('error')}")


@pub_app.command("verify")
def publish_verify(
    publication_id: Annotated[str, typer.Argument()],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Re-check a published URL and update its status."""
    result = verify_publication(publication_id, _store())
    if _emit(result, as_json):
        return
    check = result.get("verification") or {}
    (ch.success if check.get("ok") else ch.warning)(
        f"{publication_id}: {check.get('status') or check.get('error') or 'unverified'}")


@pub_app.command("due")
def publish_due_cmd(
    dry_run: Annotated[bool, typer.Option("--dry-run", help="List what is due; submit nothing")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Submit every scheduled publication whose approved time has passed."""
    from ..service import publish_due

    try:
        from ..social_bridge import publish_to_social as _social
    except Exception:  # noqa: BLE001 — navig-social absent → social rows refuse honestly
        _social = None
    result = publish_due(store=_store(), dry_run=dry_run, social_publish=_social)
    if _emit(result, as_json):
        return
    if not result["due"]:
        ch.info("nothing is due")
        return
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Publication", no_wrap=True)
    table.add_column("Project", no_wrap=True)
    table.add_column("Scheduled", no_wrap=True)
    table.add_column("Outcome")
    failed = False
    for row in result["results"]:
        if dry_run:
            outcome = "[dim]would submit[/dim]"
        elif row.get("ok"):
            outcome = f"[green]● {row.get('status')}[/green]"
        else:
            failed = True
            outcome = f"[red]✗ {row.get('error') or row.get('status')}[/red]"
        table.add_row(row["id"], row["project_id"], str(row.get("scheduled_for") or "—"), outcome)
    ch.console.print(table)
    if dry_run:
        ch.info("dry run: nothing was submitted")
    if failed:
        raise typer.Exit(code=1)


@pub_app.command("journal")
def publish_journal(
    project: Annotated[str, typer.Option("--project")] = "",
    status_filter: Annotated[str, typer.Option("--status")] = "",
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """The publication journal."""
    rows = _store().list_publications(project or None, status_filter or None)
    if _emit(rows, as_json):
        return
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Id", no_wrap=True)
    table.add_column("Channel", style="bold", no_wrap=True)
    table.add_column("Mode", no_wrap=True)
    table.add_column("Status", no_wrap=True)
    table.add_column("Published", no_wrap=True)
    table.add_column("Url", overflow="fold")
    for row in rows:
        bucket = states.bucket(str(row.get("status")))
        glyph = {"open": "[yellow]●[/yellow]", "live": "[green]●[/green]"}.get(bucket, "[red]●[/red]")
        table.add_row(row["id"], row.get("channel_name") or row["channel_id"], row["mode"],
                      f"{glyph} {row['status']}", str(row.get("published_at") or "—"),
                      str(row.get("url") or "—"))
    ch.console.print(table)


# ── maintenance ─────────────────────────────────────────────────────────────

@distribution_app.command("maintain")
def distribution_maintain(
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Recompute eligibility, list stale verifications, and report the policy."""
    store = _store()
    from ..service import maintenance

    data = maintenance(store)
    stale = data["stale_channels"]
    recomputed = data["recomputed_pairs"]
    if _emit(data, as_json):
        return
    ch.success(f"recomputed {recomputed} project×channel pairs")
    if data.get("expired_scheduled_posts"):
        ch.info(f"parked {data['expired_scheduled_posts']} expired scheduled post(s)")
    if stale:
        ch.warning(f"{len(stale)} channel(s) need re-verification:")
        for row in stale[:20]:
            ch.console.print(f"  [dim]·[/dim] {row['name']} ({row['age_days']} days)")
    else:
        ch.info("every verification is inside the freshness window")


@distribution_app.command("seed")
def distribution_seed(
    force: Annotated[bool, typer.Option("--force", help="Re-import over existing data")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Import the bundled channel research, campaigns and identities."""
    from .. import seed

    result = seed.import_all(get_store(), force=force)
    if _emit(result, as_json):
        return
    if result.get("applied"):
        counts = result.get("counts") or {}
        ch.success("imported: " + " · ".join(f"{k}={v}" for k, v in counts.items()))
    else:
        ch.info(result.get("reason") or "already imported")


@distribution_app.command("analytics")
def distribution_analytics(
    project: Annotated[str, typer.Option("--project")],
    sync: Annotated[bool, typer.Option("--sync", help="Copy what NAVIG Social measured first")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Measured outcomes — and explicit gaps where nothing was measured."""
    store = _store()
    synced = None
    if sync:
        from ..analytics import sync_from_social

        synced = sync_from_social(store, project)
        if not as_json:
            if synced.get("ok"):
                ch.success(f"copied {synced['events']} measurement(s) from NAVIG Social")
            else:
                ch.warning(synced.get("error") or "could not read NAVIG Social")
    data = analytics(project, store)
    if _emit({"analytics": data, "sync": synced}, as_json):
        return
    ch.header(f"Analytics · {data['project']['name']}")
    ch.console.print(f"  {data['published']}/{data['publications']} publications are live")
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Funnel step", no_wrap=True)
    table.add_column("Measured", no_wrap=True)
    table.add_column("Value", no_wrap=True)
    for step in data["funnel"]:
        table.add_row(step["step"],
                      "[green]● yes[/green]" if step["measured"] else "[dim]○ not measured[/dim]",
                      str(step["value"]) if step["measured"] else "[dim]—[/dim]")
    ch.console.print(table)
    ch.console.print(f"\n  [dim]{data['note']}[/dim]")


@distribution_app.command("schedule")
def distribution_schedule(
    cron: Annotated[str, typer.Option("--cron", help="Cron expression, e.g. '0 6 * * *'")] = "0 6 * * *",
    enable: Annotated[bool, typer.Option("--enable/--disable")] = True,
    publish_due: Annotated[bool, typer.Option("--publish-due", help="Also schedule `publish due` (every 15 min): submits only rows a human approved FOR that time")] = False,
) -> None:
    """Schedule re-verification and re-scoring through NAVIG's own scheduler.

    The job runs ``navig distribution maintain --json``. It never publishes: a
    scheduled task can prepare and re-check, but a publication still needs its
    own gate and its own human decision.
    """
    try:
        from navig.scheduler.habit_store import create_job

        job = create_job("distribution:maintain", cron, f"{CMD} maintain --json",
                         enabled=enable, timeout_seconds=300, replace=True)
    except Exception as exc:  # noqa: BLE001 — no daemon, no scheduler; say so
        ch.error(f"could not schedule through NAVIG: {exc}")
        raise typer.Exit(code=1) from exc
    ch.success(f"scheduled 'distribution:maintain' ({cron}) · job {job.get('id')}")
    ch.console.print("  [dim]It re-verifies and re-scores. It never publishes by itself.[/dim]")
    if publish_due:
        try:
            due_job = create_job("distribution:publish-due", "*/15 * * * *",
                                 f"{CMD} publish due --json",
                                 enabled=enable, timeout_seconds=600, replace=True)
        except Exception as exc:  # noqa: BLE001
            ch.error(f"could not schedule 'distribution:publish-due': {exc}")
            raise typer.Exit(code=1) from exc
        ch.success(f"scheduled 'distribution:publish-due' (*/15 * * * *) · job {due_job.get('id')}")
        ch.console.print("  [dim]It submits only SCHEDULED rows whose approval binds that exact time.[/dim]")


def main() -> int:
    """Standalone entry point (``navig-distribution``)."""
    try:
        distribution_app(prog_name="navig-distribution")
        return 0
    except SystemExit as exc:  # typer exits 0/1/2
        return int(exc.code or 0)


# Imported last: it registers `testers` on the app above and needs `_emit` to exist.
from .testers import testers_app  # noqa: E402,F401  (sub-app registration)


# Vacation mode is registered here for the same reason: it needs `_emit` from above.
from .vacation import vacation_app  # noqa: E402,F401  (sub-app registration)
