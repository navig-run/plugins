"""One capability descriptor for an application, across all of its transports.

This is the plugin's answer to the mission's Phase 1: an application (YouTube Music) exposes
capabilities; each capability can be served by one or more transports; every capability
carries its status, side-effect class, permissions, schema references and the evidence that
produced it. It is deliberately a *descriptor model*, not a new automation framework: the
transport implementations are the ones that already exist (the app's native API and NAVIG's
CDP discipline), and this module only says what is true about them right now.

Status vocabulary (exact, and distinct):

    available               verified now on at least one transport
    degraded                usable but not fully verified (e.g. exact-mode read needs CDP)
    unsupported             the installed app has no interface for it
    authentication_required the app wants a paired token (or the vault is locked)
    offline                 the app is not running / its API or CDP does not answer
    permission_denied       NAVIG policy forbids it (e.g. destructive writes disabled)

An app-wide result never claims every action is available: :func:`probe` computes one status
per capability and the summary counts them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from . import APP_ID, SCHEMA_VERSION, __version__

# ── vocabulary ──────────────────────────────────────────────────────────────

AVAILABLE = "available"
DEGRADED = "degraded"
UNSUPPORTED = "unsupported"
AUTHENTICATION_REQUIRED = "authentication_required"
OFFLINE = "offline"
PERMISSION_DENIED = "permission_denied"

STATUSES = (AVAILABLE, DEGRADED, UNSUPPORTED, AUTHENTICATION_REQUIRED, OFFLINE, PERMISSION_DENIED)

READ = "read"
REVERSIBLE = "reversible"
DESTRUCTIVE = "destructive"
EXTERNAL = "external"

SIDE_EFFECTS = (READ, REVERSIBLE, DESTRUCTIVE, EXTERNAL)

#: Transport families the model accounts for (only two exist for this app today).
FAMILIES = {
    "local_authenticated_api": "authenticated local HTTP/WebSocket API",
    "cdp": "Chrome DevTools Protocol over the app's existing debug port",
    "windows_media": "Windows system media transport controls",
    "official_oauth": "official external API with OAuth",
    "adb": "Android Debug Bridge",
    "mcp": "MCP server / external agent tool",
    "cli_sdk": "CLI or vendor SDK adapter",
}

#: Permissions a caller can require before invoking a capability.
PERM_MUSIC_READ = "music.read"
PERM_MUSIC_CONTROL = "music.control"
PERM_MUSIC_LIBRARY_WRITE = "music.library.write"
PERM_MUSIC_DESTRUCTIVE = "music.queue.destructive"
PERM_APP_ATTACH = "music.attach"

PERMISSIONS = {
    PERM_MUSIC_READ: "read playback state, queue, search results and library listings",
    PERM_MUSIC_CONTROL: "change playback: play/pause/next/seek/volume/repeat/shuffle",
    PERM_MUSIC_LIBRARY_WRITE: "change account-visible library state (like/unlike, queue additions)",
    PERM_MUSIC_DESTRUCTIVE: "destroy queue contents",
    PERM_APP_ATTACH: "pair NAVIG as an authorized client of the app",
}


@dataclass(frozen=True)
class TransportDescriptor:
    """One way to reach the application, with the evidence that it works right now."""

    id: str
    family: str
    label: str
    endpoint: str
    priority: int
    status: str
    verified: bool = False
    evidence: str = ""
    limitations: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "family": self.family,
            "family_label": FAMILIES.get(self.family, self.family),
            "label": self.label,
            "endpoint": self.endpoint,
            "priority": self.priority,
            "status": self.status,
            "verified": self.verified,
            "evidence": self.evidence,
            "limitations": self.limitations,
        }


@dataclass(frozen=True)
class CapabilityDescriptor:
    """One semantic action, transport-agnostic, with its contract and live status."""

    id: str
    label: str
    description: str
    transports: tuple[str, ...]
    side_effect: str
    permissions: tuple[str, ...]
    input_schema: str = ""
    output_schema: str = ""
    confirmation_required: bool = False
    event_types: tuple[str, ...] = ()
    status: str = AVAILABLE
    support: str = "verified"  # verified | derived | partial | unsupported
    evidence: str = ""
    limitations: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "description": self.description,
            "transports": list(self.transports),
            "side_effect": self.side_effect,
            "permissions": list(self.permissions),
            "confirmation_required": self.confirmation_required,
            "event_types": list(self.event_types),
            "input_schema": self.input_schema,
            "output_schema": self.output_schema,
            "status": self.status,
            "support": self.support,
            "evidence": self.evidence,
            "limitations": self.limitations,
        }


# ── the static catalogue (support facts are pinned by tests) ────────────────

_SCHEMA = "navig_youtube_music/schemas"

#: Capabilities that take structured input — the only ones with an input-schema definition.
INPUT_CAPABILITIES = frozenset(
    {
        "attach",
        "play",
        "search",
        "seek",
        "volume",
        "repeat",
        "shuffle",
        "like",
        "queue_add",
        "queue_clear",
        "queue_remove",
        "playlists_show",
        "playlists_play",
        "library_search",
        "history",
        "watch",
        "export",
        "screenshot",
        "snapshot",
    }
)


def _cap(
    capability_id: str,
    label: str,
    description: str,
    *,
    transports: tuple[str, ...] = ("native-api",),
    side_effect: str = READ,
    permissions: tuple[str, ...] = (PERM_MUSIC_READ,),
    input_schema: str = "",
    output_schema: str = "",
    confirmation_required: bool = False,
    event_types: tuple[str, ...] = (),
    status: str = AVAILABLE,
    support: str = "verified",
    limitations: str = "",
) -> CapabilityDescriptor:
    return CapabilityDescriptor(
        id=capability_id,
        label=label,
        description=description,
        transports=transports,
        side_effect=side_effect,
        permissions=permissions,
        input_schema=input_schema
        or f"{_SCHEMA}/input.schema.json#/{capability_id if capability_id in INPUT_CAPABILITIES else 'none'}",
        # Every command returns the versioned envelope; typed domain objects are separate
        # schemas referenced from the envelope's data fields.
        output_schema=output_schema or f"{_SCHEMA}/envelope.schema.json",
        confirmation_required=confirmation_required,
        event_types=event_types,
        status=status,
        support=support,
        limitations=limitations,
    )


CATALOGUE: tuple[CapabilityDescriptor, ...] = (
    # discovery
    _cap("status", "Status", "Installed app, running process, verified ports and transports."),
    _cap("doctor", "Doctor", "Diagnose every layer and print the exact next action."),
    _cap("capabilities", "Capabilities", "This descriptor set, probed live, one status per action."),
    _cap(
        "attach",
        "Attach",
        "Pair NAVIG with the app's authenticated local API (token stored in NAVIG vault).",
        side_effect=REVERSIBLE,
        permissions=(PERM_APP_ATTACH, PERM_MUSIC_CONTROL),
        confirmation_required=True,
    ),
    _cap("detach", "Detach", "Forget the stored API token (revoke the client in the app too).",
         side_effect=REVERSIBLE, permissions=(PERM_APP_ATTACH,)),
    _cap("selftest", "Self-test", "Read-only checks of identity, API, CDP and playback observation."),
    _cap("download", "Download audio", "Save the current track, a query, a playlist, the queue "
         "or liked songs as tagged local files (yt-dlp + FFmpeg), verified with ffprobe.",
         transports=("local-engine",), side_effect=REVERSIBLE,
         permissions=(PERM_MUSIC_READ,), support="verified",
         limitations="personal offline copies; NAVIG stamps provenance and refuses to upload them"),
    _cap("upload", "Upload owned audio", "Upload the operator's own files to the YouTube Music "
         "library through the app's Upload music chooser, verified against the library page.",
         transports=("cdp",), side_effect=REVERSIBLE,
         permissions=(PERM_MUSIC_LIBRARY_WRITE,), confirmation_required=True,
         support="partial",
         limitations="owned files only (--owned + --yes); provenance refusals; YouTube processing "
                     "is asynchronous, so an unobserved upload reports pending, never success"),
    _cap("speed", "Playback speed", "Read or set the player speed, verified from the page's player rate.",
         transports=("cdp",), side_effect=REVERSIBLE, permissions=(PERM_MUSIC_CONTROL,),
         support="verified"),
    _cap("skip", "Skip", "Skip forward 30 s / back 10 s, verified by the observed progress.",
         side_effect=REVERSIBLE, permissions=(PERM_MUSIC_CONTROL,), support="verified"),
    _cap("radio", "Radio / mix", "Start a YouTube Music mix from the current track or a page row, "
         "verified by the generated context and playing state.",
         transports=("cdp",), side_effect=REVERSIBLE, permissions=(PERM_MUSIC_CONTROL,),
         support="verified"),
    _cap("autoplay", "Autoplay", "Read or set the Up next autoplay switch, verified by its state.",
         transports=("cdp",), side_effect=REVERSIBLE, permissions=(PERM_MUSIC_CONTROL,),
         support="verified"),
    _cap("lyrics", "Lyrics", "Read the player page's lyrics for the current track.",
         transports=("cdp",), side_effect=READ, permissions=(PERM_MUSIC_READ,),
         support="verified"),
    _cap("comments", "Comments", "Read the player page's comments (paginated; never complete).",
         transports=("cdp",), side_effect=READ, permissions=(PERM_MUSIC_READ,),
         support="verified", limitations="the page paginates comments; NAVIG reads only what rendered"),
    _cap("stats", "Listening stats", "Aggregate NAVIG-observed events (opt-in capture); never a "
         "complete-history claim.",
         transports=("events",), side_effect=READ, permissions=(PERM_MUSIC_READ,),
         support="verified", limitations="observed events only; no invented durations"),
    _cap("stats_for_nerds", "Playback diagnostics", "Read the player's own stats-for-nerds panel.",
         transports=("cdp",), side_effect=READ, permissions=(PERM_MUSIC_READ,), support="verified"),
    _cap("playlist_export", "Playlist export", "Export a playlist as M3U8 or JSON (local file).",
         transports=("cdp",), side_effect=READ, permissions=(PERM_MUSIC_READ,), support="verified"),
    _cap("playlist_import", "Playlist import", "Create a playlist from an M3U and add its tracks "
         "(each add verified; the app's editor acts on playback).",
         transports=("cdp",), side_effect=REVERSIBLE,
         permissions=(PERM_MUSIC_LIBRARY_WRITE,), confirmation_required=True, support="partial",
         limitations="each track is played once to add it; large imports are slow and may need "
                     "app restarts when the renderer wedges"),
    _cap("vibe", "Vibe / mood music", "Choose music from explicit words, local time/occasion "
         "and observed listening behaviour; every choice is explained and the local feedback "
         "store is inspectable/erasable.",
         transports=("cdp", "native-api"), side_effect=REVERSIBLE,
         permissions=(PERM_MUSIC_READ, PERM_MUSIC_CONTROL), support="verified",
         limitations="infers intent from consented local signals only (no mic/camera/biometrics); "
                     "'sad' prefers comfort, not sad songs; not therapy"),
    _cap("session", "Vibe session", "Start/status/end a local vibe session; behaviour is folded "
         "into the feedback store on end.",
         transports=("cdp", "native-api"), side_effect=REVERSIBLE,
         permissions=(PERM_MUSIC_READ, PERM_MUSIC_CONTROL), support="verified"),
    _cap("cast", "Cast", "Cast to a Chromecast device.", transports=(),
         side_effect=READ, permissions=(PERM_MUSIC_READ,), status=UNSUPPORTED,
         support="unsupported",
         limitations="the app renders a Cast button but no device/session API is exposed; NAVIG "
                     "refuses to fake cast control"),
    _cap("import_local", "Import local files", "Read local audio tags/durations and match them "
         "against the app's search results (read-only).",
         transports=("cdp", "local-engine"), side_effect=READ,
         permissions=(PERM_MUSIC_READ,), support="verified",
         limitations="read-only matching: it never plays, likes or uploads by itself"),
    # playback — native API, verified by re-reading state
    _cap("now", "Now playing", "Current track + playback state as typed JSON.",
         output_schema=f"{_SCHEMA}/track.schema.json"),
    _cap("play", "Play", "Play a track by id, or resolve a query through the app's search UI.",
         side_effect=REVERSIBLE, permissions=(PERM_MUSIC_CONTROL,)),
    _cap("pause", "Pause", "Pause playback.", side_effect=REVERSIBLE,
         permissions=(PERM_MUSIC_CONTROL,)),
    _cap("toggle", "Toggle", "Toggle play/pause.", side_effect=REVERSIBLE,
         permissions=(PERM_MUSIC_CONTROL,)),
    _cap("next", "Next", "Skip to the next track.", side_effect=REVERSIBLE,
         permissions=(PERM_MUSIC_CONTROL,)),
    _cap("previous", "Previous", "Return to the previous track.", side_effect=REVERSIBLE,
         permissions=(PERM_MUSIC_CONTROL,)),
    _cap("seek", "Seek", "Absolute or relative seek within the current track.",
         side_effect=REVERSIBLE, permissions=(PERM_MUSIC_CONTROL,)),
    _cap("volume", "Volume", "Read or set the player volume (0-100).",
         side_effect=REVERSIBLE, permissions=(PERM_MUSIC_CONTROL,)),
    _cap("mute", "Mute", "Mute by setting volume to 0 and restore the previous level.",
         side_effect=REVERSIBLE, permissions=(PERM_MUSIC_CONTROL,),
         support="derived",
         limitations="the app has no mute endpoint; this is volume=0 with a remembered level"),
    _cap("repeat", "Repeat", "Set repeat mode (off/all/one) or cycle it, verified from the page.",
         side_effect=REVERSIBLE, permissions=(PERM_MUSIC_CONTROL,), support="partial",
         limitations="the native API only cycles; the exact mode is read from the app's page"),
    _cap("shuffle", "Shuffle", "Enable/disable shuffle, verified from the page.",
         side_effect=REVERSIBLE, permissions=(PERM_MUSIC_CONTROL,), support="partial",
         limitations="the native API only toggles; the state is read from the app's page"),
    # music discovery
    _cap("search", "Search", "Search the app's own UI; returns typed candidates with ids.",
         transports=("cdp",), event_types=("track_changed",)),
    _cap("play_album", "Play album", "Resolve an album and start it as a playlist.",
         transports=("cdp", "native-api"), side_effect=REVERSIBLE,
         permissions=(PERM_MUSIC_CONTROL,)),
    _cap("play_artist", "Play artist", "Open an artist page and start its own play control.",
         transports=("cdp", "native-api"), side_effect=REVERSIBLE,
         permissions=(PERM_MUSIC_CONTROL,), support="partial",
         limitations="falls back to the artist's top song when the header has no play control"),
    _cap("play_playlist", "Play playlist", "Play a known playlist id.",
         side_effect=REVERSIBLE, permissions=(PERM_MUSIC_CONTROL,)),
    _cap("queue_list", "Queue list", "Current playback queue.",
         output_schema=f"{_SCHEMA}/queue.schema.json"),
    _cap("queue_add", "Queue add", "Add a resolved track or playlist to the queue, deduplicated.",
         side_effect=REVERSIBLE, permissions=(PERM_MUSIC_CONTROL, PERM_MUSIC_LIBRARY_WRITE),
         support="partial",
         limitations="the app needs an active queue context; duplicates are refused by NAVIG"),
    _cap("queue_clear", "Queue clear", "Clear the upcoming queue (destructive).",
         side_effect=DESTRUCTIVE,
         permissions=(PERM_MUSIC_DESTRUCTIVE,), confirmation_required=True,
         support="verified"),
    _cap("queue_remove", "Queue remove", "Remove the playing entry from the queue through "
         "the player menu, verified by the queue/now-playing changing.",
         transports=("cdp",), side_effect=DESTRUCTIVE,
         permissions=(PERM_MUSIC_DESTRUCTIVE,), confirmation_required=True, support="verified",
         limitations="drives the app's own Remove from queue action; needs --yes"),
    _cap("queue_next", "Queue next", "Insert a track right after the current one through a "
         "page row's Play next, verified by queue order.",
         transports=("cdp",), side_effect=REVERSIBLE,
         permissions=(PERM_MUSIC_CONTROL, PERM_MUSIC_LIBRARY_WRITE), support="verified",
         limitations="needs --from <album|playlist>: the app's Play next lives on a row"),
    _cap("library_save", "Save to library", "Save or remove an album/playlist in the library, "
         "verified by the header control's aria-pressed state.",
         transports=("cdp",), side_effect=REVERSIBLE,
         permissions=(PERM_MUSIC_LIBRARY_WRITE,), support="verified",
         limitations="artists use Subscribe (not supported here)"),
    _cap("playlist_create", "Playlist create", "Create a library playlist through Library → "
         "New playlist, verified by the new row.",
         transports=("cdp",), side_effect=REVERSIBLE,
         permissions=(PERM_MUSIC_LIBRARY_WRITE,), support="verified"),
    _cap("playlist_edit", "Playlist edit", "Rename a playlist through its row menu → Edit "
         "playlist, verified by the renamed row.",
         transports=("cdp",), side_effect=REVERSIBLE,
         permissions=(PERM_MUSIC_LIBRARY_WRITE,), support="verified"),
    _cap("playlist_delete", "Playlist delete", "Delete a playlist through its row menu, "
         "verified by the row disappearing (destructive, --yes).",
         transports=("cdp",), side_effect=DESTRUCTIVE,
         permissions=(PERM_MUSIC_DESTRUCTIVE,), confirmation_required=True, support="verified"),
    _cap("playlist_track_add", "Playlist add track", "Add the playing track to a playlist via "
         "the player menu's Save to playlist, verified by the playlist page.",
         transports=("cdp",), side_effect=REVERSIBLE,
         permissions=(PERM_MUSIC_LIBRARY_WRITE,), support="verified",
         limitations="plays the track first — the app's playlist editor acts on playback"),
    _cap("playlist_track_remove", "Playlist remove track", "Remove a track from a playlist via "
         "its row menu, verified by the row disappearing.",
         transports=("cdp",), side_effect=REVERSIBLE,
         permissions=(PERM_MUSIC_LIBRARY_WRITE,), support="verified"),
    _cap("upload_delete", "Delete upload", "Delete an uploaded album/song from Library → "
         "Uploads, verified by the row disappearing (destructive, --yes).",
         transports=("cdp",), side_effect=DESTRUCTIVE,
         permissions=(PERM_MUSIC_DESTRUCTIVE,), confirmation_required=True, support="verified"),
    _cap("playlists_list", "Playlists list", "The operator's library playlists.",
         transports=("cdp",)),
    _cap("playlists_show", "Playlist show", "A playlist's header and tracks.",
         transports=("cdp",)),
    _cap("playlists_play", "Playlist play", "Start a library playlist.",
         transports=("native-api",), side_effect=REVERSIBLE,
         permissions=(PERM_MUSIC_CONTROL,)),
    _cap("library_songs", "Library songs", "The operator's liked songs.",
         transports=("cdp",)),
    _cap("library_search", "Library search", "Filter library listings by text (client-side).",
         transports=("cdp",), support="partial",
         limitations="YouTube Music has no library-local search route; NAVIG filters the "
                     "rendered library rows and says so"),
    _cap("like", "Like", "Like the current track.", side_effect=REVERSIBLE,
         permissions=(PERM_MUSIC_LIBRARY_WRITE,)),
    _cap("unlike", "Unlike", "Remove the like from the current track.", side_effect=REVERSIBLE,
         permissions=(PERM_MUSIC_LIBRARY_WRITE,)),
    # data
    _cap("history", "History", "Observed events and/or the app's rendered history page.",
         transports=("events", "cdp"), support="partial",
         limitations="the app UI shows a paginated history; NAVIG-observed history only "
                     "covers what it actually observed"),
    _cap("watch", "Watch", "Stream normalized playback events as JSONL.",
         transports=("events",), event_types=(
             "track_changed", "playback_started", "playback_paused", "playback_finished",
             "queue_changed", "connection_lost", "connection_restored")),
    _cap("export", "Export", "Export state/history as JSON, JSONL, CSV, Markdown or a "
         "checksummed archive.", transports=("native-api", "cdp", "events")),
    _cap("snapshot", "Snapshot", "One JSON object with app, playback, queue and capabilities.",
         transports=("native-api", "cdp")),
    _cap("screenshot", "Screenshot", "PNG of the YouTube Music page (never the desktop).",
         transports=("cdp",)),
    # transports that do not exist for this app (documented, not invented)
    _cap("system_media_control", "System media control",
         "Control playback through Windows media transport controls.",
         transports=("windows_media",), status=UNSUPPORTED, support="unsupported",
         limitations="no Windows media-session transport exists in this app build; the "
                     "native API is richer and already local"),
    _cap("remote_cloud_api", "Remote cloud API", "Official YouTube Music account API.",
         transports=("official_oauth",), status=UNSUPPORTED, support="unsupported",
         limitations="no official YouTube Music playback API exists; NAVIG does not use "
                     "copied cookies, internal tokens or private endpoints"),
    _cap("android_control", "Android control", "Drive YouTube Music on an Android device.",
         transports=("adb",), status=UNSUPPORTED, support="unsupported",
         limitations="out of scope for the desktop app; navig-mobile would own an ADB transport"),
)


# ── live probing ────────────────────────────────────────────────────────────


@dataclass
class LiveFacts:
    """What the service could actually verify at probe time."""

    installed: bool = False
    running: bool = False
    app_version: str = ""
    api_configured: bool = False
    api_verified: bool = False
    api_auth_required: bool = True
    token_present: bool = False
    token_valid: bool = False
    cdp_verified: bool = False
    cdp_port: int = 0
    api_port: int = 0
    events_available: bool = False
    writes_allowed: bool = True
    destructive_allowed: bool = False
    notes: list[str] = field(default_factory=list)


def _transport_status(facts: LiveFacts) -> tuple[str, str, str]:
    """(status, evidence, limitations) for the native API transport."""
    if not facts.installed:
        return OFFLINE, "executable not found", ""
    if not facts.running:
        return OFFLINE, "no running app process", ""
    if not facts.api_configured:
        return DEGRADED, "app settings expose no api block", "enable the API in the app settings"
    if not facts.api_verified:
        return OFFLINE, f"no verified API answer on 127.0.0.1:{facts.api_port}", ""
    if facts.api_auth_required and not facts.token_present:
        return AUTHENTICATION_REQUIRED, "pairing token missing", ""
    if facts.api_auth_required and facts.token_present and not facts.token_valid:
        return AUTHENTICATION_REQUIRED, "pairing token rejected", "re-run `navig music attach`"
    return AVAILABLE, f"GET / identified YTMDesktop2 Api on 127.0.0.1:{facts.api_port}", ""


def transports(facts: LiveFacts) -> list[TransportDescriptor]:
    api_status, api_evidence, api_limits = _transport_status(facts)
    if not facts.installed:
        cdp_status, cdp_evidence = OFFLINE, "app not installed"
    elif not facts.running:
        cdp_status, cdp_evidence = OFFLINE, "app not running"
    elif not facts.cdp_port:
        cdp_status, cdp_evidence = DEGRADED, "app was started without --remote-debugging-port"
    elif facts.cdp_verified:
        cdp_status, cdp_evidence = AVAILABLE, (
            f"User-Agent YouTubeMusicforDesktop on 127.0.0.1:{facts.cdp_port} + music page ready"
        )
    else:
        cdp_status, cdp_evidence = DEGRADED, (
            f"CDP on 127.0.0.1:{facts.cdp_port} did not answer or was not verified"
        )
    events_status = AVAILABLE if api_status == AVAILABLE else api_status
    engine = _download_engine()
    engine_status = AVAILABLE if engine.available else UNSUPPORTED
    engine_evidence = (
        f"yt-dlp {engine.yt_dlp_version}; ffmpeg + ffprobe on PATH"
        if engine.available
        else "install yt-dlp and FFmpeg to download or ffprobe local files"
    )
    return [
        TransportDescriptor(
            id="native-api",
            family="local_authenticated_api",
            label="App local API (authenticated HTTP/WebSocket)",
            endpoint=f"http://127.0.0.1:{facts.api_port}" if facts.api_port else "",
            priority=1,
            status=api_status,
            verified=api_status == AVAILABLE,
            evidence=api_evidence,
            limitations=api_limits,
        ),
        TransportDescriptor(
            id="cdp",
            family="cdp",
            label="App debug port (Chrome DevTools Protocol, loopback)",
            endpoint=f"http://127.0.0.1:{facts.cdp_port}" if facts.cdp_port else "",
            priority=2,
            status=cdp_status,
            verified=cdp_status == AVAILABLE,
            evidence=cdp_evidence,
            limitations=(
                "read/verify transport: search, library, playlist and history pages; "
                "playback control stays on the native API"
            ),
        ),
        TransportDescriptor(
            id="events",
            family="local_authenticated_api",
            label="Native API event stream (/socket)",
            endpoint=(f"ws://127.0.0.1:{facts.api_port}/socket" if facts.api_port else ""),
            priority=3,
            status=events_status,
            verified=events_status == AVAILABLE and facts.events_available,
            evidence="track:change / track:state pushes on the app's own WebSocket",
            limitations="only events observed while the watcher is connected",
        ),
        TransportDescriptor(
            id="windows-media",
            family="windows_media",
            label="Windows system media transport controls",
            endpoint="",
            priority=9,
            status=UNSUPPORTED,
            evidence="not implemented in the app bridge or NAVIG",
            limitations="native API + CDP already cover control and observation",
        ),
        TransportDescriptor(
            id="official-api",
            family="official_oauth",
            label="Official YouTube Music account API",
            endpoint="",
            priority=10,
            status=UNSUPPORTED,
            evidence="no official playback API exists for this product",
            limitations="NAVIG never uses copied cookies, internal tokens or private endpoints",
        ),
        TransportDescriptor(
            id="local-engine",
            family="local_engine",
            label="Local media engine (yt-dlp + FFmpeg)",
            endpoint="",
            priority=6,
            status=engine_status,
            verified=engine_status == AVAILABLE,
            evidence=engine_evidence,
            limitations=(
                "local files only: downloading needs no app interface; yt-dlp goes stale and "
                "must be updated when the provider changes"
            ),
        ),
    ]


def _download_engine():
    """Probe the local download engine once (yt-dlp + FFmpeg presence)."""
    from .download import engine  # noqa: PLC0415 - breaks a load-time cycle

    return engine()


def _capability_status(
    capability: CapabilityDescriptor,
    facts: LiveFacts,
    transport_rows: dict[str, TransportDescriptor],
) -> tuple[str, str]:
    """Compute one capability's live status. Returns (status, evidence)."""
    if capability.status == UNSUPPORTED:
        return UNSUPPORTED, capability.limitations or "no app interface"
    if capability.id in {"queue_clear", "queue_remove", "playlist_delete", "upload_delete"} \
            and not facts.destructive_allowed:
        return PERMISSION_DENIED, "destructive edits are disabled by NAVIG policy"
    if capability.id in {"status", "doctor", "capabilities", "selftest", "detach"}:
        return AVAILABLE, "local diagnostics"
    engine = _download_engine()
    if capability.id == "download":
        if not engine.available:
            return UNSUPPORTED, "install yt-dlp and FFmpeg to download audio"
        # An explicit --url/--id needs no app interface; query/playlist sources do.
        return AVAILABLE, "local yt-dlp + FFmpeg engine ready (app needed only to resolve a query)"
    if capability.id == "import_local" and not engine.available:
        return UNSUPPORTED, "install FFmpeg/ffprobe to read local audio tags"
    if not facts.installed or not facts.running:
        return OFFLINE, "app is not running"
    if capability.id in {"attach"}:
        return AVAILABLE, "the app exposes /auth/requestcode and /auth/request"
    if capability.id == "export":
        return AVAILABLE, "local diagnostics and the observed-event log"
    if capability.id == "watch":
        if "events" in transport_rows and transport_rows["events"].verified:
            return AVAILABLE, "event stream verified"
        return transport_rows.get("events", transport_rows["native-api"]).status, "event stream follows the API"
    needed = [transport_rows[tid] for tid in capability.transports if tid in transport_rows]
    if not needed:
        return UNSUPPORTED, "no transport implements it"
    statuses = {row.status for row in needed}
    if AVAILABLE in statuses:
        # Verification nuance: a capability whose *read* path needs CDP is degraded when
        # only the native API is available, even though the action itself would run.
        if set(capability.transports) & {"cdp"} and not any(
            row.id == "cdp" and row.verified for row in needed
        ):
            return DEGRADED, "the CDP page is unavailable; native half only"
        if capability.support == "partial" or capability.support == "derived":
            return AVAILABLE, "verified by re-reading app state (see limitations)"
        return AVAILABLE, "transport verified"
    if AUTHENTICATION_REQUIRED in statuses:
        return AUTHENTICATION_REQUIRED, "pair NAVIG with the app first"
    if OFFLINE in statuses:
        return OFFLINE, "no transport answers"
    if DEGRADED in statuses:
        return DEGRADED, "transport present but not fully verified"
    return DEGRADED, "no fully verified transport"


