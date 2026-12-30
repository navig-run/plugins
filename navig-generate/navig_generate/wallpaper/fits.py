"""The small vocabulary the wallpaper commands validate against.

Kept apart from ``compose`` so the command layer can validate arguments without
importing numpy/Pillow — those are optional extras of navig-generate.
"""

from __future__ import annotations

MODES = ("cover", "blur", "contain", "stretch")
ANCHORS = ("center", "top", "bottom", "left", "right")
CORNERS = ("br", "bl", "tr", "tl")

__all__ = ["ANCHORS", "CORNERS", "MODES"]
