"""`doctor` — prove the environment before trusting the corpus."""

from __future__ import annotations

import typer

from .. import doctor
from ._common import (
    DbOption,
    JsonOption,
    PassphraseStdinOption,
    console,
    emit_json,
    open_container,
    resolve_db,
)


def register(app: typer.Typer) -> None:
    app.command("doctor")(cmd_doctor)


def cmd_doctor(
    db: DbOption = None,
    passphrase_stdin: PassphraseStdinOption = False,
    as_json: JsonOption = False,
) -> None:
    """Diagnose driver, cipher, key sources, permissions, archive backends, config."""
    target = resolve_db(db)
    container = None
    opened_error = ""
    try:
        container, _ = open_container(db, passphrase_stdin=passphrase_stdin, require=False)
    except typer.Exit:
        # `typer.Exit` derives from RuntimeError, so a bare `except SystemExit` here would
        # miss it and turn "no container yet" into a failed doctor.
        opened_error = "container could not be opened (pass a key to include live checks)"
    checks = doctor.run(target, container=container)
    if opened_error:
        checks.append(doctor.Check("container_open", False, opened_error,
                                   "run `unlock` or pass --passphrase-stdin", warn=True))
    if container is not None:
        container.close()

    payload = {"path": str(target), "healthy": doctor.healthy(checks),
               "checks": [check.as_dict() for check in checks]}
    if as_json:
        emit_json(payload)
    else:
        console.table(
            ["Check", "Result", "Detail"],
            [[check.name, "ok" if check.ok else ("warn" if check.warn else "FAILED"), check.detail]
             for check in checks],
        )
        fixes = [check for check in checks if not check.ok and check.fix]
        if fixes:
            console.plain("")
            for check in fixes:
                console.plain(f"  {check.name}: {check.fix}")
        if payload["healthy"]:
            console.success("environment healthy")
        else:
            console.error("problems found — see FAILED rows above")
    if not payload["healthy"]:
        raise typer.Exit(1)
