"""navig github issue-logs — archive the debug logs linked from GitHub issues.

Bug reports link their logs on paste services (dpaste, paste.rs, pastebin) that delete the
text after a while, or attach them as files. This saves each issue thread plus every log it
links under ``<out>/<number>/`` so the evidence outlives the paste.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
from navig_sdk import console as ch

_STATE_STYLE = {"saved": "green", "kept": "dim", "expired": "yellow", "failed": "red"}
_STATE_GLYPH = {"saved": "●", "kept": "○", "expired": "◌", "failed": "✗"}


def _size(n: int) -> str:
    if not n:
        return "—"
    return f"{n / 1024:.1f} KB" if n < 1024 * 1024 else f"{n / (1024 * 1024):.1f} MB"


def issue_logs(
    numbers: Annotated[list[int] | None, typer.Argument(help="Issue numbers (default: every open issue)")] = None,
    repo: Annotated[str | None, typer.Option("--repo", "-r", help="owner/name (default: this checkout's origin)")] = None,
    all_states: Annotated[bool, typer.Option("--all", help="Open and closed issues")] = False,
    out: Annotated[Path, typer.Option("--out", "-o", help="Archive folder (relative to where you run it)")] = Path(".dev/issue-logs"),
    force: Annotated[bool, typer.Option("--force", help="Download again even when a log is already archived")] = False,
    json_out: Annotated[bool, typer.Option("--json", help="Machine-readable output")] = False,
):
    """Archive the debug logs linked from GitHub issues, before their paste links expire.

    Finds dpaste, paste.rs and pastebin links and files dropped into the issue, saves each one
    with the issue thread as markdown, and keeps what is already archived. Paste hosts are asked
    one request at a time (dpaste allows one per second).

    Examples:
        navig github issue-logs --repo cybesis/screensavers
        navig github issue-logs 19 21 --repo cybesis/screensavers
        navig github issue-logs --all --out ./support/logs
    """
    from navig_github._typed_path import resolve_user_path
    from navig_github.commands.github import _resolve_github_token
    from navig_github.commands.reviews import _repo
    from navig_github.issue_logs import (
        ArchiveStats,
        GitHubError,
        Throttle,
        archive_issue,
        list_comments,
        list_issues,
        system_fetcher,
        requests_getter,
    )

    target = _repo(repo)
    folder = resolve_user_path(out)
    get = requests_getter(_resolve_github_token())

    try:
        issues = list_issues(get, target, state="all" if all_states else "open", numbers=numbers or [])
        stats = ArchiveStats()
        fetch, throttle = system_fetcher(), Throttle()
        for issue in issues:
            archive_issue(issue, list_comments(get, target, issue), folder,
                          fetch=fetch, throttle=throttle, force=force, stats=stats)
    except GitHubError as exc:
        ch.error(f"GitHub: {exc}")
        raise typer.Exit(1) from exc

    failed = stats.count("failed")
    if json_out:
        ch.emit_json({"repo": target, "out": str(folder), **stats.as_dict()})
        raise typer.Exit(1 if failed else 0)

    if stats.outcomes:
        from rich.table import Table

        table = Table(box=None, show_header=True, padding=(0, 2))
        table.add_column("Issue", justify="right", no_wrap=True)
        table.add_column("State", no_wrap=True)
        table.add_column("Size", justify="right", no_wrap=True)
        table.add_column("Log")
        for o in stats.outcomes:
            style = _STATE_STYLE[o.state]
            label = f"[{style}]{_STATE_GLYPH[o.state]} {o.state}[/{style}]"
            where = Path(o.file).name if o.state in ("saved", "kept") else f"{o.url} ({o.detail})"
            table.add_row(f"#{o.issue}", label, _size(o.size), where)
        ch.console.print(table)

    summary = (f"{stats.scanned} issue(s) scanned, {stats.with_logs} with logs: "
               f"{stats.count('saved')} saved · {stats.count('kept')} already archived · "
               f"{stats.count('expired')} expired · {failed} failed")
    (ch.warning if failed else ch.success)(summary)
    ch.dim(f"Archive: {folder}")
    if failed:
        ch.dim(f"Next: navig github issue-logs --repo {target} (re-run retries the failed ones)")
        raise typer.Exit(1)
