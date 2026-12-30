"""Capability probe: which media providers have a key (``navig.capabilities``).

Uses ``key_status`` from navig-media-core — True/False per provider, never the key.
"""

from __future__ import annotations

from typing import Any


def probe() -> dict[str, Any]:
    from navig_media_core.tools.media_providers import MEDIA_CATALOG, key_status

    accounts: list[dict[str, Any]] = []
    for modality, entries in MEDIA_CATALOG.items():
        for entry in entries:
            if entry["id"] == "local":
                continue  # needs a local server; "always available" would overclaim
            ready = bool(key_status(entry))
            accounts.append({
                "provider": entry["id"],
                "label": f"{modality}: {entry.get('label') or entry['id']}",
                "state": "connected" if ready else "missing",
                "next_step": (f"navig generate gen \"<prompt>\" --modality {modality} "
                              f"--provider {entry['id']}") if ready
                else f"store a {entry.get('vault_provider') or entry['id']} key in the vault",
            })
    ready = sorted({a["label"].split(":")[0] for a in accounts if a["state"] == "connected"})
    notes = [f"can generate: {', '.join(ready)}"] if ready else ["no media provider key set"]
    return {"accounts": accounts, "notes": notes}
