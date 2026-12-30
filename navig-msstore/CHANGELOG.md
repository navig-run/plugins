# Changelog — navig-msstore

## 0.10.0 — 2026-12-28
### Added
- `listing audit` ranks apps by the money a weak Store page puts at stake, and flags near-black
  screenshots, both published (`--check-shots`) and local (`--screenshots`).
- `competitors` shows what the Store returns for a search; `prices` shows each market's price.
- `funnel --monthly` shows installs, paid units, conversion and price per unit month by month.
- `window` compares a window's conversion with a recorded baseline and gives one verdict.

## 0.9.0 — 2026-12-19
### Added
- **`navig mstore funnel` — the install→paid funnel, per app.** `sales` says what was
  bought; `funnel` says which app has demand it fails to convert and how many dollars sit
  behind that gap. It reads the read-only Partner-Center ledger
  (`<data dir>/store/bizops.db`: `project_products` + `product_revenue`), honouring
  `--ledger` / `NAVIG_MSSTORE_LEDGER`, and never fetches or writes anything. Per app it
  reports installs, paid units, conversion %, gross, revenue per 1,000 installs, average
  price, a half-window trend, and **headroom** — `(best conversion − this app's) × installs
  × price`, i.e. the money locked behind a conversion gap, ranked. `--json` emits the whole
  report for other surfaces; `--days` sets the window (default 365).
- **`--live` reads Partner Center directly, 104 tests green.** The funnel no longer depends on
  the BizOps sync being fresh: `navig mstore funnel --live` runs the same paced acquisition sweep
  the sales digest uses (`fetch_sales(include_free=True)`), folds the rows into the ledger shape
  and computes the identical funnel. Two money bases are labelled, never mixed: Partner Center
  reports gross **including** tax, the ledger reports credited revenue **excluding** it —
  conversion is comparable across both, dollars are not.
- **Data-quality flags in the same report** — duplicate add-on listings, app listings that
  collide once case/punctuation is normalised (`Gaze Ink` vs `gazeink`), add-ons whose parent
  app is missing, and apps with zero installs in the window (a distribution problem, not a
  conversion one). These silently distort every per-SKU number, so they are surfaced next to
  the table instead of being averaged away.
- A missing or unreadable ledger raises a clear `LedgerUnavailable` message (`navig mstore
  funnel` exits 1) instead of printing an empty report that looks like "no sales".

### Fixed
- **One unreadable app no longer aborts the sales sweep.** `fetch_sales(on_app_error=…)` skips it;
  the check is saved but marked `complete: false` (the operator is told which apps), the daily
  digest and backfill wait for a whole sweep, and a partial FIRST sweep never seeds the
  baseline — the apps it missed would otherwise ring their whole history as new sales.
- Ported from the copy the outpost brain ran (never landed): it now ships from `main`.

## 0.8.1 — 2026-12-13
### Added
- **Sales history records what it has read.** Every successful check and backfill widens
  `covered_from` — the earliest day any fetch has covered — and `history_series()` returns
  it (clamped to the kept history). A day on or after it with no row is a day that sold
  nothing, so NAVIG OS's Store sales chart no longer has to guess the range from
  `backfilled_days`. A history file written before this field is seeded from its
  backfill on the first write, so its older rows are never dropped from the range.

## 0.8.0 — 2026-10-20
### Added
- **Windows signing, read-only.** `navig mstore signing --dir <app> [--json]` reports an
  app's publisher identity, the certificates its signing policy names (expiry included),
  the latest built artifact's Authenticode classification (signed / development-signed /
  unsigned / tampered / wrong publisher), MSIX Package Identity + Publisher, Store
  readiness and blockers/warnings. It **never signs, never exports a private key and
  never writes a trust store** — Store-side signing (Microsoft re-signs uploads) is
  reported separately from Authenticode on direct downloads.
- **Projects hub card.** NAVIG OS projects that carry a signing policy now get a
  "Windows signing" card (read-only, cached), surfaced in the new **Distribution** tab
  rather than buried in Links.
