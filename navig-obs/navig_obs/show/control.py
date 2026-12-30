"""The control channel: a show's control room asks, this machine's OBS answers.

A control room never touches OBS. Each press is recorded on the show's API as
an *intent* with a revision; navig-obs on the OBS machine is the ONE writer. It
polls the pending intents, applies each in OBS, reads OBS back and
acknowledges ``applied`` (with what it read) or ``failed`` (with why):

    GET  <air.api><control.pendingPath>?since=<revision>
         -> {"intents": [{intentId, kind, args, appliedRevision, actorKind,
             createdAt, expiresAt}, ...], "latch": {...}, "show": {...}, ...}
    POST <air.api><control.ackPath>        ({id} = the intent id)
         {"result": "applied"|"failed", "observed": {...}, "error": "..."}
         -> 200 (a replay of the same ack is 200 too) · 409 already settled /
            not pending · 410 expired (the read-back is still kept) · 404 unknown

Both carry ``Authorization: Bearer <token>`` — the air lease's credential
(``NAVIG_OBS_AIR_TOKEN``, else the vault entry named by the profile's
``air.vault.token``). The API base is ``NAVIG_OBS_AIR_API``, else ``air.api``.
A 404 on the pending route means "control is off" (switched off, or this token
is not the API's): the loop backs off quietly and says so once.

Kinds:

* ``set_preview {scene}`` — studio mode on if needed, then the preview scene.
* ``take {scene?}`` — preview to program (a studio-mode transition; without
  studio mode, ``scene`` goes straight to program). ``scene`` names what the
  operator saw in preview: if OBS's preview is another scene, it is refused.
* ``emergency_cut {reason?}`` — program to the profile's safe scene
  (``scenes.emergency``, else ``scenes.signalLost``, else ``scenes.brb``) at
  once, ahead of anything queued with it; every intent queued *before* the cut
  is acknowledged failed (``superseded_by_emergency_cut``) and never applied.
  The cut latches this machine: preview, take and cue are refused until a
  ``clear_latch``.
* ``clear_latch`` — no OBS move; clears the local latch, acks the read-back.
* ``cue {cue}`` — fires the cue book's cue through the one cue input.

Rules: an intent whose ``expiresAt`` has passed is skipped (no move, no ack);
an intentId is applied at most once per process, whatever the API hands out
again; OBS closed is a ``failed`` ack (the room shows "not confirmed"), never
a crash; an ack that does not land is retried, never re-applied.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable

from navig_obs.engine.errors import ObsError, ObsRequestError

_log = logging.getLogger(__name__)

KINDS = ("set_preview", "take", "emergency_cut", "clear_latch", "cue")
USER_AGENT = "navig-obs/control"
MAX_OBSERVED_BYTES = 8 * 1024
MAX_ERROR_CHARS = 200
CONFIRM_SECONDS = 4.0  # a transition takes its time; read back until it lands
CONFIRM_STEP = 0.1
UNSENT_KEEP_SECONDS = 150.0  # past the longest intent TTL the API answers 410
NET_BACKOFF = (2.0, 60.0)
OFF_BACKOFF = (30.0, 300.0)
UNCONFIGURED_WAIT = 300.0
LIVE, READY, OFFLINE, DEGRADED = "LIVE", "READY", "OFFLINE", "DEGRADED"
# The API's clock, from its Date header: expiry is judged on the server's time,
# so a workstation clock that drifted never skips (or applies) the wrong intent.
SERVER_TIME = "_serverTime"


class ControlRefused(Exception):
    """An intent that cannot be applied; ``str(exc)`` is the short ack error."""


class ControlNetError(Exception):
    """The show's API could not be reached."""


