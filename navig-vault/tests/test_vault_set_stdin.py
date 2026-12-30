"""`vault set --stdin` stores everything it was given."""

import io

import pytest

from navig_vault.commands import vault as vault_cmd


@pytest.mark.parametrize(
    ("piped", "stored"),
    [
        ("BEGIN\nabc\ndef\nEND\n", "BEGIN\nabc\ndef\nEND"),
        ("one-line\r\n", "one-line"),
        ("no-newline", "no-newline"),
    ],
)
def test_the_whole_stream_is_the_secret(monkeypatch, piped, stored):
    monkeypatch.setattr(vault_cmd.sys, "stdin", io.StringIO(piped))
    assert vault_cmd._secret_from_sources(None, None, None, True) == stored


def test_an_empty_pipe_is_refused(monkeypatch):
    monkeypatch.setattr(vault_cmd.sys, "stdin", io.StringIO("\n"))
    with pytest.raises(vault_cmd.typer.Exit):
        vault_cmd._secret_from_sources(None, None, None, True)
