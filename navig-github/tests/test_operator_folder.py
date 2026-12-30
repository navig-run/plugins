"""Defaults that mean "here" use the operator's folder, not the active space.

navig moves to the active space before a command runs and keeps the folder the operator
stood in in NAVIG_INVOCATION_CWD.
"""

from __future__ import annotations

import subprocess

import pytest

from navig_github.commands import github, reviews


@pytest.fixture
def here(tmp_path, monkeypatch):
    checkout, space = tmp_path / "checkout", tmp_path / "space"
    checkout.mkdir()
    space.mkdir()
    monkeypatch.chdir(space)
    monkeypatch.setenv("NAVIG_INVOCATION_CWD", str(checkout))
    return checkout


def test_the_ledger_reads_the_repository_the_operator_stands_in(here):
    for args in (["init", "-q"], ["remote", "add", "origin", "https://github.com/acme/widgets.git"]):
        subprocess.run(["git", "-C", str(here), *args], check=True)
    assert reviews._origin_repo() == "acme/widgets"


@pytest.mark.parametrize(("dest", "expected"), [(None, "."), ("mirrors", "mirrors")])
def test_the_plain_clone_lands_where_the_operator_stands(here, monkeypatch, dest, expected):
    seen = []
    monkeypatch.setattr(github, "_engine_available", lambda: False)
    monkeypatch.setattr(github, "_resolve_github_token", lambda: None)
    monkeypatch.setattr(github, "_fallback_git_clone", lambda url, where: seen.append(where))
    github.gh_clone("acme/widgets", dest=dest, token=None)
    assert seen == [str((here / expected).resolve())]
