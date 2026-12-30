"""``/api/deck/assistant/speakers`` — speakers on the settings page.

A thin shell over :class:`~navig_voice.setup_flow.SetupFlow`: the page and the terminal
share one controller and one draft. The routes answer only this computer, on top of deck
auth — a microphone is not something to switch on from elsewhere. They act on the computer
NAVIG's gateway runs on, and the page says so.

* ``GET  …/speakers`` — speakers, audio devices and any unfinished setup. Opens nothing.
* ``GET  …/speakers/ring`` — the light-ring loops for the preview.
* ``POST …/speakers/setup/{begin|answer|cancel|save|model}``
* ``POST …/speakers/{id}/test/{output|microphone|note}``
* ``POST …/speakers/{id}/{start|talk|stop|mute|unmute|enable|disable|revoke|repair|remove}``
* ``GET  …/speakers/jobs/{job}`` — a check that outlives one request: the microphone and note
  tests, a model download and a start answer ``{"job": …}`` at once and are read here.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any, Callable

from aiohttp import web

from navig_voice import endpoints, ring, runtime
from navig_voice.devices import DeviceError
from navig_voice.locking import LockBusy
from navig_voice.setup_flow import EDITABLE, SetupFlow

_log = logging.getLogger(__name__)
BASE = "/api/deck/assistant/speakers"
_CONFLICTS = frozenset({"conflict", "mic_busy", "already_running", "busy"})


def _error(code: str, message: str, hint: str = "", status: int = 400) -> web.Response:
    return web.json_response({"ok": False, "error": message, "code": code, "hint": hint}, status=status)


class _Job:
    """One long check. Its answer is handed over once and then forgotten: it can hold words
    somebody just said."""

    def __init__(self, key: str) -> None:
        self.key = key
        self.level = 0.0
        self.cancel = threading.Event()
        self.answer: dict[str, Any] | None = None

    def hear(self, value: float) -> None:
        self.level = value

    def run(self, work: Callable[[], Any]) -> None:
        try:
            self.answer = {"ok": True, "result": work()}
        except Exception as exc:  # noqa: BLE001 - the page needs an answer, the log the details
            code, message, hint, _status = _problem(exc)
            self.answer = {"ok": False, "error": message, "code": code, "hint": hint}


_jobs: dict[str, _Job] = {}
_jobs_lock = threading.Lock()


def _begin(key: str, work: Callable[[_Job], Any]) -> dict[str, Any]:
    with _jobs_lock:
        running = _jobs.get(key)
        if running is not None and running.answer is None:
            raise DeviceError("this check is already running", code="busy")
        job = _jobs[key] = _Job(key)
    threading.Thread(target=job.run, args=(lambda: work(job),), name=f"speaker-{key}", daemon=True).start()
    return {"job": key}


def _job(_flow: SetupFlow, _body: dict[str, Any], path: dict[str, str]) -> dict[str, Any]:
    with _jobs_lock:
        job = _jobs.get(path["job"])
        if job is None:
            raise DeviceError("that check is over", code="not_found")
        if job.answer is None:
            return {"done": False, "level": round(job.level, 2)}
        del _jobs[path["job"]]
    return {"done": True, **job.answer}


def _problem(exc: Exception) -> tuple[str, str, str, int]:
    """``(code, message, hint, status)``. Only known problems show their own words."""
    if isinstance(exc, DeviceError):
        return exc.code, str(exc), exc.hint, 404 if exc.code == "not_found" else 409 if exc.code in _CONFLICTS else 400
    if isinstance(exc, LockBusy):
        return "busy", "another change is being saved", "try again in a moment", 409
    _log.warning("speaker request failed: %s", type(exc).__name__, exc_info=exc)
    hint = str(getattr(exc, "hint", ""))
    return "failed", str(exc) if hint else "that did not work", hint, 500


def _route(work: Callable[[SetupFlow, dict[str, Any], dict[str, str]], Any]) -> Any:
    """Local only; runs *work* off the event loop and maps known problems to an answer."""

    async def handler(request: web.Request) -> web.Response:
        try:
            from navig.gateway.deck.auth import is_local_request  # noqa: PLC0415
        except ImportError:  # an older core: refuse, never guess
            return _error("local_only", "this NAVIG is too old for speaker settings", status=403)
        if not is_local_request(request):
            return _error("local_only", "speakers can only be changed from this computer", status=403)
        body: Any = {}
        if request.method == "POST":
            if request.content_type != "application/json":
                return _error("invalid", "send JSON", status=415)
            try:
                body = await request.json()
            except ValueError:
                return _error("invalid", "the request is not valid JSON")
            if not isinstance(body, dict):
                return _error("invalid", "the request must be an object")
        try:
            data = await asyncio.to_thread(lambda: work(SetupFlow(), body, dict(request.match_info)))
        except Exception as exc:  # noqa: BLE001 - mapped to an answer
            return _error(*_problem(exc))
        return web.json_response({"ok": True, "data": data})

    return handler


def _overview(flow: SetupFlow, _body: dict[str, Any], _path: dict[str, str]) -> dict[str, Any]:
    view = flow.overview()
    try:
        view["endpoints"] = [e.as_dict() for e in endpoints.available()]
    except DeviceError as exc:
        view["endpoints"], view["endpoints_problem"] = [], {"code": exc.code, "message": str(exc), "hint": exc.hint}
    return view


def _setup(flow: SetupFlow, body: dict[str, Any], path: dict[str, str]) -> Any:
    action = path["action"]
    if action == "begin":
        return flow.begin(kind=str(body.get("kind") or "capsula"), device_id=str(body.get("id") or ""),
                          mode=str(body.get("mode") or ""), restart=body.get("restart") is True)
    if action == "answer":
        values = body.get("values")
        if not isinstance(values, dict) or not set(values) <= EDITABLE:
            raise DeviceError("unknown setting", code="invalid")
        return flow.answer(str(body.get("step") or ""), **values)
    if action == "cancel":
        return {"cancelled": flow.cancel()}
    if action == "save":
        return flow.describe(flow.save())
    if action == "model":
        return _begin("model", lambda _job: {"model": flow.download_model()})
    raise DeviceError("unknown action", code="not_found")


def _test(flow: SetupFlow, body: dict[str, Any], path: dict[str, str]) -> Any:
    draft = flow.draft()
    in_setup = bool(draft) and draft["profile"]["id"] == path["id"]
    profile = flow.profile() if in_setup else flow.store.get(path["id"])
    check = path["check"]
    if profile.mode == "simulated" and check != "note":
        raise DeviceError("a simulated speaker has no real audio", code="simulated")
    if check == "output":
        if isinstance(body.get("heard"), bool):
            flow.confirm_output(profile, body["heard"])
            return {"confirmed": body["heard"]}
        return flow.play_chime(profile, str(body.get("output_id") or ""))
    if check == "microphone":
        key = f"{profile.id}-microphone"
        if body.get("cancel") is True:
            job = _jobs.get(key)
            if job is not None:
                job.cancel.set()
            return {"cancelled": job is not None}
        return _begin(key, lambda job: flow.check_microphone(profile, on_level=job.hear, cancel=job.cancel))
    if check == "note":
        if body.get("remove"):
            return {"removed": flow.remove_test_note(str(body["remove"]))}
        return _begin(f"{profile.id}-note", lambda _job: flow.note_test(profile, keep=body.get("keep") is True))
    raise DeviceError("unknown check", code="not_found")


def _act(flow: SetupFlow, body: dict[str, Any], path: dict[str, str]) -> Any:
    device_id, action = path["id"], path["action"]
    if action == "remove":
        if not flow.remove(device_id):
            raise DeviceError("no such speaker", code="not_found")
        return {"removed": True}
    if action == "repair":
        return flow.repair(device_id, input_id=str(body.get("input_id") or ""),
                           output_id=str(body.get("output_id") or ""))
    profile = flow.store.get(device_id)
    if action == "start":
        blocked = profile.blocked()
        if blocked is not None:
            raise blocked
        return _begin(f"{device_id}-start", lambda _job: flow.start(device_id))
    if action in ("enable", "disable"):
        return flow.describe(flow.set_enabled(device_id, action == "enable"))
    if action == "revoke":
        return flow.describe(flow.revoke(device_id))
    if action in ("talk", "stop", "mute", "unmute"):
        reached = runtime.send(device_id, action)
        if not reached and action != "mute":
            raise DeviceError("the speaker is not running", code="not_running", hint="start it first")
        return {"reached": reached, "status": runtime.status(device_id)}
    raise DeviceError("unknown action", code="not_found")


def _ring(_flow: SetupFlow, _body: dict[str, Any], _path: dict[str, str]) -> Any:
    return {"loops": [ring.loop(state) for state in ring.STATES]}


def register(app: web.Application) -> None:
    app.router.add_get(BASE, _route(_overview))
    app.router.add_get(f"{BASE}/ring", _route(_ring))
    app.router.add_get(f"{BASE}/jobs/{{job}}", _route(_job))
    app.router.add_post(f"{BASE}/setup/{{action}}", _route(_setup))
    app.router.add_post(f"{BASE}/{{id}}/test/{{check}}", _route(_test))
    app.router.add_post(f"{BASE}/{{id}}/{{action}}", _route(_act))


__all__ = ["BASE", "register"]
