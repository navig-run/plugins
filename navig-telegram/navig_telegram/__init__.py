"""navig-telegram — the Telegram surface for navig.

Moved out of core as its own extension plugin: 58 commands (13 bot-management + 45 MTProto
user-account verbs). The bot itself (`navig.telegram`, the channel and gateway wiring) and
the transport (`navig.telegram.api`) stay in core — this package is the CLI over them.

Core keeps `telegram` / `tg` in its command map pointing at thin aliases, so the verbs behave
exactly as before whether or not this package is installed.
"""

from __future__ import annotations

__version__ = "0.1.8"

__all__ = ["__version__"]
