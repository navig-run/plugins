"""Contract media warnings name only what this side can actually check.

A contract's media paths are workspace-relative to the producer, which
verifies them itself; a relative path cannot be resolved here, so warning on
it only teaches the reader to ignore warnings. A missing absolute path is
checkable and still warns.
"""

from __future__ import annotations

from navig_social.deck_routes.studio import _validate_external

TARGETS = [{"network": "telegram", "target": "@chan"}]


def _content(media):
    return {"contract": {"captions": {"canonical": "A line from the Grid"},
                         "destinations": [{"network": "telegram"}],
                         "media": media}}


def test_relative_built_media_raises_no_warning():
    media = [{"role": "variant:instagram", "state": "built",
              "path": "out/instagram/stories/transmission-006-story.png"}]
    errors, warnings = _validate_external(_content(media), TARGETS, "A line")
    assert errors == []
    assert warnings == []


def test_missing_absolute_media_still_warns(tmp_path):
    missing = tmp_path / "gone.png"
    media = [{"role": "primary", "state": "built", "path": str(missing)}]
    _, warnings = _validate_external(_content(media), TARGETS, "A line")
    assert any("not found" in w for w in warnings)


def test_present_absolute_media_is_quiet(tmp_path):
    here = tmp_path / "here.png"
    here.write_bytes(b"x")
    media = [{"role": "primary", "state": "built", "path": str(here)}]
    _, warnings = _validate_external(_content(media), TARGETS, "A line")
    assert warnings == []
