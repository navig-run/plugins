# The channel pipeline — `navig distribution broadcast`

One project's daily channel, end to end: a calendar that fills itself, a post frozen
to a file, a review card on your phone, one approval, one publication through NAVIG,
and a receipt that makes a second send impossible.

This is the flow that used to live in a channel folder's own scripts
(`telegram_post.py`, `navig_contract.py`, `navig_bridge.py`, `navig_status.py`,
`navig_calendar.py`). The **engine** now lives here; the **project** keeps everything
that only it can know — the words, the media, the rotation, the state files.

```
plan ──► due ──► freeze ──► card ──► approve ──► receipt
                 (frozen file)  (your phone)  (NAVIG)   (one row)
                                   │
                                   ├─ edit / regenerate ──► re-freeze, new version
                                   └─ skip ──────────────► archived, nothing sent
```

## What moves where

| Concern | Owner |
|---|---|
| Rotation, pinned days, copy, media, state, contracts | the project folder (`channel.json` + `out/`) |
| Rendering, hashing, guards, versions, transport, receipts | this plugin |
| Publishing, accounts, idempotency, the post's lifecycle | NAVIG Social (the Studio API) |
| Where you press "approve" | your phone (`navig social card`, else `navig notify`) |

Nothing is copied into this repository and no media enters it: the plugin is handed a
workspace path and works there.

## The review card

The card is another plugin's public command (`navig social card`), so this one **probes it
instead of assuming it**: one `--help` call, then the rich flags are used when advertised —
the network row, ✏️ Edit, 🔄 Regenerate, the queue position, the scheduled time, a video for a
motion post. A NAVIG whose card offers only the small set still works: the network rides in
the title and a `navig notify send approval` ping carries the same approve/skip argv.

Read what the probe found at any time:

```bash
navig distribution broadcast card --workspace <project> --json   # the payload it would send
```

The probe has to see through the help's own presentation — measured live, an option list that
arrives inside a drawn box starts every line with `│`, and a line-anchored search then finds
no flags at all and silently drops the whole flow to the small card.

## First run

The project declares its channel in `channel.json` under a `broadcast` block. Every key
is optional except `channel` — the defaults are the rest of a sane daily channel.

```json
{
  "master": "out/ALL-TEXTS.md",
  "broadcast": {
    "channel": "@yourchannel",
    "timezone": "Europe/Paris",
    "hour": 10,
    "language": "en",
    "project_id": "your-project",
    "campaign_id": "launch",
    "content_id_prefix": "your-project:",
    "title_prefix": "YOUR channel",
    "state_dir": "out/telegram",
    "contracts_dir": "out/contracts",
    "connected": ["telegram", "youtube"],
    "rotation": ["tx-001", "ep-002", "text-lore"],
    "pinned": {"2026-12-24": ["ep", "christmas"]},
    "texts": {"door": "<b>Doors open</b>\n\n{seats} seats left."},
    "modules": {
      "values": ["build", "live"],
      "publish": "publish_kit",
      "bulletin": "transmission",
      "lore": "lore_texts"
    },
    "telegram_target": "-1001234567890"
  }
}
```

- `rotation` — one entry per day, `kind-ref` (`tx-001`, `ep-002`, `text-lore`, `text-door`).
  A `text` entry named `lore` asks the `lore` module for that day's words; every other
  name must exist in `texts` (a missing one fails loudly and names `channel.json`).
- `content_id_prefix` — the namespace every id of this channel starts with, colon included.
  It defaults to `project_id:`, and **a channel that already published must declare its own**:
  the id is the join key with everything NAVIG already knows, so a new prefix reads as a
  second content. `schema:wave1:` is what the channel in `C:\studio\schema\promo\wave1` keeps.
- `pinned` — a dated override. The pinned post only lands on its own date; the rotation
  rotates past it, so a seasonal post is never spent early.
- `modules` — the project's own Python modules, imported from the workspace. `values`
  is `[builder, live]`: the first flattens the second's readings into the `{placeholders}`
  in your copy.
- `telegram_target` — the numeric chat id. Omit it and NAVIG resolves the handle from its
  own Telegram catalog; an unknown channel is refused rather than guessed.
- `connected` — the networks you actually publish to. Anything not listed reads
  **blocked** on the calendar. Nothing is invented.

Point at the folder with `--workspace` (or `NAVIG_BROADCAST_WORKSPACE`), or run from
inside it:

```bash
navig distribution broadcast plan --days 14
```

## The daily loop

```bash
# 1. What is due, and what would it say? Freezes nothing.
navig distribution broadcast due --dry-run

# 2. Freeze it: media copied into _pending/<slot>/, caption written, identity attached,
#    draft submitted to NAVIG, review card sent to your phone.
navig distribution broadcast due

# 3. Not happy with the words? Edit in place (new version, new card) …
navig distribution broadcast edit --caption "<b>New opening</b>\n\nNew body."
#    … or ask the model to rewrite them, then read what it wrote.
navig distribution broadcast regenerate

# 4. Your yes. Bound to the hash you actually reviewed.
navig distribution broadcast approve
#    or, from the card itself:
navig distribution broadcast approve --expect-hash "sha256:…"

# 5. What happened.
navig distribution broadcast status
```

`send <slot>` does steps 2 and 4 in one go; `card` re-sends the review card;
`skip` archives the pending post and drops its NAVIG draft without sending.

## The guards (why an approval cannot send the wrong thing)

`approve` refuses, in this order, and never silently:

1. a pending post from an earlier day is expired first (archived under `_pending/expired/`,
   its draft dropped) — a stale post can never be approved late;
