# Changelog — navig-calendar

## 0.4.0 — 2026-12-28

### Added
- **Dated pauses in NAVIG OS.** Calendar › Settings › Pauses holds briefings, check-ins and
  reminders for one calendar (or all) on a range of days — "no work coaching 24–30 August" —
  while the entries stay in the agenda. A global pause set from Telegram shows there with Resume.
- **A Feed row opens its entry.** A message about one entry links to that entry's sheet in the
  Calendar, not only to Today.

## 0.3.0 — 2026-12-19

### Added
- **A year of plans, kept in NAVIG.** `import <file.ics>` previews exactly what a file would
  change (new, updated, unchanged, not-in-file, problems) and writes nothing until `--yes`;
  `undo <id>` takes back one import. Re-importing the same file — under any name — changes
  nothing, and a re-import keeps every status, note and move. `inspect <file.ics>` reads a file
  on its own, without navig.
- **One agenda, three surfaces.** `agenda`, NAVIG OS (the Calendar app) and Telegram
  (`/today` `/tomorrow` `/week` `/month` `/next` `/calendar`) show the same entries from the same
  store. Done / Started / Blocked / Skip / Move / +30 min on one is on the others at the next
  refresh; two surfaces editing at once never overwrite each other silently.
- **An opt-in agent.** Off · Reminders · Coach · Coach + Research. A morning briefing at your
  hour, a check-in only when something is still untouched, an evening review (the weekly summary
  replaces it on its day), quiet hours, a daily limit, per-calendar pauses, and one catch-up after
  downtime instead of a replay. Useful with no AI provider; with one, the wording gets better.
- **Date-only entries stay dates.** An all-day entry is a plan for the day and surfaces at your
  briefing time, never as a meeting at 00:00 — while a real midnight meeting keeps its reminder.
- **Repeating entries** expand inside the window asked for, with exceptions and cancellations; a
  rule that cannot be expanded safely is reported at import, never collapsed to one day.

### Changed
- The live ICS provider marks all-day entries (`all_day`) at the parser, keeps them in range
  for their whole day, and gives a date with no end one day rather than one hour. `list` prints
  "all day" and `list --json` carries `all_day`.
- Requires `navig-sdk>=2.17.0` (its `BaseStore`); declares `python-dateutil` and `tzdata`.

### Security
- An imported file can ask for nothing: alarms and attachments are counted and dropped, text is
  stored as text, and size, entry-count and expansion limits are enforced before parsing.
- Telegram buttons carry an opaque handle bound to the operator, their private chat, an expiry
  and the entry's revision — a forwarded, replayed or stale press changes nothing. Calendar text
  is never sent to a group or channel.

## 0.2.2 — 2026-12-13

### Fixed
- **The standalone `add` hint names the config key to set**, not `navig setup`, which does not
  exist without navig.

## 0.2.1 — 2026-10-17

### Changed
- Re-release: the source had moved under the already-published `0.2.0` (version drift) — this wheel ships exactly the tree in the repo.


## 0.2.0 — 2026-09-28

### Added
- **Runs on its own.** `pip install navig-calendar` now gives a `navig-calendar` command with no
  navig installed: the same app navig mounts as `navig calendar`. The ICS/CalDAV providers now
  live in this package (navig's `navig.agent.proactive.ics_calendar` is an alias of
  `navig_calendar.ics`), and feeds are fetched through navig-sdk's SSRF guard — the same single
  copy navig uses.
- `list --ics <url>` reads any ICS feed directly (Google's private address works), no config needed.

### Fixed
- **A feed that could not be read printed "No upcoming events" and exited 0.** A blocked,
  unreachable or failing feed is now an error with the reason, exit 1. An unreachable host used
  to end in a traceback (httpx errors are not `OSError`).
- **`icalendar` was declared nowhere**, so ICS worked only where it had been installed by hand.
  It is a dependency now; CalDAV is the `caldav` extra.
- **`sync` printed "✓ Calendar synced" and did nothing.** There is no cache: it now says so.

## 0.1.2 — 2026-09-04

### Fixed
- **Requires `navig>=3.25.0`.** 0.1.1 declared `navig>=3.24.0`, and the published navig 3.24.0
  does not contain modules this package imports — `core/pyproject.toml` had said 3.24.0 for 541
  commits, so the source and the wheel answering to that number were different code. Installing
  with the navig it asked for produced `ModuleNotFoundError`: immediately if the import was at
  module scope, otherwise the moment the feature ran. navig 3.25.0 contains them, and
  `scripts/check_plugin_core_floor.py` now checks every declared floor against the file list of
  the wheel it actually selects.

## 0.1.1 — 2026-09-01

First changelog entry. This package existed before this file did, so earlier
history lives in the monorepo's git log rather than being reconstructed here —
an invented history would be worse than an honest starting point.

### Packaging
- Declares its dependency on `navig` (or deliberately does not, if it runs
  standalone) and ships the full licence text in the wheel.
