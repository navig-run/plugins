---
name: perplexity-research
description: Redirects to the broader `perplexity-delegate` skill — delegating research, writing, marketing, naming, comparisons and second opinions to the operator's Perplexity desktop app. Kept so existing links and instructions still resolve.
activation_keywords: [perplexity, research, delegate]
metadata:
  version: 4.0.0
  toolsAllowed:
    - bash_exec
---

# Moved — use `perplexity-delegate`

This capability grew from "research" into a general delegation engine: task routing, model and
reasoning policy, and persistent conversations. The full procedure lives in the
**`perplexity-delegate`** skill (same plugin, `navig_perplexity/skills/perplexity-delegate/`).

Quick reference:

```bash
navig perplexity ask "<work>" --json                 # routed: task → model → reasoning → thread
navig perplexity ask "…" --topic <topic>             # reuse this project's thread for the topic
navig perplexity ask "…" --continue <alias>          # continue a known conversation
navig perplexity write "<brief>" --out article.md    # article / marketing / report
navig perplexity ask "…" --attach ./brief.pdf        # a local file as context
navig perplexity threads list                        # the persistent registry
navig perplexity models --capabilities               # thinking / writing / reasoning / speed
navig perplexity backend                             # API or desktop app, and why
navig perplexity capture --out shot.png              # a PNG of the app window (no image generation here)
navig perplexity capabilities                        # what this build/account really exposes
navig perplexity threads prune --yes                 # delete this session's TEMPORARY conversations only
```
