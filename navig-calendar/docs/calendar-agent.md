# The Calendar and its agent

One agenda, kept by the brain you chose, shown in NAVIG OS and in Telegram, with an opt-in
agent that takes initiative inside limits you set.

## How it fits together

```mermaid
flowchart LR
  subgraph surfaces [Surfaces — two views, no state of their own]
    OS[NAVIG OS · Calendar app]
    TG[Telegram · /today, cards, replies]
    CLI[navig calendar …]
    AT[Agent tools · calendar_agenda / calendar_update]
  end
  subgraph plugin [navig-calendar — on the brain]
    SVC[agenda.py — the ONE service]
    ST[(calendar.db — events · commitments · intents)]
    PL[planning.py — what is due now, pure]
    W[watcher.py — claim → deliver → record]
    OUT[outbound.py — Feed first, then the private chat]
  end
  subgraph core [navig core]
    ENG[ProactiveEngine — the one 60 s loop]
    COACH[agent/proactive/agenda_coach — the only model call]
    PUB[notify.publish — the Feed]
    BOT[the existing Telegram channel]
    PLAN[Planner — shown read-only]
  end
  OS -- /api/deck/calendar/* --> SVC
  TG -- cal: buttons, commands, replies --> SVC
  CLI --> SVC
  AT --> SVC
  SVC <--> ST
  ENG -- tick --> W
  W --> PL
  W --> SVC
  W -. coach modes only .-> COACH
  W --> OUT
  OUT --> PUB
  OUT --> BOT
  PLAN -. appointments .-> SVC
```

- **One brain owns the plan.** NAVIG OS and Telegram both call `agenda.py`; neither keeps a
  copy. A snooze in Telegram is on the OS at its next refresh (`calendar_update` event).
- **Three things, three lifetimes.** A source *event* is what a file said and is never
  rewritten. A *commitment* is what you did with one occurrence (status, move, snooze, note) —
  an overlay, so re-importing keeps it. An *intent* is one logical notification, claimed before
  it is sent, carrying the outcome per channel.
- **One execution owner.** The proactive engine ticks the watcher once a minute. There is no
  job per entry and no timer in a client. The Planner's own appointments are shown in the agenda
  read-only and are never re-announced here.
- **The model proposes, code disposes.** Only `agenda_coach` calls a model, only for a message
  that is actually due, and its answer is validated against three safe actions. With no AI
  provider everything still works, from the entry's own description.

## Set it up

**NAVIG OS** — open **Calendar**. The first screen walks through it: choose a file (or start
with an empty local calendar), read the preview, confirm; then choose the agent's mode, your
time zone, language, quiet hours, daily limit and whether Telegram may be used. **Send a test**
shows exactly how a message arrives. Nothing is sent until you choose a mode other than *Off*.

**Telegram** — after an import: `/today`, `/tomorrow`, `/week`, `/month`, `/next`, `/calendar`.
Turn on Telegram delivery in Calendar → Settings to receive briefings there.

**Terminal** — `navig calendar import plans.ics` (preview) then `--yes`; `navig calendar agenda`.

## Settings

| Setting | Default | What it does |
|---|---|---|
| `mode` | `off` | `off` · `reminders` (briefing + timed reminders) · `coach` (+ check-in, review, weekly, preparation) · `coach_research` (+ web for non-private entries, with `web` in `sources`) |
| `timezone` | *(not chosen)* | Your IANA zone. Days are computed in it wherever the brain runs. |
| `language` | brain's | `en`, `ru`, `fr` |
| `briefing_time` / `checkin_time` / `review_time` | 09:00 / 14:30 / 20:30 | When each message becomes due |
| `quiet_start` / `quiet_end` | 22:00 / 08:00 | Nothing unsolicited inside; a message due inside waits for the end |
| `daily_cap` | 3 | Most coaching contacts per local day, across channels |
| `catchup_hours` | 6 | How late a missed briefing is still worth sending |
| `event_lead_minutes` | 30 | Reminder lead for timed entries |
| `weekly_day` | 6 (Sunday) | The weekly summary replaces that day's review |
| `telegram` | off | Allow delivery to your private Telegram chat |
| `sources` | none | Read-only context the coach may use: `notes` (what you said helped), `web` |
| `pauses` | none | `{calendar_id, from, to}` — coaching paused for one calendar (a holiday) |
| `paused_until` / `stopped` | — | Hold everything until a day / stop everything |

Per calendar: **Goals** (entries you can act on — only these are coached), **Notify**, **Visible**,
and for a workspace calendar **Shared**.

**Kill switch.** Calendar → Settings → *Stop everything* (`stopped`), `/calendar pause` in
Telegram, or switch the Calendar module off. To stop every proactive message from the brain:
`navig config set proactive.enabled false` — read on the next cycle, no restart.

## What it will and will not do

- An all-day entry surfaces at your briefing time, never at 00:00. A timed entry — a real
  midnight meeting included — gets a reminder, given *before* quiet hours rather than during them.
- After two optional nudges in a row with no reaction, optional nudges stop until you do
  anything. Silence is recorded as "no word yet", never as "not done".
- After downtime: one catch-up within the window, then an offer to review. Never a replay,
  and nothing is rolled over automatically.
- It sends to **your private chat only**. If the linked Telegram destination is a group or a
  channel, Telegram delivery is disabled and Settings says why.
- It never moves, deletes, books, publishes or messages anyone on its own. Those are not in
  the agent's vocabulary; a change to your plan is something you tap.
- It needs a running brain. While the brain is asleep or unreachable nothing is sent;
  Settings shows the brain, when the watcher last ran and the last success or error.

## Data, and rolling back

Everything is in `<navig data dir>/calendar.db` on the brain: your calendars, what you did
with each entry, and a record of each notification. It is your data — removing a calendar
removes its entries; *Forget what helped* erases the coach's notes.

- **Undo one import:** Calendar → the calendar → *Undo import*, or `navig calendar undo <id>`.
- **Turn the feature off:** set the mode to *Off*, or switch the Calendar module off. Data stays.
- **Remove it entirely:** switch the module off, then delete `calendar.db`. Nothing else in
  NAVIG reads it. The schema is version 1; there is no migration to reverse.
- **Roll the code back:** reinstall `navig-calendar` 0.2.2. That version ignores `calendar.db`.

## Limits worth knowing

- One owner per brain. Every row is scoped to a principal and an unbound identity is refused,
  but this is not multi-tenant isolation and is not claimed to be.
- Imports are snapshots. A live feed (`list`, the proactive engine's `proactive.calendar`)
  is a separate operation and is not written into the store.
- The coach's context is the entry itself and, if you allow them, your own notes and the web.
  It does not read repositories, issues or other project evidence.
