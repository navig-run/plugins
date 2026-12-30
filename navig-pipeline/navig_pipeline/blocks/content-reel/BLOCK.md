---
id: content-reel
spec_version: 1
name: Content Reel
version: 0.1.0
category: media
license: MIT
description: Run the content production line on a topic through `navig apply` — script → post copy, with the written draft as a verified artifact and a receipt for the run.
author: navig
tags: [content, media, production, navig-pipeline, receipt]
allowed-tools: Bash
target: local

requires:
  plugins:
    - name: navig-pipeline
      install: pip install navig-pipeline

inputs:
  - key: topic
    type: string
    label: What to write about (drives `navig content run --topic`)
    required: true
  - key: kind
    type: enum
    label: Post style
    required: false
    default: social
    values: [social, caption, brief, article]
  - key: networks
    type: string
    label: Comma-separated fan-out targets (previewed only — nothing is published)
    required: false
    default: x,telegram

steps:
  - id: wiring
    kind: command
    safety: safe
    capabilities: [exec:navig]
    argv: [navig, content, status, --json]
    verify:
      expect:
        exit_code: 0

  - id: produce
    kind: command
    safety: moderate
    capabilities: [exec:navig]
    network: required
    timeout_seconds: 1800
    argv:
      [
        navig, content, run,
        --topic, "{{inputs.topic}}",
        --kind, "{{inputs.kind}}",
        --to, "{{inputs.networks}}",
        --json,
      ]
    # The run report lists each stage with its artifact path; grab the written script.
    # When the stage failed there is no quoted path, the key stays unset, and the
    # file_exists verification below fails — an empty capture can never pass.
    capture:
      artifact: '(?s)"name":\s*"script"[^{}]*"artifact":\s*"([^"]+)"'

verify:
  kind: file_exists
  level: self-check
  path: "{{outputs.artifact}}"

outputs:
  - key: artifact
    label: The drafted script file the run produced

receipt:
  redact: []
---
# Run the content production line on a topic

Drives `navig content run --topic …` (navig-pipeline) through `navig apply`, so an
integrated run gets the same plan, approval and **receipt** every block gets.

## Steps

1. **wiring** — `navig content status --json` fails the block up front when a stage's
   plugin (navig-text, navig-audio, navig-video, …) is not installed, instead of half-running.
2. **produce** — the assembly line from your topic: script → post copy (the report's
   `artifact` is captured). Costs one LLM call; **nothing is published** — the run stays in
   preview (`--dry-run`), and publishing is a separate, deliberate `--live` act.

## What it does NOT do

- It never publishes (`--live` is not passed) and it does not narrate, render video or
  fan out — those are `navig content run --narrate … --live`, `navig content reel` and
  `navig content publish`, run deliberately.
- The name is the brief's; the block wraps the production line `navig content run`.

## Verify

`file_exists` on the captured draft: a run whose script stage failed has no artifact, so
the receipt records a failed verification rather than a green tick over nothing.
