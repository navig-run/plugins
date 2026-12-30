"""`navig signing` — NAVIG's surface for a project's own Windows signing tooling.

Read-only by default. `sign` requires an explicit approval flag and delegates to the
project's policy-enforcing signer; this package never handles key material.

Standalone: `navig-signing status --dir <project>` works without the NAVIG runtime.
Hosted: NAVIG mounts the Typer app as `navig signing` and adds read-only deck routes.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import typer

from navig_signing import runner

app = typer.Typer(
    name="signing",
    help="Read-only Windows signing inspection; signing delegates to the project's own policy.",
    no_args_is_help=True,
    add_completion=False,
)


def _dir(dir_: str | None) -> str:
    return dir_ or str(Path.cwd())


def _print(data: dict, as_json: bool) -> None:
    if as_json:
        typer.echo(json.dumps(data, indent=2, default=str))
        return
    typer.echo(json.dumps(data, indent=2, default=str))


@app.command("status")
def status(
    dir_: str = typer.Option(None, "--dir", "-C", help="Project directory (default: cwd)."),
    mode: str = typer.Option("production", "--mode", help="dev | production | store."),
    json_: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Policy summary for a project: domain, enforcement, publisher, latest artifact."""
    data = runner.signing_status(_dir(dir_), mode=runner.allowed_mode(mode))
    _print(data, json_)
    raise typer.Exit(0 if data.get("ok") else 1)


@app.command("verify")
def verify(
    dir_: str = typer.Option(None, "--dir", "-C", help="Project directory (default: cwd)."),
    artifact: str = typer.Option(None, "--artifact", help="Artifact path (default: newest built artifact)."),
    mode: str = typer.Option("production", "--mode", help="dev | production | store."),
    json_: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Read-only signature verification through the project's verifier."""
    try:
        data = runner.verify(_dir(dir_), artifact=artifact, mode=runner.allowed_mode(mode))
    except runner.SigningError as exc:
        typer.secho(str(exc), fg=typer.colors.RED)
        raise typer.Exit(2) from None
    _print(data, json_)
    raise typer.Exit(0 if data.get("ok") else 1)


@app.command("readiness")
def readiness(
    dir_: str = typer.Option(None, "--dir", "-C", help="Project directory (default: cwd)."),
    json_: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Run the project's signing-readiness report (enrollment, tools, certificate)."""
    try:
        data = runner.readiness(_dir(dir_))
    except runner.SigningError as exc:
        typer.secho(str(exc), fg=typer.colors.RED)
        raise typer.Exit(2) from None
    _print(data, json_)
    state = str(data.get("readiness", ""))
    raise typer.Exit(0 if state in ("ENFORCED", "READY_TO_ENFORCE") else 1)


@app.command("sign")
def sign(
    dir_: str = typer.Option(None, "--dir", "-C", help="Project directory (default: cwd)."),
    artifact: str = typer.Option(..., "--artifact", help="Artifact to sign (must be inside the project)."),
    mode: str = typer.Option("dev", "--mode", help="dev | production."),
    approve: bool = typer.Option(False, "--approve", help="Required: confirms this is a deliberate signing operation."),
    json_: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Sign one artifact using the project's own policy-enforcing signer."""
    typer.secho(
        "Signing runs the project's sign-artifact.ps1; keys stay in the Windows store / Artifact Signing HSM.",
        fg=typer.colors.YELLOW,
    )
    try:
        data = runner.sign(_dir(dir_), artifact=artifact, mode=mode, approve=approve)
    except runner.SigningError as exc:
        typer.secho(str(exc), fg=typer.colors.RED)
        raise typer.Exit(2) from None
    _print(data, json_)
    raise typer.Exit(0 if data.get("ok") else 1)


@app.command("guide")
def guide(
    dir_: str = typer.Option(None, "--dir", "-C", help="Project directory (default: cwd)."),
    json_: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Where the project's enrollment guide lives, and the checklist."""
    data = runner.guide(_dir(dir_))
    _print(data, json_)
    raise typer.Exit(0 if data.get("ok") else 1)


def main() -> None:
    app()


if __name__ == "__main__":  # pragma: no cover
    sys.exit(app())
