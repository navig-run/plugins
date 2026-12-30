# Architecture audit — NAVIG Distribution

Audited 2026-10-19 against the real trees, not the earlier report's paths. Two
checkouts were inspected read-only: the NAVIG monorepo (`<labs-checkout>`,
`navig-run/labs`) and SCHEMA (`<schema-checkout>`, `sch8ma/network`).

## 1. Repository identities (verified, not assumed)

| Name | Reality |
|---|---|
| NAVIG org | `navig-run` — 20 repos, sole member `miztizm`. `os`, `api`, `forge`, `www`, `anchor`, `shared`, `deck`, `dock`, `signals`, `mini`, `vault`, `shared-desktop` are **private and archived**; the monorepo `labs` is canonical. |
| OS shell | `apps/os` in the monorepo (the archived `navig-run/os` is a 2026-03 mirror). Web UI: `apps/os/apps/webui` (React 18 + Vite + Tailwind v4, Bun workspace). |
| SCHEMA | org `sch8ma`, repo **`sch8ma/network`** (repo name ≠ org name). Distribution engine: `packages/distribution/`. |
| Cybesis Studios | `cybesis/studios` (not a `CybesisStudios` org). |
| Gaze.ink | `cybesis/gaze` (not `gazeink`). |
| Grabnite | `cybesis/grabnite` — a pirate-themed daily flash-sale **e-commerce** platform, not a game. |
| NobiCast / NobiWave | `sch8ma/nobicast`; NobiWave is `apps/nobiwave-app` inside it. No `NobiWave` repo exists. |
| WakeUpNerd | `sch8ma/wakeupnerd` — a Matrix-themed terminal web game (undiscovered by the brief). |
| `arsh404` | a personal account with **no** NAVIG connection. Not an identity source. |

Consequence: the project registry is seeded from verified repository and README
facts, and three repositories with no README or description (`getbossed`,
`mousefy`, `onebuckhero`) are registered as `needs-classification` rather than
guessed. An unclassified project ranks no channels at all.

## 2. What NAVIG already provides (reused, not reinvented)

| Need | Reused | Where |
|---|---|---|
| App tile / enable-disable | `ModuleDef` + `register_module`, `os-tile:` surface | `core/navig/modules/registry.py` |
| Live route gating | `requires_module("distribution")` (403/503, fails closed) | `core/navig/modules/gate.py` |
| HTTP surface | aiohttp routes mounted on `gateway:register_routes` | `core/navig/gateway/deck/__init__.py` |
| Persistence | `BaseStore` (WAL, schema versioning, write serialisation) | `core/navig/store/base.py`, `core/navig/storage/engine.py` |
| Data location | `paths.data_dir()` | `core/navig/platform/paths.py` |
| CLI + output | Typer entry point, `navig.console_helper` tables, `emit_json` | `core/navig/cli/registration.py`, `console_helper.py` |
| Scheduling | cron jobs with string commands (`habit_store.create_job`) | `core/navig/scheduler/habit_store.py` |
| LLM access | `navig.llm.generate.llm_generate` (the only sanctioned entry) | `core/navig/llm/generate.py` |
| Social transport + accounts | `navig_social.social.{registry,publishers,receipts,accounts}` | `plugins/navig-social/` |
| Browser / CDP profiles | `navig_browser.cdp_actions`, `cdp_bridge`, `profiles` | `plugins/navig-browser/` |
| Secrets + redaction | `navig_vault` `SecretStr`, `navig.core.security` patterns | `core/navig/vault/*`, `core/navig/core/security.py` |
| OS design system | tokens `navig-tokens.css`, `components/ui/*`, `PanelHeader` | `apps/os/...` |

No new backend, database engine, agent framework or frontend framework was
introduced. The app adds one plugin package, one SQLite database and one
renderer component.

## 3. What was migrated from SCHEMA

The engine's own audit states its premise: *"Schema-specific content is isolated
under `data/`; reusing it for another product means replacing `data/`, not
rewriting `src/`."* This migration follows that split.

