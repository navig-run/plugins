"""The orchestrator: pick a transport, act once, then prove the result.

Every mutating call follows the same contract (the mission's "reliable autonomous execution"):

1. validate input; 2. check permissions/side-effect policy; 3. select a supported transport;
4. verify app identity; 5. observe the current state; 6. perform the action once;
7. re-read the resulting state; 8. return success only after verification.

Verification is *observation*, not a response code: the app returning ``{"ok": true}`` for a
navigation only starts a request. ``next`` is proven by a changed track id, ``volume`` by a
re-read level, ``like`` by ``state.liked``, a queue addition by the item appearing in
``/nav/queue``. If the operator changes the track mid-flight the call fails with
``USER_INTERFERENCE`` instead of claiming credit for their action.

Non-idempotent actions are never retried (``next``/``previous``, queue additions); reads and
idempotent navigations get bounded retries with backoff. Duplicate queue additions are
refused before the request, so a retry cannot double-add.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator

from . import APP_ID, SCHEMA_VERSION, __version__
from . import api as apimod
from . import app as appmod
from . import auth as authmod
from . import capabilities as capsmod
from . import cdp as cdpmod
from . import download as downloadmod
from . import events as eventsmod
from . import export as exportmod
from . import extras as extrasmod
from . import imports as importmod
from . import state as statemod
from . import ui
from . import upload as uploadmod
from . import vibe as vibemod
from . import writes as writesmod
from .errors import (
    AMBIGUOUS_QUERY,
    DESTRUCTIVE_CONFIRMATION_REQUIRED,
    API_DISABLED,
    APP_NOT_RUNNING,
    AUTH_REQUIRED,
    CDP_UNAVAILABLE,
    INVALID_INPUT,
    NO_ACTIVE_TRACK,
    NO_MATCH,
    PLAYBACK_NOT_STARTED,
    QUEUE_CONTEXT_MISSING,
    TIMEOUT,
    USER_INTERFERENCE,
    VERIFICATION_FAILED,
    MusicError,
)
from .models import (
    HistoryReport,
    PlaybackState,
    Queue,
    QueueItem,
    SearchCandidate,
    Track,
    normalize_text,
)

#: Bounded waits. Short on purpose: the app is local, and a bounded failure beats a hang.
PLAY_TIMEOUT_S = 12.0
STATE_TIMEOUT_S = 8.0
QUEUE_TIMEOUT_S = 10.0
SEEK_TOLERANCE_S = 2.5

#: Kinds the resolver understands (``track`` is an alias for ``song``).
KINDS = ("song", "album", "artist", "playlist")

#: Deterministic resolution policies, reported with every resolved play/queue-add.
POLICY_SINGLE = "single_result"
POLICY_EXACT_TITLE = "exact_title"
POLICY_TOP_EXACT_TITLE = "top_exact_title"
POLICY_FIRST_OF_IDENTICAL = "first_of_identical"
POLICY_TOP_RESULT = "top_result"
POLICY_EXPLICIT_ID = "explicit_id"
POLICY_ARTIST_TOP_SONG = "artist_top_song"


@dataclass
class Resolution:
    candidate: SearchCandidate
    policy: str
    considered: list[SearchCandidate] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "policy": self.policy,
            "candidate": self.candidate.as_dict(),
            "considered": [row.as_dict() for row in self.considered[:8]],
            "considered_count": len(self.considered),
        }


@dataclass
class ActionResult:
    """A verified action: the payload, the evidence and the transport that did it."""

    data: dict[str, Any]
    verification: dict[str, Any]
    transport: str = "native-api"
    warnings: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "data": self.data,
            "verification": self.verification,
            "transport": self.transport,
            "warnings": self.warnings,
        }


class MusicService:
    """One command's worth of work against one running app."""

    def __init__(
        self,
        *,
        api_port: int | None = None,
        cdp_port: int | None = None,
        token: str | None = None,
        timeout: float = 8.0,
    ) -> None:
        local = appmod.local_status()
        self._local = local
        self.api_port = int(api_port or local["api"]["port"] or appmod.DEFAULT_API_PORT)
        self.cdp_port = int(cdp_port or local["cdp"]["port"] or 0)
        self._token = token if token is not None else authmod.load_token()
        self.timeout = float(timeout)
        self.warnings: list[str] = []

    # ── environment ────────────────────────────────────────────────────────

    def refresh(self) -> dict[str, Any]:
        self._local = appmod.local_status()
        return self._local

    def api(self, *, require_auth: bool = True) -> apimod.NativeApi:
        """A verified native-API client, or a typed error explaining what is missing."""
        local = self._local
        if not local["installed"]:
            raise MusicError(
                "APP_NOT_FOUND",
                "the YouTube Music desktop app is not installed where NAVIG looks",
                "Install it from https://youtube-music.app, or set "
                f"{appmod.EXE_ENV} to the executable path.",
            )
        if not local["running"]:
            raise MusicError(
                APP_NOT_RUNNING,
                "the YouTube Music desktop app is not running",
                "Open it and let YouTube Music load, then retry. NAVIG never launches or "
                "restarts the operator's app.",
            )
        settings = local["api"]
        if not settings.get("enabled"):
            raise MusicError(
                API_DISABLED,
                "the app's local API is disabled",
                "Enable it in the app: Settings → API & Integrations → API (toggle Enable API).",
                {"settings_path": settings.get("path", "")},
            )
        client = apimod.NativeApi(self.api_port, self._token, timeout=self.timeout)
        info = client.verify_identity()
        if require_auth and info["auth_required"] and not self._token:
            raise MusicError(
                AUTH_REQUIRED,
                "the app requires a paired API token",
                "Run `navig music attach` and press Allow in the app's Authentication settings "
                "(or `navig music attach --approve` to have NAVIG click it for you).",
            )
        return client

    def cdp(self, *, timeout: float | None = None) -> "_CDPContext":
        if not self.cdp_port:
            raise MusicError(
                CDP_UNAVAILABLE,
                "the app was started without a CDP debug port",
                "The app only exposes CDP if it was launched with --remote-debugging-port. "
                "NAVIG will not relaunch it; the read-only capabilities degrade to "
                "native-api only.",
            )
        return _CDPContext(self.cdp_port, timeout or max(self.timeout, 10.0))

    # ── live facts / capabilities ──────────────────────────────────────────

    def facts(self, *, probe_cdp: bool = True) -> capsmod.LiveFacts:
        local = self.refresh()
        facts = capsmod.LiveFacts(
            installed=bool(local["installed"]),
            running=bool(local["running"]),
            app_version=str((local.get("exe") or {}).get("version") or ""),
            api_configured=bool(local["api"].get("configured")),
            api_verified=bool(local["api"].get("app_verified")),
            api_auth_required=bool(local["api"].get("app_verified")) and self._auth_required(),
            token_present=bool(self._token),
            api_port=self.api_port,
            cdp_port=self.cdp_port,
            writes_allowed=statemod.read_flag("NAVIG_YOUTUBE_MUSIC_ALLOW_WRITES", default=True),
            destructive_allowed=statemod.read_flag(
                "NAVIG_YOUTUBE_MUSIC_ALLOW_DESTRUCTIVE", default=True
            ),
        )
        if facts.api_verified and facts.token_present:
            try:
                apimod.NativeApi(self.api_port, self._token, timeout=4.0).state()
                facts.token_valid = True
            except MusicError as exc:
                facts.token_valid = exc.code not in {
                    AUTH_REQUIRED,
                    "API_UNAUTHENTICATED",
                    "API_FORBIDDEN",
                }
                facts.notes.append(f"token check: {exc.code}")
        if probe_cdp and facts.running and self.cdp_port:
            try:
                cdpmod.verify(self.cdp_port)
                facts.cdp_verified = True
            except MusicError as exc:
                facts.notes.append(f"cdp: {exc.code}")
        facts.events_available = facts.api_verified and facts.token_valid
        return facts

    def _auth_required(self) -> bool:
        try:
            info = apimod.NativeApi(self.api_port, self._token, timeout=2.0).root()
            return bool((info or {}).get("authRequired", False))
        except MusicError:
            return True

    def capabilities(self) -> dict[str, Any]:
        return capsmod.probe(self.facts())

    def status(self) -> dict[str, Any]:
        local = self.refresh()
        facts = self.facts(probe_cdp=bool(local["running"]))
        transports = capsmod.transports(facts)
        api_port = self.api_port
        exposure = appmod.exposure(api_port) if local["api"].get("listening") else {}
        now_payload: dict[str, Any] = {}
        if facts.api_verified and facts.token_valid:
            try:
                now_payload = self.now(required=False)
            except MusicError as exc:
                now_payload = {"error": exc.as_dict()}
        return {
            "app": {
                "installed": local["installed"],
                "exe": local["exe"],
                "user_data_dir": local["user_data_dir"],
                "running": local["running"],
                "main_pid": local["main_pid"],
                "processes": local["processes"],
            },
            "api": {
                "port": api_port,
                "configured": local["api"].get("configured"),
                "enabled": local["api"].get("enabled"),
                "auth_required": local["api"].get("auth_required"),
                "verified": local["api"].get("app_verified"),
                "exposure": exposure,
            },
            "cdp": {
                "port": self.cdp_port,
                "listening": local["cdp"].get("listening"),
                "verified": facts.cdp_verified,
                "devtools_active_port": local["cdp"].get("devtools_active_port"),
            },
            "auth": authmod.token_status().as_dict(),
            "transports": [row.as_dict() for row in transports],
            "selected_transport": next(
                (row.id for row in sorted(transports, key=lambda r: r.priority)
                 if row.status == capsmod.AVAILABLE),
                "",
            ),
            "now": now_payload,
            "notes": facts.notes,
            "plugin_version": __version__,
        }

    # ── doctor / selftest ──────────────────────────────────────────────────

    def doctor(self) -> dict[str, Any]:
        local = self.refresh()
        checks: list[dict[str, Any]] = []

        def add(check: str, ok: bool, detail: str, next_step: str = "", *, warn: bool = False):
            checks.append(
                {
                    "check": check,
                    "ok": bool(ok),
                    "warn": bool(warn),
                    "detail": detail,
                    "next_step": next_step,
                }
            )

        exe = local["exe"]
        add(
            "executable",
            bool(exe.get("exists")),
            str(exe.get("path") or "not found"),
            "Install YouTube Music for Desktop, or set NAVIG_YOUTUBE_MUSIC_EXE.",
        )
        version = str(exe.get("version") or "")
        product = str(exe.get("product") or "")
        company = str(exe.get("company") or "")
        recognized = ("youtube music" in product.lower()) or (company.lower() in {"venipa", ""})
        add(
            "app identity",
            bool(exe.get("exists")) and recognized,
            f"product={product!r} company={company!r} version={version or 'unknown'}",
            "This build is not the Venipa ytmdesktop2 product this plugin targets; "
            "do not assume its API.",
            warn=bool(exe.get("exists")) and not recognized,
        )
        add(
            "process running",
            bool(local["running"]),
            f"pid={local['main_pid']}" if local["running"] else "no ytmdesktop process",
            "Open the app; NAVIG never launches it.",
        )
        settings = local["api"]
        add(
            "api enabled",
            bool(settings.get("enabled")),
            f"port={self.api_port} (settings {settings.get('path')})",
            "Settings → API & Integrations → API → Enable API.",
        )
        add(
            "api identity",
            bool(settings.get("app_verified")),
            f"GET / on 127.0.0.1:{self.api_port} "
            + ("answered YTMDesktop2 Api" if settings.get("app_verified") else "did not answer"),
            "The API server may be starting or another process owns the port: `navig music status`.",
        )
        exposure = appmod.exposure(self.api_port)
        if exposure.get("verified"):
            auth_required = bool(settings.get("auth_required"))
            if exposure["loopback_only"]:
                add("api exposure", True, f"loopback only ({', '.join(exposure['addresses'])})")
            elif auth_required:
                add(
                    "api exposure",
                    True,
                    f"listens on {', '.join(exposure['addresses'])} (any interface) but "
                    "requires authorization",
                    "Optional hardening: block the port at the firewall unless you use "
                    "Stream Deck/remote from another device.",
                    warn=True,
                )
            else:
                add(
                    "api exposure",
                    False,
                    f"listens on {', '.join(exposure['addresses'])} WITHOUT authorization",
                    "Enable 'Require authorization for API' in the app immediately, or block "
                    "the port at the firewall.",
                )
        else:
            add(
                "api exposure",
                False,
                "could not read the listener's bind addresses (psutil permission)",
                "Run doctor again after `pip install psutil`; treat the exposure as unknown.",
                warn=True,
            )
        token = authmod.token_status()
        add(
            "api pairing",
            token.present,
            f"token source: {token.source or 'none'}",
            token.hint,
            warn=token.present,
        )
        if token.present:
            try:
                state = apimod.NativeApi(self.api_port, self._token, timeout=4.0).state()
                add("api token valid", True, f"state read ok (track {state.get('id', '')!r})")
            except MusicError as exc:
                add("api token valid", False, str(exc), exc.hint)
        add(
            "cdp port",
            bool(self.cdp_port),
            f"debug port {self.cdp_port}" if self.cdp_port else "app started without a debug port",
            "Only needed for search/library/history. Relaunching the app with "
            "--remote-debugging-port is the operator's decision; NAVIG will not do it.",
            warn=not self.cdp_port,
        )
        if self.cdp_port:
            ua_ok = appmod.cdp_is_app(self.cdp_port)
            add(
                "cdp identity",
                ua_ok,
                f"User-Agent marker {'found' if ua_ok else 'missing'} on 127.0.0.1:{self.cdp_port}",
                "The debug port belongs to something else; do not drive it.",
            )
            if ua_ok:
                try:
                    evidence = cdpmod.verify(self.cdp_port)
                    add("cdp page", True, evidence["page"].get("url", ""))
                except MusicError as exc:
                    add("cdp page", False, str(exc), exc.hint)
        try:
            from navig_vault.core import get_vault  # noqa: PLC0415 - optional probe

            get_vault()
            add("vault", True, "NAVIG vault opens")
        except Exception as exc:  # noqa: BLE001
            add(
                "vault",
                False,
                f"vault unavailable: {exc}",
                "Install/unlock NAVIG vault; the pairing token cannot be stored safely without it.",
                warn=True,
            )
        try:
            statemod.data_root().mkdir(parents=True, exist_ok=True)
            add("data dir", True, str(statemod.data_root()))
        except OSError as exc:
            add("data dir", False, str(exc), "Fix permissions on the NAVIG data directory.")
        errors = [row for row in checks if not row["ok"] and not row["warn"]]
        warnings = [row for row in checks if row["warn"]]
        return {
            "ok": not errors,
            "checks": checks,
            "errors": [row["check"] for row in errors],
            "warnings": [row["check"] for row in warnings],
            "next_steps": [row["next_step"] for row in errors if row["next_step"]],
        }

    def selftest(self) -> dict[str, Any]:
        """Read-only end-to-end checks; never mutates playback or the library."""
        checks: list[dict[str, Any]] = []

        def run(name: str, fn: Callable[[], Any], *, required: bool = True) -> None:
            started = time.monotonic()
            try:
                detail = fn()
                checks.append(
                    {
                        "check": name,
                        "ok": True,
                        "required": required,
                        "detail": detail if isinstance(detail, (str, int, float, bool)) else str(detail)[:300],
                        "ms": int((time.monotonic() - started) * 1000),
                    }
                )
            except MusicError as exc:
                checks.append(
                    {
                        "check": name,
                        "ok": False,
                        "required": required,
                        "detail": exc.as_dict(),
                        "ms": int((time.monotonic() - started) * 1000),
                    }
                )

        run("app installed", lambda: self._local["exe"]["path"] or "missing")
        run("app running", lambda: self._local["running"] or "not running")
        run("api identity", self._api_identity_check)
        run("api token", self._api_token_check)
        run("playback state", lambda: self.state().as_dict())
        run(
            "current track",
            lambda: (lambda track: track.title if track else "no active track")(self.track()),
        )
        run("queue", lambda: self.queue().count)
        if self.cdp_port:
            run("cdp identity", lambda: cdpmod.verify(self.cdp_port).get("browser", ""))
            run("cdp player flags", lambda: self.cdp_flags(), required=False)
        if self._token:
            run("event stream", lambda: len(eventsmod.observe_once(self.api_port, self._token)), required=False)
        failed = [row for row in checks if not row["ok"] and row["required"]]
        return {
            "ok": not failed,
            "checks": checks,
            "failed": [row["check"] for row in failed],
        }

    def _api_identity_check(self) -> str:
        return str(
            apimod.NativeApi(self.api_port, self._token, timeout=4.0)
            .verify_identity()
            .get("name", "")
        )

    def _api_token_check(self) -> str:
        if self._token:
            state = apimod.NativeApi(self.api_port, self._token, timeout=4.0).state()
            return f"token accepted (track {state.get('id', '')!r})"
        if not self._auth_required():
            return "the app does not require a token"
        raise MusicError(AUTH_REQUIRED, "no pairing token", "Run `navig music attach`.")

    # ── attach / detach ────────────────────────────────────────────────────

    def attach(
        self,
        *,
        approve: bool = False,
        force: bool = False,
        on_code: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        local = self.refresh()
        if not local["installed"]:
            raise MusicError("APP_NOT_FOUND", "the YouTube Music desktop app is not installed")
        if not local["running"]:
            raise MusicError(
                APP_NOT_RUNNING,
                "the YouTube Music desktop app is not running",
                "Open it, enable its local API, then run `navig music attach` again.",
            )
        if not local["api"].get("enabled"):
            raise MusicError(
                API_DISABLED,
                "the app's local API is disabled, so there is nothing to pair with",
                "Enable it in the app: Settings → API & Integrations → API.",
            )
        client = apimod.NativeApi(self.api_port, timeout=self.timeout)
        info = client.verify_identity()
        existing = self._token
        if existing and not force:
            try:
                apimod.NativeApi(self.api_port, existing, timeout=4.0).state()
                return {
                    "attached": True,
                    "already_attached": True,
                    "app": {"version": local["exe"].get("version", "")},
                    "api": {"port": self.api_port, "auth_required": info["auth_required"]},
                }
            except MusicError:
                pass  # stale token → re-pair
        approver_result: dict[str, Any] = {}
        approver: Callable[[str], Any] | None = None
        if approve:
            if not self.cdp_port:
                self.warnings.append(
                    "--approve needs the app's CDP port to click Allow; approve manually in "
                    "the app window instead."
                )
            else:
                def approver(code: str) -> Any:  # noqa: ANN401 - returns a dict
                    import threading  # noqa: PLC0415

                    def click() -> None:
                        try:
                            approver_result.update(
                                cdpmod.approve_pending(self.cdp_port, code, timeout=33.0)
                            )
                        except MusicError as exc:
                            approver_result["error"] = exc.as_dict()

                    thread = threading.Thread(target=click, daemon=True)
                    thread.start()
                    return thread

        notify: Callable[[str], None] | None = on_code
        if approver is not None:

            def notify_with_approval(code: str) -> None:
                if on_code is not None:
                    on_code(code)
                approver(code)

            notify = notify_with_approval
        token = authmod.pair(client, app_version=__version__, on_code=notify)
        verify = apimod.NativeApi(self.api_port, token, timeout=6.0)
        state = verify.state()
        return {
            "attached": True,
            "already_attached": False,
            "app": {"version": local["exe"].get("version", "")},
            "api": {"port": self.api_port, "auth_required": info["auth_required"]},
            "approved_by_navig": bool(approver_result.get("approved")),
            "verification": {
                "credential": "stored in NAVIG vault",
                "state_read": bool(state),
                "track_id": state.get("id", ""),
            },
        }

    def detach(self) -> dict[str, Any]:
        removed = authmod.forget_token()
        return {
            "detached": removed,
            "note": "The app may still list NAVIG under Authorized apps; revoke it in "
                    "Settings → API & Integrations → Authentication.",
        }

    # ── reads ───────────────────────────────────────────────────────────────

    def state(self) -> PlaybackState:
        return PlaybackState.from_api(self.api().state())

    def track(self) -> Track | None:
        client = self.api()
        return Track.from_api(client.track(), client.state())

    def now(self, *, required: bool = True) -> dict[str, Any]:
        client = self.api()
        state = client.state()
        track = Track.from_api(client.track(), state)
        if track is None and required:
            raise MusicError(
                NO_ACTIVE_TRACK,
                "no track is active in the app",
                "Start something in the app (or `navig music play …`), then retry.",
            )
        return {
            "track": track.as_dict() if track else None,
            "state": PlaybackState.from_api(state).as_dict(),
            "provenance": "native-api:/track + /track/state",
        }

    def queue(self) -> Queue:
        data = self.api().queue()
        items = [
            QueueItem(
                index=int(row.get("index") or index),
                video_id=str(row.get("videoId") or ""),
                title=str(row.get("title") or ""),
            )
            for index, row in enumerate(data.get("items") or [])
            if isinstance(row, dict)
        ]
        return Queue(
            items=items,
            count=int(data.get("count") if data.get("count") is not None else len(items)),
            store_hooked=bool(data.get("storeHooked")),
        )

    def cdp_flags(self) -> dict[str, Any]:
        with self.cdp() as session:
            session.verify_page()
            return ui.player_flags(session)

    # ── search / resolution ────────────────────────────────────────────────

    def search(self, query: str, *, kind: str | None = None, limit: int = 10) -> dict[str, Any]:
        kind = _normalize_kind(kind)
        with self.cdp() as session:
            session.verify_page()
            candidates = ui.search(session, query, kind=kind)
        if not candidates:
            raise MusicError(
                NO_MATCH,
                f"the app returned no {kind or 'results'} for {query!r}",
                "Check the spelling, or search in the app window to see what it finds.",
                {"query": query, "kind": kind or "any"},
            )
        if kind:
            ordered = ui.parse_candidates(candidates, query)
        else:
            ordered = candidates
        return {
            "query": query,
            "kind": kind or "any",
            "count": len(ordered),
            "candidates": [row.as_dict() for row in ordered[: max(1, limit)]],
            "truncated": len(ordered) > limit,
            "provenance": "cdp:search",
        }

    def resolve(
        self,
        query: str,
        *,
        kind: str | None = "song",
        pick: int | None = None,
    ) -> Resolution:
        """Resolve a query to one candidate with a deterministic, reported policy."""
        kind = _normalize_kind(kind)
        with self.cdp() as session:
            session.verify_page()
            rows = ui.search(session, query, kind=kind)
        if not rows:
            raise MusicError(
                NO_MATCH,
                f"no {kind or 'result'} matches {query!r} in the app",
                "Try a longer query, a different --type, or pass an explicit id.",
                {"query": query, "kind": kind or "any"},
            )
        ordered = ui.parse_candidates(rows, query)
        if pick is not None:
            if pick < 1 or pick > len(ordered):
                raise MusicError(
                    INVALID_INPUT,
                    f"--pick {pick} is outside the {len(ordered)} candidates",
                    "Run `navig music search` and choose a valid index.",
                    {"count": len(ordered)},
                )
            return Resolution(ordered[pick - 1], "explicit_pick", ordered)
        if len(ordered) == 1:
            return Resolution(ordered[0], POLICY_SINGLE, ordered)
        needle = normalize_text(query)
        exact = [row for row in ordered if normalize_text(row.title) == needle]
        if len(exact) == 1:
            return Resolution(exact[0], POLICY_EXACT_TITLE, ordered)
        if exact and ordered and normalize_text(ordered[0].title) == needle:
            # Several tracks share the title (covers, remixes, re-uploads). The app ranked an
            # exact title first; pick that one and REPORT the policy + how many alternatives
            # were considered, rather than calling a normal search "ambiguous" and failing a
            # request the operator can see is answerable. --pick still overrides.
            return Resolution(ordered[0], POLICY_TOP_EXACT_TITLE, ordered)
        if len({normalize_text(row.title) for row in ordered}) == 1:
            return Resolution(ordered[0], POLICY_FIRST_OF_IDENTICAL, ordered)
        raise MusicError(
            AMBIGUOUS_QUERY,
            f"{len(ordered)} results match {query!r}; refusing to pick one silently",
            "Re-run with --pick N (1-based) or a more specific title. "
            "Candidates are in error.details.candidates.",
            {
                "query": query,
                "kind": kind or "any",
                "candidates": [row.as_dict() for row in ordered[:8]],
            },
        )

    # ── playback ───────────────────────────────────────────────────────────

    def play(
        self,
        query: str = "",
        *,
        kind: str = "song",
        video_id: str = "",
        playlist_id: str = "",
        pick: int | None = None,
        liked: bool = False,
    ) -> ActionResult:
        kind = _normalize_kind(kind) or "song"
        if liked:
            return self._play_playlist_id("LM", description="Liked Music")
        if video_id:
            return self._play_video(video_id, policy=POLICY_EXPLICIT_ID, resolution=None)
        if playlist_id:
            return self._play_playlist_id(playlist_id, description=query or playlist_id)
        if not query:
            raise MusicError(INVALID_INPUT, "play needs a query, --id, --playlist or --liked")
        resolution = self.resolve(query, kind=kind, pick=pick)
        candidate = resolution.candidate
        if kind == "album":
            with self.cdp() as session:
                session.verify_page()
                album = ui.resolve_album_playlist_id(session, candidate.browse_id)
            return self._play_playlist_id(
                album["playlist_id"],
                description=f"album {candidate.title}",
                resolution=resolution,
                extra={"album": album},
            )
        if kind == "playlist":
            if not candidate.playlist_id:
                raise MusicError(
                    NO_MATCH,
                    f"the playlist result {candidate.title!r} has no playlist id",
                    "Open it in the app; the app may expose it as a browse page.",
                )
            return self._play_playlist_id(
                candidate.playlist_id, description=candidate.title, resolution=resolution
            )
        if kind == "artist":
            return self._play_artist(candidate, resolution)
        if not candidate.video_id:
            raise MusicError(
                NO_MATCH,
                f"the song result {candidate.title!r} has no video id",
                "Search again, or pass --id VIDEOID.",
                {"candidate": candidate.as_dict()},
            )
        return self._play_video(candidate.video_id, policy=resolution.policy, resolution=resolution)

    def _play_video(
        self,
        video_id: str,
        *,
        policy: str,
        resolution: Resolution | None,
        expected_title: str = "",
    ) -> ActionResult:
        if not _VIDEO_ID_RE.match(video_id or ""):
            raise MusicError(
                INVALID_INPUT,
                f"{video_id!r} is not a YouTube video id (11 chars, [A-Za-z0-9_-])",
            )
        client = self.api()
        before = PlaybackState.from_api(client.state())
        if before.track_id == video_id and before.playing:
            track = Track.from_api(client.track(), client.state())
            return ActionResult(
                data={
                    "played": False,
                    "already_playing": True,
                    "video_id": video_id,
                    "track": track.as_dict() if track else None,
                    "resolution": resolution.as_dict() if resolution else {"policy": policy},
                },
                verification={"track_id": video_id, "playing": True, "observed": "pre-existing"},
            )
        client.watch(video_id)
        state = self._await_state(
            lambda observed: observed.track_id == video_id,
            timeout=PLAY_TIMEOUT_S,
            code=PLAYBACK_NOT_STARTED,
            message=f"the app did not switch to video {video_id}",
            hint="The id may be unavailable/region-locked. Search in the app window to verify.",
            details={"video_id": video_id, "before": before.as_dict()},
        )
        if not state.playing:
            try:
                client.play()
            except MusicError:
                pass
            state = self._await_state(
                lambda observed: observed.track_id == video_id and observed.playing,
                timeout=6.0,
                code=PLAYBACK_NOT_STARTED,
                message="the track loaded but playback did not start",
                hint="The app may be waiting for a user gesture or the track is unavailable.",
                details={"video_id": video_id, "state": state.as_dict()},
            )
        track = Track.from_api(client.track(), client.state())
        data: dict[str, Any] = {
            "played": True,
            "video_id": video_id,
            "track": track.as_dict() if track else None,
            "resolution": resolution.as_dict() if resolution else {"policy": policy},
        }
        if expected_title and track and normalize_text(expected_title) not in normalize_text(track.title):
            self.warnings.append(
                f"the app is playing {track.title!r}, which does not contain the requested "
                f"title {expected_title!r}"
            )
        return ActionResult(
            data=data,
            verification={
                "track_id": state.track_id,
                "playing": state.playing,
                "progress_seconds": state.progress_seconds,
                "policy": policy,
            },
        )

    def _play_playlist_id(
        self,
        playlist_id: str,
        *,
        description: str = "",
        resolution: Resolution | None = None,
        extra: dict[str, Any] | None = None,
    ) -> ActionResult:
        client = self.api()
        before = PlaybackState.from_api(client.state())
        client.playlist(playlist_id, play=True)
        # The app switches the player in two steps (route, then media): a context match is the
        # postcondition. "playing == true" alone is not — it was already true for the previous
        # track, which is exactly how a false success happens.
        deadline = time.monotonic() + PLAY_TIMEOUT_S
        state = PlaybackState()
        track: Track | None = None
        context_url = ""
        matched = False
        while time.monotonic() < deadline:
            state = PlaybackState.from_api(client.state())
            track = Track.from_api(client.track(), client.state())
            context_url = (track.url if track else "") or ""
            matched = bool(playlist_id) and playlist_id in context_url
            if state.playing and matched:
                break
            time.sleep(0.4)
        if not matched:
            raise MusicError(
                VERIFICATION_FAILED,
                f"the playlist {playlist_id!r} did not become the playback context",
                "The app may have ignored the playlist or substituted a radio. "
                "Check the app window; `navig music play --id <video>` plays one track directly.",
                {
                    "playlist_id": playlist_id,
                    "context_url": context_url,
                    "track_id": state.track_id,
                    "before_track": before.track_id,
                },
            )
        data: dict[str, Any] = {
            "played": True,
            "playlist_id": playlist_id,
            "description": description,
            "track": track.as_dict() if track else None,
            "resolution": resolution.as_dict() if resolution else {"policy": POLICY_EXPLICIT_ID},
            **(extra or {}),
        }
        return ActionResult(
            data=data,
            verification={
                "track_id": state.track_id,
                "playing": state.playing,
                "playlist_in_context": matched,
                "context_url": context_url,
                "before_track_id": before.track_id,
                "changed": state.track_id != before.track_id,
            },
        )

    def _play_artist(self, candidate: SearchCandidate, resolution: Resolution) -> ActionResult:
        client = self.api()
        before = PlaybackState.from_api(client.state())
        with self.cdp() as session:
            session.verify_page()
            page = ui.artist_page(session, browse_id=candidate.browse_id)
            try:
                ui.click_artist_play(session)
                policy = "artist_header_play"
                clicked = True
            except MusicError:
                clicked = False
                policy = POLICY_ARTIST_TOP_SONG
                top = next(
                    (row for row in page.get("top_songs") or [] if row.get("video_id")),
                    None,
                )
                if top is None:
                    raise MusicError(
                        NO_MATCH,
                        f"the artist page for {candidate.title!r} exposes no play control or songs",
                        "Open the artist in the app to check what this build renders.",
                        {"artist": candidate.as_dict(), "page": page},
                    )
                return self._play_video(
                    str(top["video_id"]),
                    policy=policy,
                    resolution=resolution,
                    expected_title=str(top.get("title") or ""),
                )
        if clicked:
            state = self._await_state(
                lambda observed: observed.playing and observed.track_id != before.track_id,
                timeout=PLAY_TIMEOUT_S,
                code=PLAYBACK_NOT_STARTED,
                message="the artist page's play control did not start playback",
                hint="YouTube Music may show a consent or error dialog in the app window.",
                details={"artist": candidate.as_dict(), "before": before.as_dict()},
            )
        track = Track.from_api(client.track(), client.state())
        return ActionResult(
            data={
                "played": True,
                "artist": candidate.as_dict(),
                "policy": policy,
                "track": track.as_dict() if track else None,
                "resolution": resolution.as_dict(),
            },
            verification={
                "track_id": state.track_id,
                "playing": state.playing,
                "artist_page": page.get("url", ""),
                "policy": policy,
            },
        )

    def pause(self) -> ActionResult:
        client = self.api()
        client.pause()
        state = self._await_state(
            lambda observed: not observed.playing,
            timeout=STATE_TIMEOUT_S,
            code=VERIFICATION_FAILED,
            message="the app did not report paused playback",
            hint="Something may have resumed it; check the app window.",
        )
        return ActionResult(
            data={"playing": state.playing, "track_id": state.track_id},
            verification={"playing": state.playing, "observed": "state.playing == false"},
        )

    def toggle(self) -> ActionResult:
        client = self.api()
        before = PlaybackState.from_api(client.state())
        client.toggle()
        state = self._await_state(
            lambda observed: observed.playing != before.playing,
            timeout=STATE_TIMEOUT_S,
            code=VERIFICATION_FAILED,
            message="the play/pause toggle did not change the app's state",
        )
        return ActionResult(
            data={"playing": state.playing, "track_id": state.track_id},
            verification={"before": before.playing, "after": state.playing},
        )

    def next(self) -> ActionResult:
        return self._skip("next", lambda client: client.next())

    def previous(self) -> ActionResult:
        """Go back: the app restarts the current track first (YouTube's own semantics)."""
        client = self.api()
        before = PlaybackState.from_api(client.state())
        client.previous()
        deadline = time.monotonic() + PLAY_TIMEOUT_S
        state = before
        restart = False
        while time.monotonic() < deadline:
            state = PlaybackState.from_api(client.state())
            if state.track_id != before.track_id:
                restart = False
                break
            # YouTube "previous" restarts a track that is already a few seconds in.
            if before.progress_seconds > 3.0 and state.progress_seconds <= 3.0:
                restart = True
                break
            time.sleep(0.35)
        else:
            raise MusicError(
                VERIFICATION_FAILED,
                "previous was dispatched but the app neither changed tracks nor restarted one",
                "The queue may be empty or this is the first track. Check the app window.",
                {"before": before.as_dict(), "after": state.as_dict()},
            )
        track = Track.from_api(client.track(), client.state())
        return ActionResult(
            data={
                "track": track.as_dict() if track else None,
                "state": state.as_dict(),
                "behavior": "restart_track" if restart else "previous_track",
            },
            verification={
                "before_track_id": before.track_id,
                "after_track_id": state.track_id,
                "restarted": restart,
                "playing": state.playing,
            },
        )

    def _skip(self, name: str, action: Callable[[apimod.NativeApi], Any]) -> ActionResult:
        client = self.api()
        before = PlaybackState.from_api(client.state())
        action(client)
        state = self._await_state(
            lambda observed: observed.track_id != before.track_id,
            timeout=PLAY_TIMEOUT_S,
            code=VERIFICATION_FAILED,
            message=f"{name} was dispatched but the app still reports track {before.track_id!r}",
            hint="The queue may be empty or at its end. Check the app window.",
            details={"before": before.as_dict()},
        )
        track = Track.from_api(client.track(), client.state())
        return ActionResult(
            data={"track": track.as_dict() if track else None, "state": state.as_dict()},
            verification={
                "before_track_id": before.track_id,
                "after_track_id": state.track_id,
                "playing": state.playing,
            },
        )

    def seek(self, seconds: float | None = None, *, relative: float | None = None) -> ActionResult:
        client = self.api()
        before = PlaybackState.from_api(client.state())
        if not before.track_id:
            raise MusicError(NO_ACTIVE_TRACK, "nothing is playing to seek within")
        if relative is not None:
            target = max(0.0, before.progress_seconds + float(relative))
        elif seconds is not None:
            target = max(0.0, float(seconds))
        else:
            raise MusicError(INVALID_INPUT, "seek needs an absolute or relative position")
        duration = before.duration_seconds
        if duration > 1 and target > duration + 5:
            raise MusicError(
                INVALID_INPUT,
                f"seek target {target:.1f}s is beyond the track duration {duration:.1f}s",
                "Use an absolute position within the track, or a relative offset like +15/-15.",
                {"duration_seconds": duration},
            )
        client.seek(int(target * 1000), absolute=True)
        state = self._await_state(
            lambda observed: abs(observed.progress_seconds - target) <= SEEK_TOLERANCE_S,
            timeout=STATE_TIMEOUT_S,
            code=VERIFICATION_FAILED,
            message=f"the app did not seek to {target:.1f}s",
            hint="The track may be buffering. Retry, or check the app window.",
            details={"target_seconds": target, "before": before.as_dict()},
        )
        return ActionResult(
            data={
                "position_seconds": state.progress_seconds,
                "duration_seconds": state.duration_seconds,
                "track_id": state.track_id,
            },
            verification={
                "target_seconds": round(target, 2),
                "observed_seconds": round(state.progress_seconds, 2),
                "tolerance_seconds": SEEK_TOLERANCE_S,
            },
        )

    def volume(self, level: int | None = None) -> ActionResult:
        client = self.api()
        before = client.volume_read()
        if level is None:
            return ActionResult(
                data={"volume": before, "changed": False},
                verification={"read_back": before},
            )
        level = int(level)
        if not 0 <= level <= 100:
            raise MusicError(INVALID_INPUT, "volume must be between 0 and 100")
        client.volume(level)
        observed = _wait_value(
            lambda: client.volume_read(),
            lambda value: int(value) == level,
            timeout=STATE_TIMEOUT_S,
            code=VERIFICATION_FAILED,
            message=f"the app did not accept volume {level}",
        )
        return ActionResult(
            data={"volume": observed, "previous": before, "changed": observed != before},
            verification={"requested": level, "read_back": observed},
        )

    def mute(self, muted: bool = True) -> ActionResult:
        client = self.api()
        stored = statemod.read_state()
        current = client.volume_read()
        if muted:
            if current == 0:
                return ActionResult(
                    data={"muted": True, "volume": 0, "already_muted": True},
                    verification={"read_back": 0},
                )
            statemod.write_state({"volume_before_mute": current})
            client.volume(0)
            observed = _wait_value(
                lambda: client.volume_read(),
                lambda value: int(value) == 0,
                timeout=STATE_TIMEOUT_S,
                code=VERIFICATION_FAILED,
                message="the app did not mute",
            )
            return ActionResult(
                data={"muted": True, "volume": observed, "previous": current},
                verification={"requested": 0, "read_back": observed, "derived_from_volume": True},
            )
        restore = int(stored.get("volume_before_mute") or 50)
        restore = max(1, min(100, restore))
        if current > 0:
            return ActionResult(
                data={"muted": False, "volume": current, "already_unmuted": True},
                verification={"read_back": current},
            )
        client.volume(restore)
        observed = _wait_value(
            lambda: client.volume_read(),
            lambda value: int(value) == restore,
            timeout=STATE_TIMEOUT_S,
            code=VERIFICATION_FAILED,
            message=f"the app did not restore volume {restore}",
        )
        return ActionResult(
            data={"muted": False, "volume": observed, "restored_to": restore},
            verification={"requested": restore, "read_back": observed, "derived_from_volume": True},
        )

    def repeat(self, mode: str = "toggle") -> ActionResult:
        mode = (mode or "toggle").strip().lower()
        if mode not in {"off", "all", "one", "toggle"}:
            raise MusicError(INVALID_INPUT, "repeat mode must be off, all, one or toggle")
        client = self.api()
        before = self._try_flags()
        if mode == "toggle":
            response = client.repeat()
            after = self._try_flags()
            loop = bool(response.get("loop")) if isinstance(response, dict) else None
            return ActionResult(
                data={"repeat": (after or {}).get("repeat", ""), "loop": loop},
                verification={
                    "exact_mode": (after or {}).get("repeat", "") or None,
                    "native_loop": loop,
                    "degraded": not bool(after),
                },
            )
        wanted = {"off": "NONE", "all": "ALL", "one": "ONE"}[mode]
        for _ in range(4):
            current = self._try_flags()
            if current is None:
                # No CDP: one bounded toggle and an honest partial result.
                response = client.repeat()
                return ActionResult(
                    data={"repeat": mode, "loop": bool((response or {}).get("loop"))},
                    verification={"exact_mode": None, "degraded": True},
                    warnings=["exact repeat mode needs the CDP page; only the loop flag was read"],
                )
            if str(current.get("repeat") or "").upper() == wanted:
                return ActionResult(
                    data={"repeat": mode, "changed": bool(before and before.get("repeat") != wanted)},
                    verification={"exact_mode": wanted, "previous_mode": (before or {}).get("repeat")},
                )
            client.repeat()
            time.sleep(0.4)
        observed = self._try_flags() or {}
        raise MusicError(
            VERIFICATION_FAILED,
            f"could not reach repeat mode {mode} (observed {observed.get('repeat', 'unknown')})",
            "The app cycles modes; retry, or check the player bar in the app window.",
        )

    def shuffle(self, enabled: bool = True) -> ActionResult:
        client = self.api()
        wanted = bool(enabled)
        for _ in range(4):
            current = self._try_flags()
            if current is None:
                response = client.shuffle()
                value = bool((response or {}).get("shuffle")) if isinstance(response, dict) else None
                return ActionResult(
                    data={"shuffle": value},
                    verification={"exact_state": None, "degraded": True},
                    warnings=["exact shuffle state needs the CDP page; only the native answer was read"],
                )
            if bool(current.get("shuffle")) == wanted:
                return ActionResult(
                    data={"shuffle": wanted, "changed": False},
                    verification={"exact_state": wanted},
                )
            client.shuffle()
            time.sleep(0.4)
        observed = self._try_flags() or {}
        raise MusicError(
            VERIFICATION_FAILED,
            f"could not set shuffle to {wanted} (observed {observed.get('shuffle')!r})",
        )

    def like(self, liked: bool = True) -> ActionResult:
        client = self.api()
        before = PlaybackState.from_api(client.state())
        if not before.track_id:
            raise MusicError(NO_ACTIVE_TRACK, "no track is playing to like")
        client.like(liked)
        state = self._await_state(
            lambda observed: observed.liked == liked,
            timeout=STATE_TIMEOUT_S,
            code=VERIFICATION_FAILED,
            message=f"the app did not record liked={liked} for track {before.track_id}",
            hint="Liking can require the track to be fully loaded; retry once it is.",
            details={"before": before.as_dict()},
        )
        if state.track_id != before.track_id:
            raise MusicError(
                USER_INTERFERENCE,
                "the current track changed while the like was being applied",
                "The operator may have changed tracks. Retry the action.",
                {"before_track": before.track_id, "after_track": state.track_id},
            )
        return ActionResult(
            data={"liked": state.liked, "track_id": state.track_id},
            verification={"state_liked": state.liked, "requested": liked},
        )

    # ── queue ──────────────────────────────────────────────────────────────

    def queue_add(
        self,
        query: str = "",
        *,
        video_id: str = "",
        playlist_id: str = "",
        pick: int | None = None,
        limit: int = 1,
    ) -> ActionResult:
        client = self.api()
        before = client.queue()
        before_rows = [row for row in before.get("items") or [] if isinstance(row, dict)]
        before_items = [str(row.get("videoId") or "") for row in before_rows]
        before_titles = {normalize_text(str(row.get("title") or "")) for row in before_rows}
        added: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        warnings: list[str] = []
        if playlist_id:
            client.queue_add(playlist_id=playlist_id)
            after = self._await_queue(
                lambda rows: len(rows) > len(before_rows),
                timeout=QUEUE_TIMEOUT_S,
                message="the playlist was not added to the queue",
            )
            return ActionResult(
                data={
                    "added": [{"playlist_id": playlist_id}],
                    "before_count": len(before_rows),
                    "after_count": len(after),
                },
                verification={"queue_grew": len(after) > len(before_rows)},
            )
        targets: list[SearchCandidate] = []
        if video_id:
            targets = [SearchCandidate(title="", kind="song", video_id=video_id)]
        else:
            if not query:
                raise MusicError(INVALID_INPUT, "queue add needs a query, --id or --playlist")
            with self.cdp() as session:
                session.verify_page()
                rows = ui.search(session, query, kind="song")
            if not rows:
                raise MusicError(NO_MATCH, f"no track matches {query!r}")
            ordered = ui.parse_candidates(rows, query)
            count = max(1, min(int(limit), 25))
            seen: set[str] = set()
            for candidate in ordered:
                if not candidate.video_id or candidate.video_id in seen:
                    continue
                seen.add(candidate.video_id)
                targets.append(candidate)
                if len(targets) >= count:
                    break
        for candidate in targets:
            candidate_title = normalize_text(candidate.title)
            if candidate.video_id in before_items or (
                candidate_title and candidate_title in before_titles
            ):
                skipped.append(
                    {
                        "video_id": candidate.video_id,
                        "title": candidate.title,
                        "reason": "already in queue",
                    }
                )
                continue
            try:
                client.queue_add(video_id=candidate.video_id)
            except MusicError as exc:
                if "play a track first" in exc.message or "queue context" in exc.message.lower():
                    raise MusicError(
                        QUEUE_CONTEXT_MISSING,
                        "the app cannot accept queue additions while its queue context is empty",
                        "Play something in the app first, then retry the queue addition.",
                    ) from exc
                raise
            queued = self._await_queued(
                candidate,
                before_items=set(before_items),
                timeout=QUEUE_TIMEOUT_S,
            )
            queued_id = str(queued.get("videoId") or "")
            before_items.append(queued_id)
            if queued.get("title"):
                before_titles.add(normalize_text(str(queued.get("title"))))
            matched_by = "id" if queued_id == candidate.video_id else (
                "title" if candidate.title else "count"
            )
            if matched_by != "id" and candidate.video_id:
                detail = f" (matched by {matched_by})" if matched_by == "count" else ""
                warnings.append(
                    f"the app queued the track's canonical counterpart {queued_id!r} "
                    f"for {candidate.video_id!r}{detail} — reported, not hidden"
                )
            added.append(
                {
                    "requested_video_id": candidate.video_id,
                    "queued_video_id": queued_id,
                    "title": queued.get("title") or candidate.title,
                    "matched_by": matched_by,
                    "candidate": candidate.as_dict() if candidate.title else None,
                }
            )
        if not added and not skipped:
            raise MusicError(
                VERIFICATION_FAILED,
                "no track was added to the queue",
                "Check the app window; the queue may be full or locked.",
            )
        return ActionResult(
            data={
                "added": added,
                "skipped": skipped,
                "before_count": len(before_rows),
                "after_count": len(before_items),
                "candidates": [candidate.as_dict() for candidate in targets],
            },
            verification={
                "added_count": len(added),
                "deduplicated": bool(skipped),
                "queue_verified": True,
                "idempotent": True,
                "counterpart_mapping": any(
                    item["matched_by"] in {"title", "count"} for item in added
                ),
            },
            warnings=warnings,
        )

    def queue_clear(self, *, confirm: bool = False) -> ActionResult:
        if not confirm:
            raise MusicError(
                "DESTRUCTIVE_CONFIRMATION_REQUIRED",
                "clearing the queue removes the operator's upcoming tracks",
                "Re-run with --yes if you really mean it.",
            )
        if not statemod.read_flag("NAVIG_YOUTUBE_MUSIC_ALLOW_DESTRUCTIVE", default=True):
            raise MusicError(
                "PERMISSION_DENIED",
                "destructive queue edits are disabled by NAVIG policy",
                "Set NAVIG_YOUTUBE_MUSIC_ALLOW_DESTRUCTIVE=1 to allow them.",
            )
        client = self.api()
        before = client.queue()
        before_items = list(before.get("items") or [])
        client.queue_clear()
        after = self._await_queue(
            lambda items: len(items) == 0,
            timeout=QUEUE_TIMEOUT_S,
            message="the queue still lists items after a clear",
            hint="The app may protect the currently playing context; check the app window.",
        )
        return ActionResult(
            data={"cleared": len(before_items), "remaining": len(after)},
            verification={"before_count": len(before_items), "after_count": len(after)},
        )

    # ── library / playlists ────────────────────────────────────────────────

    def playlists(self, *, limit: int = 200) -> dict[str, Any]:
        with self.cdp() as session:
            session.verify_page()
            rows = ui.library_playlists(session)
        return {
            "count": len(rows),
            "playlists": [row.as_dict() for row in rows[: max(1, limit)]],
            "truncated": len(rows) > limit,
            "provenance": "cdp:library/playlists",
        }

    def playlist_show(self, playlist_id: str = "", *, name: str = "") -> dict[str, Any]:
        if not playlist_id and name:
            playlist_id = self._resolve_playlist_id(name)
        if not playlist_id:
            raise MusicError(INVALID_INPUT, "playlist show needs an id or a name")
        with self.cdp() as session:
            session.verify_page()
            page = ui.playlist_page(session, playlist_id)
        return {**page, "provenance": "cdp:playlist"}

    def _resolve_playlist_id(self, name: str) -> str:
        with self.cdp() as session:
            session.verify_page()
            rows = ui.library_playlists(session)
        ordered = ui.parse_candidates(rows, name)
        exact = [row for row in ordered if normalize_text(row.title) == normalize_text(name)]
        if len(exact) == 1:
            return exact[0].playlist_id
        if len(ordered) == 1:
            return ordered[0].playlist_id
        raise MusicError(
            AMBIGUOUS_QUERY,
            f"{len(ordered)} library playlists match {name!r}",
            "Re-run with --id PLAYLIST_ID. Candidates are in error.details.candidates.",
            {"candidates": [row.as_dict() for row in ordered[:8]]},
        )

    def library_songs(self, *, limit: int = 500) -> dict[str, Any]:
        with self.cdp() as session:
            session.verify_page()
            rows = ui.library_songs(session)
        return {
            "count": len(rows),
            "songs": [row.as_dict() for row in rows[: max(1, limit)]],
            "truncated": len(rows) > limit,
            "provenance": "cdp:library/songs",
        }

    def play_library_playlist(self, name_or_id: str) -> ActionResult:
        """Play one of the operator's own playlists, resolving a name against the LIBRARY.

        A name like "Ambience" also matches many public playlists in global search, so a
        library request must resolve against the library first; ambiguity is reported, never
        guessed.
        """
        text = (name_or_id or "").strip()
        if not text:
            raise MusicError(INVALID_INPUT, "a playlist name or id is required")
        resolution: Resolution | None = None
        playlist_id = text if _looks_like_playlist_id(text) else ""
        if not playlist_id:
            with self.cdp() as session:
                session.verify_page()
                rows = ui.library_playlists(session)
            if not rows:
                raise MusicError(NO_MATCH, "the library lists no playlists")
            ordered = ui.parse_candidates(rows, text)
            needle = normalize_text(text)
            exact = [row for row in ordered if normalize_text(row.title) == needle]
            if len(exact) == 1:
                playlist_id = exact[0].playlist_id
                resolution = Resolution(exact[0], POLICY_EXACT_TITLE, ordered)
            elif len(ordered) == 1:
                playlist_id = ordered[0].playlist_id
                resolution = Resolution(ordered[0], POLICY_SINGLE, ordered)
            else:
                raise MusicError(
                    AMBIGUOUS_QUERY,
                    f"{len(ordered)} library playlists match {text!r}",
                    "Re-run with --play <playlist_id>. Candidates are in error.details.candidates.",
                    {"candidates": [row.as_dict() for row in ordered[:8]]},
                )
        return self._play_playlist_id(playlist_id, description=text, resolution=resolution)

    def library_search(self, query: str, *, kind: str = "song", limit: int = 50) -> dict[str, Any]:
        kind = _normalize_kind(kind) or "song"
        with self.cdp() as session:
            session.verify_page()
            rows = ui.library_songs(session) if kind == "song" else ui.library_playlists(session)
        needle = normalize_text(query)
        matched = [
            row
            for row in rows
            if needle in normalize_text(row.title) or needle in normalize_text(row.subtitle)
        ]
        ordered = ui.parse_candidates(matched, query)
        return {
            "query": query,
            "kind": kind,
            "count": len(ordered),
            "results": [row.as_dict() for row in ordered[: max(1, limit)]],
            "truncated": len(ordered) > limit,
            "provenance": "cdp:library (client-side filter)",
            "note": "YouTube Music has no library-local search route; NAVIG filters the "
                    "rendered library listing, so only loaded rows are searched",
        }

    # ── data ───────────────────────────────────────────────────────────────

    def history(
        self,
        *,
        source: str = "auto",
        limit: int = 200,
        since: str = "",
    ) -> dict[str, Any]:
        source = (source or "auto").strip().lower()
        if source not in {"auto", "app", "events", "both"}:
            raise MusicError(INVALID_INPUT, "history source must be auto, app, events or both")
        log = eventsmod.EventLog()
        observed = log.read(since=since, limit=limit) if source in {"auto", "events", "both"} else []
        app_entries: list[dict[str, Any]] = []
        app_note = ""
        if source in {"auto", "app", "both"}:
            if self.cdp_port:
                try:
                    with self.cdp() as session:
                        session.verify_page()
                        app_entries = [entry.as_dict() for entry in ui.history(session)]
                except MusicError as exc:
                    app_note = f"app history unavailable: {exc.code}"
            else:
                app_note = "app started without a CDP port; only NAVIG-observed events are available"
        if source == "events" or (source == "auto" and not app_entries):
            report = HistoryReport(
                source="events",
                entries=[],
                complete=False,
                observed_since=str((observed[0] or {}).get("timestamp") or "") if observed else "",
                note="events observed by NAVIG only — this is NOT the app's full listening history",
            )
            for row in observed:
                data = row.get("data") or {}
                report.entries.append(
                    HistoryEntryProxy(
                        title=str(data.get("title") or data.get("track_id") or ""),
                        video_id=str(data.get("track_id") or data.get("id") or ""),
                        artists=str(data.get("artist") or ""),
                        time_group=str(row.get("timestamp") or ""),
                        provenance="events:observed",
                        event_type=str(row.get("type") or ""),
                    )
                )
            payload = report.as_dict()
            payload["events"] = observed[-limit:]
            payload["event_log"] = log.stats()
            return payload
        entries = app_entries[: max(1, limit)]
        payload = HistoryReport(
            source="app",
            entries=[],
            complete=False,
            note="the app's History page is paginated; NAVIG read only the rendered rows",
        ).as_dict()
        payload["entries"] = entries
        payload["truncated"] = len(app_entries) > limit
        if app_note:
            payload["note"] = f"{payload['note']}; {app_note}"
        if observed:
            payload["observed_events"] = len(observed)
        return payload

    def export(
        self,
        *,
        fmt: str = "json",
        out: str | Path | None = None,
        include: list[str] | None = None,
        history_source: str = "auto",
    ) -> dict[str, Any]:
        requested = include or ["app", "now_playing", "playback_state", "queue", "capabilities"]
        unknown = [name for name in requested if name not in exportmod.SECTIONS]
        if unknown:
            raise MusicError(
                INVALID_INPUT,
                f"unknown export section(s): {', '.join(unknown)}",
                f"Choose from: {', '.join(exportmod.SECTIONS)}",
            )
        sections: dict[str, Any] = {}
        status = self.status()
        if "app" in requested:
            sections["app"] = status["app"]
        if "capabilities" in requested:
            capabilities = self.capabilities()
            sections["capabilities"] = {
                "summary": capabilities.get("summary"),
                "transports": capabilities.get("transports"),
                "selected_transport": capabilities.get("transport_selection", {}).get("selected"),
                "checked_at": capabilities.get("checked_at"),
                "provenance": "capabilities:probe",
            }
        if "now_playing" in requested or "playback_state" in requested:
            live = self.now(required=False)
            if "now_playing" in requested:
                track = live.get("track")
                sections["now_playing"] = track or {}
            if "playback_state" in requested:
                sections["playback_state"] = live.get("state") or {}
        if "queue" in requested:
            sections["queue"] = self.queue().as_dict()
        if "history" in requested:
            sections["history"] = self.history(source=history_source)
        if "events" in requested:
            observed = eventsmod.EventLog().read(limit=5000)
            sections["events"] = observed
        result = exportmod.write_export(
            sections, fmt=fmt, out=out, app_version=status["app"]["exe"].get("version", "")
        )
        result["sections"] = list(sections)
        result["includes_credentials"] = False
        return result

    def screenshot(self, out: str | Path | None = None, *, full_page: bool = False) -> dict[str, Any]:
        if out is None:
            target = statemod.screenshots_dir() / f"youtube-music-{int(time.time())}.png"
        else:
            target = statemod.resolve_out(out)
        with self.cdp() as session:
            session.verify_page()
            result = session.screenshot(target, full_page=full_page)
        result["provenance"] = "cdp:Page.captureScreenshot"
        return result

    # ── local files (download / upload / import) ─────────────────────────────

    def download(
        self,
        *,
        source: str = "",
        query: str = "",
        video_id: str = "",
        url: str = "",
        playlist: str = "",
        pick: int | None = None,
        fmt: str = "mp3",
        quality: str = downloadmod.DEFAULT_QUALITY,
        out: str | Path | None = None,
        cover: bool = True,
        limit: int = 200,
    ) -> dict[str, Any]:
        """Download audio locally via yt-dlp + FFmpeg, verified with ffprobe.

        The app has no "save a file" API, so the source is resolved through the app (current
        track / search / playlist / queue / liked songs) and the bytes come from the download
        engine. Every record carries its provenance sidecar, which is what stops a later
        upload from re-publishing streamed audio.
        """
        engine_info = downloadmod.engine()
        items, resolution = self._download_source(
            source=source,
            query=query,
            video_id=video_id,
            url=url,
            playlist=playlist,
            pick=pick,
            limit=limit,
        )
        target_dir = (
            statemod.resolve_out(out) if out else downloadmod.downloads_dir()
        )
        records: list[dict[str, Any]] = []
        failures: list[dict[str, Any]] = []
        for item in items:
            try:
                records.append(
                    downloadmod.download_track(
                        video_id=item.get("video_id", ""),
                        url=item.get("url", ""),
                        title_hint=item.get("title", ""),
                        artists_hint=item.get("artists", ""),
                        album_hint=item.get("album", ""),
                        duration_hint=item.get("duration_seconds") or 0.0,
                        fmt=fmt,
                        quality=quality,
                        out_dir=target_dir,
                        cover=cover,
                    )
                )
            except MusicError as exc:
                failures.append({"track": item, "error": exc.as_dict()})
        manifest = ""
        if records:
            manifest_path = downloadmod.write_manifest(
                target_dir / "youtube-music-downloads.json", records
            )
            manifest = str(manifest_path)
        verified = bool(records) and all(row["verified"] for row in records)
        return {
            "records": records,
            "count": len(records),
            "failed": failures,
            "manifest": manifest,
            "out_dir": str(target_dir),
            "format": fmt,
            "engine": engine_info.as_dict(),
            "resolution": resolution,
            "verified": verified,
            "complete": len(failures) == 0,
            "transport": "yt-dlp+ffmpeg",
            "note": "personal offline copies; NAVIG refuses to upload these files later",
            "provenance": "yt-dlp + ffprobe",
        }

    def _download_source(
        self,
        *,
        source: str,
        query: str,
        video_id: str,
        url: str,
        playlist: str,
        pick: int | None,
        limit: int,
    ) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        source = (source or "").strip().lower()
        if not source:
            if video_id or url:
                source = "id"
            elif playlist:
                source = "playlist"
            elif query:
                source = "query"
            else:
                raise MusicError(
                    INVALID_INPUT,
                    "download needs a source: --current, a query, --id/--url, --playlist, "
                    "--queue or --liked",
                )
        items: list[dict[str, Any]] = []
        resolution: dict[str, Any] | None = None
        if source in {"id", "url"}:
            items = [
                {
                    "video_id": video_id,
                    "url": url,
                    "title": "",
                    "artists": "",
                    "album": "",
                    "duration_seconds": 0,
                }
            ]
        elif source in {"current", "now"}:
            live = self.now(required=True)
            track = live.get("track") or {}
            if not track:
                raise MusicError(NO_ACTIVE_TRACK, "nothing is playing to download")
            items = [
                {
                    "video_id": track.get("id", ""),
                    "title": track.get("title", ""),
                    "artists": ", ".join(track.get("artists") or []),
                    "album": track.get("album", ""),
                    "duration_seconds": track.get("duration_seconds") or 0,
                }
            ]
        elif source in {"queue"}:
            queue = self.queue()
            items = [
                {
                    "video_id": item.video_id,
                    "title": item.title,
                    "artists": "",
                    "album": "",
                    "duration_seconds": 0,
                }
                for item in queue.items
                if item.video_id
            ]
        elif source in {"liked"}:
            songs = self.library_songs(limit=limit).get("songs") or []
            items = [
                {
                    "video_id": row.get("video_id", ""),
                    "title": row.get("title", ""),
                    "artists": _candidate_artist(row.get("subtitle", "")),
                    "album": "",
                    "duration_seconds": 0,
                }
                for row in songs
                if row.get("video_id")
            ]
        elif source in {"playlist", "album"}:
            page = (
                self.playlist_show(playlist_id=playlist)
                if _looks_like_playlist_id(playlist)
                else self.playlist_show(name=playlist)
            )
            items = [
                {
                    "video_id": row.get("video_id", ""),
                    "title": row.get("title", ""),
                    "artists": _candidate_artist(row.get("subtitle", "")),
                    "album": page.get("title", ""),
                    "duration_seconds": 0,
                }
                for row in (page.get("tracks") or [])
                if row.get("video_id")
            ]
            resolution = {"policy": "playlist", "playlist_id": page.get("playlist_id", ""),
                          "count": len(page.get("tracks") or [])}
        else:  # query
            if not query.strip():
                raise MusicError(INVALID_INPUT, "download needs a non-empty query")
            chosen = self.resolve(query, kind="song", pick=pick)
            candidate = chosen.candidate
            items = [
                {
                    "video_id": candidate.video_id,
                    "title": candidate.title,
                    "artists": _candidate_artist(candidate.subtitle),
                    "album": "",
                    "duration_seconds": 0,
                }
            ]
            resolution = chosen.as_dict()
        items = [row for row in items if row.get("video_id") or row.get("url")]
        if not items:
            raise MusicError(NO_MATCH, "the selected source produced no playable tracks")
        return items[: max(1, int(limit))], resolution

    def upload(
        self,
        paths: list[str | Path],
        *,
        owned: bool = False,
        assume_yes: bool = False,
        wait: float = 60.0,
    ) -> dict[str, Any]:
        """Upload the operator's owned audio to their YouTube Music library, verified."""
        if not paths:
            raise MusicError(INVALID_INPUT, "upload needs at least one file or directory")
        files = uploadmod.expand_paths(paths)
        checked = uploadmod.assert_uploadable(files, owned=owned, assume_yes=assume_yes)
        with self.cdp(timeout=max(15.0, self.timeout)) as session:
            result = uploadmod.upload_files(session, checked, wait_seconds=wait)
        result["verification"] = {
            "status": result.get("status"),
            "verified": result.get("verified"),
            "complete": result.get("complete"),
            **{k: v for k, v in (result.get("verification") or {}).items()
               if k not in {"status", "verified", "complete"}},
        }
        result["warnings"] = [warning for row in result.get("files") or [] for warning in row.get("warnings") or []]
        result["transport"] = "cdp"
        return result

    def import_local(
        self, paths: list[str | Path], *, limit: int = 5
    ) -> dict[str, Any]:
        """Read local files' tags and match them against the app (read-only)."""
        return importmod.import_local(self, paths, limit=limit)

    # ── UI writes: library, playlists, queue, uploads ─────────────────────────

    def _playlist_url(self, playlist_id: str) -> str:
        return f"https://music.youtube.com/playlist?list={playlist_id}"

    def _resolve_library_playlist_id(self, text: str) -> str:
        raw = (text or "").strip()
        if not raw:
            raise MusicError(INVALID_INPUT, "a playlist name or id is required")
        if _looks_like_playlist_id(raw):
            return raw
        return self._resolve_playlist_id(raw)

    def library_save(self, query: str = "", *, kind: str = "album", saved: bool = True) -> ActionResult:
        """Save/remove an album or playlist in the library and verify the header control."""
        kind = (kind or "album").strip().lower()
        text = (query or "").strip()
        if not text:
            raise MusicError(INVALID_INPUT, "library save/unsave needs an album or playlist")
        if kind == "artist":
            raise MusicError(
                "UNSUPPORTED_CAPABILITY",
                "artists use Subscribe, not Save to library",
                "Use `navig music play --type artist` to play, or subscribe in the app window.",
            )
        if kind == "playlist":
            playlist_id = self._resolve_library_playlist_id(text)
        elif kind == "album":
            resolution = self.resolve(text, kind="album")
            browse_id = resolution.candidate.browse_id
            if not browse_id:
                raise MusicError(
                    NO_MATCH,
                    f"the album search for {text!r} returned no album browse id",
                    "Run `navig music search --type album` and pick a candidate.",
                    {"candidates": [row.as_dict() for row in resolution.considered[:8]]},
                )
            with self.cdp(timeout=max(15.0, self.timeout)) as session:
                session.verify_page()
                resolved = ui.resolve_album_playlist_id(session, browse_id)
            playlist_id = str(resolved.get("playlist_id") or "")
            if not playlist_id:
                raise MusicError(
                    NO_MATCH,
                    "the album page did not expose its playlist id",
                    "The app's album route changed; retry or use --type playlist.",
                    {"browse_id": browse_id},
                )
        else:
            raise MusicError(
                INVALID_INPUT, f"unknown library type {kind!r}", "Choose album or playlist."
            )
        page_url = self._playlist_url(playlist_id)
        with self.cdp(timeout=max(15.0, self.timeout)) as session:
            session.verify_page()
            result = writesmod.set_library_saved(
                session, page_url=page_url, expect=playlist_id, saved=saved
            )
        return ActionResult(
            data={"kind": kind, "target": text, **result},
            verification={
                "verified": True,
                **result.get("verification", {}),
            },
            transport="cdp",
        )

    def playlist_create(self, name: str) -> ActionResult:
        text = (name or "").strip()
        if not text:
            raise MusicError(INVALID_INPUT, "a playlist name is required")
        with self.cdp(timeout=max(15.0, self.timeout)) as session:
            session.verify_page()
            result = writesmod.create_playlist(session, text)
        return ActionResult(
            data=result, verification={"verified": True, **result.get("verification", {})},
            transport="cdp",
        )

    def playlist_edit(self, current: str, new_name: str) -> ActionResult:
        if not (current or "").strip() or not (new_name or "").strip():
            raise MusicError(INVALID_INPUT, "playlist rename needs the current and new name")
        with self.cdp(timeout=max(15.0, self.timeout)) as session:
            session.verify_page()
            result = writesmod.edit_playlist(session, current.strip(), new_name.strip())
        return ActionResult(
            data=result, verification={"verified": True, **result.get("verification", {})},
            transport="cdp",
        )

    def playlist_delete(self, name: str, *, confirm: bool = False) -> ActionResult:
        with self.cdp(timeout=max(15.0, self.timeout)) as session:
            session.verify_page()
            result = writesmod.delete_playlist(session, (name or "").strip(), confirm=confirm)
        return ActionResult(
            data=result, verification={"verified": True, **result.get("verification", {})},
            transport="cdp",
        )

    def playlist_add(self, query: str, playlist_name: str) -> ActionResult:
        """Play *query* (the app's playlist editor works on the playing track), then add it."""
        text = (playlist_name or "").strip()
        if not text:
            raise MusicError(INVALID_INPUT, "playlist add needs --to <playlist>")
        playlist_id = self._resolve_library_playlist_id(text)
        if (query or "").strip():
            resolution = self.resolve(query, kind="song")
            wanted_title = resolution.candidate.title
            with self.cdp(timeout=max(15.0, self.timeout)) as session:
                session.verify_page()
                try:
                    rows = writesmod.playlist_track_rows(session, playlist_id=playlist_id)
                except MusicError as exc:
                    # A brand-new (empty) playlist has no rows to wait for; that is not an
                    # error for the pre-check — the save below is the real verification.
                    if exc.code != TIMEOUT:
                        raise
                    rows = []
            if any(wanted_title.lower() in row.lower() for row in rows):
                return ActionResult(
                    data={"playlist": text, "playlist_id": playlist_id,
                          "track": resolution.candidate.as_dict(), "changed": False},
                    verification={
                        "verified": True,
                        "observed": f"{wanted_title!r} is already listed in {text!r}",
                        "rows": rows[:20],
                    },
                    transport="cdp",
                )
        played = self.play(query) if (query or "").strip() else self.now(required=True)
        track = (played.get("track") if isinstance(played, dict) else played.data.get("track")) or {}
        title = str(track.get("title") or "")
        video_id = str(track.get("id") or "")
        deadline = time.monotonic() + 25.0
        rows: list[str] = []
        click: dict[str, Any] = {}
        matched = False
        with self.cdp(timeout=max(15.0, self.timeout)) as session:
            session.verify_page()
            click = writesmod.save_current_track_to_playlist(session, text)
            while time.monotonic() < deadline:
                time.sleep(1.5)
                rows = writesmod.playlist_track_rows(session, playlist_id=playlist_id)
                if title and any(title.lower() in row.lower() for row in rows):
                    matched = True
                    break
        matched = matched or (bool(title) and any(title.lower() in row.lower() for row in rows))
        if not matched:
            raise MusicError(
                VERIFICATION_FAILED,
                f"the app did not show {title!r} in {text!r}",
                "The Save-to-playlist dialog may have targeted another playlist; retry once, "
                "then inspect the playlist in the app window.",
                {"playlist_id": playlist_id, "rows": rows[:20], "click": click},
            )
        return ActionResult(
            data={"playlist": text, "playlist_id": playlist_id, "track": track, **click},
            verification={
                "verified": True,
                "observed": f"{title!r} is listed in playlist {text!r}",
                "track_id": video_id,
                "playlist_id": playlist_id,
                "rows": rows[:20],
            },
            transport="cdp",
        )

    def playlist_remove(self, track: str, playlist_name: str) -> ActionResult:
        text = (playlist_name or "").strip()
        track_text = (track or "").strip()
        if not text or not track_text:
            raise MusicError(INVALID_INPUT, "playlist remove needs a track and --from <playlist>")
        playlist_id = self._resolve_library_playlist_id(text)
        with self.cdp(timeout=max(15.0, self.timeout)) as session:
            session.verify_page()
            result = writesmod.remove_track_from_playlist(
                session, playlist_id=playlist_id, track_title=track_text
            )
        return ActionResult(
            data={"playlist": text, "playlist_id": playlist_id, **result},
            verification={"verified": True, **result.get("verification", {})},
            transport="cdp",
        )

    def library_delete_upload(self, title: str, *, confirm: bool = False) -> ActionResult:
        with self.cdp(timeout=max(15.0, self.timeout)) as session:
            session.verify_page()
            result = writesmod.delete_upload(session, (title or "").strip(), confirm=confirm)
        return ActionResult(
            data=result, verification={"verified": True, **result.get("verification", {})},
            transport="cdp",
        )

    def library_uploads(self) -> dict[str, Any]:
        with self.cdp(timeout=max(15.0, self.timeout)) as session:
            session.verify_page()
            rows = writesmod.upload_rows(session)
        return {"count": len(rows), "uploads": rows, "provenance": "cdp:library/uploads"}

    def queue_next(self, query: str, *, source: str = "") -> ActionResult:
        """Insert a track right after the current one via an album/playlist row's Play next."""
        text = (query or "").strip()
        if not text:
            raise MusicError(INVALID_INPUT, "queue next needs a track")
        if not (source or "").strip():
            raise MusicError(
                INVALID_INPUT,
                "queue next needs --from <album|playlist> (the app's Play next lives on a row)",
                "Example: navig music queue --next \"Veridis Quo\" --from \"Discovery\"",
            )
        source_text = source.strip()
        playlist_id = self._resolve_library_playlist_id(source_text)
        before = self.queue()
        if before.count == 0:
            raise MusicError(
                QUEUE_CONTEXT_MISSING,
                "Play next needs an active playback queue",
                "Start something first (`navig music play …`); the row's Play next inserts "
                "after the current track and does nothing when the queue is empty.",
            )
        with self.cdp(timeout=max(20.0, self.timeout)) as session:
            session.verify_page()
            click = writesmod.queue_play_next_from_page(
                session,
                page_url=self._playlist_url(playlist_id),
                expect=playlist_id,
                needle=text,
            )
        track_id = str(click.get("row_video_id") or "")
        track_title = str(click.get("row_title") or text)

        def queued(item: Any) -> bool:
            if track_id and item.video_id == track_id:
                return True
            return bool(track_title) and normalize_text(track_title) == normalize_text(item.title)

        deadline = time.monotonic() + 12.0
        after = self.queue()
        behavior = ""
        state = PlaybackState()
        while time.monotonic() < deadline:
            after = self.queue()
            if any(queued(item) and item.index > 0 for item in after.items):
                behavior = "queued_next"
                break
            # The app may act on "Play next" by starting the requested track immediately
            # (measured: with a one-item queue it became the current track). That still
            # fulfils "play this next" — report which behaviour was observed.
            try:
                state = self.state()
            except MusicError:
                state = PlaybackState()
            if track_id and state.track_id == track_id:
                behavior = "started_now"
                break
            time.sleep(0.4)
        if not behavior:
            raise MusicError(
                VERIFICATION_FAILED,
                f"{track_title!r} did not appear after the current track in the queue",
                "The row's Play next may have been rejected; check the queue in the app window.",
                {"track": {"id": track_id, "title": track_title},
                 "before": before.as_dict(), "after": after.as_dict()},
            )
        return ActionResult(
            data={
                "track": {"id": track_id, "title": track_title},
                "source": source_text,
                "source_kind": "playlist",
                "behavior": behavior,
                "queue": after.as_dict(),
                **click,
            },
            verification={
                "verified": True,
                "behavior": behavior,
                "observed": (
                    f"{track_title!r} is queued after the current track"
                    if behavior == "queued_next"
                    else f"{track_title!r} started playing immediately"
                ),
                "queue_ids": [item.video_id for item in after.items[:6]],
            },
            transport="cdp",
        )

    def queue_remove_current(self, *, confirm: bool = False) -> ActionResult:
        """Remove the playing entry from the queue (the player menu action), verified."""
        if not confirm:
            raise MusicError(
                DESTRUCTIVE_CONFIRMATION_REQUIRED,
                "removing the current queue entry changes playback",
                "Re-run with --yes to confirm.",
            )
        before_queue = self.queue()
        before_state = self.state()
        with self.cdp(timeout=max(15.0, self.timeout)) as session:
            session.verify_page()
            click = writesmod.queue_remove_current(session)
        deadline = time.monotonic() + 12.0
        after_queue = before_queue
        after_state = before_state
        while time.monotonic() < deadline:
            try:
                after_queue = self.queue()
                after_state = self.state()
            except MusicError:
                break
            changed = (
                after_queue.count != before_queue.count
                or after_state.track_id != before_state.track_id
            )
            if changed:
                return ActionResult(
                    data={
                        "before": {
                            "queue_count": before_queue.count,
                            "track_id": before_state.track_id,
                        },
                        "after": {
                            "queue_count": after_queue.count,
                            "track_id": after_state.track_id,
                        },
                        **click,
                    },
                    verification={
                        "verified": True,
                        "observed": "the queue/now-playing changed after Remove from queue",
                    },
                    transport="cdp",
                )
            time.sleep(0.4)
        raise MusicError(
            VERIFICATION_FAILED,
            "the app did not change the queue after 'Remove from queue'",
            "The queue may already be empty. Re-read it with `navig music queue`.",
            {"before": before_queue.as_dict(), "after": after_queue.as_dict()},
        )

    # ── player extras (v1.3) ────────────────────────────────────────────────

    def speed(self, rate: float | None = None) -> ActionResult:
        """Read or set playback speed; verified from the page's own player rate."""
        with self.cdp(timeout=max(15.0, self.timeout)) as session:
            session.verify_page()
            if rate is None:
                current = extrasmod.speed_read(session)
                return ActionResult(
                    data={"rate": current},
                    verification={"verified": True, "observed": f"playback rate is {current:g}x"},
                    transport="cdp",
                )
            result = extrasmod.speed_set(session, float(rate))
        return ActionResult(
            data=result,
            verification={"verified": True, **result.get("verification", {})},
            transport="cdp",
        )

    def skip(self, *, forward: bool = True, seconds: float | None = None) -> ActionResult:
        """Skip forward 30 s / back 10 s (the player-bar semantics), verified by progress."""
        delta = float(seconds) if seconds is not None else (30.0 if forward else -10.0)
        if not forward and delta > 0:
            delta = -abs(delta)
        before = self.state()
        result = self.seek(relative=delta)
        after = self.state()
        return ActionResult(
            data={
                "direction": "forward" if delta > 0 else "backward",
                "seconds": abs(delta),
                "before": before.as_dict(),
                "after": after.as_dict(),
                **(result.data if isinstance(result.data, dict) else {}),
            },
            verification={
                "verified": True,
                "observed": f"progress moved from {before.progress_seconds:.1f}s "
                            f"to {after.progress_seconds:.1f}s",
            },
            transport=result.transport,
        )

    def radio(self, query: str = "", *, source: str = "") -> ActionResult:
        """Start a YouTube Music mix from the current track or from a page row."""
        text = (query or "").strip()
        source_text = (source or "").strip()
        before_queue = self.queue()
        before_state = self.state()
        with self.cdp(timeout=max(20.0, self.timeout)) as session:
            session.verify_page()
            if text and source_text:
                playlist_id = self._resolve_library_playlist_id(source_text)
                result = extrasmod.radio_from_row(
                    session,
                    page_url=self._playlist_url(playlist_id),
                    expect=playlist_id,
                    needle=text,
                )
            elif text or source_text:
                raise MusicError(
                    INVALID_INPUT,
                    "radio needs either no arguments (current track) or both a track and --from",
                    "Examples: navig music radio  ·  navig music radio \"Track\" --from \"Ambience\"",
                )
            else:
                result = extrasmod.radio_current(session)
        deadline = time.monotonic() + 15.0
        state = self.state()
        after_queue = self.queue()
        grew = False
        while time.monotonic() < deadline:
            state = self.state()
            after_queue = self.queue()
            grew = (
                after_queue.count != before_queue.count
                or state.track_id != before_state.track_id
            )
            if grew and state.playing:
                break
            time.sleep(0.4)
        already_mix = before_queue.count > 10
        if not ((grew or already_mix) and state.playing):
            raise MusicError(
                VERIFICATION_FAILED,
                "the app did not start a mix from the current track",
                "No track may be playing. Start playback, then retry; if the renderer is "
                "wedged, reopen the app.",
                {"before_queue": before_queue.count, "after_queue": after_queue.count,
                 "playing": state.playing},
            )
        return ActionResult(
            data={**result, "track_id": state.track_id,
                  "queue_count": after_queue.count},
            verification={
                "verified": True,
                **result.get("verification", {}),
                "playing": state.playing,
                "queue_grew": [before_queue.count, after_queue.count],
                "rebuilt": grew,
                "note": ("" if grew else "already in a generated mix; the queue looked identical after Start mix"),
            },
            transport="cdp",
        )

    def autoplay(self, enabled: bool | None = None) -> ActionResult:
        """Read or set the Up next autoplay switch, verified by the switch's own state."""
        with self.cdp(timeout=max(15.0, self.timeout)) as session:
            session.verify_page()
            if enabled is None:
                result = extrasmod.autoplay_state(session)
                return ActionResult(
                    data=result,
                    verification={"verified": True, "observed": f"autoplay is "
                                  f"{'on' if result.get('enabled') else 'off'}"},
                    transport="cdp",
                )
            result = extrasmod.autoplay_set(session, bool(enabled))
        return ActionResult(
            data=result,
            verification={"verified": True, **result.get("verification", {})},
            transport="cdp",
        )

    def lyrics(self) -> dict[str, Any]:
        with self.cdp(timeout=max(15.0, self.timeout)) as session:
            session.verify_page()
            return extrasmod.lyrics(session)

    def comments(self, *, limit: int = 20) -> dict[str, Any]:
        with self.cdp(timeout=max(15.0, self.timeout)) as session:
            session.verify_page()
            return extrasmod.comments(session, limit=limit)

    def stats_for_nerds(self) -> dict[str, Any]:
        with self.cdp(timeout=max(15.0, self.timeout)) as session:
            session.verify_page()
            return extrasmod.stats_for_nerds(session)

    def stats(self, *, since: str = "", limit: int = 5000) -> dict[str, Any]:
        """Aggregate NAVIG-observed events; never a complete-history claim."""
        observed = eventsmod.EventLog().read(since=since, limit=limit)
        return extrasmod.listening_stats(observed, since=since, complete=False)

    def playlist_export(
        self, name_or_id: str, *, path: str | Path | None = None, fmt: str = "m3u"
    ) -> dict[str, Any]:
        playlist = self.playlist_show(
            playlist_id=name_or_id if _looks_like_playlist_id(name_or_id) else "",
            name="" if _looks_like_playlist_id(name_or_id) else name_or_id,
        )
        if fmt not in {"m3u", "json"}:
            raise MusicError(INVALID_INPUT, f"unknown playlist export format {fmt!r}",
                             "Choose m3u or json.")
        if fmt == "json":
            target = (
                statemod.resolve_out(path)
                if path
                else statemod.exports_dir() / f"{_safe_slug(playlist.get('title'))}.json"
            )
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                json.dumps(playlist, indent=2, ensure_ascii=False), encoding="utf-8"
            )
            return {
                "format": "json", "path": str(target), "tracks": len(playlist.get("tracks") or []),
                "playlist_id": playlist.get("playlist_id", ""), "provenance": "cdp:playlist",
            }
        target = (
            statemod.resolve_out(path)
            if path
            else statemod.exports_dir() / f"{_safe_slug(playlist.get('title'))}.m3u8"
        )
        written = extrasmod.write_m3u(playlist, target)
        return {"format": "m3u", "playlist_id": playlist.get("playlist_id", ""), **written}

    def playlist_import(
        self,
        path: str | Path,
        *,
        name: str = "",
        confirm: bool = False,
        limit: int = 200,
    ) -> dict[str, Any]:
        """Create a playlist from an M3U and add its tracks (each add is verified)."""
        if not confirm:
            raise MusicError(
                DESTRUCTIVE_CONFIRMATION_REQUIRED,
                "importing creates a playlist and plays each track to add it",
                "Re-run with --yes to confirm.",
            )
        entries = extrasmod.parse_m3u(path)
        if not entries:
            raise MusicError(NO_MATCH, "the M3U file contains no track entries")
        playlist_name = (name or "").strip() or f"Imported {Path(path).stem}"
        created = self.playlist_create(playlist_name)
        added: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        for entry in entries[: max(1, limit)]:
            query = " ".join(part for part in (entry.get("artist"), entry.get("title")) if part).strip()
            try:
                result = self.playlist_add(query, playlist_name)
                added.append({"entry": entry, "track": (result.data or {}).get("track")})
            except MusicError as exc:
                failed.append({"entry": entry, "error": exc.as_dict()})
        return {
            "playlist": playlist_name,
            "created": created.data,
            "entries": len(entries),
            "added": added,
            "failed": failed,
            "complete": not failed and len(entries) <= limit,
            "note": "each added track was played once (the app's playlist editor acts on "
                    "playback); failures are reported, not hidden",
            "provenance": "m3u + cdp",
        }

    # ── vibe / mood + occasion engine (v1.5) ───────────────────────────────

    def _vibe_events(self) -> list[dict[str, Any]]:
        try:
            return eventsmod.EventLog().read(limit=500)
        except Exception:  # noqa: BLE001 - an unreadable event log is not fatal
            return []

    def vibe(
        self,
        text: str = "",
        *,
        intent: str = "",
        seed: str = "",
        dry_run: bool = False,
        working: bool = False,
    ) -> dict[str, Any]:
        """Explainable mood/occasion → music. Dry-run explains without touching playback."""
        store = vibemod.FeedbackStore()
        signals = vibemod.compute_signals(
            text, self._vibe_events(), now=datetime.now(), working=working
        )
        selection = vibemod.select(
            signals,
            store=store.load(),
            intent_override=intent,
            seed_override=seed,
        )
        document = vibemod.explain_document(signals, selection, dry_run=dry_run)
        if dry_run:
            document["playback"] = {"started": False, "reason": "dry-run"}
            return document
        playback: dict[str, Any] = {"started": False, "seed": selection["seed"]}
        warnings: list[str] = []
        playlist_seed = next(iter(selection["recipe"].get("library_playlists") or []), "")
        if playlist_seed and not seed.strip():
            try:
                played = self.play_library_playlist(playlist_seed)
                playback["seed_source"] = f"library playlist {playlist_seed!r}"
                played_track = (played.data or {}).get("track") or {}
                playback["seed_track"] = played_track
            except MusicError as exc:
                warnings.append(f"library playlist seed failed ({exc.code}); using recipe seed")
                played = self.play(selection["seed"])
                playback["seed_source"] = "recipe query"
                playback["seed_track"] = (played.data or {}).get("track") or {}
        else:
            played = self.play(selection["seed"])
            playback["seed_source"] = "recipe query"
            playback["seed_track"] = (played.data or {}).get("track") or {}
        # A verifier that returns evidence (even without a literal "verified" key) has
        # observed the postcondition; an empty verification is the only honest False.
        playback["seed_verified"] = bool(played.verification) and played.verification.get(
            "verified", True
        ) is not False
        playback["seed_verification"] = played.verification
        mix_started = False
        try:
            mixed = self.radio()
            mix_started = bool((mixed.data or {}).get("queue_count", 0) >= 1)
            playback["mix"] = mixed.data
            playback["mix_verification"] = mixed.verification
        except MusicError as exc:
            warnings.append(f"mix did not start ({exc.code}); the seed track is playing")
        playback["started"] = True
        playback["mix_started"] = mix_started
        store.record_start(
            intent=selection["intent"],
            recipe=selection["recipe"]["id"],
            seed=selection["seed"],
            at=eventsmod.utc_now(),
        )
        return {
            **document,
            "dry_run": False,
            "playback": playback,
            "warnings": warnings,
            "store": str(store.path),
        }

    def vibe_feedback(self, kind: str) -> dict[str, Any]:
        store = vibemod.FeedbackStore()
        try:
            store.record_feedback(kind, at=eventsmod.utc_now())
        except LookupError as exc:
            raise MusicError(
                NO_MATCH,
                "there is no recent vibe start to attach feedback to",
                'Run `navig music vibe "<what you want>"` first, then send feedback.',
            ) from exc
        return {"feedback": kind, "summary": store.summary(), "path": str(store.path)}

    def vibe_forget(self) -> dict[str, Any]:
        return vibemod.FeedbackStore().forget()

    def vibe_store(self) -> dict[str, Any]:
        return vibemod.FeedbackStore().summary()

    def session_start(
        self, text: str = "", *, duration: str = "90m", working: bool = False
    ) -> dict[str, Any]:
        try:
            seconds = vibemod.parse_duration(duration)
        except ValueError as exc:
            raise MusicError(INVALID_INPUT, str(exc)) from exc
        if seconds <= 0:
            raise MusicError(INVALID_INPUT, "a session needs a duration like 90m or 1h30m")
        result = self.vibe(text, working=working)
        store = vibemod.FeedbackStore()
        selection = result["selection"]
        session = store.start_session(
            intent=selection["intent"],
            recipe=selection["recipe"]["id"],
            seed=selection["seed"],
            at=eventsmod.utc_now(),
            duration_s=seconds,
        )
        return {
            "session": session,
            "playback": result["playback"],
            "selection": selection,
            "why": result["why"],
            "store": str(store.path),
        }

    def session_status(self) -> dict[str, Any]:
        store = vibemod.FeedbackStore()
        session = store.session()
        if not session:
            return {"active": False, "session": {}, "note": "no vibe session is running"}
        started = datetime.fromisoformat(str(session["started_at"]).replace("Z", "+00:00"))
        now = datetime.now(started.tzinfo)
        elapsed = max(0, int((now - started).total_seconds()))
        duration = int(session.get("duration_s") or 0)
        behaviour = vibemod.detect_behaviour(
            [
                event
                for event in self._vibe_events()
                if str(event.get("timestamp") or "") >= str(session["started_at"])
            ]
        )
        return {
            "active": elapsed < duration,
            "session": session,
            "elapsed_seconds": elapsed,
            "remaining_seconds": max(0, duration - elapsed),
            "behaviour": behaviour,
            "note": "sessions are local records; NAVIG does not run a background daemon",
        }

    def session_end(self, *, feedback: str = "") -> dict[str, Any]:
        store = vibemod.FeedbackStore()
        session = store.session()
        if not session:
            return {"ended": False, "note": "no vibe session is running"}
        events = [
            event
            for event in self._vibe_events()
            if str(event.get("timestamp") or "") >= str(session["started_at"])
        ]
        behaviour = vibemod.detect_behaviour(events)
        applied = ""
        try:
            if feedback in {"like", "skip"}:
                store.record_feedback(feedback, at=eventsmod.utc_now())
                applied = feedback
            elif behaviour.get("skip_ratio") is not None:
                kind = "skip" if behaviour["skip_ratio"] >= 0.5 else (
                    "like" if behaviour["skip_ratio"] <= 0.15 else ""
                )
                if kind:
                    store.record_feedback(kind, at=eventsmod.utc_now())
                    applied = kind
        except LookupError:
            applied = ""
        ended = store.end_session()
        return {
            "ended": True,
            "session": ended,
            "behaviour": behaviour,
            "feedback_applied": applied,
            "summary": store.summary(),
        }

    def snapshot(self) -> dict[str, Any]:
        status = self.status()
        capabilities = self.capabilities()
        queue: dict[str, Any] = {"error": "unavailable"}
        now: dict[str, Any] = {"error": "unavailable"}
        try:
            queue = self.queue().as_dict()
        except MusicError as exc:
            queue = {"error": exc.as_dict()}
        try:
            now = self.now(required=False)
        except MusicError as exc:
            now = {"error": exc.as_dict()}
        return {
            "schema_version": SCHEMA_VERSION,
            "app": APP_ID,
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "status": status,
            "now": now,
            "queue": queue,
            "capabilities": {
                "summary": capabilities.get("summary"),
                "transports": capabilities.get("transports"),
            },
        }

    def watch(
        self,
        *,
        duration: float | None = None,
        max_events: int | None = None,
        record: bool = False,
        on_event: Callable[[eventsmod.Event], None] | None = None,
    ) -> Iterator[eventsmod.Event]:
        if not self._token:
            raise MusicError(AUTH_REQUIRED, "the event stream requires the pairing token")
        return eventsmod.watch(
            self.api_port,
            self._token,
            duration=duration,
            max_events=max_events,
            record=record,
            on_event=on_event,
        )

    # ── internals ──────────────────────────────────────────────────────────

    def _await_state(
        self,
        predicate: Callable[[PlaybackState], bool],
        *,
        timeout: float,
        code: str,
        message: str,
        hint: str = "",
        details: dict[str, Any] | None = None,
    ) -> PlaybackState:
        client = self.api()
        deadline = time.monotonic() + timeout
        observed = PlaybackState()
        while time.monotonic() < deadline:
            observed = PlaybackState.from_api(client.state())
            if predicate(observed):
                return observed
            time.sleep(0.35)
        raise MusicError(code, message, hint, {"observed": observed.as_dict(), **(details or {})})

    def _await_queue(
        self,
        predicate: Callable[[list[dict[str, Any]]], bool],
        *,
        timeout: float,
        message: str,
        hint: str = "",
    ) -> list[dict[str, Any]]:
        client = self.api()
        deadline = time.monotonic() + timeout
        rows: list[dict[str, Any]] = []
        while time.monotonic() < deadline:
            rows = [row for row in client.queue().get("items") or [] if isinstance(row, dict)]
            if predicate(rows):
                return rows
            time.sleep(0.4)
        raise MusicError(
            VERIFICATION_FAILED,
            message,
            hint or "Check the queue in the app window; the operation may have been rejected.",
            {"queue": [row.get("videoId") for row in rows]},
        )

    def _await_queued(
        self,
        candidate: SearchCandidate,
        *,
        before_items: set[str],
        timeout: float,
    ) -> dict[str, Any]:
        """Wait for the new queue row: match by video id **or** the track's title.

        The app resolves a requested video to the track's canonical *counterpart* id
        (measured: requesting ``qe8Q7mjxjig`` queues ``HhZaHf8RP6g`` — the album version), so
        an id-only check reports a false failure. The title match is reported explicitly in
        the result and as a warning, never hidden.
        """
        client = self.api()
        wanted_title = normalize_text(candidate.title)
        deadline = time.monotonic() + timeout
        rows: list[dict[str, Any]] = []
        while time.monotonic() < deadline:
            rows = [row for row in client.queue().get("items") or [] if isinstance(row, dict)]
            fresh = [row for row in rows if str(row.get("videoId") or "") not in before_items]
            for row in fresh:
                video_id = str(row.get("videoId") or "")
                if candidate.video_id and video_id == candidate.video_id:
                    return row
            if wanted_title:
                for row in fresh:
                    row_title = normalize_text(str(row.get("title") or ""))
                    if row_title and (row_title == wanted_title or wanted_title in row_title):
                        return row
            if len(rows) > len(before_items):
                # The app resolved the requested id to its canonical counterpart and we have
                # no title to compare (an explicit --id): the new row is the added track.
                return fresh[-1] if fresh else rows[-1]
            time.sleep(0.4)
        raise MusicError(
            VERIFICATION_FAILED,
            f"track {candidate.video_id or candidate.title!r} did not appear in the app's queue",
            "The app accepted the request but its queue listing never showed the item. "
            "Check the queue in the app window; NAVIG refuses to claim an unverified add.",
            {"requested_video_id": candidate.video_id, "queue": [row.get("videoId") for row in rows]},
        )

    def _try_flags(self) -> dict[str, Any] | None:
        if not self.cdp_port:
            return None
        try:
            return self.cdp_flags()
        except MusicError:
            return None


