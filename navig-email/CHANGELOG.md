# Changelog — navig-email

## 0.4.19 — 2026-12-29

### Changed
- **A sign-in code arrives as a code.** The Telegram message shows the code itself, how long it is
  valid and a Copy button, and is deleted when the code runs out. Only your own private chat gets it:
  the Feed and other channels keep the masked form, and so does mail that failed its sender check.
- **Routine mail from one sender is one card.** Store reports, ratings and other automatic mail update
  a single message silently for six hours, with equal subjects counted. Problems, money, tasks, sign-in
  alerts and people still get a message of their own.
- **"It was me" and Close remove the message** instead of leaving "✓ Closed" in the chat. The Feed marks
  it read.

### Fixed
- **One email no longer makes two notifications**: a code or a priority mail is announced once.
- **Mail to a domain alias can be announced once.** The edge Worker and the mail watch each posted it.
  Set `mailroom.edge.announce: watch` and redeploy the Worker: it then only forwards and records.
- **`navig email edge deploy` can no longer point your mail at a placeholder address.** Without an
  address in accounts.yaml it keeps the one the live Worker forwards to, and refuses when it cannot
  read it.

## 0.4.18 — 2026-12-29

### Fixed
- **The preview of a designed email shows its words, not its code.** Mail that starts with a long style
  sheet was read only partly and showed `body { background-color…` in the Inbox and in notifications.
- **Searches and lists of app-password mailboxes are faster.** Each email was its own request to the mail
  server; a page of emails is now one. A slow answer could pass the time limit and leave a mailbox out
  of the Inbox.

## 0.4.17 — 2026-12-28

### Fixed
- **The Email app's Inbox and Compose work with app-password and Microsoft mailboxes.** They answered "Not
  connected" unless Gmail was signed in with Google, while the Mailroom beside them worked.

### Added
- The Inbox searches every connected mailbox at once, newest first, or the one you pick. A mailbox that
  does not answer is named and the others still show.
- Opening an email in the Inbox marks it read in the mailbox; it can be marked unread again.
- A new email from Compose waits in the outbox until you approve it or send it now.

### Changed
- The Inbox opens on the inbox (`in:inbox`), not on every email of the last 7 days, sent mail included.

## 0.4.16 — 2026-12-28

### Added
- **An email that asks for something arrives as that task and its deadline**: "URSSAF: declare your turnover
  for November 2026, due 31.12.2026 23:59", in English, French or Russian, with the email's own sentence
  under it. Read by pattern, without AI. A sender that could not be verified is marked.
- **The whole email opens inside the Telegram card**, page by page, with Back to the notification.
- **Add to calendar** puts the deadline in your NAVIG calendar once; from NAVIG OS you can pick another day.
- **Filter a sender from its notification**: notify, only in NAVIG OS, or no notifications. Codes, recovery
  and security mail ignore the filter.
- Archive can be undone on the Telegram card. Known French services get a button to their own site, from a
  fixed list and never a link from the email.

### Changed
- Up to four emails that arrive together are separate cards, each with its own buttons; more are one digest.
- An ordinary email's subject is the headline of its notification.
- Mail that says it was sent automatically is learned like mail whose headers say so, and has no Reply button.

## 0.4.15 — 2026-12-28

### Fixed
- **Clearing the send time of a scheduled email takes it off the schedule**; it then waits for approval
  again. It used to say saved and still go out at the old time.
- "Two-factor authentication was disabled" and other account changes are no longer shown as a password
  reset request that can be ignored.

## 0.4.14 — 2026-12-28

### Added
- **Mail notifications in the NAVIG OS Feed can be acted on**: read the email, have a reply drafted,
  archive it (with Undo) or open the mailbox. A drafted reply waits for approval, as on Telegram.
  One-time-code, recovery and security mail only opens in the mailbox.
- Editing a queued email can also change its Cc.

### Changed
- The Telegram Reply and Hide buttons and the Feed share one implementation.

## 0.4.13 — 2026-12-28

### Changed
- **A security email arrives as the event it reports**: which service, which account, the device, the
  place and the time, and what to do. Buttons: "It was me", "Not me" (the service's own security page,
  from a fixed list, never a link from the email) and "Open email". In English, French or Russian.
