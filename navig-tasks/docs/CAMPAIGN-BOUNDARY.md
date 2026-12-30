# Campaign Layer ↔ navig-tasks — Lead boundary decisions

Status: decided 2026-10-21. Source: navig-tasks campaign integration (152 tests) +
campaign-layer branch (`feat/campaign-layer`, core/navig/campaign).

## 1) One campaign store — `tasks.db` wins

- `navig-tasks` owns campaigns, phases, budgets, checkpoints, receipts and events in
  `tasks.db`. It is the **single writer** for task/phase campaigns.
- `campaign-layer`'s `campaign.db` is **legacy**: it stays read-only for its existing
  data until a migration is designed. `navig-tasks` ships the checkpoint
  validation/markdown, the verifier and the receipt builder natively, so nothing here
  imports `navig.campaign` — the campaign layer is not a dependency of this plugin.
- No dual writes. The headless campaign worker (`navig tasks worker`,
  `navig_tasks/worker.py`) reads and writes `tasks.db` only and never opens
  `campaign.db`.

## 2) Namespaced receipt identity

- navig-tasks mission ids: `campaign:tasks:<slug>`
- campaign-layer keeps `campaign:<slug>` while its store exists.
- Every receipt carries `metadata.source="navig-tasks"` (already implemented) plus the
  namespaced id so a journal merge cannot confuse the two.

## 3) One product surface

- Canonical: `navig tasks campaigns …`, `navig tasks worker` and
  `/api/deck/tasks/campaigns/*`.
- `navig campaign …` (campaign-layer) stays **internal/experimental** until the store
  migration; its `/api/deck/campaigns` path is not promoted.
- The Tasks OS tile is the visible surface: board + Campaigns section
  (list/create/show, advance/pause/resume/checkpoint/verify/done).

## 4) Semantics: phases + budgets are the model

- `max_rounds` → phases (no round cap). If someone needs a cap, it becomes a phase
  count, not a new budget.
- `killed` → `state=cancelled` (task-level) — campaigns terminate `done|blocked|budget`.
- `failed` → `state=blocked` + `terminal` reason, never a silent stop.
- `tool_policy` → the existing tasks approval gate for `agent_run` (no second policy
  language).
- Compatibility aliases are **not** added; the mapping table in the README is the
  contract.

## 5) Verifier shared, not duplicated

- One shell-proof rule (exit 0) implemented in navig-tasks (`run_verifier`), reused by
  campaigns; OS session goals keep their own guard until a shared helper is extracted.
  No behaviour divergence: same timeout/exit semantics.

## Remaining work (ordered)

1. `npm run regen` + land through the cherry-pick path (`eb6f3dff44` plus subsequent).
2. Cron: `navig tasks tick` every minute, the daily review and
   `navig tasks worker` every five minutes (opt-in via
   `automations.campaigns.auto_run`); re-verify after the daemon restart.
3. If `feat/campaign-layer` lands, it is a **reader** of this data, not a dependency:
   `navig_tasks.campaign` stays the implementation of checkpoint/verifier/receipt
   helpers and the worker keeps writing `tasks.db` only. Sharing those helpers would
   be a new decision, made against the merged module rather than a lazy import of one
   that does not exist yet.