| SCHEMA | Distribution | Notes |
|---|---|---|
| `data/channels/registry.json` (139 records, 33 fields) | `data/seed/channels.json` → `channels` table | ids, URLs, `verifySourceUrl`, `verifiedAt`, `confidence`, `status`, `disqualifier`, `riskReasons` preserved verbatim (camelCase → snake_case) |
| `data/policy.json` | `settings.publication_policy` | empty `autoAllowlist` preserved — AUTO ships disabled |
| `data/accounts.json` (3 identities + 1 unavailable) | `identities` + `schema_unavailable_identities` | the disclosure `note` and the withheld identity survive; SCHEMA's type system dropped both |
| `data/phases.json` (12) | `phases` table | `channel.campaign` is a **phase id**, not a campaign id |
| `data/campaigns/campaigns.json` (10) | `campaigns` + `campaign_channels` | campaign↔channel links derived through `distributionTargets` — a join the old engine never performed |
| `.dev/distribution/drafts/*.json` (2) | `contents` + `content_versions` | imported as `meta.imported`, `legacy_id`, `legacy_hash`; flat body split into addressable blocks |
| `.dev/distribution/journal.jsonl` (4 rows) | `publications` + `publication_attempts` | `legacy_id` kept, outcome→status mapped, receipt + evidence reference retained |
| `packages/shared/src/i18n/glossary.json` (101 terms + fr/ru rules) | `data/seed/glossary.json` → `localize.py` | the real glossary, so FR/RU validation is not a stub |
| `scoring.ts` (62 criteria weights, time-dependent) | `eligibility.py` (6 weighted signals, project-scoped) | the old score was a function of `(record, now)` and was never stored; this one is stored **with its reasons** and is also recomputable |

**Deliberately not migrated:** `dashboard.html` (a rendering — now replaced by
the native app), `narratives/*.json` (A–E marketing narratives; SCHEMA-specific
copy), `research/*.json` raw segments (the registry is their deduplicated form),
`scores` (never existed as data).

**Preserved invariants:** a hard disqualifier still zeroes a destination; a
`VERIFIED` record cannot have `confidence: low`; `INELIGIBLE` must name a
disqualifier; `automationPolicy` stays `unknown` unless the site states a
policy, and `unknown` resolves to MANUAL.

## 4. Gaps and how they were closed

| Gap in the old engine | Closure |
|---|---|
| Single-project (`data/` implied one product) | `projects` + `project_channels`; every read is project-scoped |
| Eligibility was implicit in scoring | stored per project with `reasons`/`exclusions`, overridable downward only |
| No block model — prose was one string | ordered blocks with ids; one edit = one block = one new version |
| `contentVersion` never incremented | version bumps only when the hash changes; every save appends a version row |
| `assetProblems` never populated (dead gate) | assets are read from content meta and hashed into the approval |
| `isUpdate` had no storage, so duplicates could never be satisfied | `publications.is_update`, and the duplicate gate honours it |
| `expire_due()` had no caller | out of scope here; scheduling runs `distribution maintain`, and expiry is not claimed |
| No URL verification | `verify_url` (HEAD→GET) plus `last_verified`; a failed check parks the row as `NEEDS_UPDATE` |
| No per-project analytics | `analytics_events` + funnel that reports missing steps as "not measured" |

## 5. Decisions worth keeping

1. **MANUAL is the default**, and a public form is not permission for a bot.
   AUTO requires an allowlist entry the operator commits; the shipped allowlist
   is empty. An operator override can only lower a destination's mode.
2. **Approval binds a hash, not a boolean** — content history + identity +
   destination + assets. Editing one character invalidates it (tested).
3. **Distribution owns channel research, eligibility, campaigns, content and
   cross-project reporting. NAVIG Social owns transport and accounts.** A
   reddit/telegram/discord destination is delegated to Social's publisher and the
   receipt is mirrored into Social's ledger (`source="distribution"`). There is
   no second account store and no second social ledger.
4. **Refuse rather than guess.** No reviewed adapter for a directory form → the
   publication is blocked with a manual package and a "record the URL" path.
   Browser automation asserts the destination permits it before opening a page.
5. **Imported content is labelled imported.** Legacy ids and hashes live in
   `legacy_*` columns; nothing claims this app wrote SCHEMA's drafts.

## 6. Resolved after the first slice (2026-10-19, second pass)

1. **Activated.** `pip install -e plugins/navig-distribution` and
   `navig service restart`; the live gateway now answers
   `GET /api/deck/distribution/overview` (200, 10 projects · 139 channels), the
   module tile is in the catalog (`os-tile:distribution`, icon `megaphone`) and
   `navig distribution …` resolves through the installed entry point.
   **Landing is still the operator's step:** the main checkout sits on another
   feature branch with staged work, so fast-forwarding `main` would disturb a
   live session. The commits are on `feat/distribution`.
   After landing, re-run the editable install from the main tree so the plugin
   does not point at a worktree that will be removed.
2. **Media upload exists.** `navig_browser.cdp_actions.upload(port, selector,
   paths)` attaches files to a file input with no OS fallback, refusing a
   missing path or a detached target. It is the transport a reviewed form
   adapter needs; per-destination field maps remain deliberate work.
3. **Discovery is a pipeline.** `research.validate|dedupe|import|stale`
   (module + `navig distribution research …`) enforces the 33-field contract and
   the three cross-field invariants, reports every merge, stamps provenance and
   re-scores each project. Import refuses a batch with any invalid record.