- **Unknown emails are learned automatically, in any language.** For automatic mail that is about to be
  announced, the AI reads the first email of a format and says what happened, in your language, with the
  facts copied from the email. Later emails of that format are shown the same way without AI. One-time-code
  mail is never sent to it, and possible codes and links are removed first. It follows
  `mailroom.ai.allow_cloud`; turn it off with `navig config set mailroom.ai.learn false`.
- Sign-in alerts are recognised in 11 more languages without AI.

### Fixed
- A sign-in alert no longer shows a verification code it does not contain.
- `mailroom.ai.allow_cloud` set to `false` with `navig config set` now means no; it was read as yes.
- Times in mail notifications use this machine's clock instead of UTC.

## 0.4.12 — 2026-12-24

### Fixed
- The briefing reads job-board digests from known senders such as free-work.com; words like "salary"
  no longer exclude them. Everything else that protects private mail still applies.
- `email send` honours `smtp_security` (`auto`, `ssl`, `starttls`) for servers that use implicit TLS on a
  port other than 465. Needs a core with the option.

## 0.4.11 — 2026-12-23

### Fixed
- **One code, one prompt**: a mail whose code has its own card is not also announced by the priority lane.
- **No instruction without a button**, and an unused code is explained in plain words.
- **Code, recovery and security notices** offer no Reply; "Hide card" leaves the email alone; previews carry no code and no link.

## 0.4.10 — 2026-12-23

### Fixed
- **OTP safety:** an unverified sender is only presented, never auto-submitted; a dry run stores no code and sends no SMS; held and ready flows still correlate; expired and consumed codes are not reused; closed flows refuse card actions.
- **Mail watch:** a message is claimed only after it was handled, failed priority alerts and review cards are retried, and replies use the mailbox the card came from.
- **Graph delta** pages correctly and starts from a fresh delta link; the mailroom Worker template now ships in the wheel; same-name attachments are all sent, and `--attach` is rejected where it was silently ignored.
- **`navig email edge deploy` works from a pip install.** The Worker source moved into the package (`navig_email/edge_worker/`) and now ships in the wheel; the first deploy runs `npm ci` there.

## 0.4.9 — 2026-12-22

### Fixed
- **Alias sends fail closed**, `dmarc=pass` authenticates only its own From domain, and edge secrets are vaulted only after the Worker accepts them.

## 0.4.8 — 2026-12-15

### Added
- **The edge worker files alias mail in the NAVIG Feed.** With `NAVIG_INGEST_URL` and
  `NAVIG_INGEST_SECRET` set, every notified arrival (support@ …) is also POSTed to the
  brain's Signals ingest, HMAC-signed (`X-Navig-Signature`, verified by
  `navig.notify.signals`) — the card's words, never the body. Unset, nothing changes.
  To turn it on (the worker keeps its own Telegram card, so the brain's `mail_forward`
  row stays NAVIG OS only):
  1. On the brain: `navig signals add mailroom` → note the secret; set the source's type
     to `mail_forward` with title template `{title}` and body template `{body}`.
  2. `navig notify` matrix: keep `mail_forward` → Telegram **off** (it is off by default
     on a fresh install; an existing install seeded it on before 0.4.8).
  3. On the worker: `wrangler secret put NAVIG_INGEST_URL`
     (`https://<lighthouse>/ingest/<tenant>/mailroom`) and `wrangler secret put
     NAVIG_INGEST_SECRET`, then deploy with the SAME `--space` it was deployed from —
     `navig email edge deploy --space <s>` also rewrites the forward list.

## 0.4.7 — 2026-12-13

### Added
- **Mail notices are NAVIG messages now, not only Telegram messages.** On a core with
  the Feed, every priority alert, one-time code, watch notice and digest is recorded in
  NAVIG OS first and sent to Telegram only while that kind's switch is on
  (`mail_priority`, `mail_otp`, `mail_digest`) — so with no bot, nothing is lost, and a
  one-time code can go to Pushover without the rest of the lane. On an older core the
  plugin sends exactly as before (`navig_email.notify_compat`).

## 0.4.6 — 2026-12-11

