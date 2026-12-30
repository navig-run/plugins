"""navig-ahk — AutoHotkey v2 automation surface for navig (Windows).

Moved out of core as its own extension plugin: 50 commands over one module, plus the AI
automation verbs. The AHK *adapter* (`navig.adapters.automation.ahk`, used by the agent's
hands and by the run-detached path) stays in core — this package is the CLI over it.

Core keeps `ahk` in its command map pointing at a thin alias
(`core/navig/commands/ahk.py`), so `navig ahk` behaves exactly as before whether or not this
package is installed, and registration stays Windows-only as it always was.
"""

from __future__ import annotations

__version__ = "0.1.4"

__all__ = ["__version__"]
