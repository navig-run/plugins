"""The `content-reel` block ships inside the package, parses, and says what it claims.

A block whose manifest is malformed is only found when someone runs `neng block verify`
by hand, and one whose verify references a token the runner never sets is a receipt that
cannot pass (or, worse, one that passes over nothing) — so the spec itself is pinned here.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import navig_pipeline

BLOCK = Path(navig_pipeline.__file__).parent / "blocks" / "content-reel" / "BLOCK.md"


@pytest.fixture(scope="module")
def block():
    loader = pytest.importorskip("navig.blocks.loader")  # core is optional for the plugin
    parsed = loader.parse_block_file(BLOCK)
    assert parsed is not None, f"could not parse {BLOCK}"
    return parsed, loader


def test_the_block_file_ships_with_the_package():
    assert BLOCK.is_file(), BLOCK


def test_it_parses_validates_and_lints(block):
    parsed, loader = block
    assert parsed.id == "content-reel"
    assert loader.validate_block(parsed) == [], loader.validate_block(parsed)
    assert loader.lint_block(parsed) == [], loader.lint_block(parsed)


def test_it_drives_the_production_line_and_verifies_the_artifact(block):
    parsed, _loader = block
    argvs = [" ".join(s.argv) for s in parsed.steps]
    assert any(a.startswith("navig content status") for a in argvs), argvs
    produce = next(a for a in argvs if "navig content run" in a)
    assert "--topic" in produce and "--json" in produce
    # Nothing is ever published by the block itself.
    assert "--live" not in produce
    # The verification is the captured draft — an empty capture cannot pass.
    assert parsed.verify.kind == "file_exists"
    assert parsed.verify.path == "{{outputs.artifact}}"
    assert "artifact" in (parsed.steps[1].capture or {})


def test_its_inputs_cover_the_run_flags_the_block_pins(block):
    parsed, _loader = block
    keys = {i.key for i in parsed.inputs}
    assert keys == {"topic", "kind", "networks"}
    by_key = {i.key: i for i in parsed.inputs}
    assert by_key["topic"].required
    assert by_key["kind"].default == "social"
    assert by_key["networks"].default == "x,telegram"
