"""navig-youtube-music — autonomous control of the YouTube Music desktop app.

The package is deliberately layered so every piece can be tested without the application:

* :mod:`navig_youtube_music.app` — installed-app identity (exe, version, process, ports).
* :mod:`navig_youtube_music.api` — the app's authenticated local HTTP API (primary transport).
* :mod:`navig_youtube_music.cdp` — a no-Origin CDP client for the app's existing debug port
  (read/verify transport for pages the native API does not expose).
* :mod:`navig_youtube_music.ui` — DOM readers for search, library, playlists and history.
* :mod:`navig_youtube_music.service` — the orchestrator: select transport, act, verify.
* :mod:`navig_youtube_music.commands.music` — the ``navig music`` CLI.
"""

from __future__ import annotations

__version__ = "1.5.3"

APP_ID = "youtube-music"
APP_NAME = "YouTube Music"
SCHEMA_VERSION = "1.0"

#: The app's own product name, used in hints and process matching.
APP_PRODUCT = "YouTube Music for Desktop"

__all__ = ["__version__", "APP_ID", "APP_NAME", "APP_PRODUCT", "SCHEMA_VERSION"]
