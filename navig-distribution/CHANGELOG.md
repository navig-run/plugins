# CHANGELOG — navig-distribution

## 0.8.3 — 2026-12-24

### Fixed
- **`testers reading --notify` exits 1 when the drop alert could not be sent.** The reading is
  still recorded.

## 0.8.2 — 2026-12-23

### Fixed
- **Outreach cards lead with the state** and say that "Approve and post" cannot be unsent; an old button cannot override a rejection, repeat a failed send or post twice.
- **The vacation digest** leads with new approvals and ageing backlog, uses local dates and separates app testers from vacation mail.

## 0.8.1

- **Opt-outs and consent hold on every send.** A tester-directory opt-out now blocks campaign
  posts too (scoped opt-outs apply until a campaign or product is recorded), and an invitation
  that was only sent is no longer read as consent.
- **Approval covers the words on the card.** A Send pressed on a card drawn before an edit is
  refused. Campaign drafts open for review again instead of showing "Approval is gone".
- The same holds for the outreach review card: Approve acts only on the words it showed. A card
  drawn before an edit, or sent before this release, redraws with the current words instead.
- NAVIG OS approves only the words on its screen too: the draft list carries `text_version`, and
  an Approve that sends one for an edited draft is refused with 409. Sending none works as before.
- A person's daily allowance no longer caps the whole account at one message a day.
- Time spent below the tester floor no longer counts towards continuity.
- A publication approved after its scheduled time is queued; blocked rows no longer starve the
  queue; a campaign patch with an unknown channel changes nothing.

## 0.8.0

- **`broadcast pin` snapshots the navig code a workspace's jobs import.** navig-distribution,
  navig-social and navig-text are usually installed editable from a checkout other sessions
  switch branches in; `navig distribution broadcast pin` git-archives those three packages at
  `--ref` (default `origin/main`) into `<workspace>/_pin/site`, proves the snapshot imports from
  itself in a fresh interpreter, then swaps it in and writes `_pin/PIN.txt` (ref, sha, source
  repo). A snapshot that does not import leaves the previous pin untouched. The source repo is
  `--repo`, then `$NAVIG_REPO`, then the one the current pin came from.

## 0.7.3

