"""The app's authenticated local HTTP API — the primary transport.

Endpoints and payloads are taken from the installed build (1.8.4-rc.0), not guessed:

    GET  /                       → {"name": "YTMDesktop2 Api", "authRequired": true, "routes": [...]}
    GET  /track                  → current track record (or null)
    GET  /track/state            → {id, playing, progress, duration, liked, disliked, loop, ...}
    GET  /nav/queue              → {items: [{index, videoId, title}], count, storeHooked}
    POST /track/{play,pause,toggle-play-state,next,prev,seek,volume,volume-up,volume-down,
                repeat,shuffle,like,dislike,forward,backward}
    POST /nav/{watch,playlist,channel,queue,queue/clear,open,home}
    POST /auth/{requestcode,request}

Auth is ``Authorization: Bearer <token>`` against ``api.authRequired: true``; the token is
minted by the app's own pairing flow (:mod:`navig_youtube_music.auth`). Some payloads are
plain JSON scalars (``like`` takes ``true``/``false``), so the client accepts any JSON body.

The client is deliberately thin: it maps transport failures to typed errors and does **no**
verification. Postcondition checks live in :mod:`navig_youtube_music.service`, one layer up,
so a test can exercise the transport without pretending to verify playback.
"""

from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request
from typing import Any

from . import app as appmod
from .errors import (
    API_DISABLED,
    API_FORBIDDEN,
    API_UNAUTHENTICATED,
    API_UNREACHABLE,
    APP_UNRESPONSIVE,
    INVALID_INPUT,
    MusicError,
    NOT_LOGGED_IN,
)

#: Commands that mutate the app's state — used by callers to pick a safety class.
WRITE_OPERATIONS = frozenset(
    {
        "play",
        "pause",
        "toggle",
        "next",
        "previous",
        "seek",
        "volume",
        "repeat",
        "shuffle",
        "like",
        "watch",
        "playlist",
        "channel",
        "queue_add",
        "queue_clear",
    }
)


