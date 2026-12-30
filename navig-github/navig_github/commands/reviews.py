"""navig github reviews — review debt: PR review findings tracked until verified.

  scan     import every PR's review threads, reviews and comments (paged, resumable)
  status   counts by status / severity / provider
  list     findings, filtered
  show     one finding in full, with its verdict history
  set      record a verdict (status + evidence)
  import   apply a batch of verdicts from a JSON file
  report   markdown or JSON report
  check    exit 1 when a PR carries a confirmed-open P0/P1 (landing gate)
  open     open the original review thread in the browser
"""

from __future__ import annotations

import json
import subprocess
import webbrowser
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any

import typer
from navig_sdk import console as ch
from navig_sdk.host import config_dir

reviews_app = typer.Typer(
    name="reviews",
    help="🔎 Review debt: PR review findings (Codex, Copilot, humans) tracked until verified",
    no_args_is_help=True,
)

RepoOpt = Annotated[str | None, typer.Option("--repo", "-r", help="owner/name (default: this checkout's origin)")]
JsonOpt = Annotated[bool, typer.Option("--json", help="Machine-readable output")]
LedgerOpt = Annotated[Path | None, typer.Option("--ledger", hidden=True, help="Ledger file override")]

_STATUS_STYLE = {
    "confirmed_open": "red", "reproduced": "red", "reopened": "red", "blocked": "yellow",
    "needs_human_review": "yellow", "new": "dim", "fix_in_progress": "cyan", "fix_pr_open": "cyan",
    "verified_fixed": "green", "already_fixed": "green", "superseded": "green",
    "false_positive": "green", "not_applicable": "green",
}


def _origin_repo() -> str | None:
    from navig_github._typed_path import resolve_user_path

    try:
        # The operator's folder: navig has already moved to the active space by now.
        url = subprocess.run(["git", "remote", "get-url", "origin"],
                             cwd=str(resolve_user_path(".")), capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=5, check=True).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    tail = url.removesuffix(".git").replace(":", "/").split("/")
    return "/".join(tail[-2:]) if len(tail) >= 2 and "github" in url else None


def _repo(repo: str | None) -> str:
    resolved = repo or _origin_repo()
    if not resolved or "/" not in resolved:
        ch.error("No repository: pass --repo owner/name (or run inside a GitHub checkout).")
        raise typer.Exit(2)
    return resolved


def _ledger(repo: str | None, ledger_path: Path | None):
    from navig_github.reviews.ledger import Ledger, LedgerError, default_path

    name = _repo(repo)
    try:
        return Ledger(ledger_path or default_path(config_dir(), name), name)
    except LedgerError as exc:
        ch.error(str(exc))
        raise typer.Exit(1) from exc


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@reviews_app.command("scan")
def reviews_scan(
    repo: RepoOpt = None,
    full: Annotated[bool, typer.Option("--full", help="Re-walk every PR (default: incremental after the first import)")] = False,
    max_pages: Annotated[int | None, typer.Option("--max-pages", help="Stop after N pages (resume later)")] = None,
    json_out: JsonOpt = False,
    ledger_path: LedgerOpt = None,
):
    """Import review findings from every PR — open, closed and merged.

    Examples:
        navig github reviews scan --repo navig-run/labs
        navig github reviews scan --full
    """
    from navig_github.commands.github import _resolve_github_token
    from navig_github.reviews.sync import SyncError, requests_transport, sync

    led = _ledger(repo, ledger_path)
    token = _resolve_github_token()
    if not token:
        ch.warning("No GitHub token — review threads need one for most repos (navig github token set).")

    def progress(st) -> None:
        if not json_out:
            ch.dim(f"  page {st.pages} · {st.prs_seen} PRs · +{st.new} new · {st.updated} updated")

    try:
        stats = sync(led, requests_transport(token), full=full, max_pages=max_pages, on_page=progress)
    except SyncError as exc:
        ch.error(f"Scan stopped: {exc}")
        ch.info("Progress up to the last page is saved; run the same command again to resume.")
        raise typer.Exit(1) from exc

    if json_out:
        ch.emit_json({"repo": led.repo, **stats.as_dict(), "summary": led.summary()})
        return
    rng = stats.as_dict()["pr_range"]
    (ch.success if stats.complete else ch.warning)(
        f"{stats.mode} scan of {led.repo}: {stats.prs_seen} PRs"
        + (f" (#{rng[0]}–#{rng[1]})" if rng else "")
        + f" of {stats.total_prs}, {stats.pages} pages · {stats.new} new · {stats.updated} updated"
        + ("" if stats.complete else " — incomplete, run again to resume")
    )
    ch.info(f"Next: navig github reviews status --repo {led.repo}")


