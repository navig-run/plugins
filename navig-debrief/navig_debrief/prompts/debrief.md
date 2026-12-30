---
name: debrief
description: Turn a finished work session into a visual presentation — a slide deck (and optionally the full report) — narrative, diagrams, verdict and next steps.
argument-hint: "[session id | last] [--shots] [--plan "proposal"]"
tags: [debrief, recap, session, presentation, slides, report, visualization]
---

# Build a session debrief

You are producing a **story**, not a log: what we did, how it works, what is
good and bad, what comes next. The facts are deterministic; you write the story.
The primary artifact is the **slide presentation** (`navig debrief`); the
scrolling report (`navig debrief build`) carries the technical detail.

If you are inside NAVIG chat, the `debrief_build` tool does steps 2 and 4 — prefer it
over shelling out. The CLI equivalents are shown so this prompt also works elsewhere.

## 1. Pick the session

- An id was given → use it. Nothing given → use `last`, and **say which id you picked**.
- `navig debrief list --limit 10` shows `id · title · cwd · created`.
- The session you are currently in is still being written; a debrief of it is a snapshot.

## 2. Get the facts

```bash
navig debrief build <id> --no-shots
```

Read the printed manifest (or `~/.navig/debrief/<id>/manifest.json`): `session.title`,
`stats` (turns, toolCalls, files, deliverables). **Every number you write must match
these.** Do not infer, round up, or reuse a number from another session.

## 3. Write `story.json`

Put it next to the report (`~/.navig/debrief/<id>/story.json`) or anywhere; pass the path.

```json
{
  "title": "Short, human title — what changed",
  "subtitle": "three or four words of scope",
  "narrative": [
    "What we set out to do, in plain language.",
    "How it works / the interesting decision, and why it was made that way.",
    "Where we left it: what is verified, what is still pending."
  ],
  "summary": ["outcome one", "outcome two", "outcome three"],
  "rating": {
    "score": 8,
    "status": "shipped",
    "headline": "One sentence you would say out loud",
    "good": ["what is verified and solid"],
    "bad": ["what is thin, late, or unverified"],
    "verdict": "One honest paragraph: confidence, and what still needs a human."
  },
  "next": [
    {"title": "First thing to do", "detail": "Concrete, with the file or command.", "priority": "now"},
    {"title": "Then this", "priority": "next"},
    {"title": "Later, if it matters", "priority": "later"}
  ],
  "sections": [
    {"id": "map", "kind": "mermaid", "title": "How it works", "caption": "One line on what the arrows mean.",
     "diagram": "flowchart TB\n  a[\"First step\"] --> b[\"Second step\"]"},
    {"id": "mind", "kind": "markmap", "title": "What it covers", "markdown": "# Scope\n## Part\n- point"},
    {"id": "ui", "kind": "mockups", "title": "The interface", "frames": [{"label": "screen.html", "html": "<div>…</div>"}]}
  ]
}
```

Rules that make it read well:

- **Narrative, not log.** Three short paragraphs in plain language: what it is, what it
  does for you, what still needs a person. Explain jargon in parentheses (a service is
  "a program that runs without a window"); no command lists, no "then I ran…" sequences.
- **The map is the product, not the process.** The `mermaid` must show the thing that
  was built at the top and its parts/modules branching below (report · fix script ·
  cleanup · risk labels → services/startup/tasks). Never draw the agent's workflow.
- **A real page beats a mockup.** When the product is a local HTML file, use
  `{"id": "ui", "kind": "embed", "title": "What it looks like", "src": "…/report.html", "height": 640}`.
  The renderer inlines the actual page in a sandboxed iframe, so it cannot drift; only
  use `mockups` when there is no real page to show.
- **Rating is judgement, not measurement.** Score what is verified: solid output and a
  clean hand-off is 8–9; unverified or half-finished is 5–6; blocked is lower. `good`
  should cite evidence, `bad` should be specific and fair (process misses are valid).
- **Next is actionable.** Each item names the file, command, or decision a person picks
  up next. Use `now` only for the thing that must happen first.
- **At most three sections.** One product `mermaid`, one `mockups` frame of the product
  when it has a UI, optionally one `callout`. The renderer already adds the hero,
  narrative, verdict and next — do not duplicate them.
- **The renderer keeps it short for you:** a story page has no timeline, no files table,
  no artifact cards, no process diagram. Do not add them back.

## 4. Build the real page

```bash
navig debrief build <id> --story <path> --shots --open
```

`--shots` adds ~30 s (headless browser) and gives you `shots/report.png` plus one PNG
per section. Skip it if the user only wants the page.

## 5. Verify before you claim it

- Open the report (or read `shots/report.png`): narrative visible, diagrams rendered,
  Files / Session todos folds closed, verdict present.
- A blank diagram is a failure — fix the mermaid/markmap text and rebuild.
- Then tell the user the report path and its section list. The OS tile
  (Knowledge → Debrief) lists the same report.

## 6. The presentation (primary)

With the story from step 3, build the deck of this session:

```bash
navig debrief --session <id> --story <path> --open          # the slide deck
navig debrief --session <id> --story <path> --export pdf    # …and a PDF of it
navig debrief --session <id> --profile board                # 4–6 slides for a board
navig debrief --session <id> --technical                    # + developer evidence
```

The skeleton deck is derived from the facts and your story (hero → problem →
impact → how it unfolds → status → next). For full control — before/after
captures, a board decision slide, a demo walkthrough — author
**`presentation.json`** (schema in the `debrief-plan` prompt and in
`presentation.py`) and pass `--presentation presentation.json`.

For **proposals** (work not yet done), use the `debrief-plan` prompt or:

```bash
navig debrief --plan "<what should be built>"               # authored via the LLM router
navig debrief --plan --presentation presentation.json       # …or your authored spec
```

A plan deck is stamped `mode: plan` — the renderer shows a persistent
"Proposed — not implemented" band, and the validator rejects any completed
status on it.

## Guardrails

- Never invent a number, a test result, or a delivered file. If it is not in the
  manifest, it does not go in the story.
- Do not claim the rating is objective. It is your judgement; say so if asked.
- If the summary and the facts disagree, the facts win — fix the story, rebuild.
- Metrics slides need sources; targets belong to plan decks only (`tone: target`),
  never to a completed one.
- A `before_after` slide with no real captures says so ("schematic — no capture
  available") — never present a mockup as the implemented interface.
