# navig-debrief — examples

A debrief is a story, not a report. The renderer supplies the hero, verdict and
next-steps; you supply the narrative, the product map and the product shot.

## Example story

[`example-story.json`](example-story.json) is the shape used for a real session
(a Windows audit). Copy it next to your report and edit:

```bash
navig debrief build last --story docs/example-story.json --shots --open
```

Relative `src` paths in an `embed` section resolve against the story file's folder,
so `"src": "product.html"` means *next to this story*.

## What belongs on the page

| Section | Who writes it | Notes |
|---|---|---|
| Hero (title, TL;DR, rating, meta) | renderer + `rating` | one line a person would say out loud |
| What we did | `narrative` | 3 short paragraphs, jargon explained in parentheses |
| What you got | `sections` → `mermaid` | **product → modules**, never the agent's workflow |
| What it looks like | `sections` → `embed` | the real HTML page, sandboxed; `mockups` only if there is no real page |
| How it went | `rating` | score, status, what went well, what to watch, one verdict |
| What to do next | `next` | `now` / `next` / `later`, each with a concrete first action |

Not rendered on a story page: timelines, file tables, artifact walls, command
dumps, tool histograms. If you need them, they exist in `manifest.json` and the
CLI — the page is for reading.

## A real build

```bash
navig debrief list
navig debrief build 6d7697de --story docs/example-story.json --shots --open
```

Output lands in `~/.navig/debrief/<session-id>/` (override with `NAVIG_DEBRIEF_DIR`).

## Presentation contract (`presentation.json`)

Bare `navig debrief` writes `presentation.html` + `presentation.json` next to the
report. The spec is validated before it can render (`navig_debrief/presentation.py`):

| Rule | Enforced because |
|---|---|
| `mode` is `completed` or `plan`; plan decks wear `proposed` pills only | a proposal can never look like results |
| completed decks reject `tone: "target"` metrics | targets are not measurements |
| every metric needs a `source` | numbers stay traceable |
| `before_after` sides need a real `src` or an honest `schematic` | no mockup dressed as a shipped UI |
| one `hero`, unique slide ids | the deck opens correctly and deep-links survive |
| `evidence` slides require `technical: true` | developer detail is opt-in |

Profiles: `standard` (adaptive, normally 5–8 slides) and `board` (4–6: results,
risks, priorities — invents nothing to decide). Re-render an edited spec with
`navig debrief --presentation presentation.json` (add `--plan` for `mode: plan`).