@reviews_app.command("status")
def reviews_status(repo: RepoOpt = None, json_out: JsonOpt = False, ledger_path: LedgerOpt = None):
    """Review-debt counts by status, severity and provider."""
    led = _ledger(repo, ledger_path)
    s = led.summary()
    if json_out:
        ch.emit_json(s)
        return
    if not s["findings"]:
        ch.info(f"No findings recorded for {led.repo}. Next: navig github reviews scan --repo {led.repo}")
        return
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Status", no_wrap=True)
    for sev in ("P0", "P1", "P2", "P3", "-"):
        table.add_column(sev, justify="right", no_wrap=True)
    table.add_column("Total", justify="right", no_wrap=True)
    grid: dict[str, dict[str, int]] = {}
    for f in led.findings.values():
        row = grid.setdefault(f.get("status") or "new", {})
        row[f.get("severity") or "-"] = row.get(f.get("severity") or "-", 0) + 1
    for status, row in sorted(grid.items(), key=lambda kv: -sum(kv[1].values())):
        style = _STATUS_STYLE.get(status, "")
        table.add_row(f"[{style}]{status}[/{style}]" if style else status,
                      *(str(row.get(sv, "")) for sv in ("P0", "P1", "P2", "P3", "-")),
                      str(sum(row.values())))
    ch.console.print(table)
    providers = " · ".join(f"{k} {v}" for k, v in s["by_provider"].items())
    ch.info(f"{s['findings']} findings on {s['prs_with_findings']} PRs ({providers}); "
            f"{s['open']} open · {s['blocking_p0_p1']} confirmed P0/P1 · "
            f"{s['unresolved_on_github']} threads unresolved on GitHub")
    nxt = "navig github reviews list --status confirmed_open" if s["blocking_p0_p1"] else "navig github reviews list --status new"
    ch.dim(f"Next: {nxt}")


@reviews_app.command("list")
def reviews_list(
    repo: RepoOpt = None,
    status: Annotated[str | None, typer.Option("--status", "-s")] = None,
    severity: Annotated[str | None, typer.Option("--severity", "-p", help="P0..P3")] = None,
    provider: Annotated[str | None, typer.Option("--provider", help="codex · copilot · human · bot")] = None,
    pr: Annotated[int | None, typer.Option("--pr")] = None,
    open_only: Annotated[bool, typer.Option("--open", help="Only findings that are still debt")] = False,
    limit: Annotated[int, typer.Option("--limit", "-n")] = 50,
    json_out: JsonOpt = False,
    ledger_path: LedgerOpt = None,
):
    """List findings, most severe first."""
    led = _ledger(repo, ledger_path)
    rows = led.select(status=status, severity=severity, provider=provider, pr=pr, open_only=open_only)
    if json_out:
        ch.emit_json(rows[:limit] if limit else rows)
        return
    if not rows:
        ch.info("No findings match.")
        return
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    for col in ("PR", "Sev", "Status", "Who"):
        table.add_column(col, no_wrap=True)
    table.add_column("Finding")
    table.add_column("Where", no_wrap=True, style="dim")
    for f in rows[:limit]:
        style = _STATUS_STYLE.get(f.get("status") or "", "")
        st = f.get("status") or "new"
        where = f"{f.get('path') or '—'}" + (f":{f['line']}" if f.get("line") else "")
        table.add_row(f"#{f['pr']}", f.get("severity") or "-", f"[{style}]{st}[/{style}]" if style else st,
                      f.get("provider") or "?", f.get("title") or "", where[-48:])
    ch.console.print(table)
    more = f" (showing {limit} of {len(rows)})" if limit and len(rows) > limit else ""
    ch.dim(f"{len(rows)} findings{more}. Next: navig github reviews show <id-or-url>")


def _get(led, ref: str) -> dict[str, Any]:
    fid = led.resolve_ref(ref)
    if not fid:
        ch.error(f"No finding {ref!r} in {led.repo}.")
        raise typer.Exit(1)
    return led.findings[fid]


@reviews_app.command("show")
def reviews_show(ref: str, repo: RepoOpt = None, json_out: JsonOpt = False, ledger_path: LedgerOpt = None):
    """One finding in full: the claim, where it lives, the verdict and its history."""
    led = _ledger(repo, ledger_path)
    f = _get(led, ref)
    if json_out:
        ch.emit_json(f)
        return
    for k in ("id", "pr", "severity", "provider", "status", "path", "line", "url", "evidence",
              "current_location", "remediation"):
        if f.get(k) not in (None, ""):
            ch.kv(k, f.get(k))
    ch.console.print(f.get("body") or "", markup=False, highlight=False)
    for h in f.get("history") or []:
        ch.dim(f"  {h.get('at') or '?'}  {h.get('from')} → {h.get('to')}  by {h.get('by')}: {h.get('evidence') or ''}")


@reviews_app.command("set")
def reviews_set(
    ref: str,
    status: Annotated[str, typer.Option("--status", "-s")],
    evidence: Annotated[str, typer.Option("--evidence", "-e", help="What proves it: commit, test, file:line")] = "",
    remediation: Annotated[str | None, typer.Option("--remediation", help="Fix commit or PR url")] = None,
    repo: RepoOpt = None,
    ledger_path: LedgerOpt = None,
):
    """Record a verdict. Closing statuses require evidence."""
    from navig_github.reviews.ledger import CLOSED_STATUSES, LedgerError

    if status in CLOSED_STATUSES and not evidence.strip():
        ch.error(f"'{status}' closes the finding — give --evidence (a commit, test or file:line).")
        raise typer.Exit(2)
    led = _ledger(repo, ledger_path)
    f = _get(led, ref)
    try:
        led.set_verdict(f["id"], status, evidence=evidence, by="operator", at=_now(), remediation=remediation)
    except LedgerError as exc:
        ch.error(str(exc))
        raise typer.Exit(2) from exc
    led.save()
    ch.success(f"{f['id']} → {led.findings[f['id']]['status']}")