- **`/vacation` in the chat.** The bot answers `/vacation` with the status card (on/off,
  digest time, quiet hours, today's allowance, waiting messages); `/vacation on` and
  `/vacation off` flip the same switch the digest, the sync and the health alert read, so
  coming back from vacation no longer needs a shell on the brain. The switch flips only in a
  private chat; turning it on still sends nothing without an approval press.
- **Today's allowance and the digest count the owner's day.** Rows are stamped in UTC but
  were matched against a local date, so between local midnight and the UTC rollover the cap
  read 0 sent and the digest missed the hour's messages. The day is now a UTC range in the
  configured zone.

## 0.7.2

- **The vacation digest is filed in NAVIG OS.** On a core with the Feed, `vacation digest --send`
  records the digest there first and writes it into Saved Messages only while the
  `vacation_digest` switch is on — so with Telegram off nothing is lost, and the digest is not
  re-filed when the same text is retried. `__version__` now matches the package version (it
  still said 0.6.0).

## 0.7.1

- **`vacation disable` now stops vacation mode instead of only saying so.** `enabled` was read
  by `status` alone: the scheduled `vacation sync` kept reading the campaign account's
  Telegram and drafting, and `vacation digest --send` kept writing the morning digest after
  the owner came back. With the switch off, `sync` returns before it opens the account
  (`--json` reports `"skipped": "vacation mode is off"`; `--everyone` audits still run) and
  `digest --send` writes nothing unless `--force`. Turning it back on resumes both.

## 0.7.0

- **`navig distribution broadcast` — the channel pipeline lives in NAVIG.** A project's
  daily channel used to need five scripts of its own (`telegram_post.py`,
  `navig_contract.py`, `navig_bridge.py`, `navig_status.py`, `navig_calendar.py`). The
  engine now ships here and the project keeps only what only it can know: the words,
  media, rotation, state files and contracts, all declared in its own `channel.json`
  under `broadcast`. Eleven verbs: `plan`, `calendar`, `due`, `freeze`, `card`, `edit`,
  `regenerate`, `skip`, `approve`, `send`, `status`. Docs:
  [docs/broadcast.md](docs/broadcast.md).
- **The identity is the one that already existed.** `content_hash` is the documented
  canonical form (sorted keys, compact separators, built media only), so contracts written
  by the old scripts stay valid and a change of caption is a new version, never a silent
  edit. `approve` refuses: an expired day, a hash the operator did not review, an
  already-posted slot, a caption or media file changed after freeze, or missing frozen
  media.
- **Publishing is NAVIG-only and idempotent.** Every publish carries
  `content_id:content_hash:vN` as the idempotency key, asks NAVIG first and reports a
  usable receipt as `replayed` — never a second send. There is no direct-API fallback
  sender: "nothing was sent" and "the outcome is unknown" are different answers, and both
  exit 3 with the resume hint. `NAVIG_BROADCAST_TRANSPORT=off` takes the flow out of the
  loop.
- **The review card is probed, never assumed.** `navig social card` gained flags over time
  (`--network`, `--channel`, `--queue-file`, `--position`, `--scheduled-at`, `--edit`,
  `--regenerate`, `--content-id`, `--video`). One `--help` call decides: with them the card
  carries the network row, Edit, Regenerate, the queue position and the scheduled time; without
  them the network rides in the title and `navig notify send approval` carries the same
  approve/skip argv, refusal quoted. The probe reads through the help's box borders and colour
  — a line-anchored search saw no flags at all and silently used the small card.
- **`status` keeps both ledgers and reports the disagreement.** The local receipt file and
  NAVIG's posts are compared: a publication NAVIG has that the ledger does not means
  somebody published outside NAVIG; a receipt NAVIG has no post for means the scheduled
  task never ran.
- **A calendar that does not invent a destination.** `calendar` merges the schedule, the
  contracts and the operator's declared connections into auto / hand-off / blocked /
  waiting per network, and `gaps` says why in words.

## 0.6.0

- **A project's own accounts are channels.** Channels gain `owner_project`,
  `social_account` and `social_target` (store v3, additive migration; research
  contract: `submissionType: "own-account"` + `ownerProject`, new platforms
  `instagram`, `facebook`, `youtube`, `tiktok`). An owned channel is ineligible for
  every other project. Its Social account and chat come from the channel; an identity
  that names a different account is `BLOCKED`.
- **SCHEMA's accounts are seeded** (owner-confirmed 2026-10-25): `schema-telegram`
  (@sch8ma, posts through the Telegram bot to its own chat), `schema-instagram` and
  `schema-facebook` (@sch8ma, Graph API — refused until that account is connected in
  NAVIG Social), and `schema-youtube` (video only, through `navig social upload`),
  `schema-tiktok`, `schema-vk` (no Social publisher: manual packages). Seed: 145
  channels. An installed store gets them with `navig distribution research import`.

## 0.5.0

- **Identity binding fails closed** on NAVIG Social: the identity's account is
  resolved through Social (`resolve_account`, id or unique label, never a fallback to
  the default). A single-account network publishes only when that account is its
  default; otherwise — and for an account that is not connected — the publication is
  `BLOCKED`, not `RETRYABLE_ERROR`, and nothing is sent. Before, a single-account
  network posted through its default token while the approval named another account.
- **`navig distribution draft-map <channel> --profile <name> [--out] [--url]`**:
  reads a live form read-only through the CDP operator (`inspect_form`) and writes a
  review draft — unique selectors, labels, types, submit candidates, challenge flag,
  `suggested_slot` per field. A draft never validates until a person signs it;
  `prohibited` channels are refused.

## 0.4.0

- **Live CDP form operator** (`cdp_operator.CdpFormOperator`): reviewed form maps now
  run in a real browser through `navig_browser.cdp_actions` — an explicitly named
  automation profile only (`publish run --profile <name>`, `{"profile": …}` on the
  route); personal (`real`) profiles are refused; an OS-level fallback screenshot is
  deleted, never kept as evidence; one submission per destination at a time
  (cross-process lock); a driver failure after the click is `RETRYABLE_ERROR`.
- **Scheduled publications**: `prepare --scheduled_for` → approve binds the time →
  `SCHEDULED`; `publish due [--dry-run]` (+ `POST /publications/due`, and
  `schedule --publish-due` for a 15-minute job) submits only rows whose approved
  time has passed; rescheduling without re-approval is blocked; revoke steps a
  scheduled row back.
- **Module settings are applied**: `stale_days` (gate + maintenance + `research
  stale`), `default_mode` (a manual-only ceiling) and `auto_mirror_receipts` —
  coerced and clamped, conservative defaults on any failed read.
- **Campaigns**: update (`PATCH /campaigns/{id}`), delete-or-archive
  (`DELETE /campaigns/{id}` — referenced campaigns are archived, never orphaned),
  and a `navig distribution campaign list|show|new|update|delete` CLI group.
- **Provenance**: each verification reading is its own `research_sources` row
  (deterministic id per channel + source + date): history is kept, re-imports stay
  idempotent.
- Includes the Telegram outreach group landed on `main` since 0.3.0.

## 0.3.0

- Reconciled the three feature lines (local, pushed remote, launch-2026 articles
  wiring) onto current `main`; `content import` gained `--campaign` and per-platform
  adaptation import from the articles line.
- Publication safety: no re-post of submitted/published rows, verify-or-`--retry`
  after uncertain results, legal-only state transitions, honest analytics events,
  redacted transport errors, and the CLI passes the NAVIG Social transport.
- Approvals: 30-day expiry written on approve, revocation path
  (`revoke_publication` + `POST …/revoke`), store schema 1→2, future-aware expiry
  check (fresh approvals used to read as expired).
- Project scoping: idempotency keys segment on the project; by-id reads/writes
  refuse other projects' rows when the caller names its project.
- Attribution: destinations carry `ref=<channel>` + UTM; visit events resolve
  ref → channel.
- Maintenance: one `maintenance()` behind the CLI and `POST /maintain`, now parking
  expired Social scheduled posts (`expire_due`'s first production caller).
- The OS app persists the selected project across refresh, shows attempts/approval
  detail, and refreshes on `distribution_update` events.

## 0.1.0

- New NAVIG OS app: **Distribution** (`os-tile:distribution`), free and toggleable.
- Project registry with verified claims, canon rules, voice and readiness checks;
  SCHEMA, NAVIG, Cybesis Studios, NobiCast/NobiWave, Gaze.ink, Grabnite and
  WakeUpNerd ship configured, with three repositories left explicitly
  `needs-classification` rather than guessed.
- Channel database: SCHEMA's 139 audited records imported with ids, evidence,
  verdicts and disqualifiers preserved; eligibility computed **per project** and
  stored with the reasons that produced it.
- Publication policy ported: MANUAL by default, APPROVAL only where a destination
  states automation is acceptable, AUTO only behind an operator allowlist (empty
  on purpose). An operator override can lower the mode, never raise it.
- Block-level content studio: one block per edit, every edit a recoverable
  version, AI regeneration scoped to the selected block, localisation into a new
  document.
- The fifteen-check gate, idempotency keys, approval bound to content hash +
  identity + destination, manual packages with redacted evidence, URL
  verification, and a journal that says "not measured" rather than zero.
- Deck API (`/api/deck/distribution/*`, 37 routes), `navig distribution` CLI, and
  scheduling of re-verification through NAVIG's own cron.
