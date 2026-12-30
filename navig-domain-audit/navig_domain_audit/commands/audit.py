"""``navig domain-audit …`` — the CLI seam.

Five verbs, each one a different question:

``audit``    collect + score + store (the only verb that touches the network)
``show``     read back the latest stored run
``history``  the score over time for one domain
``score``    recompute the rubric from a stored run (no network)
``explain``  print the rubric: weights and why each criterion exists
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Optional

import typer

from navig_domain_audit import audit as audit_mod, score as score_mod, store

domain_audit_app = typer.Typer(
    name="domain-audit",
    help="🌐 Domain Audit: passive external security audit — WHOIS/RDAP concealment, DNS "
    "posture (DNSSEC · CAA · wildcard), TLS metadata, email authentication, reputation and "
    "a reproducible 0-100 scam-risk score. Stored per domain, re-readable without network.",
    no_args_is_help=True,
)

JsonOpt = Annotated[bool, typer.Option("--json", help="Machine-readable JSON output.")]


def _emit(data) -> None:
    typer.echo(json.dumps(data, indent=2, ensure_ascii=False, default=str))


def _summary(report: dict) -> None:
    scored = report.get("score") or {}
    findings = report.get("findings") or []
    p1 = [f for f in findings if f["severity"] == "P1"]
    p2 = [f for f in findings if f["severity"] == "P2"]
    p3 = [f for f in findings if f["severity"] == "P3"]
    domain = report.get("domain")
    typer.echo(
        f"{domain}: scam-risk {scored.get('total')}/100 ({scored.get('band')}) · "
        f"{len(p1)} P1 · {len(p2)} P2 · {len(p3)} P3"
    )
    rdap = report.get("rdap") or {}
    registrant = "absent" if not rdap.get("registrant") else "published"
    dns = report.get("dns") or {}
    tls = report.get("tls") or {}
    typer.echo(
        f"  whois      registrant {registrant} · created {rdap.get('created') or '?'} · "
        f"registrar {(rdap.get('registrar') or {}).get('name') or '?'}"
    )
    typer.echo(
        f"  dns        dnssec {'signed' if dns.get('dnssec_signed') else 'UNSIGNED'} · "
        f"caa {'present' if dns.get('caa') else 'ABSENT'} · wildcard {dns.get('wildcard')}"
    )
    typer.echo(
        f"  tls        {tls.get('protocol') or 'failed'} · chain "
        f"{'valid' if tls.get('chain_valid') else 'invalid'}"
    )
    for finding in p1 + p2:
        typer.echo(f"  [{finding['severity']}] {finding['id']} {finding['title']}")
    paths = report.get("paths") or {}
    if paths.get("json"):
        typer.echo(f"  stored     {paths['json']}")


@domain_audit_app.command("audit", rich_help_panel="Collect")
def audit(
    domain: Annotated[str, typer.Argument(help="Domain to audit (e.g. example.com)")],
    json_out: JsonOpt = False,
    sweep: Annotated[
        bool, typer.Option("--sweep/--no-sweep", help="Resolve Certificate-Transparency subdomains")
    ] = True,
    save: Annotated[bool, typer.Option("--save/--no-save", help="Store the run under ~/.navig")] = True,
    timeout: Annotated[float, typer.Option("--timeout", help="Per-request timeout in seconds")] = 12.0,
    markdown_out: Annotated[
        Optional[Path], typer.Option("--md", help="Also write the Markdown report to this path")
    ] = None,
) -> None:
    """Run a full passive audit and store it."""
    from navig_domain_audit.report import render

    try:
        report = audit_mod.run_audit(domain, sweep=sweep, save=save, timeout=timeout)
    except ValueError as exc:
        typer.echo(f"REFUSED: {exc}", err=True)
        raise typer.Exit(2) from exc

    if markdown_out:
        markdown_out.write_text(render(report), encoding="utf-8")

    if json_out:
        _emit(report)
        return
    _summary(report)


@domain_audit_app.command("show", rich_help_panel="Read")
def show(
    domain: Annotated[str, typer.Argument(help="Domain whose latest stored run to print")],
    json_out: JsonOpt = False,
    markdown: Annotated[
        bool, typer.Option("--md", help="Print the stored Markdown instead of the summary")
    ] = False,
) -> None:
    """Read back the latest stored audit (no network)."""
    report = store.latest(domain)
    if not report:
        typer.echo(f"No stored audit for {domain}. Run: navig domain-audit audit {domain}", err=True)
        raise typer.Exit(1)
    if json_out:
        _emit(report)
        return
    if markdown:
        typer.echo((Path((report.get("paths") or {}).get("markdown", "")) or Path("")).read_text(encoding="utf-8") if (report.get("paths") or {}).get("markdown") else "")
        return
    _summary(report)


@domain_audit_app.command("history", rich_help_panel="Read")
def history(
    domain: Annotated[str, typer.Argument(help="Domain to list stored runs for")],
    limit: Annotated[int, typer.Option("--limit", help="Max runs to list")] = 20,
    json_out: JsonOpt = False,
) -> None:
    """Score over time for one domain."""
    runs = store.history(domain, limit=limit)
    if json_out:
        _emit(runs)
        return
    if not runs:
        typer.echo(f"No stored runs for {domain}.")
        return
    for run in runs:
        typer.echo(f"{run.get('started_at') or '?'}  {run.get('score')}/100 ({run.get('band')})")


@domain_audit_app.command("score", rich_help_panel="Read")
def rescore(
    domain: Annotated[str, typer.Argument(help="Domain whose stored run to re-score")],
    json_out: JsonOpt = False,
) -> None:
    """Recompute the rubric from a stored run (pure, no network)."""
    report = store.latest(domain)
    if not report:
        typer.echo(f"No stored audit for {domain}.", err=True)
        raise typer.Exit(1)
    result = score_mod.evaluate(report)
    if json_out:
        _emit(result)
        return
    typer.echo(f"{domain}: {result['total']}/100 ({result['band']})")
    for item in result["criteria"]:
        typer.echo(
            f"  {item['score']:>2}/{item['weight']:<2}  {item['label']}: "
            f"{'; '.join(item['reasons'])}"
        )


@domain_audit_app.command("explain", rich_help_panel="Read")
def explain(json_out: JsonOpt = False) -> None:
    """Print the scoring rubric: weights and the reason each criterion exists."""
    rubric = score_mod.explain()
    if json_out:
        _emit(rubric)
        return
    typer.echo("Scam-risk rubric (weights sum to 100):")
    for item in rubric:
        typer.echo(f"  {item['weight']:>2}  {item['label']}")
        typer.echo(f"      {item['why']}")
