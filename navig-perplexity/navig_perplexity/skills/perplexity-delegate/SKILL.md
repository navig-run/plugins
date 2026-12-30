---
name: perplexity-delegate
description: Delegate independent intellectual work — cited research, technical investigation, articles, marketing copy, social posts, naming, brainstorming, comparisons, translation, critique, long reports, image generation — to the operator's Perplexity desktop app over CDP, read the result in Typora, ask Comet's sidebar about the page in front of the operator, and run the daily brief. Use when the work is independent of the repository, needs current web sources, or needs a second model's view, and the session's own context or tokens should stay small. The conversation is reusable, so follow-ups continue the same thread.
activation_keywords: [perplexity, delegate, research, article, marketing, copy, naming, brainstorm, compare, critique, translate, second opinion, "write a post", image, typora, brief, comet]
metadata:
  version: 6.0.0
  toolsAllowed:
    - bash_exec
---

# Delegating to Perplexity (and the surfaces around it)

`navig perplexity` drives the operator's own Perplexity desktop app over CDP (or the official API
when `PERPLEXITY_API_KEY` is set). Work it finishes costs this session nothing. It owns one
capability — a work item and its result, in a conversation you can return to.

**Check availability first**, and use only what the build reports:

```bash
navig perplexity status --json     # attached? backend? which thread/model?
navig music --help                 # the music surface, only if that plugin is installed
```

## When to delegate — and when not to

**Delegate** work independent of the repository: cited research, investigations, comparisons,
market/competitor analysis, articles, marketing copy, social posts, naming and slogans,
brainstorming, translation, critique/second opinions, long reports, **image generation**, and
"what does this page say" questions via Comet's sidebar.

**Do not delegate** what only this session can know: reading this repository's source, deciding an
implementation, writing or verifying code, running tests, judging a diff. A generated answer is
never proof a code change is correct.

**Never send** credentials, `.env`, vault contents, private customer data or whole repositories.

## The command surface

```bash
# external thinking — self-contained brief, model + reasoning routed for you
navig perplexity ask "<brief>" --json
navig perplexity ask "<brief>" --task article --thinking --out draft.md --open
navig perplexity write "<brief>" --task marketing --out launch.md --json

# cited research (its own quota — budget runs)
navig perplexity research "<question>" --out report.md --open

# the daily brief: topics in, one dated document out
navig perplexity brief ~/.navig/brief/topics.md --send    # to Telegram + NAVIG OS; --open for this screen

# images (desktop only)
navig perplexity image "<subject>" --style dark-premium --aspect 16:9 --out hero.png

# read a document in Typora (generated or existing)
navig perplexity open report.md                 # --editor default|<path>

# ask about the page the operator is looking at (Comet's page-aware sidebar)
navig perplexity comet "extract the key numbers" --page <tab-substring-or-full-url>

# vision: screenshot the app window / hand over an image
navig perplexity capture && navig perplexity ask "read this" --attach shot.png

# context: attach a file instead of pasting a repository
navig perplexity ask "<brief>" --attach contract.pdf --task investigate
navig perplexity ask @brief.md --task marketing

# persistence: continue the same conversation
navig perplexity ask "make the intro sharper" --continue <alias>
navig perplexity threads list|show <alias>|set-lifecycle <alias> persistent
```

## Rules that matter

- **Self-contained prompt.** The app has no session context: state audience, length, tone, what to
  cite. `--task` routes the model; `--thinking` gives long-form work its argued, detailed pass
  (articles and reports route with thinking on by default).
- **Attach, don't dump.** `--attach`/`--file` carry the one document needed.
- **Read before overwrite.** `--out` refuses to clobber without `--force`.
- **Classify and clean up.** `--lifecycle temporary|persistent`; afterwards `threads prune` previews
  and `--yes` deletes only disposable conversations — keep project threads, editorial work and
  artifacts.
- **Verify what matters.** Keep the `sources`; distinguish generated content from verified fact.
- **Typora** is the reading surface: `--open` on `write`/`ask`/`research`/`brief`, or `open <file>`.
  It has no CDP (its Chromium disables remote debugging) — detached launch, command returns.
- **Comet sidebar** (`comet`) answers with the **active tab's** context: `--page` activates the tab
  (or opens a full URL).
- **Music** (`navig music`) drives the YouTube Music desktop app with verified playback: `now`,
  `play`, `pause`, `toggle`, `next`, `previous`, `seek`, `volume`, `mute`, `repeat`, `shuffle`,
  `queue`, `search`, `library`. Use only when `navig music --help` works.

## Other agents

- Any agent with a shell calls the CLI.
- MCP tools: `perplexity_ask`, `perplexity_write`, `perplexity_models`, `perplexity_capabilities`,
  `perplexity_threads`, `perplexity_status`; mount with
  `claude mcp add navig-perplexity -- navig mcp serve --transport stdio --only perplexity`, or
  `navig mcp install-config -c cursor|vscode`, or `navig mcp serve` for HTTP clients.
- Full per-client contract: `plugins/navig-perplexity/AGENTS.md`.
- Finishing the Claude Code sessions that are waiting: the **`navig-sessions-finisher`** skill.
