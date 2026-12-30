"""Wallpapers — the ``navig generate wallpaper`` group.

Generation already exists one level up (``navig generate gen``); this package is the
*display* half of it: take an image (freshly generated, or one you already have), compose
it to a monitor's exact pixel geometry, and set it as the desktop background.

Deliberately NOT a separate plugin: it is a surface of generation, not another producer of
media. The distinction the two verb families keep:

    navig generate gen …        produce a variant into the refs library — review, keep, edit
    navig generate wallpaper …  apply an image to the desktop — compose, fit, set

The OS seam (``winapi``) and the storage (``library``) are imported eagerly because they
are stdlib-only. The pixel layer (``compose``) imports numpy + Pillow, which are extras of
this package, so it is imported **inside** the commands that need it — `navig generate
--help` must not pay for them.
"""

from __future__ import annotations

__all__ = ["wallpaper_app"]


def __getattr__(name: str):  # keeps `from …wallpaper import wallpaper_app` lazy-ish
    if name == "wallpaper_app":
        from navig_generate.wallpaper.commands import wallpaper_app

        return wallpaper_app
    raise AttributeError(name)
