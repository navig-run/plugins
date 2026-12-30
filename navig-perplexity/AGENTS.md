# Feed your AI Perplexity — the agent contract

This file is for **whatever agent is driving NAVIG**: Claude Code, DeepSeek/DSH, Cursor, Codex, a
custom loop. It says how to make that agent use Perplexity for documents, slogans/naming, word
choice and image generation — with or without project context — and how to wire it up.

## Why an agent should delegate

Perplexity runs on the operator's own subscription, so work it finishes costs the agent no tokens and
no context. That is the whole point: **give it the brief, keep the output**. A document, a slogan set,
a naming round or an image becomes one command and one structured result.

**Delegate:** documents and reports, articles and editorial, marketing copy, slogans/taglines, product
naming, word choice and tone rewrites, translations, comparisons, critique/second opinions, research
with sources, **image generation**.

**Do not delegate:** reading this repository, deciding an implementation, writing or verifying code,
running tests. The generated text is never proof a change is correct.

## The two rules that matter

1. **The prompt must be self-contained.** The app knows nothing about the agent's session. Restate
   audience, length, tone, format and what to cite. `--task` helps the router; `--file/@file/stdin`
   carries a long brief without shell quoting.
2. **Attach context instead of pasting a repository.** `--attach <file>` (or a prompt file) sends the
   one document the task needs. Never send credentials, `.env`, vault contents or private data.

## Recipes (copy-paste)

```bash
# a document, no context needed
navig perplexity write "A 900-word explainer on provenance for AI agent changes, audience: developers" \
  --task article --out ./docs/provenance.md --json

# long-form documents: thinking on, and open the finished draft in Typora to read it
navig perplexity write "<brief>" --task article --thinking --out draft.md --open
navig perplexity open draft.md                      # reopen any document later

# slogans / naming / word choice
navig perplexity ask "20 slogan options for NAVIG Recall, max 6 words, no puns, rank the top 5 with a reason" \
  --task naming --json
navig perplexity ask "Pick the 5 strongest of these names: …; explain each choice in one line" --task naming
navig perplexity ask "Rewrite this paragraph in a plainer, more confident voice" --task rewrite --attach ./draft.md

# with context attached
navig perplexity ask "Summarise the attached contract and list the risky clauses" --attach ./contract.pdf --json
navig perplexity ask @brief.md --task marketing --out launch.md     # prompt from a file

# continue the same conversation for revisions
navig perplexity ask "Make the intro shorter and sharper" --continue slogans

# ask about a page the operator is looking at (Comet's sidebar, page-aware)
navig perplexity comet "Summarise this page in three bullets" --page <tab-substring-or-url>

# an image, generated and copied here
navig perplexity image "a red panda asleep on a branch, cinematic light" --aspect 16:9 --out panda.png
navig perplexity image "NAVIG Recall hero, glowing ledger cards" --style dark-premium --out hero.png
navig perplexity image "kraken mascot, friendly cartoon" --style cartoon --aspect 3:4 --out kraken.png
```

Results are JSON (`--json`): `success`, `content`, `sources`, `images`, `media`, `output_path`,
`model_used`, `reasoning_used`, `thread_alias`, `lifecycle`, `backend`. Images: `images` are the app's
URLs, `media` the local files, `output_path` the copy you asked for.

## Wiring — per client

**Any agent with a shell** (DeepSeek/DSH, Codex, a custom loop): call the CLI. Nothing else is
needed; the plugin is installed in NAVIG's runtime venv.

```bash
navig perplexity ask "<brief>" --json        # documents, slogans, naming, word choice
navig perplexity image "<what to draw>" --out x.png
```

**Language models they already read** — give the agent these lines (instruction file, system prompt,
or `AGENTS.md`):

> For documents, slogans, naming, word choice, research with sources and image generation that are
> independent of the repository, delegate to Perplexity: `navig perplexity ask "<self-contained
> brief>" --json` and `navig perplexity image "<subject>" --out <file>`. Attach context with
> `--file`/`--attach` instead of pasting it. Continue a conversation with `--continue <alias>`.
> Never delegate code verification or private data. Clean up scratch conversations with
> `navig perplexity threads prune` (preview) then `--yes`.

**Claude Code** — two options, both shipped:
- skill: `~/.claude/skills/perplexity-delegate/SKILL.md` (advertised by description; loaded on demand).
- MCP: `claude mcp add navig-perplexity -- navig mcp serve --transport stdio --only perplexity`
  (then the `perplexity_ask` / `perplexity_write` / `perplexity_capabilities` / `perplexity_threads`
  tools are callable in-session).

**Cursor / VS Code** — `navig mcp install-config -c cursor` or `-c vscode` writes a merge-safe
`.cursor/mcp.json` / `.vscode/mcp.json` entry; the client launches `navig mcp serve --transport stdio`.

**HTTP MCP clients** (web agents, other desktop apps) — `navig mcp serve` on
`http://127.0.0.1:3001/mcp` (add `--token`), or `navig mcp serve --print-config` for the Perplexity
connector URL. Perplexity itself can then reach NAVIG's tools.

**Availability first** — `navig perplexity status --json` says whether the desktop app is attached
and which backend is live; `navig music --help` says whether the music surface is installed. Use
only what those report, and never claim a capability you have not checked.

**The other surfaces this plugin drives** — `--open` (and `navig perplexity open <file>`) reads a
document in **Typora**; `comet "<question>" --page <tab>` asks Comet's page-aware sidebar about the
page the operator is looking at; `brief topics.md --send` writes the daily brief and delivers it to Telegram and NAVIG OS; `capture` + `--attach`
hand over a screenshot for vision questions. When `navig music` is installed it owns playback
(now/play/pause/next/previous/seek/volume/repeat/shuffle/queue/search/library) with verified state.

**API instead of the desktop app** — set `PERPLEXITY_API_KEY` and every call above uses the official
API automatically (`--backend api|cdp` to force). The API does text + citations only: no image
generation, no modes, no connectors, no file attachments.

## What the agent must still do

- Verify facts that land in code or published assets; keep `sources`.
- Report what was delegated, and which model actually answered (`model_used`, not what was requested).
- Clean up only the **scratch** conversations it created: `navig perplexity threads prune` previews,
  `--yes` deletes; persistent project threads, editorial work and anything with artifacts stay.
- Never claim an image was generated when it was captured or downloaded: `image` generates, `capture`
  screenshots the window, `--media` copies images an answer shows.
- Finishing the Claude Code sessions that are waiting is a repo tool, not a delegation:
  `tools/sessions/finish_sessions.py --dry-run` then `--limit N` (the `navig-sessions-finisher` skill).
