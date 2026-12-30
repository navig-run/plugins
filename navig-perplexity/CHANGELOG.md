# Changelog — navig-perplexity

## 0.11.3

- **The brief is written in your language.** It follows `user.language`, headings included, whatever
  language the topics are noted in; `brief --language French` picks another for one run. A brief with
  English topics used to come back in English.
- The `.md` file comes to Telegram only when the text is too long for one message.

## 0.11.2

- **The brief no longer depends on one app.** When Perplexity cannot answer a topic, Google (through
  `navig-google`) and then a web search summarised by your AI do, and each section names who
  answered. `--providers` picks the chain. When nobody could answer, the command exits 1, opens
  nothing and keeps the last good brief of the day; it used to report success.
- **A question starts Perplexity when it is closed**, including the Microsoft Store build, which is
  now found without having been open first. `NAVIG_PERPLEXITY_AUTOSTART=0` turns this off.
- **`brief --send`** (the same flag as `--telegram`) delivers the whole brief, formatted, with its
  `.md` attached, to Telegram and to the NAVIG OS Feed.
- **Fixed: `attach` moves to a free port** when another browser holds the default one, instead of
  refusing.
- **`brief --telegram` follows your notification settings.** The brief is recorded in the NAVIG OS
  Feed and posted only while "Daily briefing" is on and not paused for Telegram. When it is off, the
  command says so and still saves the file.

## 0.11.1

- **Fixed: `brief --telegram` finds a bot token kept in the vault.** The reader looked only at
  `TELEGRAM_BOT_TOKEN` and `config.yaml`, so an install whose token lives in the NAVIG vault or
  `.env` was told to configure one. It now asks NAVIG core's resolver after the environment and
  falls back to the config file when core is unavailable.

## 0.11.0

- **Image variants and reference edits.** `image --variants N` (1–6) generates distinct variations
  (numbered outputs `hero-v1.png`, `hero-v2.png`), and `image --reference <file>` attaches an image
  and asks for a change while keeping its subject/composition — the edit loop, on the app's own
  image generation.
- **The brief goes to Telegram.** `brief --telegram` posts a formatted summary message *and* the
  complete `.md` as a document (Telegram renders the message, and the file opens anywhere) via the
  configured bot token; the owner chat is the default target (`--telegram-chat` to override). A
  failed delivery is reported in the JSON without losing the saved brief.


## 0.10.0

- **`navig perplexity brief` — the daily brief.** Point it at a Markdown list of topics (or repeat
  `--topic`); it delegates each one, assembles the answers with their sources into one dated
  document, and optionally opens it in Typora. Search by default, Deep Research per topic with
  `--research` or a `research:` prefix. A failed topic is reported inside the brief instead of
  aborting the whole run, so a scheduler can rely on it.

## 0.10.1

- **The agent-facing docs now describe every surface the plugin has:** the `perplexity-delegate` skill
  and `AGENTS.md` cover `--open`/Typora, the Comet page-aware sidebar, the daily brief, capture +
  `--attach` vision questions, the availability checks (`status --json`, `navig music --help`) and the
  session finisher. The same text is installed globally (`~/.claude/skills/perplexity-delegate`), so
  every agent knows these features exist before it starts delegating.


## 0.9.0

- **Read the long text in Typora.** `navig perplexity write … --out article.md --open` (and the same
  on `ask` and `research`) hands the finished document to **Typora** — the right surface for reading
  and annotating an article or report. With `--out` absent, the document is saved to the
  conversation's `docs/` folder and linked as an artifact before opening.
- **`navig perplexity open <file>`** opens any existing document the same way; `--editor
  typora|default|<path>` chooses the target (`NAVIG_PERPLEXITY_EDITOR` / `NAVIG_PERPLEXITY_TYPORA`
  also work). Typora has no CDP endpoint — remote debugging is disabled in its Chromium — so this is
  a detached launch: the document opens and the command returns.
- Editor failures are reported as a warning on the result, never as a lost document: the file is
  already written and the report says what went wrong.


## 0.8.1

- **Root cause of the "desktop app will not attach" episode: two environment facts, not a build
  limit.** (1) The agent shell exports `ELECTRON_RUN_AS_NODE=1`; launching the Electron app with it
  makes it run as a Node process — no window, no debug port, and the OS error reads like "Access is
  denied". The spawn now strips that variable (`spawn_env()`), verified by attaching with it
  deliberately set. (2) A CDP browser (Comet) may already own port 9224, so the app cannot bind:
  `launch()` now takes the next free port. The earlier "Store/MSIX cannot be spawned" claim was
  **wrong** and its short-circuit is removed — the packaged build launches fine with a clean env.