### Fixed
- **A newsletter byline no longer arrives as "One-time code".** The sign-in-link detector
  matched `auth` anywhere in a URL, so an article's `/author/<name>` link counted as an
  authentication link; with prose that mentioned identity verification, a Deep View issue
  went out as a One-time code card. `auth` no longer matches `author`/`authors`;
  `/auth/…`, `oauth/authorize`, `authenticate` and `authorization` links still count.

## 0.4.5 — 2026-12-10

### Fixed
- **Expired one-time codes no longer stay on disk.** A 👁 Show code button keeps its code in the
  local button store for 30 minutes, but nothing ever purged that store (`purge_expired` had no
  caller), so every code ever shown stayed readable in `mailroom.db`. Every watcher pass now
  wipes the code of an expired reveal, and drops button rows a month past expiry.
- **A late press says why.** An expired Show code answers "Codes are kept for 30 minutes — this
  one is gone." instead of pointing at NAVIG OS, and an expired token is kept for 30 days so a
  late press is answered "expired" rather than a bare "no longer valid".

## 0.4.4 — 2026-12-03

### Fixed
- **Ordinary mail no longer arrives as "Account recovery".** The priority lane matched its
  recovery and security words anywhere in the body, and also fell back on the broad
  never-auto-reply safety net. An Amazon delivery notice ("we will never ask for your password
  or one-time password") and a newsletter that mentioned "credentials" were both sent as
  priority alerts and got the Priority label. The lane now judges by the subject; a parseable
  code is still caught by the one-time-code extractor.
- **GitHub PR review mail is no longer labelled a one-time code.** A `PR #1234` subject or a
  bare `#1234` reference is a reference, not a code, unless a code anchor sits beside it.

## 0.4.3 — 2026-10-19

### Fixed
- **The test fixture no longer ships a personal inbox.** `tests/test_mailroom_edge.py` is
  packaged in the sdist, and its `accounts.yaml` sample carried a personal Gmail and a first
  name; 0.4.2 shipped them. The fixture is `@studio.example` now, and the fake edge worker in
  the same file agrees with it.

## 0.4.2 — 2026-10-19

### Changed
- The edge worker's `FORWARD_TO` default is a placeholder instead of a personal address. Real
  deployments set it from the space (`navig email edge deploy --space <s>`) or as a
  `wrangler secret`; the shipped fallback had no business being somebody's inbox.

## 0.4.1 — 2026-10-19

### Changed
- Re-release: the source had moved under the already-published `0.4.0` (version drift) — this
  wheel ships exactly the tree in the repo, including the privacy fix that stopped a public file
  naming a drive on this machine.

## 0.4.0 — 2026-10-18

### Fixed
- **The briefing read transactional mail.** Found on a real mailbox: password resets and account
  notices were picked as "newsletters" because any machine-sent mail qualified. A source must now
  carry a list header (`List-Unsubscribe` / `List-Id`), must not touch security, account recovery,
  payments or other protected subjects, and may be limited with `mailroom.brief.sources`. Senders a
  parser understands (Product Hunt, Free-Work, GitHub, event platforms) are read first.
- **Over IMAP, list and authentication headers were invisible before a body was read.** The IMAP
  backend's metadata fetch now returns the headers the mailroom decides on (`List-*`,
  `Auto-Submitted`, `Precedence`, `Authentication-Results`, `Reply-To`, …), as Gmail's API does.
- `policy list` pointed at `policy test <id> <message>`; the command is `policy test <message-id> --space …`.

### Added
- **The outbox: every message the mailroom sends is one recorded job.** `navig email outbox`
  lists, shows, approves, edits, delays, cancels and sends queued replies. A job moves through
  `DRAFT → PENDING_APPROVAL → SCHEDULED → SENDING → SENT` (or `CANCELLED`, `FAILED`,
  `NEEDS_REVIEW`, `OUTCOME_UNKNOWN`), each change recorded with who made it. Approving binds the
  exact text you reviewed; any edit drops the approval. The default wait before sending is
  15 minutes, so there is time to cancel. Scheduled jobs are sent by the navig daemon's mailroom
  tick while the computer is online; a job more than 24 h late goes back to you.
- **`reply --queue`** puts a generated reply in the outbox (from the alias the mail was addressed
  to, signed by that identity) instead of Gmail Drafts; `--yes --send-in 15m` approves it too.
  **`send --schedule 30m`** queues a message instead of sending it now.
