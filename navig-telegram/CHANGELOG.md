# Changelog — navig-telegram

## 0.1.8 — 2026-12-24

### Fixed
- `navig telegram business status` exits 0 while the business layer is off. An unsafe owner gate still
  fails the command when the layer is on, and is still shown either way.

## 0.1.7 — 2026-12-19

- **Fixed** `navig telegram deletions scan` says when its alert was not sent (a blocked bot, a
  failed delivery) instead of printing nothing — run from cron, a broken alert looked exactly
  like a quiet day. An alert held back on purpose (Telegram switched off for Deleted messages in
  NAVIG OS) says it was filed in NAVIG OS only.

## 0.1.6 — 2026-12-15

- **Added** `navig telegram send` to the operator's own chat files the message in the NAVIG
  Feed (NAVIG OS). With `--kind <type>` it is a full NAVIG message — kept in the Feed and sent
  to Telegram only while that type's switch is on; without, it is sent exactly as before and a
  copy is recorded, so no script that reaches the phone today can be silenced. Sends to any
  other chat are unchanged. `__version__` now matches the package (it said 0.1.2).

## 0.1.5 — 2026-12-14

- **Fixed** `navig telegram history sync`, `story`, every `deletions` command and every
  `blocked` command stopped with an ImportError on navig 3.33.0: they use core modules
  (`navig.telegram.accounts`, `blocked`, `user_deletions`) that first shipped in 3.34.0.
  The plugin now requires `navig>=3.34.0`.

## 0.1.4 — 2026-12-13

- **Changed** `navig telegram deletions deleted` shows when each message was deleted in
  local time ("today 20:00") instead of the stored UTC stamp.

## 0.1.3 — 2026-12-10

- **Changed** `navig telegram deletions scan` says how many chats it skipped because this
  account cannot resolve them; those chats are no longer recorded as deleted.

## 0.1.2 — 2026-12-08

- **Changed** `navig telegram deletions target`: the default is now `bot` (the navig bot
  DMs you), `me` selects Saved Messages, and a chat id still posts there as your account.
  `deletions status` and `deletions scan` say where the alert actually went, including a
  fallback to Saved Messages.

## 0.1.1 — 2026-10-18

- **Fixed** the declared core floor: `navig>=3.25.0` (2026-09-04) predates
  `navig.telegram.api`, which the transport move `30e916bb3d` created on 2026-10-18 — along
  with the `.briefing_cards`, `.chat_tidy` and `.status` names this plugin imports. Installing
  against a 3.25.x core satisfied the old floor and then raised ImportError on first use.
  Raised to `navig>=3.27.2` (uploaded 2026-10-18 09:46 UTC, after the move);
  `scripts/check_plugin_core_floor.py` verified every import against that actual wheel.

- **Fixed** the module entry lost two of its three surfaces when the plugin took over
  the builtin `telegram` id (the registry's override is a total replace, not a merge):
  `os-tile:telegram` and `deck-section:telegram` dropped out of the live catalog, so
  the OS tile and deck section disappeared for every install that loaded the plugin —
  and `tests/gateway/test_deck_http_routes.py::test_modules_is_flat_and_carries_app_surface_fields`
  went red on every gate on the box. The entry now carries all three surfaces plus
  `requires=["gateway"]` (the field the registry WARN named).

## 0.1.0 — 2026-10-18

- Initial split: the Telegram bot, extensions, commands, chats, account and business
  surfaces as the standalone `navig-telegram` plugin.
