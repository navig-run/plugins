"""Small shared CLI helpers for the navig-home subcommand modules."""

from __future__ import annotations

from typing import Any, NoReturn

import typer
from navig_sdk import console as ch
from rich.markup import escape

from navig_home import inventory
from navig_home.errors import HomeError


def fail(exc: HomeError) -> NoReturn:
    ch.error(escape(str(exc)))
    if exc.hint:
        ch.dim(escape(exc.hint))
    raise typer.Exit(exc.exit_code)


def json_out(data: Any, *, indent: int | None = 2) -> None:
    ch.emit_json(data, indent=indent)


def esc(value: Any) -> str:
    return escape(str(value))


def load_devices() -> list[inventory.Device]:
    try:
        return inventory.load()
    except HomeError as exc:
        fail(exc)


def resolve_device(target: str) -> inventory.Device:
    devices = load_devices()
    try:
        return inventory.resolve(target, devices)
    except HomeError as exc:
        fail(exc)