class NativeApi:
    """One authenticated session against the running app's local API.

    ``port`` comes from the verified identity (:mod:`navig_youtube_music.app`), never from a
    user flag alone; ``token`` comes from the vault. Every request is bounded by ``timeout``.
    """

    transport = "native-api"

    def __init__(
        self,
        port: int,
        token: str = "",
        *,
        timeout: float = 8.0,
        host: str = "127.0.0.1",
    ) -> None:
        if not appmod.is_loopback_url(f"http://{host}/"):
            raise MusicError(API_UNREACHABLE, f"refusing a non-loopback API host: {host}")
        self.port = int(port)
        self.host = host
        self.timeout = float(timeout)
        self._token = (token or "").strip()

    # ── identity ──────────────────────────────────────────────────────────────

    def root(self) -> dict[str, Any]:
        """The API's own identity document (used before anything else is called)."""
        return self._request("GET", "/", require_auth=False)

    def verify_identity(self) -> dict[str, Any]:
        info = self.root()
        if appmod.API_NAME_MARKER not in str(info.get("name", "")).lower():
            raise MusicError(
                API_UNREACHABLE,
                f"port {self.port} answers HTTP but is not the YouTube Music desktop API",
                "The app's local API identifies itself as 'YTMDesktop2 Api'. "
                f"Port owner: {appmod.port_owner_hint(self.port) or 'unknown'}.",
                {"port": self.port, "root": info.get("name")},
            )
        return {
            "name": info.get("name"),
            "channel": info.get("channel", ""),
            "auth_required": bool(info.get("authRequired", False)),
            "routes": list(info.get("routes") or []),
            "port": self.port,
        }

    # ── reads ─────────────────────────────────────────────────────────────────

    def track(self) -> dict[str, Any] | None:
        return self._request("GET", "/track") or None

    def state(self) -> dict[str, Any]:
        data = self._request("GET", "/track/state")
        return data if isinstance(data, dict) else {}

    def queue(self) -> dict[str, Any]:
        data = self._request("GET", "/nav/queue")
        return data if isinstance(data, dict) else {"items": [], "count": 0}

    def volume_read(self) -> int:
        """Read the volume: the app exposes no GET; an empty POST returns the current level."""
        data = self._request("POST", "/track/volume", None)
        try:
            return int(data.get("volume"))
        except (AttributeError, TypeError, ValueError):
            raise MusicError(APP_UNRESPONSIVE, "the app returned no volume reading") from None

    # ── playback ──────────────────────────────────────────────────────────────

    def play(self) -> dict[str, Any]:
        return self._dict(self._request("POST", "/track/play"))

    def pause(self) -> dict[str, Any]:
        return self._dict(self._request("POST", "/track/pause"))

    def toggle(self) -> dict[str, Any]:
        return self._dict(self._request("POST", "/track/toggle-play-state"))

    def next(self) -> Any:
        return self._request("POST", "/track/next")

    def previous(self) -> Any:
        return self._request("POST", "/track/prev")

    def seek(self, milliseconds: int, *, absolute: bool = True) -> Any:
        body: dict[str, Any] = {"time": int(milliseconds)}
        if absolute:
            body["type"] = "seek"
        return self._request("POST", "/track/seek", body)

    def volume(self, level: int) -> int:
        data = self._request("POST", "/track/volume", {"volume": int(level)})
        return int(data.get("volume", level))

    def repeat(self) -> dict[str, Any]:
        """Cycle repeat mode (the API has no explicit setter). Returns {loop, isPlaying, time}."""
        return self._dict(self._request("POST", "/track/repeat"))

    def shuffle(self) -> dict[str, Any]:
        return self._dict(self._request("POST", "/track/shuffle"))

    def like(self, liked: bool) -> bool:
        data = self._request("POST", "/track/like", bool(liked))
        return bool(data)

    def dislike(self, disliked: bool) -> bool:
        data = self._request("POST", "/track/dislike", bool(disliked))
        return bool(data)

    # ── navigation / queue ────────────────────────────────────────────────────

    def watch(self, video_id: str, playlist_id: str | None = None) -> Any:
        body: dict[str, Any] = {"videoId": video_id}
        if playlist_id:
            body["playlistId"] = playlist_id
        return self._request("POST", "/nav/watch", body)

    def playlist(self, playlist_id: str, *, play: bool = False) -> Any:
        return self._request(
            "POST", "/nav/playlist", {"playlistId": playlist_id, "play": bool(play)}
        )

    def channel(self, *, channel_id: str = "", handle: str = "") -> Any:
        body = {key: value for key, value in (("channelId", channel_id), ("handle", handle)) if value}
        return self._request("POST", "/nav/channel", body)

    def queue_add(self, *, video_id: str = "", playlist_id: str = "") -> Any:
        body = {key: value for key, value in (("videoId", video_id), ("playlistId", playlist_id)) if value}
        return self._request("POST", "/nav/queue", body)

    def queue_clear(self) -> Any:
        """Destructive: clears the upcoming queue. Callers gate this behind an explicit --yes."""
        return self._request("POST", "/nav/queue/clear")

    def home(self) -> Any:
        return self._request("POST", "/nav/home")

    def open_url(self, url: str) -> Any:
        return self._request("POST", "/nav/open", {"url": url})

    # ── pairing (unauthenticated by design) ───────────────────────────────────

    def auth_request_code(self, app_id: str, app_name: str, app_version: str) -> str:
        data = self._request(
            "POST",
            "/auth/requestcode",
            {"appId": app_id, "appName": app_name, "appVersion": app_version},
            require_auth=False,
            timeout=8.0,
        )
        code = str((data or {}).get("code") or "").strip()
        if not code:
            raise MusicError(API_FORBIDDEN, "the app did not return a pairing code")
        return code

    def auth_request(self, app_id: str, code: str, *, timeout: float = 36.0) -> str:
        """Wait for the operator to approve the pairing in the app; returns the token."""
        data = self._request(
            "POST",
            "/auth/request",
            {"appId": app_id, "code": code},
            require_auth=False,
            timeout=timeout,
        )
        token = str((data or {}).get("token") or "").strip()
        if not token:
            raise MusicError(API_FORBIDDEN, "the app approved the client but returned no token")
        return token

    # ── transport ─────────────────────────────────────────────────────────────

    def _request(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        require_auth: bool = True,
        timeout: float | None = None,
    ) -> Any:
        if require_auth and not self._token:
            raise MusicError(
                API_UNAUTHENTICATED,
                "this app requires a paired API token",
                "Run `navig music attach` and approve NAVIG in the app's Authentication settings.",
            )
        url = f"http://{self.host}:{self.port}{path}"
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        effective_timeout = float(timeout or self.timeout)
        try:
            with appmod.open_loopback(request, timeout=effective_timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            raise self._http_error(exc, path) from None
        except (socket.timeout, TimeoutError) as exc:
            raise MusicError(
                APP_UNRESPONSIVE,
                f"the app's local API did not answer {method} {path} within {effective_timeout:.0f}s",
                "The app may be wedged or starting. The plugin never restarts it: "
                "quit and reopen YouTube Music for Desktop, then retry.",
                {"port": self.port, "path": path},
            ) from exc
        except (urllib.error.URLError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise MusicError(
                API_UNREACHABLE,
                f"the app's local API is not reachable on 127.0.0.1:{self.port} ({reason})",
                "Enable the API in the app: Settings → API & Integrations → API, then `navig music doctor`.",
                {"port": self.port, "reason": str(reason)},
            ) from None
        if not raw:
            return None
        try:
            return json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            raise MusicError(
                APP_UNRESPONSIVE,
                f"the app's local API returned non-JSON for {method} {path}",
                "Usually a proxy or another service on the port. `navig music doctor` verifies identity.",
                {"port": self.port, "path": path},
            ) from None

    def _http_error(self, exc: urllib.error.HTTPError, path: str) -> MusicError:
        try:
            raw = exc.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            raw = ""
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = {}
        message = str((payload or {}).get("error") or raw.strip() or exc.reason)
        if exc.code == 401:
            return MusicError(
                API_UNAUTHENTICATED,
                f"the app rejected the API token for {path}",
                "The pairing was revoked or belongs to another install. Run `navig music attach --force`.",
                {"status": 401},
            )
        if exc.code == 400:
            return MusicError(
                INVALID_INPUT,
                f"the app rejected the request: {message}",
                "Check the value (the app validates ids and time ranges itself).",
                {"status": 400, "path": path},
            )
        if exc.code == 404:
            return MusicError(
                NOT_LOGGED_IN,
                f"the app has nothing at {path}: {message}",
                "Play or open something in the app first, then retry.",
                {"status": 404, "path": path},
            )
        if exc.code == 503:
            return MusicError(
                APP_UNRESPONSIVE,
                f"the app is not ready yet: {message}",
                "Its YouTube Music view is still loading. Wait a moment and retry.",
                {"status": 503, "path": path},
            )
        if exc.code == 403:
            return MusicError(API_FORBIDDEN, message, "The app refused this operation.")
        return MusicError(
            API_DISABLED,
            f"the app's local API returned HTTP {exc.code}: {message}",
            "`navig music doctor` shows the app and API state.",
            {"status": exc.code, "path": path},
        )

    @staticmethod
    def _dict(value: Any) -> dict[str, Any]:
        return value if isinstance(value, dict) else {}