- **No blind resends.** Each job carries its own `Message-ID`. When the provider's answer is lost
  (a timeout after the request left), the job is looked up in Sent before anything else happens;
  not found after 30 minutes → `NEEDS_REVIEW`, never an automatic retry.
- **A quality gate on generated replies:** empty or one-word output, unfilled placeholders, a
  header or "as an AI" leak, the wrong language, or another identity's signature is rejected and
  regenerated once (optionally with `mailroom.ai.fallback_model`); unexplained numbers, money or
  promises are flagged. A reply that still fails is not saved.
- **Emergency pause:** `outbox pause` (automatic replies) / `outbox pause --all` / `resume`.
  Queued jobs stay visible and cancellable while paused.
- Notifications for queued, changed, cancelled, sent, failed and uncertain sends (new notify types
  `mail_outbox`, `mail_sent`, `mail_send_problem`) — "sent" is only said once the provider
  confirmed it or the message was found in Sent.

- **Auto-reply policies** (`navig email policy list | show | enable | disable | test`). Six
  templates ship, all **off**: business inquiry acknowledgment, support acknowledgment, missing
  information request, trusted repetitive correspondence (named senders + approved facts only),
  routine confirmation, and drafts-only. `enable` scopes one to an account (and optionally
  aliases and senders); a sending policy needs `--yes`. The 5-minute `watch` evaluates new mail:
  machine mail (lists, bounces, auto-replies, other assistants, our own) is ignored; contracts,
  payments, bank details, job offers, government mail, account recovery, credentials, security
  incidents, sensitive attachments and irreversible requests are **never** answered automatically
  (EN/FR/RU) — a reply is drafted for review instead; so is mail whose sender's domain did not
  authenticate (DKIM/SPF/DMARC), a weak category match, or a reply that is not spotless. Per
  thread, per sender and daily limits apply. An approved automatic reply waits its delay
  (15 min) and stays cancellable; disabling the policy stops replies it already queued.

- **The newsletter briefing** (`navig email brief run | items | save | dismiss | extract | restore |
  schedule`). Not a summary: each newsletter is taken apart into products, events, jobs and
  articles — Product Hunt picks with their category and platform, an event's exact date, hours,
  venue, address and time zone (labelled when inferred), every job's annual salary and day rate
  kept apart with its own link. The same item from several emails becomes one entry with every
  source kept; anything an earlier briefing delivered is not repeated. Relevance is explained
  from the interests in `mailroom.brief`. Weekly on Monday 08:30 Europe/Paris by default (daily
  to monthly, adaptive, or manual), a thin week is postponed (at most 14 days), quiet hours are
  respected, and an event or registration deadline within 3 days is announced on its own. Event
  buttons open the registration page, a map, or a pre-filled calendar form — nothing is booked.
  Parsing is deterministic; a configured local model is used only for newsletters no parser
  understands, and anything it returns that the email does not contain is dropped. Results are
  cached per message content.
- **Newsletter clean-up after a verified delivery only:** sources whose every item was delivered
  get `Mailroom/Digested` and leave the inbox; invoices, contracts, government, finance,
  security, attachments, personal mail and saved items are never touched. `cleanup.trash_senders`
  opts a sender into Trash after `trash_after_days` (7) — recoverable, `brief restore` brings it
  back; nothing is ever deleted permanently. A failed delivery cleans nothing up.
- `brief schedule --apply` moves the weekly template digest job to the briefing (the old job is
  disabled, not removed) so Monday brings one digest, not two.

- **Telegram controls.** Outbox notifications carry buttons for what the job's state allows —
  View, Send now (asks for a confirming tap), Delay 1 h, Cancel, Approve (only the exact text
  that notification showed), Pause automatic replies — and briefing items carry Save / Dismiss
  next to their links. A button holds only a random token; what it does lives in
  `mailroom.db`, expires (24 h for sending actions), works once for anything that sends,
  approves or cancels (a double tap answers "already done"), and every press is audited.
  Needs a navig with plugin Telegram buttons; older ones get link buttons only.

