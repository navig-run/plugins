"""The cross-network grid: which slot goes where, and what stops it.

One row per scheduled post, one cell per network. A cell is a promise the
operator can keep without opening anything else:

``auto``      the plugin can publish it (NAVIG holds the target)
``handoff``   a human uploads the rendered variant by hand
``blocked``   the network is in the plan but no account is connected
``skip``      this kind of post does not go to that network
``waiting``   the variant file has not been built yet

Connectivity is never guessed: Telegram is asked of NAVIG's own catalogue, the
other networks come from ``broadcast.connected`` in the project's
``channel.json``. An unlisted network reads ``blocked``, which is the truth.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import contract as CT
from . import schedule as S
from . import transport as T
from .workspace import BroadcastWorkspace

NETWORKS = ("telegram", "youtube", "tiktok", "instagram", "vk")

GLYPH = {"auto": "→", "handoff": "✋", "blocked": "·", "skip": " ", "waiting": "…"}


def connected(ws: BroadcastWorkspace) -> dict[str, bool]:
    """Which networks this project can actually reach, from NAVIG and the config."""
    declared = {str(n).lower() for n in
                (ws.config.get("connected") or [])}  # operator-declared
    reach = dict.fromkeys(NETWORKS, False)
    reach["telegram"] = T.resolve_target(ws) is not None
    for network in NETWORKS:
        if network in declared:
            reach[network] = True
    return reach


VARIANT_PATHS = {
    "youtube": ("out/youtube", "tx-{ref}.mp4"),
    "tiktok": ("out/tiktok", "tx-{ref}.mp4"),
    "instagram": ("out/instagram/stories", "transmission-{ref}-story.png"),
    "vk": ("out/vk/stories", "transmission-{ref}-story.png"),
}


def variant_path(ws: BroadcastWorkspace, slot: dict, network: str) -> Path | None:
    """Where the rendered per-network copy lives (None when the network has none)."""
    spec = VARIANT_PATHS.get(network)
    if spec is None:
        return None
    folder, pattern = spec
    return ws.path / folder / pattern.format(ref=slot["ref"])


def cell(ws: BroadcastWorkspace, slot: dict, network: str,
         reach: dict[str, bool] | None = None) -> dict[str, Any]:
    """State of one network for one slot."""
    reach = reach if reach is not None else connected(ws)
    dests = {d["network"]: d for d in CT.destinations_for(ws, slot)}
    dest = dests.get(network)
    if dest is None:
        return {"state": "skip", "why": "not in this post's plan"}
    if dest["publish_mode"] == "manual_handoff":
        return {"state": "handoff", "why": "upload by hand"}
    if not reach.get(network):
        return {"state": "blocked", "why": "no connected account"}
    # auto: the variant has to exist before the promise means anything
    path = variant_path(ws, slot, network)
    if path is not None and not path.is_file():
        return {"state": "waiting", "why": "variant not built"}
    return {"state": "auto", "why": "publishes through NAVIG"}


def plan(ws: BroadcastWorkspace, days: int = 7,
         networks: tuple[str, ...] | None = None) -> list[dict[str, Any]]:
    """The grid: one row per scheduled slot, one cell per network."""
    nets = networks or NETWORKS
    reach = connected(ws)
    rows = []
    for slot in S.build_schedule(ws, days=28)[:days]:
        cells = {net: cell(ws, slot, net, reach) for net in nets}
        rows.append({
            "day": slot["day"],
            "slot": slot["id"],
            "kind": slot["kind"],
            "ref": slot["ref"],
            "label": S.slot_label(ws, slot),
            "cells": cells,
        })
    return rows


def render(rows: list[dict[str, Any]], networks: tuple[str, ...] | None = None) -> list[str]:
    """Text grid — day, label, then one glyph per network."""
    nets = networks or NETWORKS
    head = "  ".join(f"{n[:3]:3s}" for n in nets)
    lines = [f"{'day':10s} {'post':30s} {head}"]
    lines.append("-" * (10 + 31 + 5 * len(nets)))
    for row in rows:
        marks = "  ".join(f"{GLYPH[row['cells'][n]['state']]:3s}" for n in nets)
        lines.append(f"{row['day']:10s} {row['label'][:30]:30s} {marks}")
    legend = "  ".join(f"{GLYPH[s]} {s}" for s in ("auto", "handoff", "blocked", "waiting"))
    lines.append("")
    lines.append(legend)
    return lines


def gaps(rows: list[dict[str, Any]]) -> list[str]:
    """What stops the plan from happening, in one line per problem."""
    out = []
    for row in rows:
        for network, cell_ in row["cells"].items():
            if cell_["state"] in ("blocked", "waiting"):
                out.append(f"{row['day']} {network}: {cell_['why']} ({row['label']})")
    return out
