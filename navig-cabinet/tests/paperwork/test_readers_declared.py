"""The readers `navig paperwork scan` gates on must be DECLARED, and the remedy must
name the package that carries them.

A fresh `pip install navig-cabinet` installed only navig, python-docx and friends,
while `cmd_scan` unconditionally calls `missing_extractors()` and exits 2 when either
`pypdf` or `fitz` is absent — and neither this package nor core `navig` declared them.
The package's primary command therefore could not run after the normal installation
path, with a hint that named raw distributions the operator had to verify by hand.

What closes it, and what reddens a case below if reverted:

  * `pypdf` (BSD-3) is a required dependency — it is what every PDF read needs;
  * `PyMuPDF` (AGPL-3.0 against this package's Apache-2.0) is the `paperwork` EXTRA,
    never a required dependency of an Apache distribution — that is a licence
    decision, left to the owner;
  * the scan error names `navig-cabinet[paperwork]`, so the one missing piece has
    one copy-pasteable command.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

from navig_cabinet.paperwork import extract
from navig_cabinet.paperwork.commands.paperwork import paperwork_app
from typer.testing import CliRunner

PYPROJECT = Path(__file__).resolve().parents[2] / "pyproject.toml"
runner = CliRunner()


def _declared_distributions() -> set[str]:
    """Names from `dependencies` and every `optional-dependencies` extra, lowered."""
    project = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]
    requirements = list(project.get("dependencies") or [])
    for extra in (project.get("optional-dependencies") or {}).values():
        requirements.extend(extra)
    names: set[str] = set()
    for req in requirements:
        match = re.match(r"[A-Za-z0-9][A-Za-z0-9._-]*", req)
        assert match, f"unparseable requirement: {req!r}"
        names.add(match.group(0).lower())
    return names


def test_every_reader_the_scan_gates_on_is_declared() -> None:
    declared = _declared_distributions()
    for _module, label in extract.READERS:
        # The label leads with the DISTRIBUTION (`fitz` ships as PyMuPDF), which is
        # why the hint and this check can both be derived from it.
        distribution = label.split()[0]
        assert distribution.lower() in declared, (
            f"{distribution} makes `scan` exit 2 when absent, but nothing in "
            f"{PYPROJECT.name} declares it — a fresh install cannot run the command"
        )


def test_hint_names_the_extra_for_the_agpl_reader() -> None:
    hint = extract.missing_readers_hint(["PyMuPDF (scanned-PDF rendering for OCR)"])
    assert 'pip install "navig-cabinet[paperwork]"' in hint, hint
    assert "pip install PyMuPDF" not in hint  # the licence-carrying package is not bare


def test_hint_without_the_extra_reader_lists_plain_packages() -> None:
    hint = extract.missing_readers_hint(["pypdf (PDF text)", "python-docx (.docx)"])
    assert "pip install pypdf python-docx" in hint, hint
    assert "paperwork]" not in hint  # nothing AGPL is involved in that case
    assert extract.missing_readers_hint([]) == ""


def _space(tmp_path: Path) -> Path:
    root = tmp_path / "paperwork-space"
    (root / ".navig").mkdir(parents=True)
    (root / ".navig" / "config.yaml").write_text(
        "paperwork:\n  profile: personal\n", encoding="utf-8"
    )
    (root / "inbox").mkdir()
    return root


def test_scan_points_at_the_extra_when_the_scanned_pdf_reader_is_absent(
    tmp_path, monkeypatch
) -> None:
    """The user-visible line: exit 2 AND the command that actually carries the reader."""
    space = _space(tmp_path)
    monkeypatch.setattr(
        extract, "missing_extractors", lambda: ["PyMuPDF (scanned-PDF rendering for OCR)"]
    )
    res = runner.invoke(
        paperwork_app, ["scan", str(space / "inbox"), "--space", str(space)]
    )
    assert res.exit_code == 2, res.output
    assert "navig-cabinet[paperwork]" in res.output, res.output