2. no pending post at all → "nothing pending";
3. `--expect-hash` differs from the frozen hash → refused (the card you tapped is not the
   text on disk);
4. the slot already has a receipt in `_posted.jsonl` → refused (a second send);
5. the caption on disk no longer matches the hash recorded at freeze → refused;
6. the media hash changed since freeze → refused;
7. the frozen media file is gone → refused.

Editing (`edit`, `regenerate`) is the only way past 5 and 6: it re-freezes, bumps the
contract version, resets the approval to `pending`, drops and re-submits the NAVIG draft,
and prints the card payload (the `approve_argv` you would tap) as its last line.

## Identity: what a publication is

Every freeze writes a contract under `contracts_dir`, keyed by `content_id`
(`<project>:<slot>`, e.g. `schema-wave1:2026-12-01-tx-007`). The contract carries the
canonical content hash:

```
sha256 over json{ titles, captions, language, hashtags, media(built only), thumbs,
                 subtitles, destinations }  — sorted keys, compact separators
```

Publishing is bound to that hash and to the numeric target. A changed caption is a
different publication, and the version number says so (`versions[]` keeps the trail).

The algorithm is the one the channel used before it moved into NAVIG, byte for byte:
a frozen post that was written by the old scripts hashes to the same value here, so
migrating a folder changes no identity and re-approves nothing. Keep
`content_id_prefix` exactly as the folder always had it — that is what makes this true.

## Transport: NAVIG only, never twice

The plugin publishes **only** through NAVIG Social's Studio API and it has no fallback
sender. That is deliberate: one ledger, one account store, one place where "did it go
out" is answered.

- The publish carries an `Idempotency-Key` of `content_id:content_hash:vN`.
- Before publishing it asks NAVIG what already happened: a usable receipt is reported as
  `replayed` and nothing is sent twice; a post still `publishing` is polled.
- A policy refusal (`expired`, `approval_required`, 409/410) is final — the run stops and
  says so.
- "Nothing was sent" and "we do not know" are **different answers**, and both exit 3.
  The first says fix NAVIG and re-run; the second says do not retry blindly, because
  re-running is safe (the receipt or the replay settles it) but assuming is not.

To take the flow out of the loop without touching the project:

```bash
NAVIG_BROADCAST_TRANSPORT=off navig distribution broadcast approve --dry-run
```

## Exit codes

| Code | Meaning |
|---|---|
| 0 | done (or nothing to do) |
| 1 | refused by a guard — nothing was sent, the post is still frozen |
| 3 | transport: nothing was sent, or the outcome is unknown (read the line it prints) |

`--json` on every verb; `status` exits 0 found / 1 not found / 2 degraded, so a script can
distinguish "no such post" from "NAVIG did not answer".

## Scheduling it

The scheduled task does not need a second engine — it calls the same verbs:

```bat
navig distribution broadcast due --workspace C:\path\to\channel
```

Keep the project's copy gates in front of it if the project has them (for a
text-syncing channel that is `navig text channel sync --check` and `navig text channel
lint`), then let `due` do the freeze. Approval stays a human press: a scheduled task
never publishes.

## Reading the state

```bash
navig distribution broadcast status            # the last 14 days, as a ledger
navig distribution broadcast status <content_id>   # one publication, in full
navig distribution broadcast calendar --days 7     # what each network will actually do
```

`status <content_id>` prints the §2 envelope: version and hash, validation, approval,
per-network state with URLs, receipts, manual handoffs, and a `warn` line when the local
ledger and NAVIG disagree — "published outside NAVIG" (a second writer) or "the scheduled
task never ran". That tripwire is the point of keeping both ledgers.

The calendar's glyphs: `→` auto, `✋` manual handoff, `·` blocked (no connected account),
`…` waiting for a missing variant file, blank `skip` (this kind does not go there).
`gaps` names the reason in words.

## If it goes wrong

| Symptom | What it means | What to do |
|---|---|---|
| `target: unresolved` in `status --ledger` | NAVIG's catalog has no channel matching the handle | add `telegram_target` to `channel.json`, or connect the channel in NAVIG |
| `the review card was refused (…)` | the installed `navig social card` lacks a flag this flow wants | the flow already degraded to a `notify` ping; read the note, approve from the CLI |
| `ABORT … do NOT retry blindly` | NAVIG accepted the request but never settled | re-run `approve`; a receipt or a replay settles it without a second send |
| `NOT SENT … nothing left this machine` | NAVIG was unreachable before anything was sent | fix NAVIG, re-run `approve` |
| `EXPIRED <slot>` | a pending post outlived its day | nothing to do — it was archived and its draft dropped |
| `caption changed since freeze` | the file was edited by hand | use `edit --caption`, or re-freeze with `skip` then `due` |

## Tests

```bash
cd plugins/navig-distribution
$env:PYTHONPATH = "plugins/navig-distribution"
py -3.13 -m pytest tests/test_broadcast.py -q -p "no:xonsh"
```

`tests/test_broadcast.py` builds a fake channel for every test (stub modules, a
`channel.json`, no network) and pins: schedule idempotence and pinned days, the documented
content hash, contract versioning and approval reset, validation, every approve guard (a
caption or an artifact changed after freeze included), the receipt/archive happy path,
skip/expire/edit, target resolution from the catalog, replay instead of a second send, and
the honest degraded/unknown/not-found answers.

A channel that migrates in keeps its own test batteries where they are — in the project
folder, under `tests/legacy/`, with a README saying which of their criteria the plugin suite
now covers. They test the pre-port engine's internals and are not run.
