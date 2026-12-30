"""Standalone console entry point: ``navig-youtube-music``.

The same Typer app NAVIG mounts as ``navig music`` — one surface, two front doors. Running it
without navig is a supported mode (``[tool.navig] mode = "standalone"``); NAVIG-only helpers
(vault integration excepted — navig-vault is its own library) are imported lazily.
"""

from __future__ import annotations

from navig_youtube_music.commands.music import music_app


def main() -> None:
    music_app(prog_name="navig-youtube-music")


if __name__ == "__main__":  # pragma: no cover - console-script entry
    main()