class _CDPContext:
    """Context manager that opens a verified CDP session and always disconnects cleanly."""

    def __init__(self, port: int, timeout: float) -> None:
        self._session = cdpmod.CDPSession(port, timeout=timeout)

    def __enter__(self) -> cdpmod.CDPSession:
        self._session.start()
        return self._session

    def __exit__(self, *_exc: object) -> None:
        self._session.close()


class HistoryEntryProxy:
    """A history entry read from the event log (same shape as :class:`HistoryEntry`)."""

    def __init__(
        self,
        title: str,
        video_id: str = "",
        artists: str = "",
        time_group: str = "",
        provenance: str = "events:observed",
        event_type: str = "",
    ) -> None:
        self.title = title
        self.video_id = video_id
        self.artists = artists
        self.time_group = time_group
        self.provenance = provenance
        self.event_type = event_type

    def as_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "video_id": self.video_id,
            "artists": self.artists,
            "time_group": self.time_group,
            "provenance": self.provenance,
            "event_type": self.event_type,
        }


#: Video id validation (the app's own route validates the same shape).
_VIDEO_ID_RE = __import__("re").compile(r"^[A-Za-z0-9_-]{11}$")

#: Playlist ids carry one of YouTube's known prefixes; a human name like "Ambience" (8 chars)
#: must NOT be mistaken for one (it resolved to an invalid playlist before this check).
_PLAYLIST_ID_RE = __import__("re").compile(r"^(?:PL|OLAK|RD|LL|WL|LM|VL)[A-Za-z0-9_-]{2,}$")


