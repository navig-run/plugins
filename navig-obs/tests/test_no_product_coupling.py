"""navig-obs is generic: no one production's vocabulary lives in its code.

A production (its feeds, character, lines, scenes, air lease, doors, API)
describes itself in a show profile it keeps in its own repository. The
plugin's code, shipped pages, agent skill and README must not name one — the
day they do, every other user inherits a stranger's show. This guard fails the
build when a production word comes back.

Scope: the package (``navig_obs/**``: code, the shipped skill and pages) and
the README. Not scanned: ``tests/`` (fixtures describe a made-up show and pin
the compatibility profile), the CHANGELOG (history), and ``show/_legacy.py`` —
the one module that must spell what older releases shipped, so those installs,
keys and verbs keep answering.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "navig_obs"
SUFFIXES = (".py", ".md", ".html", ".json", ".js", ".css", ".toml")

# The words of the one production this plugin was first written for: its
# name, domain and handle, its people, its character, its world nouns.
BANNED = re.compile(
    r"schema\.cx|\bschema\b|sch8ma|ensina|pigeon|civic|architect|passport|\bzones?\b",
    re.IGNORECASE,
)

# Why each exemption is safe — an exemption without a reason is a place to hide.
EXEMPT = {
    PACKAGE / "show" / "_legacy.py": "spells the pre-profile names and defaults so they keep answering",
}


def _scanned() -> list[Path]:
    files = [p for p in PACKAGE.rglob("*") if p.suffix in SUFFIXES and p.is_file()]
    files.append(ROOT / "README.md")
    return sorted(p for p in files if "__pycache__" not in p.parts and p not in EXEMPT)


def test_the_scan_reaches_the_whole_package():
    files = set(_scanned())
    # A floor phrased as PRESENCE: these must be among what was read.
    must = {
        PACKAGE / "show" / "bridge.py",
        PACKAGE / "show" / "say.py",
        PACKAGE / "show" / "events.py",
        PACKAGE / "show" / "profile.py",
        PACKAGE / "show" / "voices.py",
        PACKAGE / "commands" / "show.py",
        PACKAGE / "commands" / "air.py",
        PACKAGE / "commands" / "studio_layers.py",
        PACKAGE / "captions" / "dock.html",
        PACKAGE / "skills" / "obs-control" / "SKILL.md",
        ROOT / "README.md",
    }
    assert must <= files, sorted(str(p) for p in must - files)
    assert len(files) >= 40, len(files)


def test_no_production_vocabulary_in_the_plugin():
    hits = []
    for path in _scanned():
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if BANNED.search(line):
                hits.append(f"{path.relative_to(ROOT)}:{n}: {line.strip()[:120]}")
    assert not hits, (
        "production vocabulary in navig-obs — move it into that production's show "
        "profile (or, for a pre-0.7 name that must keep answering, show/_legacy.py):\n"
        + "\n".join(hits)
    )


def test_every_exemption_still_exists_and_still_needs_it():
    for path, reason in EXEMPT.items():
        assert reason, path
        assert path.is_file(), f"stale exemption: {path}"
        assert BANNED.search(path.read_text(encoding="utf-8")), (
            f"{path.name} no longer spells a legacy name — drop its exemption"
        )


def test_the_guard_has_teeth(tmp_path, monkeypatch):
    """A production word added to a package file is caught, by the same scan."""
    probe = PACKAGE / "show" / "_coupling_probe.py"
    probe.write_text('FEED = "https://api.schema.cx/x"  # the Grid Pigeon\n', encoding="utf-8")
    try:
        assert probe in _scanned()
        try:
            test_no_production_vocabulary_in_the_plugin()
        except AssertionError as exc:
            assert "_coupling_probe.py:1" in str(exc)
        else:
            raise AssertionError("the guard let a production word through")
    finally:
        probe.unlink()
    for word in ("SCHEMA BROADCAST", "Schema TV", "schema-toast", "sch8ma", "Ensina", "civic feed",
                 "The Architect", "Passport", "a Zone", "Zones"):
        assert BANNED.search(word), word
    for generic in ("JSON schemas", "the grid() table", "a pulse light", "zoned"):
        assert not BANNED.search(generic), generic
