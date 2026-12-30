"""Recraft size mapping: an unsupported size maps to the nearest ASPECT, never to a square.

The old allowlist was DALL-E's and anything outside it fell back to 1024x1024, so a vertical
request silently came back square. These cases pin the mapping so it cannot drift back.
"""

from __future__ import annotations

import pytest

from navig_generate.tools.image_generation import RECRAFT_SIZES, nearest_recraft_size


@pytest.mark.parametrize(
    ("requested", "expected"),
    [
        ("1024x1792", "1024x1820"),  # DALL-E portrait -> Recraft 9:16, not a square
        ("1792x1024", "1820x1024"),  # DALL-E landscape -> Recraft 16:9
        ("1024x1024", "1024x1024"),  # supported sizes pass through unchanged
        ("1024x1536", "1024x1536"),
        ("garbage", "1024x1024"),    # unparseable -> the documented square fallback
        ("1024x0", "1024x1024"),     # zero height -> fallback, not ZeroDivisionError
    ],
)
def test_nearest_recraft_size(requested: str, expected: str) -> None:
    assert nearest_recraft_size(requested) == expected


def test_every_result_is_a_size_recraft_accepts() -> None:
    for requested in ("1080x1920", "1920x1080", "3000x1000", "500x2000", "1x1"):
        assert nearest_recraft_size(requested) in RECRAFT_SIZES
