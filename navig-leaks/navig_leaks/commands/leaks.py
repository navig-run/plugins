"""The `navig leaks` app, and the legacy `navig credsearch` front door.

`leaks` is a free top-level command. Nothing in core claims it (checked against
`core/navig/cli/registration.py::_EXTERNAL_CMD_MAP`), and `cred` stays the Vault's
deprecated alias — this plugin never touches it.

`credsearch` was the legacy tool's name. It is NOT registered anywhere in core, so this
entry point cannot shadow anything; it rebuilds the same command tree and prints a
deprecation notice on every invocation, then behaves identically. An operator whose
muscle memory types the old name gets a working command and a one-line nudge, not
"No such command".
"""

from __future__ import annotations

import typer

from . import db, ingest_cmd, maint, query_cmd

BANNER = "🔓  NAVIG LEAKS — encrypted breach intelligence (offline, keyed, redacted by default)"


def _build(name: str, *, deprecated: bool = False, replace_with: str = "leaks") -> typer.Typer:
    app = typer.Typer(
        name=name,
        help=BANNER if not deprecated else f"DEPRECATED — use `navig {replace_with}` instead.",
        no_args_is_help=True,
        add_completion=False,
        rich_markup_mode="rich",
    )

    @app.callback()
    def _main(ctx: typer.Context) -> None:  # noqa: ANN202
        if deprecated and ctx.invoked_subcommand:
            typer.secho(
                f"`navig {name}` is deprecated and will be removed; use `navig {replace_with}`. "
                "Same commands, same container.",
                fg=typer.colors.YELLOW,
                err=True,
            )

    db.register(app)
    ingest_cmd.register(app)
    query_cmd.register(app)
    maint.register(app)
    return app


leaks_app = _build("leaks")
credsearch_app = _build("credsearch", deprecated=True)

__all__ = ["credsearch_app", "leaks_app"]