4. **The launch package is in.** `navig distribution content import --source
   marketing/launch-2026 --project navig` imported all 10 articles as 554
   editable blocks, idempotent per folder, with frontmatter title, tags,
   disclosure and canonical URL preserved. Re-running it creates nothing.

## 7. Not done (next phases, in order)

1. **Land `feat/distribution`** and re-install from the main tree (see above).
2. **Reviewed form maps.** The engine is in (`form_adapter.py`): a map per
   destination with `reviewed_at`/`reviewed_by`/`review_notes`, slot→selector
   fills, media through `cdp_actions.upload`, a mandatory preview, a challenge
   stop, and a `run_sync` path wired into `service.publish`. **No map ships**,
   because no map has been written against a live form — that is the remaining
   work per destination, and `navig distribution adapters` lists what exists.
   Without a map the app refuses with `needs_operator`, naming the profile it
   needs. The live operator implementation (a `FormOperator` over a chosen
   `navig_browser` profile) is the small piece still missing.
3. **Research volume.** The pipeline accepts records; producing them needs
   bounded research per project category. Nothing is fabricated to inflate the
   database.
4. **Analytics emitter — done for the measured half.** `analytics.sync_from_social`
   copies NAVIG Social's campaign scorecard (clicks/views/likes/replies/shares/
   reach) into the project ledger, keyed by campaign and by the channel that
   carries it, and skips anything Social did not measure. `record_visit` records
   an attributable arrival. `navig distribution analytics --project X --sync`
   runs it. Still missing: the landing-page side that calls `record_visit`
   (SCHEMA's `registration_log.ref` is the natural emitter) and per-account
   metrics, which Social does not record.
5. **UI polish:** split-view destination preview (unblocked by the upload
   primitive), keyboard shortcuts, i18n keys for the ten section labels.
6. **Em-dash titles in the imported package** (article 08) will be flagged by
   the gate's anti-slop rule. That is the rule working; edit the title or relax
   the rule deliberately.

## 8. Verified after the second pass

- Live gateway: `GET /api/deck/distribution/overview` → 200 (10 projects, 139
  channels), `/modules` lists `distribution` enabled with `os-tile:distribution`,
  `/campaigns?project=schema` → 10 campaigns.
- `navig distribution status` and `… plan schema` run through the installed
  entry point against real data.
- `bun run webui:build` (apps/os) succeeds with the app's lazy chunk — the
  renderer surface compiles, not only typechecks.
- Campaigns now has its own section (create, channels with fit/mode, content,
  "draft for this channel"), because the API existed without a surface.
- 97 tests (research, form adapter, analytics sync included); `ruff` clean;
  command manifest regenerated so the new CLI verb ships.

## 9. Constraints carried from the launch-2026 content package

The ten NAVIG articles imported by `navig distribution content import` came with
their own QA contract. Whoever prepares a publication from them must keep it:

- **QA after every edit**: `py -3.13 marketing/launch-2026/scripts/qa-check.py`
  must stay `0 fail` — 1,200-1,800 words, banned words, media links, frontmatter.
- **Never publish anything from `research/product-truth.md` section 7**: benchmark
  or user counts, "sandboxed", "CI-passed", exact plugin counts (say "25+"),
  a downloadable desktop (UNKNOWN), and any billing claim in either direction
  (code says live, docs say test, so UNKNOWN).
- **Hacker News and daily.dev are scaffolds only.** Both platforms ban
  AI-generated text; the operator rewrites those personally before posting. The
  gate's MANUAL mode already covers this — do not add an adapter for either.
- **Re-verify at publish** (the package's facts were checked 2026-10-13 and are
  drifting): stars/commits on `navig-run/core`, navig.run pricing, the command
  count in the manifest, and `npm run showcase:check`.
- **Covers** are composed with ImageMagick's Cascadia-Mono-Regular; regenerate
  with `scripts/new-cover.ps1`.

Article 08's title contains an em dash, which the anti-slop lint blocks by
design — edit the title or relax the rule deliberately.

## 10. Open: the generated-surface trap that blocks landing

`npm run land` gates the tree, and two always-run steps are mutually exclusive on
a machine whose live index has newer plugins than the shipped Bay artifact:

| registry state | plugin registry index --check | test_bay_catalog_artifact |
|---|---|---|
| main's committed index (35 published) | FAIL — wants notes, obs, pentest published | passes |
| freshly regenerated index (38 published) | passes | FAIL — the three are absent from core/navig/data/bay-catalog.json |

Proven both ways on 2026-10-19: main's own `registry/plugins/registry.json`
fails the check in this working tree, so this is not a branch defect. The fix is
to rebuild `core/navig/data/bay-catalog.json` from a release (it is shipped
release data, generated outside this tree); the branch deliberately keeps main's
index so it adds no churn. After that: `npm run land`, then install from the main
tree, `npm run build:os`, and `navig service restart`.