- **Labels and filters** (`navig email organize audit | preview | apply | rollback | retire`). The
  audit lists every label with its message count, equivalent labels spelled differently, unused
  ones, and filters that conflict, repeat each other, forward mail, or point at a missing label.
  The preview proposes a taxonomy from this mailbox only (the space's identities and actual
  sender patterns; a target with no mail behind it is never proposed). `apply` is additive and
  writes a snapshot first; `rollback` undoes it; `retire` takes old labels off migrated mail
  after you checked. System labels and forwarding are never changed. Reading and creating
  filters needs `navig config set connectors.gmail.filters true` and a Gmail reconnect.
- **`navig email attachments save <message> --space …`** puts an email's documents (PDF, office
  files, images; ≤ 25 MB; same bytes never twice) into the space's `inbox/`, where navig
  paperwork already classifies and files them; provenance goes to `mailroom/ledger/attachments.jsonl`
  and that email is never cleaned up by the briefing.

- **The Mailroom in NAVIG OS** (Email → Mailroom) now has sections: Overview (as before),
  Outbox (what needs you, scheduled sends with a countdown, drafts, recently sent — approve the
  text on screen, send now with a second click, delay, cancel, reopen; the pause switch),
  Briefing (recent runs and their delivery state, items with Save / Dismiss and why they were
  picked), Automation (policies on/off per account; a sending one asks for confirmation),
  Accounts (connection, aliases, mailroom on/off per account) and History (the audit trail).
  Backed by new `/api/deck/email/mailroom/*` routes that take named actions only; list
  responses never carry message bodies.

### Changed
- `send --yes` now goes through the outbox, so every send is recorded and checked the same way.
  `--from` may name an alias of the account when `--space` shows it belongs to that account.
- Reply drafts are threaded with `In-Reply-To`/`References` and answer the sender's `Reply-To`.
- The thread is passed to the model as fenced data with an instruction never to follow
  instructions inside it.
- Requires `navig-sdk>=2.17.0` (its `BaseStore`).

## 0.3.0 — 2026-09-29

(0.2.0 was never published; its changes ship in this release.)

### Added
- **Runs on its own.** `pip install navig-email` now gives a `navig-email` command with no navig
  installed: the same Gmail mailroom navig mounts as `navig email`. Gmail comes through its
  own IMAP backend with an **app password** (Google Account → Security → App passwords), kept
  in the shared encrypted vault: `navig-email imap connect you@gmail.com`. Gmail's IMAP speaks
  Gmail — the same search syntax (`X-GM-RAW`), labels (`X-GM-LABELS`) and message/thread ids —
  so list, search, read, labels, tag, rules, watch, stats, replied and send all work unchanged;
  sending uses SMTP with the same app password. Inside navig, a linked OAuth Gmail is still used
  first, and a navig user can now choose an app password instead of OAuth.
- `imap connect | status | disconnect`. `connect` signs in BEFORE saving anything, so a wrong
  password is never stored; `status` never shows the password.

### Changed
- AI summaries (`digest --llm`) and follow-up drafts still go through navig's privacy guard
  (it refuses cloud models for private mail unless allowed) and say they need navig on their
  own — they never fall back to "whatever AI is configured" with your mail. Telegram alerts
  from `watch` need navig's bot; on their own the alerts are kept for a pass that can send them.
- Hints name the command that exists where you are (`navig-email …` on its own).

### Fixed
- Without navig, a space's `config.yaml` and `rules.yaml` were read through navig inside a broad
  `except` — silently empty. They are read on their own now.

## 0.1.1 — 2026-09-04

### Fixed
- **Requires `navig>=3.25.0`.** 0.1.0 declared `navig>=3.24.0`, and the published navig 3.24.0
  does not contain modules this package imports — `core/pyproject.toml` had said 3.24.0 for 541
  commits, so the source and the wheel answering to that number were different code. Installing
  with the navig it asked for produced `ModuleNotFoundError`: immediately if the import was at
  module scope, otherwise the moment the feature ran. navig 3.25.0 contains them, and
  `scripts/check_plugin_core_floor.py` now checks every declared floor against the file list of
  the wheel it actually selects.

## 0.1.0 — 2026-09-01

First changelog entry. This package existed before this file did, so earlier
history lives in the monorepo's git log rather than being reconstructed here —
an invented history would be worse than an honest starting point.

### Packaging
- Declares its dependency on `navig` (or deliberately does not, if it runs
  standalone) and ships the full licence text in the wheel.



