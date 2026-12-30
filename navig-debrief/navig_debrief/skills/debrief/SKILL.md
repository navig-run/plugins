---
name: session-debrief
description: Turn a work session into a visual presentation — a slide deck of the result, the transformation, the impact and what comes next (and the full HTML report behind it). Use when the user asks to debrief, recap, present, visualize or "show what was done" in a session, wants slides/a deck of the work, or wants to present a proposal before it is built.
activation_keywords: [debrief, recap, "session recap", presentation, "slide deck", "slides", visualize, "mind map", diagram, screenshots, "what was done", "session report"]
metadata:
  version: 1.2.0
  toolsAllowed:
    - debrief_build
---

# Session debrief

> The full step-by-step recipes live in two prompts: **`debrief`** (facts → story.json →
> report + presentation → verify) and **`debrief-plan`** (proposal → presentation.json).
> This skill is the routing layer and the quick reference.

A debrief is **facts + story + two renderers**:

* **facts** come from the session transcript (`~/.dsh/sessions/**/session.v4.jsonl.zstd`) —
  deterministic counts, no model guesses.
* **story** is the small JSON you write: what the session meant, a diagram, a mind map,
  mockups. This is the only part that costs tokens.
* **renderers**: the **slide presentation** (`presentation.html` — the primary artifact)
  and the scrolling **report** (`index.html` — the technical detail). One build path,
  one manifest.

Never generate pictures with an image model for this. Text in diagrams must be exact,
and a local browser renders the page for free.

## Commands

```bash
navig debrief --open                      # presentation of the newest session
navig debrief --session <id> --open       # …of a specific one
navig debrief --profile board --export pdf
navig debrief --technical                 # + developer evidence appendix
navig debrief --plan "<what should be built>"   # a proposal deck (never claims done)
navig debrief build last --open           # the scrolling technical report
navig debrief list                        # what is available
navig debrief shot <id> --section files   # re-shoot one report section
```

Inside a chat, call `debrief_build` with `{session, story, shots, presentation,
profile, technical}`; `presentation: true` builds the deck too and returns the merged
manifest (report path + `presentation` path + slide ids).

## presentation.json (authored decks)

For full control — before/after captures, board framing, a demo story — write
`presentation.json` and pass `--presentation`. The validated shape (12 slide kinds:
`hero` `problem` `before_after` `showcase` `diagram` `metrics` `timeline` `status`
`decision` `next` `conclusion` `evidence`) is documented in the **`debrief-plan` prompt**
and in `navig_debrief/presentation.py`. Hard rules the validator enforces:

* `mode: "plan"` decks may only wear the `proposed` pill — a proposal can never claim
  completion; completed decks may not show `tone: "target"` metrics.
* every `metrics` item needs a `source`; numbers otherwise come from the transcript.
* `before_after` sides need a real capture (`src`) or an honest `schematic` — never a
  mockup dressed as an implemented interface.

## story.json

A debrief is a *story*: narrative first, evidence folded, verdict last. Write
the explanation, not a log.

```json
{
  "title": "…",
  "narrative": ["What we set out to do.", "How it works / the interesting part.", "Where we left it."],
  "summary": ["one line per outcome"],
  "rating": {
    "score": 8,
    "status": "shipped",
    "headline": "One line you would say out loud",
    "good": ["…"], "bad": ["…"], "verdict": "One honest paragraph."
  },
  "next": [{"title": "…", "detail": "…", "priority": "now"}],
  "sections": [
    {"id": "map", "kind": "mermaid", "title": "How it fits", "diagram": "flowchart TB\n a --> b", "after": "narrative"},
    {"id": "mind", "kind": "markmap", "title": "Scope", "markdown": "# Root\n## Branch"},
    {"id": "ui", "kind": "mockups", "title": "The UI", "frames": [{"label": "screen.html", "html": "<div>…</div>"}]}
  ]
}
```

`rating.status`: `shipped` · `partial` · `blocked` · `experimental`. `next[].priority`:
`now` · `next` · `later`. Kinds: `mermaid`, `markmap`, `mockups`, `gallery`, `callout`,
`notes`, `embed`. `embed` inlines a real local HTML page (`src` + `height`) — use it
instead of a mockup when the product has one. `after` places a section behind an anchor
(`overview`, `narrative`, `timeline`, `deliverables`, `files`, `open`, `verdict`); without
one it lands right after the narrative. The page already renders turns, delivered files, folded files/todos, next
steps and the verdict — do not duplicate them in sections, and never paste a command
list or a tool histogram: those are deliberately not rendered.

Mermaid here uses `theme: base` + `look: classic`, so `themeVariables` and `classDef`
both work — do not add `%%{init}%%` headers that fight it. Mind-map markdown is raw
inside a `<script type="text/template">`; avoid a literal `</script>`.

## Honest limits

* `rating` and `next` are judgement, not measurement — say what you actually verified.
* Story prose must match the facts (`manifest.stats`); if you did not verify a number,
  do not put it in the summary.
* PNG capture needs Edge or Chrome; without one the HTML still builds.
* PDF export uses the same browser; PPTX has no pathway in this build — say so instead
  of pretending.
* A proposal deck (`--plan`) describes intent only. It must never be shown as results.
