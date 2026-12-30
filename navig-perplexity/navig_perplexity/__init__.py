"""navig-perplexity — the Perplexity desktop app as a research tool for agents.

The app is a Chrome shell: it can be launched with ``--remote-debugging-port`` and driven
over the DevTools Protocol like any browser. This package owns exactly one thing — the
translation between "a question" and "the answer that is on screen" — so an agent can hand
research to the subscription chat app (and pick the model that should answer) instead of
spending its own tokens.

Use it as ``navig perplexity`` inside navig, or ``navig-perplexity`` on its own.

Nothing here imports navig at module scope: the package installs and runs standalone.
"""

from __future__ import annotations

__version__ = "0.1.0"

__all__ = ["__version__"]
