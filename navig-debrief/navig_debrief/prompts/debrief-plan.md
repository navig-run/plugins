---
name: debrief-plan
description: Author presentation.json for a proposed (not yet built) piece of work — the plan-mode deck behind `navig debrief --plan`.
argument-hint: "\"<what should be built>\""
tags: [debrief, plan, proposal, presentation, slides, planning]
---

# Author a proposal presentation

You are turning a **proposal** into a slide deck. Nothing in it exists yet — the
deck must read as a proposal on every slide, never as a record of results.

Output **one JSON object** and nothing else (no prose around it, no markdown
fence). The renderer validates it strictly; follow the shapes exactly.

## Shape

```json
{
  "mode": "plan",
  "profile": "standard",
  "title": "Short deck title",
  "subtitle": "proposed · not implemented",
  "slides": [
    {"id": "hero", "kind": "hero", "eyebrow": "Proposal",
     "headline": "One sentence: what will exist", "points": ["…"],
     "pill": "proposed",
     "meta": [{"label": "state", "value": "proposed — nothing here exists yet"}]},
    {"id": "problem", "kind": "problem", "title": "What needed to change",
     "statement": "Why this work matters", "points": ["…"]},
    {"id": "experience", "kind": "showcase", "title": "What you will see and do",
     "points": ["…"], "caption": "…"},
    {"id": "how", "kind": "diagram", "title": "How it will work",
     "engine": "flow", "steps": [{"title": "…", "detail": "…"}]},
    {"id": "risks", "kind": "status", "title": "Dependencies & risks",
     "pill": "proposed", "headline": "…", "watch": ["…"],
     "summary": "Honest constraints."},
    {"id": "next", "kind": "next", "title": "First steps",
     "items": [{"title": "…", "detail": "…", "priority": "now"}]}
  ]
}
```

Slide kinds and their payloads: `hero` (headline, points, pill, meta) ·
`problem` (statement, points) · `showcase` (points, media, caption) ·
`diagram` (engine=flow steps | mermaid diagram | markmap markdown) ·
`metrics` (items: value, label, **source**, tone must be `target`) ·
`timeline` (items: label, time, detail) · `status` (pill, headline, good,
watch, summary) · `decision` (question, options, recommendation) · `next`
(items: title, detail, priority now|next|later) · `conclusion` (statement,
support).

## Hard rules

1. `mode` is always `plan`; every pill is `proposed`. A completed status on a
   proposal is rejected.
2. Never write as if it was built, tested or shipped. `metrics` items are
   targets: `"tone": "target"` and `"source"` says what the number measures
   (e.g. "success criterion").
3. `before_after` needs real captures you do not have — use `schematic`
   placeholders that say so, or pick another kind.
4. 4–8 slides. One idea per slide. No walls of bullets.
5. Every claim comes from the proposal text below — invent nothing, no
   invented business metrics, no fake dates.

## The proposal

{{prompt}}
