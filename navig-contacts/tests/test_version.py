"""The exported version, the package metadata and the changelog name the same release."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import navig_contacts

_ROOT = Path(__file__).resolve().parents[1]


def _pyproject_version() -> str:
    data = tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return data["project"]["version"]


def test_dunder_version_matches_pyproject() -> None:
    assert navig_contacts.__version__ == _pyproject_version()


def test_changelog_opens_with_the_shipped_version() -> None:
    text = (_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    first = re.search(r"^## (\S+)", text, re.MULTILINE)
    assert first is not None
    assert first.group(1) == _pyproject_version()
