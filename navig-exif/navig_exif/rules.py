"""Share-safety policy presets for navig-exif.

Informational in v0.1: `navig exif rules` prints what each preset means so a user
(and the agent) can pick the right `strip` behaviour. Enforcement is the caller's
`strip` invocation — we never delete metadata the user did not ask us to.
"""
from __future__ import annotations

POLICIES: dict[str, dict] = {
    "share": {
        "label": "Share with a person",
        "description": "Drop GPS, device identity and author blocks; keep capture dates.",
        "strip": ["GPS", "identity", "device", "software"],
        "keep": ["timestamps"],
    },
    "publish": {
        "label": "Publish publicly",
        "description": "Drop everything that identifies place, device, author or edit history.",
        "strip": ["GPS", "identity", "device", "software", "timestamps"],
        "keep": [],
    },
    "archive": {
        "label": "Archive untouched",
        "description": "Keep all metadata (chain of custody, dates, provenance).",
        "strip": [],
        "keep": ["GPS", "identity", "device", "software", "timestamps"],
    },
}


def describe() -> list[dict]:
    return [
        {"name": name, **policy}
        for name, policy in POLICIES.items()
    ]
