"""Smoke tests for the navig-vault scaffold."""

from __future__ import annotations

import navig_vault
from navig_vault.cli import main


def test_version_exposed() -> None:
    assert navig_vault.__version__


def test_cli_runs() -> None:
    """Bare invocation prints help and succeeds; --version exits 0 through argparse.

    Updated when the placeholder became a real CLI: argparse's `version` action raises
    SystemExit rather than returning, so asserting a return value here silently stopped
    describing the program the moment it grew a parser.
    """
    assert main([]) == 0

    import pytest

    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0


def test_version_is_not_stale_against_pyproject(capsys) -> None:
    """`navig-vault --version` prints this attribute while packaging reads pyproject.

    Measured 2026-10-19: pyproject had gone 0.12.0 → 0.13.0 (both on PyPI) while this
    still said 0.11.0, so the CLI and `verify_install` reported a version nobody had
    ever downloaded. The suite runs from the checkout, so the pyproject beside the
    package is the source of truth — pin them together.
    """
    import tomllib
    from pathlib import Path

    import pytest

    pkg = Path(navig_vault.__file__).resolve().parent
    pyproject = pkg.parent / "pyproject.toml"
    assert pyproject.is_file(), "expected the checkout's pyproject next to the package"
    expected = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["version"]
    assert navig_vault.__version__ == expected, (navig_vault.__version__, expected)

    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert expected in capsys.readouterr().out