- **First-run onboarding is dismissed.** A freshly installed app opens a two-step welcome dialog
  (*Continue* / *Skip* / *Close*) that dims the page and eats clicks; the driver now closes it before
  touching the composer, so `models` and `ask` work on a fresh install.
- Verified live after the fix: `● attached · port 9224`, the real model list (Best, GPT-6.1 Sol,
  Gemini 3.8 Flash, Claude Sonnet 5.5, Kimi K3 Thinking, GLM 5.3 Thinking, Grok 4.7, Nemotron 3.5
  Super VL Thinking; four gated), an article with `--thinking` (Kimi K3 Thinking, reasoning on,
  46.7 s) and a quick delegation in 10.6 s.


## 0.8.0

- **Comet's sidebar assistant is now a transport: `navig perplexity comet "<question>"`.** Comet
  (Perplexity's Chromium browser) ships a Copilot-style Perplexity sidebar on every page. It is a
  normal page target (`/sidecar?copilot=true`) with the same composer as the app (`#ask-input`,
  `[data-renderer="lm"]` prose), so it can be driven over CDP. `--page <substring>` activates the tab
  the question is about (or opens a full URL in a new tab), so "summarise this page" is answered with
  that page's context. Verified live: 5.1 s on the active tab, 8.6 s about
  https://en.wikipedia.org/wiki/Provenance with a correct summary.
- This is also the practical answer to the Store-build limit: the MSIX desktop build cannot expose a
  debug port (Windows denies spawning it even elevated), while Comet accepts CDP and runs the same
  Perplexity app, sidebar included.


## 0.7.2

- **The Store build's limit is recorded accurately.** Live testing showed the Microsoft Store
  (MSIX) build cannot expose a debug port at all: Windows denies spawning its executable even from
  an elevated 64-bit shell (*"Access is denied"*), and Start-menu activation drops
  `--remote-debugging-port`. The refusal now names the real fix — install the direct-download
  desktop build from https://www.perplexity.ai/desktop, which NAVIG launches itself — and the
  bundled launcher script detects a direct build and says so when only the Store one exists.
- Comet (Perplexity's Chromium browser) does answer CDP, but it is a normal Chrome user agent;
  driving the web app through it would be a separate transport, not the desktop app.


## 0.7.1

- **A restart no longer loses the app.** `find_exe()` remembers the executable seen on the running
  process (in `~/.navig/data/perplexity/app-exe.json`), so `attach` after a quit does not depend on
  the WindowsApps glob, which cannot enumerate an MSIX install while it is closed.
- **Store (MSIX) builds are explained, not mislabelled.** Windows refuses to spawn the packaged
  executable and drops `--remote-debugging-port` on Start-menu activation, so `attach` now says
  exactly that and lists the two ways through it, instead of "app not found".
- **The operator's launcher is reused.** `NAVIG_PERPLEXITY_LAUNCHER` points at a shortcut or script
  that starts the app with the debug port; without it, the Desktop and Start Menu are searched for a
  Perplexity entry (scripts receive the port as their first argument). The first launcher that opens
  the port wins, and `status` reports the launcher and whether this is a Store build.


## 0.7.0

- **Thinking is used, not just hoped for.** The model menu carries a per-model *Thinking* switch
  (Claude Sonnet 5.5 Thinking / Kimi K3 Thinking / …). The driver now reads it and flips it to match
  the routed need: `article` and `report` route with reasoning **on** by default (a long-form drafted
  answer, not one fast pass), while `social`/`chat` stay off. `ask` and `write` gained
  `--thinking / --no-thinking` to force either way for any task.
- The switch is verified after the click — if the build has no switch, the run continues with a note
  instead of failing; if the state does not change, the warning says so. The result reports
  `reasoning_used` (`on`/`off`) and `reasoning_via`.
- Requires the model menu to be reachable, so the desktop app must be attachable over CDP
  (`navig perplexity status`).


## 0.6.0

- **The Computer surfaces are now commands.** `navig perplexity artifacts` lists the Artifact
  library (`/computer/artifacts`: reports, apps, images, presentations — App-created or uploaded) and
  `--pull <dir>` copies artifact images out; `navig perplexity skills` lists/searches the Skills
  catalogue (`/computer/skills`) and `--install <name> --yes` installs one; `navig perplexity
  automations` lists the scheduled Automations (`/computer/automations`, incl. the suggested
  templates) and `--create "<what it should do>" --yes` asks the app to create one.
- **Deep Research command:** `navig perplexity research "<question>" --out report.md` selects the
  Deep research mode (verified live: a 40-source answer in ~24 s on a short question), writes the
  report, and refuses the API backend because the API cannot select modes.
- **The Pro credit limit is reported, not hidden.** Creating an automation runs as a Computer task
  and was refused live on this Pro account with *"You need more credits to continue. Add credits to
  your account to resume this task."* — the command surfaces exactly that (and the sidebar row
  "Create an Automation — Insufficient credits") instead of claiming success.
- **Mode is read from the composer's chip**, not the tools menu (which is closed most of the time):
  Search / Computer / Deep research / Learn step by step. `navig perplexity ask` also forces the
  composer back to Search when a previous Computer task left it in Computer mode, where the model
  picker does not exist.
- Fixed `--attach` on a conversation page: the app's Ctrl+U upload is tried first, the tools menu is
  the fallback, and a missing chooser is an actionable `DriverError`.


## 0.5.0

- **`navig perplexity image` — generate an image in one command.** It composes the self-contained
  image-generation prompt (`--aspect` 16:9/1:1/3:4/4:3/9:16, `--style` from a short built-in menu or
  a free description, optional `--text` for exact lettering), sends it, waits for the image answer,
  downloads the file and copies it to `--out` (never overwriting without `--force`), linking it to the
  conversation. `--file` takes a full prompt from a prompt library.
- **An agent contract.** New `AGENTS.md` in the plugin: when to delegate documents, slogans, naming,
  word choice, research and images; the self-contained-prompt and attach-context rules; copy-paste
  recipes; and the per-client wiring — CLI for any agent with a shell, an instruction snippet for
  models that read files, MCP for Claude Code / Cursor / VS Code / HTTP clients (`navig mcp serve`,
  `navig mcp install-config`), and the API fallback.
- A generated image now counts as the result even when the turn had no prose (`success: true`,
  `status: completed`, `media` populated), so `image` and `ask --media` return success rather than
  "empty answer".
- Docs: the prompt library paths are written as `<prompts>/…` so the public-tree guard stays green.


## 0.4.1

- **Image generation is real in this build — prompt-triggered.** No "generate image" menu entry and
  no image model in the picker, so the capability registry had reported it unsupported; a real
  image-generation prompt (the library at `<prompts>/08-creative/images\`) makes the app answer
  with a generated PNG from `user-gen-media-assets.s3.amazonaws.com`. Verified live end to end: the
  `promo-launch-graphic` prompt produced a 1672×941 hero with the requested headline, and `--media`
  copied it to disk (1.6 MB) as a conversation artifact.
- **Image-only answers are answers.** The completion detector counted prose only, so a generation
  turn timed out at 180 s even though the image was already on screen. It now counts a new content
  image on the page as the answer arriving, settles on image count + text, returns `images` in the
  result, and treats an image-only turn as `success: true` with empty `content`. The CLI prints the
  generated image URL(s) and the saved file paths instead of nothing.
- **Capability report corrected, with the evidence:** `image_generation` is `verified` when a live
  generation was observed and `unverified` otherwise (never `unsupported` merely because no control
  is visible — a prompt-triggered capability leaves no control behind). `capabilities` still says
  plainly that the probe cannot see it without generating. Video generation remains unsupported.
- `--media` now also reads large images from the whole conversation area (the generated answer does
  not use the prose block), not just the prose blocks.


## 0.4.0

- **Two transports.** `--backend auto|api|cdp` (default `auto`): the official Perplexity API when
  `PERPLEXITY_API_KEY` (or `plugins.perplexity.api_key`) is configured, the desktop app otherwise.
  The API path reuses NAVIG's existing provider client, returns the same result contract
  (`backend` says which transport answered), keeps citations and usage, and replays a bounded
  stored transcript for continuation because the API is stateless. Desktop-only features (modes,
  connectors, file attachments, app-side cleanup) are refused **by name** on the API path — never
  silently ignored. `navig perplexity backend` reports the choice and what each transport can do;
  `models --backend api` lists the documented Sonar family (labelled `documented`, not discovered,
  and overridable in settings).
- **`capture`.** A PNG of the connected window (or `--full-page`) written to disk and recorded as an
  artifact of the conversation it was taken in — the CDP way to "copy the app here". This is what
  exists instead of image generation: the build has no image model, but the window and its content
  can be captured and kept.
- **`--media`.** Downloads the images an answer embeds into
  `~/.navig/data/perplexity/media/<alias>/`, excluding citation favicons and avatars, and links them
  as artifacts (so cleanup protects the conversation that produced them).
- Registry schema 4: `backend` records which transport owns a conversation, so cleanup never looks
  for an API conversation in the app's history and never marks a deleted record pending for a copy
  that never existed.
- MCP: `backend` and `media` on `perplexity_ask`/`perplexity_write`; `perplexity_status` reports
  whether an API key is configured.


## 0.3.0

- **Conversation lifecycle.** A conversation now carries a purpose: `temporary` (test probes,
  throwaway rewrites), `persistent` (project/editorial work), `archived` (kept for history) or
  `deletion_pending` (a delete that could not be confirmed — kept with the reason for a retry).
  `--lifecycle` sets it explicitly; the default comes from the work (a short rewrite/structured
  probe with no topic, output or continuation is temporary, everything else is persistent) and
  `threads set-lifecycle <alias>` reclassifies it later.
- **Cleanup is lifecycle-aware, not session-wide.** `threads prune` now only ever candidates
  `temporary` conversations — persistent/archived work, conversations that produced artifacts and
  conversations another agent holds a lease on are skipped and *listed as kept*. Widening it takes
  `--include-persistent --force` (or `--include-artifacts`). The engine enforces the same policy,
  so a direct `forget()`/MCP call cannot bypass it, and a failed app-side delete leaves the row in
  `deletion_pending` instead of a silent registry-only removal.
- **Artifacts.** `--out` files are linked to their conversation (`artifacts` in the result and
  `threads show`), carry size/kind/timestamp, and make that conversation ineligible for cleanup —
  provenance survives the session.
- **File attachments.** `--attach <path>` (repeatable) uploads local files — PDF, docx, xlsx,
  images, code — as request context through the composer's real file input, and verifies the
  attachment chip before submitting. Verified live: a text file was read and answered from.
- **Connectors.** `--connector <name>` (repeatable) toggles an **already-authorized** app
  connector for one request and restores the previous state afterwards; `connectors` lists them.
  Connectors live in the home composer only, so a connector request starts a new conversation
  (continuing one is refused with that explanation, not silently ignored).
- **Capability registry.** `capabilities [--refresh]` probes the live app and reports each
  capability — modes (search, deep research, learn, model council, computer), file upload,
  connectors, image/video generation — with the evidence it came from and a status of
  `verified` / `gated` / `unsupported` / `unverified`. Cached for a day. This build: Search,
  Computer, Deep research and Learn are selectable; Model council is gated; upload and the
  Web/Academic connectors are verified; **image and video generation do not exist** (no menu entry,
  no such model) — reported as unsupported rather than assumed.
- **Modes.** Deep research and Learn step by step are now selected through the composer's own
  tools menu (a real radio with aria state) instead of only the in-conversation chevron, and the
  mode is re-read afterwards; Model council is reported as gated instead of attempted.
- MCP: new `perplexity_capabilities`; `perplexity_ask`/`perplexity_write` accept `attach`,
  `connectors` and `lifecycle`; `perplexity_threads` gains `set_lifecycle`, lifecycle/session
  filters and the same force/include flags as the CLI.
- The skill and the global instructions now describe the lifecycle policy instead of a blanket
  "prune when done": clean up verified disposable test conversations, keep reusable project
  threads, preview before deleting, never delete an operator-created conversation.


## 0.2.1

- **Cleanup: conversations can be deleted, not just archived.** A delegation that is no longer
  needed was previously impossible to remove from the app through NAVIG. Every conversation now
  records the **title** the app's history shows and the **agent session** that created it, and
  three commands act on that: `threads delete <alias> --yes`, `threads prune` (default scope: this
  session; `--project`, `--older-than 7d`, `--title` narrow it) and `threads sessions` (what each
  session left behind). Nothing is deleted without `--yes`; a preview table comes first.
- **Safe by construction.** Only NAVIG-recorded conversations are touched — the app's delete is
  reached through the row's own `Session options` menu and confirmed in its dialog, the dialog text
  is checked against the row, and the deletion is verified by row count (two conversations may
  share a first prompt). The registry row is dropped only after the app confirms the conversation
  is gone, so a half-finished cleanup can be retried. `--title` can delete a conversation the app
  has but the registry does not; `--registry-only` forgets a row whose app copy is already gone.
- **A stored id that aged out no longer breaks a conversation.** `?error=invalidThread` while the
  app still lists the conversation is recovered by reopening it from the sidebar title (and the
  registry is re-pointed at the new id). `threads resume` uses the same fallback.
- **Registry schema 2** (`title`, `session`), upgraded in place on first open — no export/import.
- MCP: `perplexity_threads` gains `delete` and `prune` (both require `confirm=true`; `prune`
  previews unless confirmed) and `sessions`.
- The delegation skill and the global instructions now say: clean up the scratch conversations you
  created when the work is done.

## 0.2.0

- **Delegation engine.** `ask` is no longer only research: it routes every request — task →
  model → reasoning → conversation — and returns structured content. Task categories: research,
  investigate, article, marketing, social, naming, brainstorm, analysis, compare, translate,
  critique, second-opinion, report, rewrite, structured, general (`--task auto` detects from the
  prompt; aliases like `copy`, `blog`, `slogan`, `strategy` work). The result carries `task_type`,
  `model_requested`, `model_used`, `reasoning_*`, `thread_*`, `content` and `sources`, with the
  0.1 keys (`ok`, `answer`, `model`, `thread`, `chars`) kept.
- **Intelligent model + reasoning routing.** Capabilities are inferred from the live menu
  (thinking, gated tier, writing/reasoning/research/speed) with an operator override map, and the
  policy scores them per task. `--model auto` is the default; an explicit model that is gated,
  missing, or incompatible with `--reasoning on` is an **error**, never a silent substitution.
  This build has no separate reasoning switch — reasoning is a property of the model, so
  `--reasoning on|off` selects one and the result reports `reasoning_via: "model"`.
- **Persistent conversations.** A SQLite registry (`~/.navig/data/perplexity/threads.db`) records
  each conversation's app thread id, project, topic, task, model, reasoning, turns, status and
  last result reference. `--topic` reuses, `--continue` continues, `--new` starts clean;
  `threads list|show|resume|archive` manage it. It survives an agent restart, is project-scoped,
  requires `--cross-project` to cross projects, and returns candidates instead of guessing when
  two conversations could match. The app's own sidebar listing moved to `threads sidebar`.
- **Concurrency safety.** A cross-process composer lease plus a per-conversation lease: a second
  agent waits (`--wait`) and then fails loudly instead of typing over the first. A failed
  delegation leaves the registry intact.
- **Pre-submit verification.** Before a character is typed, the engine confirms the thread, the
  mode and the model in the UI and refuses to continue if the state disagrees; after the turn it
  records what the app actually reported and notes any mismatch.
- **Modes.** Search ⇄ Computer are switched and verified; Deep Research is applied through the
  mode menu inside a conversation and verified. Computer mode's missing model picker is handled
  explicitly, not ignored.
- **MCP.** `perplexity_write` and `perplexity_threads` join `perplexity_ask`, `perplexity_models`,
  `perplexity_model`, `perplexity_status`; every handler uses the same engine and result shape.
- **Skill.** `perplexity-research` grew into `perplexity-delegate` (procedure, routing, recovery,
  privacy boundaries); the old name remains as a pointer so existing instructions keep resolving.
- **Files.** `--out` saves the result and refuses to overwrite without `--force`; `--full` writes
  brief + content + sources as one document.

## 0.1.0

- **Fixed: a relative `@file` / `--file` prompt path resolves where the operator stood.** navig
  chdir's into the active space before a command body runs, so `.navig/prompts/brief.md` was looked
  for inside the space and the command died with a `FileNotFoundError` traceback for a file right
  under the operator's feet. Typed paths now go through
  `navig.platform.paths.resolve_user_path`, and a missing file is a clean exit 2 that prints the
  resolved path.
- **Fixed: the driver picks a window that can actually take a question.** After a conversation was
  deleted the app left `/search/` showing "Internal Error" while the main window still had a working
  composer; the picker chose by URL shape and reported "the app's composer never appeared" for an app
  that was fine. Candidates are now probed for the composer, ranked and tried in turn.
- **New: `navig perplexity` — drive the Perplexity desktop app over CDP.**
  `ask` types a question into the running app, waits for the answer to actually finish, and
  returns the text plus its citation URLs; `model`/`models` read and switch the composer's
  model (refusing gated tiers instead of substituting one); `new`/`threads`/`open` work the
  sidebar conversations; `attach` opens the app with a debug port when it is not running, and
  `status`/`selftest` say exactly what is wired and what is not.
- Every verb takes `--json` and exits non-zero with a reason and a hint, so an agent can call
  it from a shell and trust the result.

