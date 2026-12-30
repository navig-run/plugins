# RUNBOOK — NAVIG Distribution

Operations for the Distribution workspace: install, first run, the publication
lifecycle, and the honest failure modes. The command reference lives in the plugin
README; the deep architecture record is [AUDIT.md](AUDIT.md).

## Install and first run

```bash
pip install -e plugins/navig-distribution     # from a labs checkout
navig distribution status                      # cross-project health
```

State lives in `<navig data dir>/distribution/distribution.db`
(`NAVIG_DATA_DIR` isolates it — never `NAVIG_HOME`). The first `status`/`overview`
call seeds the bundled dataset once: ten configured projects, SCHEMA's 139 channel
records with their verification evidence, campaigns, identities and the publication
policy. Re-seed with `navig distribution seed --force` (idempotent by default).

The OS app: **NAVIG OS → Distribution** (module id `distribution`, registered by the
plugin at gateway boot — if the tile says "not installed", the gateway was started
without the plugin's entry points; restart it).

## The publication lifecycle

```
prepare ──► NEEDS_APPROVAL / APPROVED (auto) / BLOCKED
   │             │
   │        approve  ── binds content hash + identity + destination,
   │                    30-day expiry, revocable (POST …/revoke)
   ▼
publish run ──► the only transport the destination allows:
   ├─ MANUAL   → evidence package, nothing submitted (you post by hand)
   ├─ SOCIAL   → NAVIG Social (the OS app and the CLI both pass the transport)
   ├─ FORM     → a reviewed adapter + an authorized browser profile, or an
   │             honest `needs_operator` refusal (no live operator ships yet)
   └─ none     → BLOCKED with the reason — never a guess
   │
   ├─ ok + URL          → SUBMITTING → SUBMITTED → PUBLISHED
   ├─ ok, no URL        → SUBMITTED (verify it before anything else)
   └─ transport failure → RETRYABLE_ERROR (verify, then --retry if nothing posted)
   │
record / verify ── operator's own URL, checked live; 404 → NEEDS_UPDATE,
                   restored page → PUBLISHED again (content hash unchanged).
```

Hard rules the tests pin (`tests/test_publication_safety.py`,
`tests/test_approval_lifecycle.py`, `tests/test_project_scope.py`):

- a PUBLISHED/SUBMITTED/PENDING row is **never** re-posted;
- RETRYABLE_ERROR requires `publish verify` (or `--retry`) before another attempt;
- every status hop is a legal state-machine transition;
- an approval dies at `expires_at` or `revoked_at` — the gate refuses both;
- by-id operations from another project answer 404;
- transport errors are redacted before storage.

## The channel pipeline (`broadcast`)

The second lifecycle in this plugin, for a project that posts to its own channel every
day: a frozen artifact, a review card, one approval, one publish. It runs on the project's
workspace (`channel.json` → `broadcast`), keeps its state in the project
(`out/telegram/_schedule.json`, `_posted.jsonl`, `_pending/…`, `out/contracts/…`) and
publishes only through NAVIG Social. Guide: [broadcast.md](broadcast.md).

```
due ─► freeze (media copied, caption hashed, contract versioned, draft submitted)
    ─► card  (navig social card, or a notify ping when the card refuses a flag)
    ─► approve  (hash + already-posted + caption + media guards, then publish)
    ─► receipt in _posted.jsonl, artifact archived under _pending/sent/
```

Operational rules:

- **A scheduled task freezes; it never publishes.** `navig distribution broadcast due`
  in the task, `approve` in a human's hand.
- **Exit 3 is not a failure to retry blindly.** It means either *nothing was sent*
  (fix NAVIG, re-run) or *the outcome is unknown* (re-run — a receipt or a replay settles
  it, and the idempotency key makes the second attempt safe). Read the line it printed.
- **No direct-API fallback.** If NAVIG Social cannot answer, nothing is sent. There is no
  second sender to reconcile later.
- **The card is probed, not assumed.** `navig social card` gained its rich flags over time
  (network row, edit, regenerate, queue position, scheduled time, video); the pipeline reads
  its `--help` once and uses them when they exist. On a NAVIG that offers only the small set
  the network moves into the title and a `navig notify send approval` ping carries the same
  approve/skip argv, with the refusal quoted. Approving from the CLI is always available.
- **`status --ledger` compares both ledgers** and prints a `warn` line when they disagree:
  "published outside NAVIG" (a second writer) or "the scheduled task never ran".
- **Target resolution:** `telegram_target` in `channel.json`, then NAVIG's own Telegram
  catalog by handle; unresolved is reported, never guessed.
- **Taking it out of the loop:** `NAVIG_BROADCAST_TRANSPORT=off` (the same switch the old
  scripts read as `NAVIG_BRIDGE=off`).

## Attribution

`prepare` attaches `ref=<channel slug>` + the UTM family to the destination when the
content does not carry its own ref (an author-chosen ref is left alone). Visits and
publication events store that ref; `POST /api/deck/distribution/events` with only a
`ref` resolves it back to the channel. Where nothing was measured, the analytics view
says "not measured" — it never invents zeros.

## Maintenance

```bash
navig distribution maintain              # stale checks, score recompute, expiry
navig distribution maintain --json       # for scripts
navig distribution schedule --cron "0 6 * * 1"   # weekly, via NAVIG's scheduler
navig distribution research stale        # verification windows
```

`maintain` never publishes. Scheduled jobs run `maintain --json` only.

## End-to-end verification recipe

1. Isolated gateway: `NAVIG_CONFIG_DIR=<dir> NAVIG_DATA_DIR=<dir> py -3.13 -m
   navig gateway start -p <port>` (PYTHONPATH including this checkout when testing a
   branch).
2. Open the OS app (or the harness page) against that gateway; first Overview load
   seeds the data.
3. Discover → pick an eligible channel → create a draft → edit one block (a new
   version is recorded) → `content review`.
4. Publishing → prepare → approve → **manual package** → post to your test fixture →
   `publish record --url <fixture-result>` → `publish verify` → the journal row is
   PUBLISHED with the checked URL.
5. Restart the gateway / reload the app: the row, approval and attempts are still
   there (all of it is in the store, not in the UI).

## Reviewed forms in a real browser

A destination is automatable only with a reviewed map under
`navig_distribution/data/adapters/<channel>.json` AND `automation_policy: allowed`.
Then:

```bash
navig cdp profile new dist-<project>             # a dedicated automation profile, log in once
navig distribution publish run <pub> --profile dist-<project>
```

The operator refuses personal Chrome profiles, never keeps a desktop screenshot,
takes a per-destination lock, and stops on any CAPTCHA/challenge text. Proven
against a local fixture form in headless Chrome (fill → preview → submit → result).

**Writing a map starts from a draft**, read from the live form — never typed from memory:

```bash
navig distribution draft-map <channel> --profile dist-<project> --out <channel>.draft.json
```

It opens the form (read-only: nothing is filled, clicked or submitted), records every
control with a selector that matches exactly one element, its label and type, the
submit candidates, and whether a challenge is on the page. Each field carries a
`suggested_slot`, never a `slot`, and the review fields are empty, so a draft can
never pass validation. To finish it: read the site's rules on automated submission,
rename each kept `suggested_slot` to `slot`, set `submit_selector`, sign
`reviewed_at`/`reviewed_by`/`review_notes`, save it as `data/adapters/<channel>.json`,
then check it with `navig distribution adapters`. A channel whose policy is
`prohibited` is refused; any policy other than `allowed` keeps the map unusable.

## Scheduled publications

`prepare` with `scheduled_for` (ISO time) → `approve` binds that exact time → the row
waits in `SCHEDULED`. `navig distribution publish due` submits what is due (the gate
re-runs; a changed time or content blocks). `navig distribution schedule
--publish-due` adds a 15-minute job; without it nothing is ever submitted unattended.

## Module settings

NAVIG OS → Distribution → Settings writes `apps.distribution.settings`:
`stale_days` (14–365, the gate's verification window), `default_mode`
(`manual` caps every proposal at manual), `auto_mirror_receipts`. Read fresh on
every gate run; a failed read uses the conservative defaults.

## A project's own accounts

A channel with `submissionType: "own-account"` and `ownerProject` is that project's own
account: no other project is offered it (eligibility marks it ineligible), and it says
which NAVIG Social account it posts as (`socialAccount`, an id or a handle like
`@sch8ma`) and, for Telegram, which chat (`socialTarget`). SCHEMA's six ship in the seed.
On an installed store, add them without touching the researched channels:

```bash
navig distribution research validate schema-own-channels.json
navig distribution research import schema-own-channels.json
```

| Channel | Posts through | Until then |
|---|---|---|
| `schema-telegram` | Social's Telegram bot → `@sch8ma` | the bot must be an admin of the channel |
| `schema-instagram`, `schema-facebook` | Social's Graph API as `@sch8ma` | `BLOCKED` until @sch8ma is connected in NAVIG Social |
| `schema-youtube` | `navig social upload --account UCoa86-RGy0gPjsB8JOgnDUg` (video) | manual in Distribution |
| `schema-tiktok`, `schema-vk` | — (no Social publisher) | manual packages |

## Identity binding on NAVIG Social

The approval names an identity; the post goes out as that identity's account or not
at all. The account is resolved through NAVIG Social (by id, or a unique label) and
never falls back to the default token. On a multi-account network it selects that
account; on a single-account network it is accepted only when it IS the default
account. Any other case — an account that is not connected, or a non-default
account on a single-account network — ends `BLOCKED` (a retry cannot fix it), with
the reason in the publication's notes.

## Honest gaps (as of 0.6.0)

- No reviewed form map ships: `data/adapters/` is empty until someone drafts one from
  a live form and signs the review — and no seeded channel has
  `automation_policy: allowed` yet (112 `unknown`, 26 `manual-only`, 3 `prohibited`),
  so even a reviewed map would be refused until a site's rules are confirmed.
- SCHEMA's Instagram and Facebook post only once `@sch8ma` is connected in NAVIG Social
  (today it has `@cxemax` and `@cybesis` on Instagram and one unnamed Facebook page);
  TikTok and VK have no NAVIG Social publisher, so they stay manual.
- `browsergames.top`'s submission form opens an email, not a request: it is an email
  submission, not a form-map destination.