- `navig_msstore.signing` is a standalone module (stdlib only) so its logic is testable
  without Windows; it degrades to `UNKNOWN` with a reason on other platforms instead of
  pretending an artifact was verified.
### Tests
- 30 new unit tests (`tests/test_signing.py`): policy discovery, identity merge, nested
  MSIX/MSIXUpload manifest parsing, classification (trusted/dev/expired/tampered/wrong
  publisher/missing timestamp), Store publisher fail-closed, readiness and card safety.

## 0.7.2 — 2026-10-18
### Added
- **Free installs are recorded beside the money.** Every acquisition row the hourly check
  reads is now kept: priced rows as sales, zero-price rows as demand. `GET
  /api/deck/msstore/sales/history` gains `free_installs` per day, per app and per product,
  and the Store sales app's "By app" table gains an **Installs** column, so a portfolio can
  be ranked by real demand. Downloads never ring, never enter the digest and never move a
  cent of the money series — sales alone read "$0" for an app nobody chose to pay for *and*
  for an app nobody ever downloaded, the same number for opposite problems. Backward
  compatible: a history file written before this release has no `paid` key and still reads
  back with identical numbers, and free rows live in their own key namespace (`free|…`) so
  they can never overwrite a sale for the same app, product and day.

## 0.7.1 — 2026-10-17
### Added
- **Store sales declares that it lives in Finance.** The `sales` app registers
  `merged_into="finance"` + `merged_section="Store"`, so NAVIG OS shows it as
  Finance → Store sales (and on Finance's Overview) instead of a separate tile, while
  Finance is unlocked. On a Free plan, where Finance is locked, it keeps its own tile.
  On a core that predates the fields, the plugin leaves them out and still registers.
- **Store card in the Projects hub.** A project folder with `store/identity.json` shows its
  Microsoft Store app in NAVIG OS → Projects → Links: sales and revenue for the last 30 days
  from the local sales history (no extra Partner Center calls). Needs a core with the
  Projects hub; on an older core the card is simply absent.
- **Sale alerts.** `navig mstore sales` lists paid sales (paid apps + add-on purchases)
  from Partner Center. Inside navig's daemon the plugin checks them every hour and sends a
  "Sales" notification for each new paid sale — NAVIG OS rings a cash register for it. The
  first check only records what already exists; free downloads never ring. Off with
  `navig config set plugins.msstore.sales_enabled false`.
- **Daily sales summary.** Once a day (first check after 09:00, `sales_digest_hour`) the
  daemon sends yesterday's sales by product and the last 7 days' total, to Telegram and the
  deck feed. It reuses the hourly check's data (no extra API calls), never rings, and goes
  out even on a day with no sales. Off with `navig config set plugins.msstore.sales_digest false`.
- **Late sales in the summary.** A day that grew after a summary reported it is listed the
  next morning ("Arrived late: 4 sales · $26.00 for Wed 7 Oct").
- **Store sales app.** A free desktop app in NAVIG OS (Money): daily chart, per-app totals,
  the daily summaries and the hourly check's status. Backed by a sales history the daemon
  keeps (`sales_history.json`, 400 days; 90 loaded once in the background).
- **An alert when the sales check keeps failing.** Three failed checks in a row send one
  "Sales check failing" notification with the reason (expired credentials, refused access,
  missing credentials, no network) and the fix; a later success sends "working again".

## 0.7.0 — 2026-09-28

### Added
- **Runs on its own.** `pip install navig-msstore` now gives a `navig-msstore` command with no
  navig installed: the same app navig mounts as `navig mstore`. Credentials, packaging,
  status and the add-on commands work without navig (credentials come from the
  `NAVIG_MSSTORE_*` / `AZURE_*` environment variables when the navig vault is not there).
  `publish` still applies the verified `msstore-publish` block, which needs navig, and now says
  so in one line instead of failing with "navig not found".

## 0.6.0 — 2026-09-01

First changelog entry. This package existed before this file did, so earlier
history lives in the monorepo's git log rather than being reconstructed here —
an invented history would be worse than an honest starting point.

### Packaging
- Declares its dependency on `navig` (or deliberately does not, if it runs
  standalone) and ships the full licence text in the wheel.
