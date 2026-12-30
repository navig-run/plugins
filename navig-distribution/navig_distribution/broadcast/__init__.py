"""Broadcast — one project's own channel pipeline, run by NAVIG.

The flow lives here (calendar, freeze, approval, publish, receipts, status);
the CONTENT stays in the project folder: its renderers, its media, its copy.
A workspace declares the plan in ``<workspace>/channel.json`` under
``"broadcast"`` and nothing is copied into the plugin.

Library modules never print; the CLI (``commands/broadcast.py``) does.
"""

from __future__ import annotations

from .workspace import BroadcastWorkspace, resolve_workspace

__all__ = ["BroadcastWorkspace", "resolve_workspace"]
