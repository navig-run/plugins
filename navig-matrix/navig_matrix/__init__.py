"""navig-matrix — the Matrix messaging surface for navig.

Moved out of core as its own extension plugin: 39 commands over a single module, with
no subsystem of its own (the `navig.comms.matrix` client and `navig.comms.matrix_features`
helpers stay in core, where other surfaces use them too).

Core keeps the `matrix` / `mx` verb in its command map pointing at a thin alias
(`core/navig/commands/matrix.py`), so `navig matrix` behaves exactly as before whether or
not this package is installed — and says how to install it when it is not.
"""

from __future__ import annotations

__version__ = "0.1.2"

__all__ = ["__version__"]
