"""NAVIG LEAKS — encrypted breach intelligence and exposure analysis.

Offline-first by construction: nothing in the ingest, search or check path opens a
socket. The corpus lives in a SQLCipher 4 container; identities and passwords are
compared through keyed HMAC fingerprints, so a search never needs a plaintext index.

Two front doors, one app:
    navig leaks …      (inside navig, via the `navig.commands` entry point)
    navig-leaks …      (standalone, via [project.scripts])
"""

from __future__ import annotations

__version__ = "0.3.0"

__all__ = ["__version__"]