def probe(facts: LiveFacts) -> dict[str, Any]:
    """Build the full capability document. Never claims everything is available."""
    transport_rows = {row.id: row for row in transports(facts)}
    capabilities: list[dict[str, Any]] = []
    for capability in CATALOGUE:
        status, evidence = _capability_status(capability, facts, transport_rows)
        row = capability.as_dict()
        row["status"] = status
        row["evidence"] = evidence or capability.evidence
        capabilities.append(row)
    summary = {status: 0 for status in STATUSES}
    for row in capabilities:
        summary[row["status"]] = summary.get(row["status"], 0) + 1
    selected = next(
        (
            row.id
            for row in sorted(transport_rows.values(), key=lambda item: item.priority)
            if row.status == AVAILABLE
        ),
        "",
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "app": APP_ID,
        "plugin_version": __version__,
        "checked_at": _now(),
        "app_version": facts.app_version,
        "transports": [row.as_dict() for row in transport_rows.values()],
        "transport_selection": {
            "selected": selected,
            "policy": "authenticated native API for control; CDP for reading the app's pages",
            "priority": [
                row.id for row in sorted(transport_rows.values(), key=lambda item: item.priority)
            ],
        },
        "capabilities": capabilities,
        "summary": summary,
        "all_available": summary.get(AVAILABLE, 0) == len(capabilities),
        "notes": list(facts.notes),
    }


def capabilities_by_id() -> dict[str, CapabilityDescriptor]:
    return {capability.id: capability for capability in CATALOGUE}


def _now() -> str:
    from .envelope import utc_now_iso  # noqa: PLC0415 - avoid an import cycle at module load

    return utc_now_iso()
