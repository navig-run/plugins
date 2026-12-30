# Wiring evidence — `marketing/launch-2026` → this desk

**Date:** 2026-10-19 · **Branch:** `feat/distribution-articles-wiring` (off `feat/distribution`)
· **Package:** the ten-article NAVIG launch campaign (landed on `main` as `a19d19dffc`).

The launch package is the importer's designed input: ten `article.md` files with
frontmatter, a five-platform adaptation beside each, QA evidence and media that stay on
disk (the desk imports the copy, not the binaries).

## What was wired

- `navig distribution content import --source <package> [--campaign <id>]` now attaches
  every created draft to a project-scoped campaign, creating the campaign row once
  (`_ensure_campaign`) when the project does not have it.
- The five adaptations beside each article (`daily-dev`, `reddit`, `hacker-news`,
  `linkedin`, `x`) import as `kind="adaptation"` documents, titled
  `<platform>: <article title>`, keyed `launch-2026/<folder>/<stem>`, with
  `meta.platform` set — idempotent on the same path-key rule as articles.
- Nothing publishes: every row lands `status=DRAFT`, `meta.imported=true`,
  `meta.source_path` pointing back at the package file.

## Reproduce (isolated store — never the operator's live database)

```powershell
$wt = "<worktree root>"
$env:PYTHONPATH = "$wt\core;$wt\registry\sdk\python;$wt\plugins\navig-distribution"
py -3.13 <script that builds DistributionStore(tmp), seed.import_all(store),
          import_package(store, root, project_id="navig", campaign="launch-2026"),
          then a second import to prove idempotency> "$wt\marketing\launch-2026"
```

## Captured result (2026-10-19)

```json
{
 "first": {
  "found": 60,
  "created": 60,
  "skipped": 0,
  "adaptations": 50,
  "campaign": "launch-2026",
  "campaign_created": true
 },
 "second": {"found": 60, "created": 0, "skipped": 60},
 "store_rows": 60,
 "kinds": {"adaptation": 50, "article": 10},
 "campaigns": ["launch-2026"],
 "sample_legacy": [
  "launch-2026/01-founder-story",
  "launch-2026/01-founder-story/daily-dev",
  "launch-2026/01-founder-story/hacker-news"
 ]
}
```

## Test evidence

```text
py -3.13 -m pytest tests -q -p "no:xonsh" --timeout=120
100 passed in 34.61s
```

The suite now includes `test_the_real_launch_package_imports_every_works` — a permanent
guard that imports the real package from the checkout (skipped only when the package is
absent) and asserts ≥10 articles, ≥50 adaptations, campaign attachment on every row.

## Live run (after this branch lands)

```powershell
navig distribution content import --source marketing/launch-2026 --campaign launch-2026
navig distribution content import --source marketing/launch-2026 --campaign launch-2026 --dry-run
# second line must report 60 already imported / 0 created
```

Not done here on purpose: the live import writes the operator's
`paths.data_dir()/distribution/` database, and this plugin is not installed from this
worktree. The run above is isolated and disposable; the live one is one command post-land.
