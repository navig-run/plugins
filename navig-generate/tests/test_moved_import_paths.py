"""Modules that moved to navig-media-core keep their published navig_generate paths."""
from __future__ import annotations

import importlib

import pytest

MOVED = [
    "media.audio_edit", "media.context_builder", "media.frames", "media.fx",
    "media.refs_library", "media.types", "media.video_edit", "generated_media",
    "tools.media_providers",
]


@pytest.mark.parametrize("name", MOVED)
def test_the_published_path_is_the_moved_module(name):
    old = importlib.import_module(f"navig_generate.{name}")

    assert old is importlib.import_module(f"navig_media_core.{name}")
