"""Agent tools — how the conversational agent controls YouTube Music.

Fifteen semantic tools on toolset ``music``: read-only status/now/search/playlists/export/
import are ``safe``; control and file-writing verbs are ``moderate``; nothing destructive is
exposed (queue clearing stays in the CLI behind ``--yes``, because an agent should not be one
tool-call away from wiping the operator's queue). ``music_upload`` still requires the explicit
``owned`` + ``yes`` arguments so the model cannot upload on its own initiative.

Every tool runs the synchronous service in a worker thread (the transport is blocking) and
returns the same verified payload the CLI returns. A tool never raises: failures come back as
``ToolResult(success=False, error=…)`` with the typed code in the message.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

_log = logging.getLogger(__name__)


def _import_tool_base():
    from navig.tools.registry import BaseTool, ToolResult

    return BaseTool, ToolResult


def _service():
    from navig_youtube_music.service import MusicService

    return MusicService()


def _payload(service, fn):
    """Run a service call and normalize the result for the model."""
    result = fn(service)
    if hasattr(result, "as_dict"):
        result = result.as_dict()
    if isinstance(result, dict) and "data" in result and "verification" in result:
        return {
            "ok": True,
            "data": result.get("data"),
            "verification": result.get("verification"),
            "warnings": result.get("warnings") or [],
            "selected_transport": result.get("transport", ""),
        }
    return {"ok": True, "data": result}


def _error(exc: Exception) -> str:
    code = getattr(exc, "code", "")
    hint = getattr(exc, "hint", "")
    return f"{code}: {exc}" + (f" — {hint}" if hint else "") if code else str(exc)


def _app_present() -> bool:
    from navig_youtube_music import app as appmod

    return appmod.find_exe() is not None


def register_music_tools() -> None:
    """Register the ``music_*`` tools on the agent registry (toolset ``music``)."""
    try:
        from navig.agent.agent_tool_registry import get_agent_tool_registry

        registry = get_agent_tool_registry()
    except Exception:  # noqa: BLE001 - agent subsystem absent
        return
    BaseTool, ToolResult = _import_tool_base()

    class _MusicTool(BaseTool):
        safety = "safe"
        parameters: list[dict[str, Any]] = []

        async def run(self, args, on_status=None):  # noqa: ANN001, ARG002
            try:
                payload = await asyncio.to_thread(self.execute, args or {})
                return ToolResult(self.name, True, output=payload)
            except Exception as exc:  # noqa: BLE001 - tools must never raise
                return ToolResult(self.name, False, error=_error(exc))

        def execute(self, args: dict[str, Any]) -> Any:  # pragma: no cover - abstract
            raise NotImplementedError

    class MusicStatusTool(_MusicTool):
        name = "music_status"
        description = (
            "Check the YouTube Music desktop app: installed/running, verified transports, "
            "pairing, and what is playing. Returns the same status view as music_now_playing."
        )
        parameters: list[dict[str, Any]] = []

        def execute(self, args):
            return _payload(_service(), lambda service: service.status())

    class MusicNowPlayingTool(_MusicTool):
        name = "music_now_playing"
        description = (
            "Return the current track and playback state as typed JSON (id, title, artists, "
            "album, position, liked). Returns null track with a warning when nothing is active; "
            "use music_play or music_search to start something."
        )
        parameters: list[dict[str, Any]] = []

        def execute(self, args):
            def call(service):
                try:
                    return service.now(required=False)
                except Exception as exc:  # noqa: BLE001
                    if getattr(exc, "code", "") in {"AUTH_REQUIRED", "API_UNAUTHENTICATED"}:
                        raise
                    return {"track": None, "warning": _error(exc)}

            return _payload(_service(), call)

    class MusicSearchTool(_MusicTool):
        name = "music_search"
        description = (
            "Search the YouTube Music app's own UI and return typed candidates with ids "
            "(songs, albums, artists, playlists). Returns the candidates plus their ids; pass "
            "the chosen id to music_play, or use --pick semantics through music_play."
        )
        parameters = [
            {"name": "query", "type": "string", "required": True,
             "description": "What to search for in the app."},
            {"name": "type", "type": "string", "required": False,
             "description": "song | album | artist | playlist | auto (default auto)."},
            {"name": "limit", "type": "integer", "required": False,
             "description": "Maximum candidates to return (default 10)."},
        ]

        def execute(self, args):
            query = str(args.get("query") or "").strip()
            kind = str(args.get("type") or "auto")
            return _payload(
                _service(),
                lambda service: service.search(
                    query, kind=None if kind == "auto" else kind, limit=int(args.get("limit") or 10)
                ),
            )

    class MusicPlayTool(_MusicTool):
        name = "music_play"
        description = (
            "Play music in the YouTube Music app and verify the resulting track. Resolves a "
            "query through music_search's UI search; ambiguous queries raise AMBIGUOUS_QUERY "
            "with candidates instead of silently substituting a different track. Returns the "
            "now-playing track and verification evidence."
        )
        safety = "moderate"
        parameters = [
            {"name": "query", "type": "string", "required": False,
             "description": "Track/album/artist/playlist to play."},
            {"name": "type", "type": "string", "required": False,
             "description": "song | album | artist | playlist (default song)."},
            {"name": "video_id", "type": "string", "required": False,
             "description": "Play this exact YouTube video id instead of searching."},
            {"name": "pick", "type": "integer", "required": False,
             "description": "Choose the Nth candidate from music_search (1-based)."},
            {"name": "liked", "type": "boolean", "required": False,
             "description": "Play the Liked Music playlist."},
        ]

        def execute(self, args):
            return _payload(
                _service(),
                lambda service: service.play(
                    str(args.get("query") or ""),
                    kind=str(args.get("type") or "song"),
                    video_id=str(args.get("video_id") or ""),
                    pick=int(args["pick"]) if args.get("pick") else None,
                    liked=bool(args.get("liked")),
                ),
            )

    class MusicPauseTool(_MusicTool):
        name = "music_pause"
        description = (
            "Pause playback and verify the app reports paused. Returns playing=false and the "
            "track id; use music_next or music_play to change what is playing."
        )
        safety = "moderate"
        parameters: list[dict[str, Any]] = []

        def execute(self, args):
            return _payload(_service(), lambda service: service.pause())

    class MusicNextTool(_MusicTool):
        name = "music_next"
        description = (
            "Skip to the next track and verify the track id changed. Returns the new "
            "now-playing track; use music_queue to inspect what is coming next."
        )
        safety = "moderate"
        parameters: list[dict[str, Any]] = []

        def execute(self, args):
            return _payload(_service(), lambda service: service.next())

    class MusicQueueTool(_MusicTool):
        name = "music_queue"
        description = (
            "Inspect or edit the YouTube Music queue. action=list returns items; action=add "
            "resolves a query through music_search and refuses duplicates (idempotent); "
            "action=next inserts right after the current track (needs source); action=remove "
            "removes the playing entry (destructive, needs yes)."
        )
        safety = "moderate"
        parameters = [
            {"name": "action", "type": "string", "required": False,
             "description": "list | add | next | remove."},
            {"name": "query", "type": "string", "required": False,
             "description": "Track to add when action=add."},
            {"name": "video_id", "type": "string", "required": False,
             "description": "Exact video id to add when action=add."},
            {"name": "limit", "type": "integer", "required": False,
             "description": "With action=add: add up to N matches (default 1)."},
            {"name": "source", "type": "string", "required": False,
             "description": "With action=next: album or playlist page whose row supplies it."},
            {"name": "yes", "type": "boolean", "required": False,
             "description": "With action=remove: confirm removing the playing queue entry."},
        ]

        def execute(self, args):
            action = str(args.get("action") or "list").lower()
            if action == "list":
                return _payload(_service(), lambda service: service.queue().as_dict())
            if action == "add":
                return _payload(
                    _service(),
                    lambda service: service.queue_add(
                        str(args.get("query") or ""),
                        video_id=str(args.get("video_id") or ""),
                        limit=int(args.get("limit") or 1),
                    ),
                )
            if action == "next":
                return _payload(
                    _service(),
                    lambda service: service.queue_next(
                        str(args.get("query") or ""), source=str(args.get("source") or "")
                    ),
                )
            if action == "remove":
                return _payload(
                    _service(),
                    lambda service: service.queue_remove_current(
                        confirm=bool(args.get("yes"))
                    ),
                )
            raise ValueError("action must be list, add, next or remove")

    class MusicPlaylistsTool(_MusicTool):
        name = "music_playlists"
        description = (
            "List, show or edit the operator's library playlists. Read actions list/show; "
            "write actions create/rename/delete/add track/remove track are verified against "
            "the rendered library, and delete needs yes. Play one with music_play instead."
        )
        safety = "moderate"
        parameters = [
            {"name": "action", "type": "string", "required": False,
             "description": "list | show | create | rename | delete | add | remove."},
            {"name": "playlist_id", "type": "string", "required": False,
             "description": "Playlist id for action=show."},
            {"name": "name", "type": "string", "required": False,
             "description": "Playlist name for action=show (must resolve unambiguously)."},
            {"name": "playlist", "type": "string", "required": False,
             "description": "Target playlist for rename/delete/add/remove."},
            {"name": "new_name", "type": "string", "required": False,
             "description": "New name for action=rename."},
            {"name": "track", "type": "string", "required": False,
             "description": "Track title/query for action=add, or the row to remove."},
            {"name": "yes", "type": "boolean", "required": False,
             "description": "Confirm action=delete or import."},
            {"name": "export_path", "type": "string", "required": False,
             "description": "Output path for action=export."},
            {"name": "import_path", "type": "string", "required": False,
             "description": "M3U path for action=import."},
            {"name": "format", "type": "string", "required": False,
             "description": "Export format for action=export: m3u (default) or json."},
        ]

        def execute(self, args):
            action = str(args.get("action") or "list").lower()
            if action == "list":
                return _payload(_service(), lambda service: service.playlists())
            if action == "show":
                return _payload(
                    _service(),
                    lambda service: service.playlist_show(
                        playlist_id=str(args.get("playlist_id") or ""),
                        name=str(args.get("name") or ""),
                    ),
                )
            if action == "create":
                return _payload(
                    _service(),
                    lambda service: service.playlist_create(str(args.get("name") or "")),
                )
            if action == "rename":
                return _payload(
                    _service(),
                    lambda service: service.playlist_edit(
                        str(args.get("name") or ""), str(args.get("new_name") or "")
                    ),
                )
            if action == "delete":
                return _payload(
                    _service(),
                    lambda service: service.playlist_delete(
                        str(args.get("playlist") or ""), confirm=bool(args.get("yes"))
                    ),
                )
            if action == "add":
                return _payload(
                    _service(),
                    lambda service: service.playlist_add(
                        str(args.get("track") or ""), str(args.get("playlist") or "")
                    ),
                )
            if action == "remove":
                return _payload(
                    _service(),
                    lambda service: service.playlist_remove(
                        str(args.get("track") or ""), str(args.get("playlist") or "")
                    ),
                )
            if action == "export":
                return _payload(
                    _service(),
                    lambda service: service.playlist_export(
                        str(args.get("playlist") or ""),
                        path=args.get("export_path") or None,
                        fmt=str(args.get("format") or "m3u"),
                    ),
                )
            if action == "import":
                return _payload(
                    _service(),
                    lambda service: service.playlist_import(
                        str(args.get("import_path") or ""),
                        name=str(args.get("name") or ""),
                        confirm=bool(args.get("yes")),
                        limit=int(args.get("limit") or 200),
                    ),
                )
            raise ValueError("unknown action")

    class MusicExportTool(_MusicTool):
        name = "music_export"
        description = (
            "Export observed YouTube Music state/history as JSON, JSONL, CSV, Markdown or a "
            "checksummed archive. Returns the written path(s) and sha256; credentials and "
            "cookies are never included, and history states whether it is complete."
        )
        parameters = [
            {"name": "format", "type": "string", "required": False,
             "description": "json | jsonl | csv | markdown | zip (default json)."},
            {"name": "out", "type": "string", "required": False,
             "description": "Output path (absolute, or relative to the invocation cwd)."},
            {"name": "include", "type": "array", "items": {"type": "string"}, "required": False,
             "description": "Sections: app, now_playing, playback_state, queue, history, "
                            "events, capabilities."},
            {"name": "history_source", "type": "string", "required": False,
             "description": "auto | app | events | both (default auto)."},
        ]

        def execute(self, args):
            include = args.get("include")
            return _payload(
                _service(),
                lambda service: service.export(
                    fmt=str(args.get("format") or "json"),
                    out=args.get("out") or None,
                    include=[str(part) for part in include] if include else None,
                    history_source=str(args.get("history_source") or "auto"),
                ),
            )

    class MusicDownloadTool(_MusicTool):
        name = "music_download"
        description = (
            "Download audio locally (yt-dlp + FFmpeg) from the current track, a query, a "
            "playlist, the queue, liked songs or an id/URL. Files are tagged, verified with "
            "ffprobe and provenance-stamped; they are personal offline copies and "
            "music_upload refuses to re-upload them. Returns paths, sizes, sha256 and a manifest."
        )
        safety = "moderate"
        parameters = [
            {"name": "source", "type": "string", "required": False,
             "description": "current | query | queue | liked | playlist | id (inferred when omitted)."},
            {"name": "query", "type": "string", "required": False,
             "description": "Track to resolve and download."},
            {"name": "video_id", "type": "string", "required": False,
             "description": "Exact video id."},
            {"name": "url", "type": "string", "required": False,
             "description": "Any yt-dlp-supported URL."},
            {"name": "playlist", "type": "string", "required": False,
             "description": "Library playlist name or id."},
            {"name": "pick", "type": "integer", "required": False,
             "description": "Nth search candidate (1-based)."},
            {"name": "format", "type": "string", "required": False,
             "description": "mp3 | m4a | opus | flac (default mp3)."},
            {"name": "out", "type": "string", "required": False,
             "description": "Directory for the files (default: NAVIG data dir)."},
        ]

        def execute(self, args):
            pick = args.get("pick")
            return _payload(
                _service(),
                lambda service: service.download(
                    source=str(args.get("source") or ""),
                    query=str(args.get("query") or ""),
                    video_id=str(args.get("video_id") or ""),
                    url=str(args.get("url") or ""),
                    playlist=str(args.get("playlist") or ""),
                    pick=int(pick) if pick else None,
                    fmt=str(args.get("format") or "mp3"),
                    quality=str(args.get("quality") or "320"),
                    out=args.get("out") or None,
                    limit=int(args.get("limit") or 200),
                ),
            )

    class MusicUploadTool(_MusicTool):
        name = "music_upload"
        description = (
            "Upload files the operator OWNS to their YouTube Music library through the app's "
            "own Upload music chooser. Requires owned=true (rights attestation) and yes=true "
            "(write confirmation); files NAVIG downloaded from streaming are refused. Uploads "
            "are asynchronous: pending means handed over but not yet visible — never report it "
            "as success."
        )
        safety = "moderate"
        parameters = [
            {"name": "paths", "type": "array", "items": {"type": "string"}, "required": True,
             "description": "Audio files or directories."},
            {"name": "owned", "type": "boolean", "required": True,
             "description": "Attest the operator owns or is licensed to upload them."},
            {"name": "yes", "type": "boolean", "required": True,
             "description": "Confirm writing them to the library."},
            {"name": "wait", "type": "number", "required": False,
             "description": "Seconds to wait for the library to show the upload (default 60)."},
        ]

        def execute(self, args):
            paths = args.get("paths") or []
            if isinstance(paths, str):
                paths = [paths]
            return _payload(
                _service(),
                lambda service: service.upload(
                    [str(item) for item in paths],
                    owned=bool(args.get("owned")),
                    assume_yes=bool(args.get("yes")),
                    wait=float(args.get("wait") or 60),
                ),
            )

    class MusicPlayerTool(_MusicTool):
        name = "music_player"
        description = (
            "Player extras: speed (read/set, verified from the player rate), skip (±10/30 s, "
            "progress-verified), radio/mix from the current track or a page row, autoplay "
            "(read/set, verified), lyrics, comments, local listening stats and stats-for-nerds. "
            "Use music_play to pick a specific track instead; comments/stats never claim "
            "completeness."
        )
        safety = "moderate"
        parameters = [
            {"name": "action", "type": "string", "required": True,
             "description": "speed | skip | radio | autoplay | lyrics | comments | stats | "
                            "stats_for_nerds."},
            {"name": "rate", "type": "number", "required": False,
             "description": "Playback rate for action=speed (0.25-2.0)."},
            {"name": "backward", "type": "boolean", "required": False,
             "description": "With action=skip: go back instead of forward."},
            {"name": "seconds", "type": "number", "required": False,
             "description": "With action=skip: custom skip size."},
            {"name": "query", "type": "string", "required": False,
             "description": "With action=radio: seed track row."},
            {"name": "source", "type": "string", "required": False,
             "description": "With action=radio: playlist containing the seed row."},
            {"name": "enabled", "type": "boolean", "required": False,
             "description": "With action=autoplay: on/off; omit to read."},
            {"name": "limit", "type": "integer", "required": False,
             "description": "With action=comments: comments to read."},
            {"name": "since", "type": "string", "required": False,
             "description": "With action=stats: only events after this ISO time."},
        ]

        def execute(self, args):
            action = str(args.get("action") or "").lower()
            service = _service()
            if action == "speed":
                rate = args.get("rate")
                return _payload(service, lambda s: s.speed(float(rate) if rate is not None else None))
            if action == "skip":
                return _payload(
                    service,
                    lambda s: s.skip(
                        forward=not bool(args.get("backward")),
                        seconds=float(args["seconds"]) if args.get("seconds") else None,
                    ),
                )
            if action == "radio":
                return _payload(
                    service,
                    lambda s: s.radio(
                        str(args.get("query") or ""), source=str(args.get("source") or "")
                    ),
                )
            if action == "autoplay":
                state = args.get("enabled")
                return _payload(
                    service, lambda s: s.autoplay(None if state is None else bool(state))
                )
            if action == "lyrics":
                return _payload(service, lambda s: s.lyrics())
            if action == "comments":
                return _payload(
                    service, lambda s: s.comments(limit=int(args.get("limit") or 20))
                )
            if action == "stats":
                return _payload(
                    service, lambda s: s.stats(since=str(args.get("since") or ""))
                )
            if action == "stats_for_nerds":
                return _payload(service, lambda s: s.stats_for_nerds())
            raise ValueError("unknown action")

    class MusicVibeTool(_MusicTool):
        name = "music_vibe"
        description = (
            "Choose music from the operator's words plus local time/occasion and observed "
            "listening behaviour ('make me happier', 'cyberpunk focus', 'christmas', tired at "
            "23:00). explain shows the signals without playing; feedback like/skip teaches the "
            "local store; forget erases it; session_start/status/end group a vibe with a "
            "duration. No microphone/camera/biometrics; 'sad' prefers comfort, not sad songs."
        )
        safety = "moderate"
        parameters = [
            {"name": "action", "type": "string", "required": True,
             "description": "play | explain | feedback | forget | signals | session_start | "
                            "session_status | session_end."},
            {"name": "text", "type": "string", "required": False,
             "description": "What the operator said they want."},
            {"name": "intent", "type": "string", "required": False,
             "description": "Force a recipe intent."},
            {"name": "seed", "type": "string", "required": False,
             "description": "Force a seed query."},
            {"name": "working", "type": "boolean", "required": False,
             "description": "The operator says they are working."},
            {"name": "feedback", "type": "string", "required": False,
             "description": "like or skip for action=feedback/session_end."},
            {"name": "duration", "type": "string", "required": False,
             "description": "Session length for action=session_start (default 90m)."},
            {"name": "dry_run", "type": "boolean", "required": False,
             "description": "Explain without touching playback."},
        ]

        def execute(self, args):
            service = _service()
            action = str(args.get("action") or "play").lower()
            text = str(args.get("text") or "")
            if action in {"play", "explain"}:
                return _payload(
                    service,
                    lambda s: s.vibe(
                        text,
                        intent=str(args.get("intent") or ""),
                        seed=str(args.get("seed") or ""),
                        dry_run=(action == "explain" or bool(args.get("dry_run"))),
                        working=bool(args.get("working")),
                    ),
                )
            if action == "feedback":
                return _payload(
                    service, lambda s: s.vibe_feedback(str(args.get("feedback") or ""))
                )
            if action == "forget":
                return _payload(service, lambda s: s.vibe_forget())
            if action == "signals":
                return _payload(service, lambda s: s.vibe_store())
            if action == "session_start":
                return _payload(
                    service,
                    lambda s: s.session_start(
                        text,
                        duration=str(args.get("duration") or "90m"),
                        working=bool(args.get("working")),
                    ),
                )
            if action == "session_status":
                return _payload(service, lambda s: s.session_status())
            if action == "session_end":
                return _payload(
                    service,
                    lambda s: s.session_end(feedback=str(args.get("feedback") or "")),
                )
            raise ValueError("unknown action")

    class MusicLibraryTool(_MusicTool):
        name = "music_library"
        description = (
            "Save or remove an album/playlist from the library (verified aria-pressed), list "
            "the operator's uploads, or delete an upload (destructive, needs yes). Artists use "
            "Subscribe instead of Save. Use music_playlists for playlist edits."
        )
        safety = "moderate"
        parameters = [
            {"name": "action", "type": "string", "required": True,
             "description": "save | unsave | uploads | delete_upload."},
            {"name": "target", "type": "string", "required": False,
             "description": "Album/playlist for save/unsave, or the upload title to delete."},
            {"name": "type", "type": "string", "required": False,
             "description": "album (default) or playlist for save/unsave."},
            {"name": "yes", "type": "boolean", "required": False,
             "description": "Confirm action=delete_upload."},
        ]

        def execute(self, args):
            action = str(args.get("action") or "").lower()
            target = str(args.get("target") or "")
            if action == "save":
                return _payload(
                    _service(),
                    lambda service: service.library_save(
                        target, kind=str(args.get("type") or "album"), saved=True
                    ),
                )
            if action == "unsave":
                return _payload(
                    _service(),
                    lambda service: service.library_save(
                        target, kind=str(args.get("type") or "album"), saved=False
                    ),
                )
            if action == "uploads":
                return _payload(_service(), lambda service: service.library_uploads())
            if action == "delete_upload":
                return _payload(
                    _service(),
                    lambda service: service.library_delete_upload(
                        target, confirm=bool(args.get("yes"))
                    ),
                )
            raise ValueError("action must be save, unsave, uploads or delete_upload")

    class MusicImportTool(_MusicTool):
        name = "music_import"
        description = (
            "Inspect local audio files (tags, duration, codec) and match them against the "
            "YouTube Music catalog. Read-only: never plays, likes or uploads. Returns matches "
            "with confidence and unresolved files."
        )
        parameters = [
            {"name": "paths", "type": "array", "items": {"type": "string"}, "required": True,
             "description": "Local audio files or directories."},
            {"name": "limit", "type": "integer", "required": False,
             "description": "Candidates per file (default 5)."},
        ]

        def execute(self, args):
            paths = args.get("paths") or []
            if isinstance(paths, str):
                paths = [paths]
            return _payload(
                _service(),
                lambda service: service.import_local(
                    [str(item) for item in paths], limit=int(args.get("limit") or 5)
                ),
            )

    tools = [
        MusicStatusTool(),
        MusicNowPlayingTool(),
        MusicSearchTool(),
        MusicPlayTool(),
        MusicPauseTool(),
        MusicNextTool(),
        MusicQueueTool(),
        MusicPlaylistsTool(),
        MusicExportTool(),
        MusicDownloadTool(),
        MusicUploadTool(),
        MusicImportTool(),
        MusicLibraryTool(),
        MusicPlayerTool(),
        MusicVibeTool(),
    ]
    try:
        for tool in tools:
            registry.register(tool, toolset="music", check_fn=_app_present)
    except Exception as exc:  # noqa: BLE001 - never block boot
        _log.warning("navig-youtube-music: agent tool registration skipped (%s)", exc)
