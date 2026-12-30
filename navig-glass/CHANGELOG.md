# Changelog — navig-glass

## 0.1.0 — 2026-10-20

Initial release: the NAVIG side of NAVIG Glass.

- Discovery via the `--navig-info` contract (`$NAVIG_GLASS_EXE` → `PATH` →
  per-user install dir), with honest "contract unreadable" reporting.
- `navig glass status | where | open` (`--json` on all three).
- Deck routes `GET /api/deck/glass/status` + `POST /api/deck/glass/open`,
  module-gated (`glass`, free) and riding standard deck auth.
- No socket, no token and no state inside the viewer — Glass itself is
  unchanged in standalone mode.