# ── configuration ───────────────────────────────────────────────────────────
@dataclass(frozen=True)
class ControlConfig:
    api: str = ""
    pending_path: str = ""
    ack_path: str = ""
    poll_seconds: float = 2.0
    safe_scene: str = ""

    @property
    def configured(self) -> bool:
        return bool(self.api and self.pending_path and "{id}" in self.ack_path)

    def pending_url(self, since: int) -> str:
        return f"{self.api}{self.pending_path}?since={int(since)}"

    def ack_url(self, intent_id: str) -> str:
        return self.api + self.ack_path.replace("{id}", urllib.parse.quote(intent_id, safe=""))


def load_config(api_override: str = "") -> ControlConfig:
    from navig_obs.show import profile as profile_mod

    p = profile_mod.active()
    api = (api_override or os.environ.get("NAVIG_OBS_AIR_API") or p.text("air.api")).strip().rstrip("/")
    poll = p.get("control.pollSeconds", 2.0)
    try:
        poll_s = min(30.0, max(0.5, float(poll)))
    except (TypeError, ValueError):
        poll_s = 2.0
    safe = p.text("scenes.emergency") or p.text("scenes.signalLost") or p.text("scenes.brb")
    return ControlConfig(
        api=api,
        pending_path=p.text("control.pendingPath"),
        ack_path=p.text("control.ackPath"),
        poll_seconds=poll_s,
        safe_scene=safe,
    )


def resolve_token() -> str | None:
    """The air lease's bearer: env first, then the profile's vault entry. Never printed."""
    value = os.environ.get("NAVIG_OBS_AIR_TOKEN")
    if value and value.strip():
        return value.strip()
    from navig_obs.commands.air import _secret, vault_paths

    vault_token = vault_paths()[0]
    return _secret("NAVIG_OBS_AIR_TOKEN", vault_token) if vault_token else None


def http_json(method: str, url: str, *, token: str, body: dict[str, Any] | None = None,
              timeout: float = 10.0) -> tuple[int, dict[str, Any]]:
    """One JSON call: ``(status, body)`` for any HTTP answer; raises :class:`ControlNetError`."""
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)  # noqa: S310 — https/loopback base
    req.add_header("accept", "application/json")
    req.add_header("user-agent", USER_AGENT)  # an edge may refuse urllib's default agent
    req.add_header("authorization", f"Bearer {token}")
    if data is not None:
        req.add_header("content-type", "application/json")
    date = None
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:  # noqa: S310
            status, raw, date = res.status, res.read(), res.headers.get("Date")
    except urllib.error.HTTPError as err:
        status = err.code
        try:
            raw = err.read()
        except OSError:
            raw = b""
    except (urllib.error.URLError, TimeoutError, OSError) as err:
        raise ControlNetError(str(getattr(err, "reason", err))) from err
    try:
        doc = json.loads(raw.decode("utf-8") or "{}")
    except ValueError:
        doc = {}
    doc = doc if isinstance(doc, dict) else {}
    if date:
        try:
            doc[SERVER_TIME] = parsedate_to_datetime(date).timestamp()
        except (TypeError, ValueError):
            pass
    return status, doc


