"""navig-debrief — turn a work session into a navigable visual report.

Three deliberate seams:

* :mod:`navig_debrief.facts` — reads DSH session transcripts (concatenated zstd
  frames of JSONL) into a plain :class:`dict`. Deterministic, no model calls.
* :mod:`navig_debrief.render` — one HTML template + the facts + an optional
  hand-authored ``story.json`` (the part an agent writes) → a single file.
* :mod:`navig_debrief.shots` — headless Edge/Chrome: measure the page, then
  screenshot it (and any single section) as a PNG. No image model involved.

The public entry points are :func:`navig_debrief.service.build_report` (used by
both the CLI and the agent tool) and the ``navig debrief`` Typer app.
"""

from __future__ import annotations

__version__ = "0.1.0"

__all__ = ["__version__"]
