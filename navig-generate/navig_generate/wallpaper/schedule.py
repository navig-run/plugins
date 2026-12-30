"""A wallpaper that rotates itself — settings, the cron job, and one tick.

The prompt and cadence live in navig's global config (`generate.wallpaper.*`), so the CLI
and the OS read the same values and changing the prompt does **not** require re-registering
the job: the job runs one fixed verb (`navig generate wallpaper tick`) and the verb reads the
settings at fire time.

    navig generate wallpaper schedule --prompt "…" --every day --at 07:30
    navig generate wallpaper tick          # what cron runs; also useful as "rotate now"

Deliberately not a second scheduler: the job is a plain navig cron job, so `navig cron list`
shows it, `navig cron remove` kills it, and it inherits cron's timeout/retry/ledger for free.
"""

from __future__ import annotations

import shutil
import sys
from datetime import datetime, timezone
from typing import Any, Callable

SECTION = "generate.wallpaper"
JOB_NAME = "wallpaper-rotate"
TICK_ARGS = "generate wallpaper tick"

DEFAULTS: dict[str, Any] = {
    "prompt": "",
    "every": "off",  # off | day | week
    "at": "08:00",  # local HH:MM
    "monitor": "primary",
    "style": "fill",
    "mode": "cover",
    "mark": "",
    "n": 1,
    "last_run": "",
    "provider": "",
    # variation: a pool rotates one entry per run; `vary` adds a changing scene clause even
    # with a single prompt, so a weekly rotation never repaints the same picture.
    "pool": [],
    "index": 0,
    "vary": True,
}

#: Appended to every rotation prompt. A bare subject renders as a texture; a wallpaper
#: prompt has to say it is a wide, cinematic, text-free desktop image.
WALLPAPER_CLAUSE = (
    "Cinematic wide desktop wallpaper, 21:9 composition, deep dark palette, one warm "
    "accent, atmospheric depth, no text, no lettering, no logos."
)

EVERY = ("off", "day", "week")
WEEKDAY_LABEL = "Monday"

#: Cycled, not random: a deterministic rotation means the next wallpaper is reproducible
#: from the settings, and two runs in a row never land on the same clause.
VARIATIONS: tuple[str, ...] = (
    "at blue hour, lights just coming on",
    "in heavy rain, wet streets reflecting every light",
    "under a low fog that hides the far side of the city",
    "at first light, cold and empty",
    "on a clear night with a hard moon",
    "in the calm after a storm, air washed clean",
    "at dusk in late autumn, low warm sun",
    "before dawn, almost monochrome",
)


class ScheduleError(RuntimeError):
    """A user-facing failure (bad cadence, daemon offline, cron refused the job)."""


# --------------------------------------------------------------------------- #
# settings
# --------------------------------------------------------------------------- #


def _config():
    from navig.config import get_config_manager  # noqa: PLC0415 — core is a hard dependency

    return get_config_manager()


def load() -> dict[str, Any]:
    """The stored rotation settings, merged over the defaults."""
    data = dict(DEFAULTS)
    stored = _config().get(SECTION, {}) or {}
    if isinstance(stored, dict):
        data.update({k: v for k, v in stored.items() if k in DEFAULTS})
    data["every"] = str(data.get("every") or "off").lower()
    if not isinstance(data.get("pool"), list):
        data["pool"] = [str(data["pool"])] if data.get("pool") else []
    else:
        data["pool"] = [str(p) for p in data["pool"] if str(p).strip()]
    try:
        data["index"] = max(0, int(data.get("index") or 0))
    except (TypeError, ValueError):
        data["index"] = 0
    return data


def save(**patch: Any) -> dict[str, Any]:
    """Write a subset of the settings (unknown keys are ignored, None means "leave")."""
    data = load()
    if isinstance(patch.get("pool"), str):
        patch["pool"] = [part.strip() for part in str(patch["pool"]).split(";") if part.strip()]
    for key, value in patch.items():
        if key in DEFAULTS and value is not None:
            data[key] = value
    _config().set(SECTION, data)
    return data


def next_prompt(data: dict[str, Any] | None = None) -> tuple[str, int, int]:
    """The prompt for THIS run: pool round-robin, plus the variation clause.

    Returns ``(prompt, next_index, variation_number)``. The index only advances when a pool
    is set, so a single-prompt rotation keeps index 0 and simply cycles the variation.
    """
    settings = data or load()
    pool = [str(p) for p in settings.get("pool") or [] if str(p).strip()]
    index = max(0, int(settings.get("index") or 0))
    base = pool[index % len(pool)] if pool else str(settings.get("prompt") or "")
    next_index = index + 1  # advances with or without a pool: the variation rides on it
    variation = index % len(VARIATIONS) if settings.get("vary") else -1
    if variation >= 0 and base:
        base = f"{base}, {VARIATIONS[variation]}"
    return base, next_index, variation

def mark_ran(when: str | None = None) -> None:
    save(last_run=when or datetime.now(timezone.utc).replace(microsecond=0).isoformat())


# --------------------------------------------------------------------------- #
# cadence -> cron
# --------------------------------------------------------------------------- #


def _hhmm(at: str) -> tuple[int, int]:
    raw = str(at or "").strip()
    try:
        hh, _, mm = raw.partition(":")
        hour, minute = int(hh), int(mm or 0)
    except ValueError as exc:
        raise ScheduleError(f"--at expects HH:MM, got {at!r}") from exc
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ScheduleError(f"--at expects a real time, got {at!r}")
    return hour, minute


