"""navig-glass — the NAVIG side of NAVIG Glass, the standalone file viewer.

One feature engine (``apps/glass``), two interfaces:

* **Standalone** — the viewer runs, opens and updates with NAVIG absent. It is
  stateless (no AppData, no registry), installs per-user, and uninstalls
  cleanly; nothing here can become a dependency of it.
* **Integrated** — this plugin discovers an installed Glass by contract
  (``--navig-info``), opens files through the same binary NAVIG already uses
  for everything else, and exposes one authenticated deck route so NAVIG
  surfaces can do the same. The app never holds a NAVIG secret, never opens a
  socket, and the integration is a toggleable free module.

The reuse model for the next product is documented in
``docs/guides/standalone-integration.md``.
"""

__version__ = "0.1.0"
