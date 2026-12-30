"""Review-debt ledger: actionable PR review feedback, tracked until verified.

GitHub review threads (Codex, Copilot, humans) outlive their PRs: a merged PR
keeps its unresolved P1 threads forever and nobody looks again. This package
pulls every PR's review surfaces into a persistent, source-linked ledger and
records a verification verdict per finding, so "unresolved on GitHub" and
"fixed in code" are tracked as the separate facts they are.

  * ``extract`` — pure: GitHub payload -> canonical finding records.
  * ``ledger``  — the restart-safe JSON store, statuses and verdict history.
  * ``sync``    — paginated, checkpointed, rate-limit-aware GraphQL import.
"""
