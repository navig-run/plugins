"""navig-youtube-music plugin entry point.

Registers three things through the existing plugin seams — no new runtime:

* a ``music`` ModuleDef so the app appears in the Store/module registry with the
  ``cli:music`` surface (and its metadata for any surface that reads the registry);
* the agent tools (``music_status`` …) on the agent tool registry, toolset ``music``;
* the ``gateway:register_routes`` hook that mounts read-only ``/api/deck/music/*`` routes.

Everything is best-effort: a failure here must never stop ``navig`` from booting (the host's
degraded-never-blocks contract).
"""

from __future__ import annotations

import logging

_log = logging.getLogger(__name__)
_REGISTERED = False


def _music_module_def():
    from navig.modules.registry import ModuleDef, ModuleKind

    return ModuleDef(
        id="music",
        label="YouTube Music",
        description="Control the YouTube Music desktop app: verified playback, search, queue, "
                    "library, events and structured export.",
        kind=ModuleKind.APP,
        category="grow",
        icon="music",
        capability=None,  # free: it drives the operator's own app
        # No os-tile: NAVIG has no reusable media-player component (audited), and a
        # separate music dashboard would be exactly the UI churn the mission forbids.
        # The gateway routes below are the extension point any surface can consume.
        surfaces=["cli:music"],
        requires=["gateway"],
        default_enabled=True,
        source="plugin",
        app_category="Life",
        scope="brain",
        about=[
            "Drives the installed YouTube Music desktop app through its own authenticated "
            "local API and its existing CDP debug port.",
            "Every control action is verified by re-reading the app's state — a dispatched "
            "click is never reported as success.",
        ],
        features=[
            "now playing / playback state as typed JSON",
            "search the app's UI and play tracks, albums, artists and playlists",
            "queue listing and deduplicated additions",
            "library playlists, liked songs, rendered history",
            "tagged local audio downloads with checksums and provenance",
            "owned-audio uploads to the YouTube Music library (verified, async-honest)",
            "local-folder tag inspection and catalog matching (read-only)",
            "verified UI writes: save/unsave albums, create/rename/delete playlists, add/remove tracks",
            "play next and remove-from-queue, verified against queue/now-playing",
            "list and delete uploaded audio from the library",
            "player extras: speed, skip, radio/mix, autoplay, lyrics, comments, diagnostics",
            "local listening stats and M3U playlist export/import",
            "explainable mood/occasion vibe engine with local feedback (sad→comfort, cyberpunk focus, holidays)",
            "vibe sessions with behaviour learning on end",
            "normalized playback events and JSON/JSONL/CSV/Markdown export",
        ],
    )


def register() -> None:
    """Idempotently register the module, agent tools and gateway routes."""
    global _REGISTERED
    if _REGISTERED:
        return
    try:
        from navig.modules.registry import register_module

        register_module(_music_module_def())
    except Exception as exc:  # noqa: BLE001 - registry absent when standalone
        _log.warning("navig-youtube-music: module registry unavailable (%s)", exc)

    try:
        from navig_youtube_music.agent_tools import register_music_tools

        register_music_tools()
    except Exception as exc:  # noqa: BLE001
        _log.warning("navig-youtube-music: agent tools not registered (%s)", exc)

    try:
        from navig.core.hooks import register_hook

        register_hook("gateway:register_routes", _register_deck_routes)
    except Exception as exc:  # noqa: BLE001 - hook bus unavailable / core too old
        _log.warning("navig-youtube-music: gateway route hook not registered (%s)", exc)

    _REGISTERED = True


def _register_deck_routes(event) -> None:
    app = (getattr(event, "context", None) or {}).get("app")
    if app is None:
        return
    try:
        from navig_youtube_music.deck_routes import register as register_routes

        register_routes(app)
        _log.debug("navig-youtube-music: deck API routes mounted")
    except Exception as exc:  # noqa: BLE001
        _log.warning("navig-youtube-music: could not mount deck routes (%s)", exc)