# ── OBS read-back ───────────────────────────────────────────────────────────
def _ask(c: Any, rtype: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
    try:
        return (c.request(rtype, data) if data is not None else c.request(rtype)) or {}
    except ObsRequestError:
        return {}


def studio_on(c: Any) -> bool:
    return bool(_ask(c, "GetStudioModeEnabled").get("studioModeEnabled"))


def read_back(c: Any) -> dict[str, Any]:
    """What OBS really shows: program, preview (studio mode only), outputs."""
    studio = studio_on(c)
    return {
        "program": _ask(c, "GetCurrentProgramScene").get("currentProgramSceneName") or None,
        "preview": (_ask(c, "GetCurrentPreviewScene").get("currentPreviewSceneName") or None)
        if studio else None,
        "studioMode": studio,
        "streaming": bool(_ask(c, "GetStreamStatus").get("outputActive")),
        "recording": bool(_ask(c, "GetRecordStatus").get("outputActive")),
    }


def _short(text: str) -> str:
    return " ".join(str(text).split())[:MAX_ERROR_CHARS]


def _expired(intent: dict[str, Any], now: float) -> bool:
    raw = intent.get("expiresAt")
    if not isinstance(raw, str) or not raw:
        return False
    try:
        at = datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return False
    return at <= now


def _valid(intent: Any) -> bool:
    return (
        isinstance(intent, dict)
        and isinstance(intent.get("intentId"), str)
        and bool(intent["intentId"])
        and isinstance(intent.get("appliedRevision"), int)
        and not isinstance(intent.get("appliedRevision"), bool)
    )


def _args(intent: dict[str, Any]) -> dict[str, Any]:
    a = intent.get("args")
    return a if isinstance(a, dict) else {}


@dataclass
class Poll:
    """One pass: when to poll next, and what was decided for each intent."""

    delay: float
    decisions: list[dict[str, Any]] = field(default_factory=list)


# ── the loop ────────────────────────────────────────────────────────────────
class ControlLoop:
    def __init__(
        self,
        config: ControlConfig,
        *,
        client_factory: Callable[[], Any],
        token_source: Callable[[], str | None] = resolve_token,
        http: Callable[..., tuple[int, dict[str, Any]]] = http_json,
        cue: Callable[[Any, str], None] | None = None,
        now: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        status_path: Path | None = None,
    ) -> None:
        self.config = config
        self._client_factory = client_factory
        self._token_source = token_source
        self._token: str | None = None
        self._http = http
        self._cue = cue
        self._now = now
        self._sleep = sleep
        self._status_path = status_path
        self.since = 0
        self.done: dict[str, str] = {}  # intentId -> applied|failed|expired|superseded
        self._unsent: dict[str, tuple[float, str, dict[str, Any]]] = {}
        self.latched = False
        self.state = "idle"
        self.detail = ""
        self.reachable: bool | None = None
        self.last_ack: dict[str, Any] | None = None
        self._failures = 0
        self._skew = 0.0  # server clock minus ours, seconds
        self._show: tuple[str, int, str | None] | None = None  # (state, since ms, previous)

    # ── status ──────────────────────────────────────────────────────────────
    def status(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "detail": self.detail or None,
            "since": self.since,
            "latched": self.latched,
            "reachable": self.reachable,
            "lastAck": self.last_ack,
            "unsentAcks": len(self._unsent),
            "safeScene": self.config.safe_scene or None,
        }

    def _set_state(self, state: str, detail: str = "") -> None:
        changed = state != self.state
        self.state, self.detail = state, detail
        if changed:
            line = f"obs-show: control {state}" + (f" ({detail})" if detail else "")
            (_log.warning if state in ("unreachable", "no-token") else _log.info)(line)
            self._save()

    def _save(self) -> None:
        if self._status_path is None:
            return
        try:
            self._status_path.parent.mkdir(parents=True, exist_ok=True)
            doc = {**self.status(), "updatedAt": int(self._now() * 1000)}
            self._status_path.write_text(json.dumps(doc, indent=2), encoding="utf-8")
        except OSError:
            pass  # status is a convenience; the loop never stops for it

    # ── one pass ────────────────────────────────────────────────────────────
    def poll_once(self, *, dry_run: bool = False) -> Poll:
        cfg = self.config
        if not cfg.configured:
            self._set_state("unconfigured", "the show profile declares no air.api + control paths")
            return Poll(UNCONFIGURED_WAIT)
        token = self._token or self._token_source()
        if not token:
            self._set_state("no-token", "no air token in the env or the vault")
            return Poll(UNCONFIGURED_WAIT)
        self._token = token
        if not dry_run:
            self._flush_unsent()
        try:
            status, body = self._http("GET", cfg.pending_url(self.since), token=token)
        except ControlNetError as exc:
            return Poll(self._backoff("unreachable", _short(str(exc)), NET_BACKOFF, reachable=False))
        if status == 404:
            # Switched off, or not this token: the door does not exist. Quiet.
            self._token = None  # a rotated vault token is read again next time
            return Poll(self._backoff("control-off", "", OFF_BACKOFF, reachable=True))
        if status != 200:
            return Poll(self._backoff("unreachable", f"HTTP {status}", NET_BACKOFF, reachable=True))
        self._failures = 0
        self.reachable = True
        self._set_state("ok")
        server_time = body.pop(SERVER_TIME, None)
        self._skew = (server_time - self._now()) if isinstance(server_time, (int, float)) else 0.0
        intents = [i for i in (body.get("intents") or []) if _valid(i)]
        latch = body.get("latch") if isinstance(body.get("latch"), dict) else {}
        api_latched = bool(latch.get("latched"))
        if not dry_run:
            if not intents:
                self.latched = api_latched  # reconcile when nothing is in flight
            elif api_latched:
                self.latched = True
        decisions = self.handle(intents, dry_run=dry_run)
        return Poll(cfg.poll_seconds, decisions)

    def _backoff(self, state: str, detail: str, bounds: tuple[float, float], *, reachable: bool) -> float:
        self._failures += 1
        self.reachable = reachable
        self._set_state(state, detail)
        lo, hi = bounds
        return min(hi, lo * (2 ** min(self._failures - 1, 10)))

    def handle(self, intents: list[dict[str, Any]], *, dry_run: bool = False) -> list[dict[str, Any]]:
        """Apply a batch: expired skipped, a cut first, everything else in revision order."""
        ordered = sorted(intents, key=lambda i: i["appliedRevision"])
        now = self._now() + self._skew
        out: list[dict[str, Any]] = []
        live: list[dict[str, Any]] = []
        for i in ordered:
            iid = i["intentId"]
            if iid in self.done:
                out.append(self._decision(i, "duplicate"))
            elif _expired(i, now):
                if not dry_run:
                    self.done[iid] = "expired"
                out.append(self._decision(i, "expired"))
            else:
                live.append(i)
        cuts = [i for i in live if i.get("kind") == "emergency_cut"]
        rest = live
        if cuts:
            top = max(i["appliedRevision"] for i in cuts)
            out.append(self._run(cuts[-1], dry_run, also=cuts[:-1]))
            for i in live:
                if i.get("kind") != "emergency_cut" and i["appliedRevision"] < top:
                    out.append(self._supersede(i, dry_run))
            rest = [i for i in live if i["appliedRevision"] > top]
        for i in rest:
            out.append(self._run(i, dry_run))
        if not dry_run:
            for i in ordered:
                self.since = max(self.since, i["appliedRevision"])
            self._save()
        return out

    @staticmethod
    def _decision(i: dict[str, Any], action: str, **extra: Any) -> dict[str, Any]:
        return {"intentId": i["intentId"], "kind": i.get("kind"), "revision": i["appliedRevision"],
                "action": action, **extra}

    def _supersede(self, i: dict[str, Any], dry_run: bool) -> dict[str, Any]:
        if dry_run:
            return self._decision(i, "superseded")
        self.done[i["intentId"]] = "superseded"
        self._ack(i, "failed", None, "superseded_by_emergency_cut")
        return self._decision(i, "superseded", result="failed")

    def _run(self, i: dict[str, Any], dry_run: bool, also: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        if dry_run:
            return self._decision(i, "apply")
        group = [i, *(also or [])]
        for x in group:
            self.done[x["intentId"]] = "applying"  # never twice, even if the move dies
        try:
            result, observed, error = self._apply(i)
        except Exception as exc:  # noqa: BLE001 — one bad intent never ends the loop
            _log.exception("obs-show: control %s failed", i.get("kind"))
            result, observed, error = "failed", None, _short(f"internal: {exc}")
        for x in group:
            self.done[x["intentId"]] = result
            self._ack(x, result, observed, error)
        return self._decision(i, "apply", result=result, error=error, observed=observed)

    # ── applying ────────────────────────────────────────────────────────────
    def _apply(self, i: dict[str, Any]) -> tuple[str, dict[str, Any] | None, str | None]:
        kind = i.get("kind")
        args = _args(i)
        if kind not in KINDS:
            return "failed", None, _short(f"unknown_kind:{kind}")
        if kind == "clear_latch":
            self.latched = False
            return "applied", self._observe_safe(), None
        if kind == "emergency_cut":
            self.latched = True  # the cut holds locally even when OBS does not answer
        elif self.latched:
            return "failed", self._observe_safe(), "latched"
        rb: dict[str, Any] | None = None
        client = None
        try:
            client = self._client_factory()
            client.connect()
            try:
                rb = self._move(client, kind, args)
            except ControlRefused as exc:
                return "failed", self._observed(read_back(client)), _short(str(exc))
        except ObsError as exc:
            return "failed", self._observed(None), _short(f"obs_unavailable: {exc}")
        except OSError as exc:
            return "failed", self._observed(None), _short(f"obs_unavailable: {exc}")
        finally:
            if client is not None:
                try:
                    client.close()
                except Exception:  # noqa: BLE001 — already gone
                    pass
        reason = _short(str(args["reason"])) if kind == "emergency_cut" and args.get("reason") else None
        return "applied", self._observed(rb, reason=reason), None

    def _move(self, c: Any, kind: str, args: dict[str, Any]) -> dict[str, Any]:
        if kind == "set_preview":
            scene = args.get("scene")
            if not isinstance(scene, str) or not scene:
                raise ControlRefused("scene_required")
            self._ensure_studio(c)
            self._obs(c, "SetCurrentPreviewScene", {"sceneName": scene})
            return self._confirm(c, lambda rb: rb["preview"] == scene, "preview_not_confirmed")
        if kind == "take":
            scene = args.get("scene") if isinstance(args.get("scene"), str) and args.get("scene") else None
            if studio_on(c):
                preview = _ask(c, "GetCurrentPreviewScene").get("currentPreviewSceneName") or None
                if not preview:
                    raise ControlRefused("nothing_in_preview")
                if scene and scene != preview:
                    raise ControlRefused("preview_changed")  # never air what was not seen
                target = preview
                self._obs(c, "TriggerStudioModeTransition", {})
            else:
                if not scene:
                    raise ControlRefused("nothing_in_preview")
                target = scene
                self._obs(c, "SetCurrentProgramScene", {"sceneName": scene})
            return self._confirm(c, lambda rb: rb["program"] == target, "program_not_confirmed")
        if kind == "emergency_cut":
            safe = self.config.safe_scene
            if not safe:
                raise ControlRefused("no_safe_scene")
            self._obs(c, "SetCurrentProgramScene", {"sceneName": safe})
            return self._confirm(c, lambda rb: rb["program"] == safe, "program_not_confirmed")
        # cue
        name = args.get("cue")
        if not isinstance(name, str) or not name:
            raise ControlRefused("cue_required")
        if self._cue is None:
            raise ControlRefused("no_cue_book")
        self._cue(c, name)
        return read_back(c)

    @staticmethod
    def _obs(c: Any, rtype: str, data: dict[str, Any]) -> None:
        try:
            c.request(rtype, data)
        except ObsRequestError as exc:
            raise ControlRefused(f"obs_refused: {exc.comment}") from exc

    def _ensure_studio(self, c: Any) -> None:
        if studio_on(c):
            return
        self._obs(c, "SetStudioModeEnabled", {"studioModeEnabled": True})
        if not studio_on(c):
            raise ControlRefused("studio_mode_refused")

    def _confirm(self, c: Any, landed: Callable[[dict[str, Any]], bool], error: str) -> dict[str, Any]:
        deadline = time.monotonic() + CONFIRM_SECONDS
        while True:
            rb = read_back(c)
            if landed(rb):
                return rb
            if time.monotonic() >= deadline:
                raise ControlRefused(error)
            self._sleep(CONFIRM_STEP)

    def _observe_safe(self) -> dict[str, Any]:
        """A read-back for a kind that moves nothing; OBS closed reads OFFLINE."""
        client = None
        try:
            client = self._client_factory()
            client.connect()
            return self._observed(read_back(client))
        except (ObsError, OSError):
            return self._observed(None)
        finally:
            if client is not None:
                try:
                    client.close()
                except Exception:  # noqa: BLE001
                    pass

    def _observed(self, rb: dict[str, Any] | None, *, reason: str | None = None) -> dict[str, Any]:
        """The read-back as the API stores it: OBS's scenes plus a show state with its transition."""
        if rb is None:
            state = OFFLINE
            rb = {"program": None, "preview": None, "studioMode": False, "streaming": False,
                  "recording": False, "obs": "unreachable"}
        elif rb.get("streaming") and self.config.safe_scene and rb.get("program") == self.config.safe_scene:
            state = DEGRADED
        elif rb.get("streaming"):
            state = LIVE
        else:
            state = READY
        now_ms = int(self._now() * 1000)
        if self._show is None or self._show[0] != state:
            previous = self._show[0] if self._show else None
            self._show = (state, now_ms, previous)
        doc = {**rb, "state": state, "since": self._show[1], "previous": self._show[2],
               "reason": reason, "latched": self.latched, "observedAt": now_ms}
        if len(json.dumps(doc)) > MAX_OBSERVED_BYTES:  # scene names are short; never send a refused size
            doc = {k: doc[k] for k in ("state", "since", "previous", "latched", "observedAt")}
        return doc

    # ── acknowledging ───────────────────────────────────────────────────────
    def _ack(self, i: dict[str, Any], result: str, observed: dict[str, Any] | None, error: str | None) -> None:
        body: dict[str, Any] = {"result": result}
        if observed:
            body["observed"] = observed
        if error:
            body["error"] = _short(error)
        self._post_ack(i["intentId"], body)

    def _post_ack(self, iid: str, body: dict[str, Any]) -> bool:
        token = self._token or ""
        try:
            status, reply = self._http("POST", self.config.ack_url(iid), token=token, body=body)
        except ControlNetError as exc:
            self._unsent[iid] = (self._now(), iid, body)
            self.reachable = False
            self._set_state("unreachable", _short(str(exc)))
            return False
        if status == 404 and reply.get("error") != "unknown_intent":
            self._unsent[iid] = (self._now(), iid, body)  # control switched off mid-flight
            return False
        if status >= 500:
            self._unsent[iid] = (self._now(), iid, body)
            return False
        self._unsent.pop(iid, None)
        self.last_ack = {"intentId": iid, "result": body["result"], "status": status,
                         "error": body.get("error") or reply.get("error"), "at": int(self._now() * 1000)}
        if status != 200:
            _log.info("obs-show: control ack %s answered %s (%s)", iid, status, reply.get("error"))
        return True

    def _flush_unsent(self) -> None:
        now = self._now()
        for iid, (at, _, body) in list(self._unsent.items()):
            if now - at > UNSENT_KEEP_SECONDS:
                self._unsent.pop(iid, None)  # the API has expired it by now
            else:
                self._post_ack(iid, body)

    # ── the forever loop (the show bridge hosts it) ─────────────────────────
    async def run_forever(self) -> None:
        while True:
            try:
                poll = await asyncio.to_thread(self.poll_once)
                delay = poll.delay
            except Exception:  # noqa: BLE001 — the loop outlives any one pass
                _log.exception("obs-show: control pass failed")
                delay = NET_BACKOFF[1]
            await asyncio.sleep(delay)