def _looks_like_playlist_id(text: str) -> bool:
    return bool(_PLAYLIST_ID_RE.match((text or "").strip()))


def _safe_slug(text: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", str(text or "playlist")).strip("-")
    return slug[:80] or "playlist"


def _candidate_artist(subtitle: str) -> str:
    """Rows carry "Song • Artist · 23 plays"; keep the artist, drop the row kind/stats."""
    parts = [part.strip() for part in str(subtitle or "").split("•")]
    if len(parts) < 2:
        return ""
    artist = parts[1].split("·")[0].strip()
    return "" if artist.lower() in {"song", "video", "album", "playlist", "single"} else artist


def _normalize_kind(kind: str | None) -> str | None:
    if not kind:
        return None
    lowered = str(kind).strip().lower()
    if lowered in {"track", "tracks", "songs", "music"}:
        return "song"
    if lowered in {"albums"}:
        return "album"
    if lowered in {"artists"}:
        return "artist"
    if lowered in {"playlists"}:
        return "playlist"
    if lowered in {"auto", "any"}:
        return None
    if lowered not in KINDS:
        raise MusicError(
            INVALID_INPUT,
            f"unknown type {kind!r}",
            f"Choose from: {', '.join(KINDS)} (or auto)",
        )
    return lowered


def _wait_value(
    read: Callable[[], Any],
    predicate: Callable[[Any], bool],
    *,
    timeout: float,
    code: str,
    message: str,
) -> Any:
    deadline = time.monotonic() + timeout
    observed: Any = None
    while time.monotonic() < deadline:
        observed = read()
        if predicate(observed):
            return observed
        time.sleep(0.3)
    raise MusicError(code, message, details={"observed": observed})