@reviews_app.command("import")
def reviews_import(
    file: Annotated[Path, typer.Argument(help="JSON list of {id|url, status, evidence, ...}")],
    by: Annotated[str, typer.Option("--by", help="Who produced these verdicts")] = "agent",
    repo: RepoOpt = None,
    json_out: JsonOpt = False,
    ledger_path: LedgerOpt = None,
):
    """Apply a batch of verdicts (e.g. from a verification run). Unknown refs are reported, not guessed."""
    from navig_github.reviews.ledger import LedgerError

    led = _ledger(repo, ledger_path)
    try:
        items = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        ch.error(f"Cannot read {file}: {exc}")
        raise typer.Exit(1) from exc
    applied, unknown, rejected = 0, [], []
    at = _now()
    for item in items:
        ref = item.get("id") or item.get("url") or ""
        fid = led.resolve_ref(ref) or (led.resolve_ref(item["url"]) if item.get("url") else None)
        if not fid:
            unknown.append(ref)
            continue
        extra = {k: item.get(k) for k in ("confidence", "current_location", "fix_plan", "effort",
                                          "platform", "owner_gated", "duplicate_of", "remediation")}
        try:
            led.set_verdict(fid, item["status"], evidence=item.get("evidence", ""), by=by,
                            at=item.get("at") or at, **extra)
            applied += 1
        except (LedgerError, KeyError) as exc:
            rejected.append(f"{ref}: {exc}")
    led.save()
    result = {"applied": applied, "unknown": unknown, "rejected": rejected}
    if json_out:
        ch.emit_json(result)
    else:
        ch.success(f"Applied {applied} verdicts to {led.repo}.")
        if unknown:
            ch.warning(f"{len(unknown)} refs match no finding (run scan first?): {', '.join(unknown[:5])}")
        if rejected:
            ch.warning(f"{len(rejected)} rejected: {'; '.join(rejected[:5])}")
    if unknown or rejected:
        raise typer.Exit(1)


@reviews_app.command("report")
def reviews_report(
    repo: RepoOpt = None,
    fmt: Annotated[str, typer.Option("--format", "-f", help="md | json")] = "md",
    out: Annotated[Path | None, typer.Option("--out", "-o")] = None,
    ledger_path: LedgerOpt = None,
):
    """Human (markdown) or machine (JSON) review-debt report."""
    from navig_github.reviews.report import render_json, render_markdown

    led = _ledger(repo, ledger_path)
    if fmt not in ("md", "json"):
        ch.error("--format must be md or json")
        raise typer.Exit(2)
    text = render_json(led) if fmt == "json" else render_markdown(led)
    if out:
        out.write_text(text, encoding="utf-8")
        ch.success(f"Wrote {out}")
    else:
        ch.raw_print(text)


@reviews_app.command("check")
def reviews_check(
    pr: Annotated[int | None, typer.Option("--pr", help="Only this PR (default: whole repo)")] = None,
    severity: Annotated[str, typer.Option("--severity", help="Block at this priority or worse")] = "P1",
    repo: RepoOpt = None,
    json_out: JsonOpt = False,
    ledger_path: LedgerOpt = None,
):
    """Exit 1 when confirmed-open findings at or above --severity remain (unverified ones never block)."""
    led = _ledger(repo, ledger_path)
    rows = led.blocking(pr=pr, max_severity=severity.upper())
    if json_out:
        ch.emit_json({"blocking": len(rows), "findings": [{"id": f["id"], "title": f.get("title"),
                                                           "url": f.get("url")} for f in rows]})
    elif rows:
        ch.error(f"{len(rows)} confirmed-open finding(s) at {severity.upper()} or worse:")
        for f in rows[:20]:
            ch.raw_print(f"  #{f['pr']} {f.get('severity')} {f.get('title')}  {f.get('url')}")
    else:
        ch.success(f"No confirmed-open {severity.upper()}+ review findings" + (f" on #{pr}." if pr else "."))
    if rows:
        raise typer.Exit(1)


@reviews_app.command("open")
def reviews_open(ref: str, repo: RepoOpt = None, ledger_path: LedgerOpt = None):
    """Open the original review thread (or the fix, when one is recorded)."""
    led = _ledger(repo, ledger_path)
    f = _get(led, ref)
    url = f.get("url") or f.get("pr_url")
    if not url or not webbrowser.open(url):
        ch.error(f"Could not open a browser. URL: {url}")
        raise typer.Exit(1)
    ch.success(f"Opened {url}")