def cron_expression(every: str, at: str = "08:00") -> str | None:
    """``off`` -> None, ``day`` -> ``M H * * *``, ``week`` -> ``M H * * 1`` (Monday)."""
    cadence = str(every or "off").strip().lower()
    if cadence == "off":
        return None
    if cadence not in EVERY:
        raise ScheduleError(f"--every expects one of {', '.join(EVERY)}, got {every!r}")
    hour, minute = _hhmm(at)
    return f"{minute} {hour} * * 1" if cadence == "week" else f"{minute} {hour} * * *"


def describe(every: str, at: str) -> str:
    cadence = str(every or "off").strip().lower()
    if cadence == "off":
        return "off"
    hour, minute = _hhmm(at)
    clock = f"{hour:02d}:{minute:02d}"
    return f"every day at {clock}" if cadence == "day" else f"every {WEEKDAY_LABEL} at {clock}"


# --------------------------------------------------------------------------- #
# the cron job (through the daemon, exactly like `navig cron add`)
# --------------------------------------------------------------------------- #


def _api(method: str, path: str, payload: dict | None = None) -> dict:
    """Call the daemon's cron API through navig's *authenticated* client.

    A raw HTTP call answers 401 here: the gateway wants a bearer token, and
    ``gateway_request`` is the one place that reads it (`gateway.auth.token`) and unwraps
    the ``{ok, data, error}`` envelope every gateway route answers with.
    """
    from navig.gateway_client import gateway_request, unwrap_envelope  # noqa: PLC0415

    kwargs: dict[str, Any] = {"timeout": 15}
    if payload is not None:
        kwargs["json"] = payload
    try:
        resp = gateway_request(method, path, **kwargs)
    except Exception as exc:  # noqa: BLE001 — offline daemon is the common case
        raise ScheduleError(
            "the navig daemon is not reachable, so the rotation job cannot be scheduled "
            "(start it with: navig service start)"
        ) from exc
    if resp.status_code >= 400:
        body = (resp.text or "")[:200]
        raise ScheduleError(f"cron API refused the request ({resp.status_code}): {body}")
    try:
        raw = resp.json()
    except ValueError:
        return {}
    data = unwrap_envelope(raw)
    if isinstance(data, dict):
        return data
    return raw if isinstance(raw, dict) else {}


def jobs() -> list[dict]:
    return list(_api("GET", "/cron/jobs").get("jobs") or [])


def find_job(rows: list[dict]) -> dict | None:
    for row in rows:
        if str(row.get("name") or "") == JOB_NAME:
            return row
    return None


def install(every: str, at: str, *, api: Callable[..., dict] = _api) -> dict:
    """Create or replace the rotation job. Returns the job row."""
    schedule = cron_expression(every, at)
    if schedule is None:
        raise ScheduleError("--every off removes the job; call uninstall() for that")
    existing = find_job(list(api("GET", "/cron/jobs").get("jobs") or []))
    if existing:
        api("DELETE", f"/cron/jobs/{existing['id']}")
    created = api(
        "POST",
        "/cron/jobs",
        {
            "name": JOB_NAME,
            "schedule": schedule,
            "command": tick_command(),
            "enabled": True,
            "timeout": 600,
        },
    )
    return created.get("job") or created


def uninstall(*, api: Callable[..., dict] = _api) -> bool:
    """Remove the rotation job. True when one existed."""
    existing = find_job(list(api("GET", "/cron/jobs").get("jobs") or []))
    if not existing:
        return False
    api("DELETE", f"/cron/jobs/{existing['id']}")
    return True


def navig_on_path() -> bool:
    """Is the `navig` console script resolvable by the daemon process?"""
    return shutil.which("navig") is not None


def tick_command() -> str:
    """The command the cron job stores — PATH-independent when it has to be.

    The daemon runs a `navig …` job with ``create_subprocess_exec``, which needs the console
    script on PATH; on a machine where pip's Scripts dir is not on PATH that job dies with
    FileNotFoundError at fire time (and the user only finds out hours later). When `navig`
    is not resolvable, register the runnable form instead — cron's ``NAVIG_EXEC:`` prefix,
    which runs the program directly, no shell and no PATH lookup.
    """
    if navig_on_path():
        return f"navig {TICK_ARGS}"
    from navig.scheduler.cron_service import EXEC_PREFIX  # noqa: PLC0415 — public constant

    return f"{EXEC_PREFIX}{sys.executable} -m navig {TICK_ARGS}"


def status() -> dict[str, Any]:
    """Settings + the live job row (None when the daemon is offline or the job is absent)."""
    data = load()
    out: dict[str, Any] = {
        "settings": data,
        "cadence": describe(str(data["every"]), str(data["at"])),
        "expression": cron_expression(str(data["every"]), str(data["at"])),
        "command": tick_command(),
        "job": None,
        "error": None,
        "navig_on_path": navig_on_path(),
    }
    try:
        out["job"] = find_job(jobs())
    except ScheduleError as exc:
        out["error"] = str(exc)
    return out


__all__ = [
    "DEFAULTS",
    "EVERY",
    "JOB_NAME",
    "SECTION",
    "ScheduleError",
    "VARIATIONS",
    "WALLPAPER_CLAUSE",
    "next_prompt",
    "tick_command",
    "cron_expression",
    "describe",
    "find_job",
    "install",
    "jobs",
    "load",
    "mark_ran",
    "navig_on_path",
    "save",
    "status",
    "uninstall",
]





