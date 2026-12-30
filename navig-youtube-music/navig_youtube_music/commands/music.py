"""``navig music`` — the CLI for the YouTube Music desktop app.

House rules honoured throughout: every command that a script might parse offers ``--json``
with the versioned envelope; list/status views are Rich tables; a printed failure exits
non-zero (usage problems 2, operation failures 1); nothing is mutated without being verified.

The same ``music_app`` object is mounted by NAVIG (``navig.commands`` entry point) and by the
standalone ``navig-youtube-music`` console script, so there is exactly one surface.
"""

from __future__ import annotations

import json
import time
from typing import Any, Callable, NoReturn

import typer

from navig_sdk import console as ch

from .. import APP_ID, __version__
from .. import events as eventsmod
from ..envelope import fail, ok
from ..errors import MusicError
from ..service import MusicService

music_app = typer.Typer(
    name="music",
    help="Control the YouTube Music desktop app: verified playback, search, queue, library, "
         "events and structured export.",
    no_args_is_help=True,
    add_completion=False,
)

#: Exit code per error category — the documented contract (plugin-spec §exit codes).
_USAGE_CATEGORIES = frozenset({"usage", "resolution"})


def _exit_code(exc: MusicError) -> int:
    return 2 if exc.category in _USAGE_CATEGORIES else 1


def _service(**kwargs: Any) -> MusicService:
    return MusicService(**kwargs)


def _started() -> float:
    return time.monotonic()


def _emit_json(payload: dict[str, Any]) -> None:
    ch.emit_json(payload)


def _result(
    action: str,
    *,
    json_output: bool,
    data: Any = None,
    transport: str = "",
    verification: dict[str, Any] | None = None,
    warnings: list[str] | None = None,
    started: float | None = None,
) -> dict[str, Any]:
    envelope = ok(
        action,
        data,
        transport=transport,
        verification=verification,
        warnings=warnings,
        started=started,
    )
    if json_output:
        _emit_json(envelope)
    return envelope


def _failure(
    action: str,
    exc: MusicError,
    *,
    json_output: bool,
    transport: str = "",
    started: float | None = None,
) -> NoReturn:
    envelope = fail(action, exc, transport=transport, started=started)
    if json_output:
        _emit_json(envelope)
    else:
        ch.error(str(exc), exc.hint or None)
        details = exc.details or {}
        candidates = details.get("candidates")
        if candidates:
            ch.info("Candidates:")
            _candidates_table(candidates)
    raise typer.Exit(_exit_code(exc))


def _guard(action: str, json_output: bool, started: float, fn: Callable[[], Any]) -> Any:
    """Run *fn*, converting typed and unexpected failures into an honest exit code."""
    try:
        return fn()
    except typer.Exit:
        raise
    except MusicError as exc:
        _failure(action, exc, json_output=json_output, started=started)
    except Exception as exc:  # noqa: BLE001 - a CLI must never traceback at the operator
        wrapped = MusicError("INTERNAL_ERROR", f"{type(exc).__name__}: {exc}", "")
        _failure(action, wrapped, json_output=json_output, started=started)


# ── pretty renderers ────────────────────────────────────────────────────────


def _table(columns: list[dict[str, str]], rows: list[list[Any]], *, title: str | None = None):
    table = ch.create_table(title=title, columns=columns)
    for row in rows:
        table.add_row(*[("" if value is None else str(value)) for value in row])
    return table


def _candidates_table(candidates: list[dict[str, Any]]) -> None:
    rows = []
    for index, candidate in enumerate(candidates, start=1):
        rows.append(
            [
                index,
                candidate.get("kind", ""),
                candidate.get("title", ""),
                candidate.get("subtitle", ""),
                candidate.get("video_id") or candidate.get("playlist_id") or candidate.get("browse_id", ""),
            ]
        )
    ch.print_table(
        _table(
            [
                {"header": "#", "style": "dim", "no_wrap": True},
                {"header": "type", "style": "cyan", "no_wrap": True},
                {"header": "title"},
                {"header": "details"},
                {"header": "id", "style": "dim", "no_wrap": True},
            ],
            rows,
        )
    )


def _track_line(track: dict[str, Any] | None) -> str:
    if not track:
        return "no active track"
    artists = ", ".join(track.get("artists") or [])
    album = track.get("album") or ""
    suffix = f" — {album}" if album else ""
    return f"{track.get('title', '')}" + (f" · {artists}" if artists else "") + suffix


def _status_render(status: dict[str, Any]) -> None:
    app = status.get("app") or {}
    exe = app.get("exe") or {}
    api = status.get("api") or {}
    cdp = status.get("cdp") or {}
    auth = status.get("auth") or {}
    now = status.get("now") or {}
    ch.subheader("YouTube Music")
    ch.kv("app", f"{'running' if app.get('running') else 'not running'} · pid {app.get('main_pid') or '—'}")
    ch.kv("version", exe.get("version") or "unknown")
    ch.kv("executable", exe.get("path") or "not found")
    ch.kv(
        "api",
        f"127.0.0.1:{api.get('port')} · "
        + ("verified" if api.get("verified") else "not verified")
        + (f" · exposure {api.get('exposure', {}).get('scope')}" if api.get("exposure") else ""),
    )
    ch.kv(
        "cdp",
        (f"127.0.0.1:{cdp.get('port')} · " + ("verified" if cdp.get("verified") else "unverified"))
        if cdp.get("port")
        else "no debug port (app started without --remote-debugging-port)",
    )
    ch.kv("pairing", f"{auth.get('source') or 'none'} token" if auth.get("present") else "not paired")
    if now.get("track") or now.get("state"):
        state = now.get("state") or {}
        ch.kv("now playing", _track_line(now.get("track")))
        ch.kv(
            "playback",
            f"{'playing' if state.get('playing') else 'paused'} · "
            f"{float(state.get('progress_seconds') or 0):.0f}/"
            f"{float(state.get('duration_seconds') or 0):.0f}s",
        )
    transports = status.get("transports") or []
    if transports:
        ch.print_table(
            _table(
                [
                    {"header": "transport", "no_wrap": True},
                    {"header": "status", "no_wrap": True},
                    {"header": "verified", "no_wrap": True},
                    {"header": "evidence"},
                ],
                [
                    [
                        row.get("id"),
                        row.get("status"),
                        "yes" if row.get("verified") else "no",
                        row.get("evidence", ""),
                    ]
                    for row in transports
                ],
                title="transports",
            )
        )
    for note in status.get("notes") or []:
        ch.dim(note)
    if not auth.get("present"):
        ch.info("Next step: navig music attach")
    elif not app.get("running"):
        ch.info("Next step: open YouTube Music for Desktop")


def _doctor_render(report: dict[str, Any]) -> None:
    glyphs = {True: ("[green]✓[/green]", "[yellow]⚠[/yellow]"), False: ("[red]✗[/red]", "[red]✗[/red]")}
    rows = []
    for check in report.get("checks") or []:
        ok_flag = bool(check.get("ok"))
        warn = bool(check.get("warn"))
        glyph = glyphs[ok_flag][1] if warn and ok_flag else glyphs[ok_flag][0]
        rows.append([glyph, check.get("check"), check.get("detail", "")])
    ch.print_table(
        _table(
            [
                {"header": "", "no_wrap": True},
                {"header": "check", "no_wrap": True},
                {"header": "detail"},
            ],
            rows,
            title="doctor",
        )
    )
    for step in report.get("next_steps") or []:
        ch.info(f"Next step: {step}")
    if report.get("ok"):
        ch.success("all required checks passed")
    else:
        # The `doctor` command raises Exit(1) right after this renders; the summary is a
        # warning here so "printed an error, then returned 0" can never be true.
        ch.warning("required checks failed: " + ", ".join(report.get("errors") or []))


def _capabilities_render(document: dict[str, Any]) -> None:
    summary = document.get("summary") or {}
    ch.kv("app version", document.get("app_version") or "unknown")
    ch.kv(
        "summary",
        " · ".join(f"{name}: {count}" for name, count in summary.items() if count),
    )
    ch.print_table(
        _table(
            [
                {"header": "transport", "no_wrap": True},
                {"header": "status", "no_wrap": True},
                {"header": "evidence"},
            ],
            [
                [row.get("id"), row.get("status"), row.get("evidence", "")]
                for row in document.get("transports") or []
            ],
            title="transports",
        )
    )
    ch.print_table(
        _table(
            [
                {"header": "capability", "no_wrap": True},
                {"header": "status", "no_wrap": True},
                {"header": "effect", "no_wrap": True},
                {"header": "transports"},
            ],
            [
                [
                    row.get("id"),
                    row.get("status"),
                    row.get("side_effect"),
                    ", ".join(row.get("transports") or []),
                ]
                for row in document.get("capabilities") or []
            ],
            title="capabilities",
        )
    )
    if not document.get("all_available"):
        ch.info(
            "Not every action is available — see the per-row status. "
            "`navig music capabilities --json` carries evidence, schemas and limitations."
        )


# ── discovery commands ─────────────────────────────────────────────────────


@music_app.command("status")
def status(json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope.")) -> None:
    """Installed app, process, verified ports, transports and what is playing."""
    started = _started()
    service = _service()
    payload = _guard("status", json_output, started, service.status)
    if json_output:
        _result("status", json_output=True, data=payload, started=started)
        return
    _status_render(payload)
    _result("status", json_output=False, data=payload, started=started)


@music_app.command("doctor")
def doctor(json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope.")) -> None:
    """Diagnose every layer; exit non-zero when a required check fails."""
    started = _started()
    service = _service()
    report = _guard("doctor", json_output, started, service.doctor)
    if json_output:
        _result("doctor", json_output=True, data=report, started=started)
    else:
        _doctor_render(report)
        _result("doctor", json_output=False, data=report, started=started)
    if not report.get("ok"):
        raise typer.Exit(1)


@music_app.command("capabilities")
def capabilities(json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope.")) -> None:
    """What this app build really supports, per capability and per transport."""
    started = _started()
    service = _service()
    document = _guard("capabilities", json_output, started, service.capabilities)
    if json_output:
        _result("capabilities", json_output=True, data=document, started=started)
        return
    _capabilities_render(document)
    _result("capabilities", json_output=False, data=document, started=started)


@music_app.command("attach")
def attach(
    approve: bool = typer.Option(
        False, "--approve", help="Click the app's own Allow button over CDP (explicit opt-in)."
    ),
    force: bool = typer.Option(False, "--force", help="Re-pair even when the stored token works."),
    json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope."),
) -> None:
    """Pair NAVIG with the app's local API; the token is stored in NAVIG's vault."""
    started = _started()
    service = _service()

    def on_code(code: str) -> None:
        if not json_output:
            ch.warning(
                "Approve NAVIG in the app window: Settings → API & Integrations → "
                f"Authentication. Request code: {code}"
            )

    result = _guard(
        "attach", json_output, started, lambda: service.attach(approve=approve, force=force, on_code=on_code)
    )
    if json_output:
        _result("attach", json_output=True, data=result, verification=result.get("verification"),
                warnings=service.warnings, started=started)
        return
    if result.get("already_attached"):
        ch.success("already paired — the stored token works")
    else:
        ch.success(
            "paired with YouTube Music"
            + (" (NAVIG clicked Allow, as requested)" if result.get("approved_by_navig") else "")
        )
    ch.info("Next step: navig music now")
    _result("attach", json_output=False, data=result, warnings=service.warnings, started=started)


@music_app.command("detach")
def detach(json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope.")) -> None:
    """Forget the stored pairing token (revoke the client in the app too, if you wish)."""
    started = _started()
    service = _service()
    result = _guard("detach", json_output, started, service.detach)
    if not json_output:
        ch.success("removed the stored token") if result.get("detached") else ch.info(
            "no stored token to remove"
        )
        ch.info(result.get("note", ""))
    _result("detach", json_output=json_output, data=result, started=started)


@music_app.command("selftest")
def selftest(json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope.")) -> None:
    """Read-only checks of identity, API, CDP, events; never changes playback."""
    started = _started()
    service = _service()
    report = _guard("selftest", json_output, started, service.selftest)
    if json_output:
        _result("selftest", json_output=True, data=report, started=started)
    else:
        rows = [
            [
                "[green]✓[/green]" if check.get("ok") else "[red]✗[/red]",
                check.get("check"),
                f"{check.get('ms', 0)} ms",
                str(check.get("detail", ""))[:120],
            ]
            for check in report.get("checks") or []
        ]
        ch.print_table(
            _table(
                [
                    {"header": "", "no_wrap": True},
                    {"header": "check", "no_wrap": True},
                    {"header": "time", "no_wrap": True},
                    {"header": "detail"},
                ],
                rows,
                title="selftest",
            )
        )
        _result("selftest", json_output=False, data=report, started=started)
    if not report.get("ok"):
        raise typer.Exit(1)


# ── playback commands ──────────────────────────────────────────────────────


@music_app.command("now")
def now(json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope.")) -> None:
    """Current track and playback state as typed JSON."""
    started = _started()
    service = _service()
    payload = _guard("now", json_output, started, service.now)
    if not json_output:
        track = payload.get("track") or {}
        state = payload.get("state") or {}
        ch.subheader(track.get("title") or "no active track")
        if track:
            ch.kv("artist", ", ".join(track.get("artists") or []) or "—")
            ch.kv("album", track.get("album") or "—")
            ch.kv("id", track.get("id") or "—")
        ch.kv("playing", "yes" if state.get("playing") else "paused")
        ch.kv("position", f"{float(state.get('progress_seconds') or 0):.1f}s")
        ch.kv("liked", "yes" if state.get("liked") else "no")
    _result("now", json_output=json_output, data=payload,
            transport="native-api", verification={"source": "re-read /track/state"},
            started=started)


@music_app.command("play")
def play(
    query: str = typer.Argument("", help="Track/album/artist/playlist to play."),
    kind: str = typer.Option("song", "--type", "-t", help="song | album | artist | playlist | auto."),
    video_id: str = typer.Option("", "--id", help="Play this exact video id."),
    playlist_id: str = typer.Option("", "--playlist", help="Play this exact playlist id."),
    pick: int | None = typer.Option(None, "--pick", help="Choose the Nth search candidate (1-based)."),
    liked: bool = typer.Option(False, "--liked", help="Play the Liked Music playlist."),
    json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope."),
) -> None:
    """Play music, verifying the resulting track and playback state."""
    started = _started()
    service = _service()
    result = _guard(
        "play",
        json_output,
        started,
        lambda: service.play(
            query, kind=kind, video_id=video_id, playlist_id=playlist_id, pick=pick, liked=liked
        ),
    )
    payload = result.data
    if not json_output:
        ch.success(f"playing {_track_line((payload.get('track') or None))}")
        resolution = payload.get("resolution") or {}
        if resolution.get("policy"):
            ch.dim(f"resolution policy: {resolution['policy']}")
        for warning in result.warnings:
            ch.warning(warning)
    _result(
        "play",
        json_output=json_output,
        data=payload,
        transport=result.transport,
        verification=result.verification,
        warnings=result.warnings,
        started=started,
    )


@music_app.command("pause")
def pause(json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope.")) -> None:
    """Pause playback and verify the app reports paused."""
    started = _started()
    service = _service()
    result = _guard("pause", json_output, started, service.pause)
    if not json_output:
        ch.success("paused")
    _result("pause", json_output=json_output, data=result.data,
            verification=result.verification, warnings=result.warnings, started=started)


@music_app.command("toggle")
def toggle(json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope.")) -> None:
    """Toggle play/pause and verify the state changed."""
    started = _started()
    service = _service()
    result = _guard("toggle", json_output, started, service.toggle)
    if not json_output:
        ch.success("playing" if result.data.get("playing") else "paused")
    _result("toggle", json_output=json_output, data=result.data,
            verification=result.verification, warnings=result.warnings, started=started)


@music_app.command("next")
def next_track(json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope.")) -> None:
    """Skip to the next track and verify the track id changed."""
    started = _started()
    service = _service()
    result = _guard("next", json_output, started, service.next)
    if not json_output:
        ch.success(f"now playing {_track_line(result.data.get('track'))}")
    _result("next", json_output=json_output, data=result.data,
            verification=result.verification, warnings=result.warnings, started=started)


@music_app.command("previous")
def previous_track(
    json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope."),
) -> None:
    """Go back one track and verify the track id changed."""
    started = _started()
    service = _service()
    result = _guard("previous", json_output, started, service.previous)
    if not json_output:
        ch.success(f"now playing {_track_line(result.data.get('track'))}")
    _result("previous", json_output=json_output, data=result.data,
            verification=result.verification, warnings=result.warnings, started=started)


@music_app.command("seek")
def seek(
    position: str = typer.Argument(..., help="Absolute position (seconds or mm:ss) or +15/-15."),
    json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope."),
) -> None:
    """Seek within the current track, then verify the reported position."""
    started = _started()
    service = _service()
    relative = position.startswith(("+", "-"))
    seconds = _parse_seconds(position)
    result = _guard(
        "seek",
        json_output,
        started,
        lambda: service.seek(relative=seconds) if relative else service.seek(seconds),
    )
    if not json_output:
        ch.success(f"position {float(result.data.get('position_seconds') or 0):.1f}s")
    _result("seek", json_output=json_output, data=result.data,
            verification=result.verification, warnings=result.warnings, started=started)


@music_app.command("volume")
def volume(
    level: int | None = typer.Argument(None, help="0-100; omit to read the current volume."),
    json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope."),
) -> None:
    """Read or set the player volume, verified by re-reading it."""
    started = _started()
    service = _service()
    result = _guard("volume", json_output, started, lambda: service.volume(level))
    if not json_output:
        ch.success(f"volume {result.data.get('volume')}")
    _result("volume", json_output=json_output, data=result.data,
            verification=result.verification, warnings=result.warnings, started=started)


@music_app.command("mute")
def mute(
    state: str = typer.Argument("on", help="on | off"),
    json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope."),
) -> None:
    """Mute (volume 0) or restore the remembered volume. Derived from volume, and says so."""
    started = _started()
    service = _service()
    wanted = state.strip().lower() not in {"off", "false", "0", "unmute"}
    result = _guard("mute", json_output, started, lambda: service.mute(muted=wanted))
    if not json_output:
        ch.success("muted" if wanted else f"unmuted (volume {result.data.get('volume')})")
    _result("mute", json_output=json_output, data=result.data,
            verification=result.verification, warnings=result.warnings, started=started)


@music_app.command("repeat")
def repeat(
    mode: str = typer.Argument("toggle", help="off | all | one | toggle"),
    json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope."),
) -> None:
    """Set or cycle repeat, verified against the player bar's exact mode."""
    started = _started()
    service = _service()
    result = _guard("repeat", json_output, started, lambda: service.repeat(mode))
    if not json_output:
        ch.success(f"repeat {result.data.get('repeat') or 'toggled'}")
        for warning in result.warnings:
            ch.warning(warning)
    _result("repeat", json_output=json_output, data=result.data,
            verification=result.verification, warnings=result.warnings, started=started)


@music_app.command("shuffle")
def shuffle(
    state: str = typer.Argument("on", help="on | off | toggle"),
    json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope."),
) -> None:
    """Enable/disable shuffle, verified against the player bar."""
    started = _started()
    service = _service()
    text = state.strip().lower()
    if text == "toggle":
        def action():
            flags = service.cdp_flags()
            return service.shuffle(not bool(flags.get("shuffle")))
    else:
        wanted = text not in {"off", "false", "0", "disable", "disabled"}
        action = lambda: service.shuffle(wanted)  # noqa: E731
    result = _guard("shuffle", json_output, started, action)
    if not json_output:
        ch.success(f"shuffle {'on' if result.data.get('shuffle') else 'off'}")
        for warning in result.warnings:
            ch.warning(warning)
    _result("shuffle", json_output=json_output, data=result.data,
            verification=result.verification, warnings=result.warnings, started=started)


@music_app.command("like")
def like(
    unlike: bool = typer.Option(False, "--unlike", help="Remove the like instead."),
    json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope."),
) -> None:
    """Like/unlike the current track, verified by the app's own state."""
    started = _started()
    service = _service()
    result = _guard("like", json_output, started, lambda: service.like(not unlike))
    if not json_output:
        ch.success("liked" if result.data.get("liked") else "like removed")
    _result("like", json_output=json_output, data=result.data,
            verification=result.verification, warnings=result.warnings, started=started)


# ── discovery of the music itself ──────────────────────────────────────────


@music_app.command("search")
def search(
    query: str = typer.Argument(..., help="What to search for in the app."),
    kind: str = typer.Option("auto", "--type", "-t", help="song | album | artist | playlist | auto."),
    limit: int = typer.Option(10, "--limit", "-n", help="How many candidates to return."),
    json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope."),
) -> None:
    """Search the app's own UI and return typed candidates with ids."""
    started = _started()
    service = _service()
    payload = _guard(
        "search",
        json_output,
        started,
        lambda: service.search(query, kind=None if kind == "auto" else kind, limit=limit),
    )
    if json_output:
        _result("search", json_output=True, data=payload, transport="cdp", started=started)
        return
    _candidates_table(payload.get("candidates") or [])
    ch.dim(f"{payload.get('count')} result(s) · policy: choose with --pick N on `navig music play`")
    _result("search", json_output=False, data=payload, transport="cdp", started=started)


@music_app.command("queue")
def queue(
    add: str = typer.Option("", "--add", help="Add the best match for this query."),
    video_id: str = typer.Option("", "--id", help="Add this exact video id."),
    playlist_id: str = typer.Option("", "--playlist", help="Add this playlist id."),
    limit: int = typer.Option(1, "--limit", "-n", help="With --add: queue up to N matches."),
    next_track: str = typer.Option(
        "", "--next", help="Insert this track right after the current one."
    ),
    from_source: str = typer.Option(
        "", "--from", help="Album or playlist page whose row supplies --next."
    ),
    remove: bool = typer.Option(
        False, "--remove", help="Remove the playing entry from the queue (destructive)."
    ),
    clear: bool = typer.Option(False, "--clear", help="Clear the upcoming queue (destructive)."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Confirm a destructive queue edit."),
    json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope."),
) -> None:
    """List the queue, add tracks, insert one next, remove the current entry or clear."""
    started = _started()
    service = _service()
    if remove:
        result = _guard(
            "queue", json_output, started, lambda: service.queue_remove_current(confirm=yes)
        )
        if not json_output:
            ch.success("removed the playing entry from the queue")
            ch.kv("before", result.data.get("before"))
            ch.kv("after", result.data.get("after"))
        _result("queue", json_output=json_output, data=result.data,
                verification=result.verification, warnings=result.warnings, started=started)
        return
    if next_track:
        result = _guard(
            "queue",
            json_output,
            started,
            lambda: service.queue_next(next_track, source=from_source),
        )
        payload = result.data
        if not json_output:
            track = payload.get("track") or {}
            ch.success(f"queued next: {track.get('title')} ({track.get('id')})")
            ch.dim("verified: the track id is after the current entry")
        _result("queue", json_output=json_output, data=payload, transport=result.transport,
                verification=result.verification, warnings=result.warnings, started=started)
        return
    if clear:
        result = _guard("queue", json_output, started, lambda: service.queue_clear(confirm=yes))
        if not json_output:
            ch.success(f"cleared {result.data.get('cleared')} queued item(s)")
        _result("queue", json_output=json_output, data=result.data,
                verification=result.verification, warnings=result.warnings, started=started)
        return
    if add or video_id or playlist_id:
        result = _guard(
            "queue",
            json_output,
            started,
            lambda: service.queue_add(
                add, video_id=video_id, playlist_id=playlist_id, limit=limit
            ),
        )
        payload = result.data
        if not json_output:
            ch.success(
                f"queued {len(payload.get('added') or [])} item(s)"
                + (f", skipped {len(payload.get('skipped') or [])} duplicate(s)"
                   if payload.get("skipped") else "")
            )
        _result("queue", json_output=json_output, data=payload, transport=result.transport,
                verification=result.verification, warnings=result.warnings, started=started)
        return
    payload = _guard("queue", json_output, started, lambda: service.queue().as_dict())
    if json_output:
        _result("queue", json_output=True, data=payload, started=started)
        return
    items = payload.get("items") or []
    ch.print_table(
        _table(
            [
                {"header": "#", "style": "dim", "no_wrap": True},
                {"header": "title"},
                {"header": "id", "style": "dim", "no_wrap": True},
            ],
            [[row.get("index", index), row.get("title", ""), row.get("video_id", "")]
             for index, row in enumerate(items)],
            title=f"queue ({payload.get('count')} items)",
        )
    )
    ch.info("Next step: navig music queue --add \"<track>\" or --next <track> --from <album>")



@music_app.command("playlists")
def playlists(
    show: str = typer.Option("", "--show", help="Show a playlist by id or name."),
    play: str = typer.Option("", "--play", help="Play a playlist by id or name."),
    create: str = typer.Option("", "--create", help="Create a new library playlist."),
    rename: str = typer.Option("", "--rename", help="Rename this library playlist."),
    new_name: str = typer.Option("", "--name", help="New name for --rename."),
    delete: str = typer.Option("", "--delete", help="Delete this library playlist (destructive)."),
    add_track: str = typer.Option("", "--add", help="Play this track and add it to --to."),
    to_playlist: str = typer.Option("", "--to", help="Target playlist for --add."),
    remove_track: str = typer.Option("", "--remove", help="Remove this track from --from."),
    from_playlist: str = typer.Option("", "--from", help="Playlist for --remove."),
    export_m3u: str = typer.Option("", "--export-m3u", help="Export this playlist to M3U8."),
    import_m3u: str = typer.Option("", "--import-m3u", help="Create a playlist from an M3U file."),
    out: str = typer.Option("", "--out", "-o", help="Output path for --export-m3u."),
    as_name: str = typer.Option("", "--as", help="Playlist name for --import-m3u."),
    limit: int = typer.Option(200, "--limit", "-n", help="Maximum tracks to import."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Confirm --delete or --import-m3u."),
    json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope."),
) -> None:
    """List, show, play or edit the library playlists (create/rename/delete/add/remove)."""
    started = _started()
    service = _service()
    if export_m3u:
        payload = _guard(
            "playlists",
            json_output,
            started,
            lambda: service.playlist_export(export_m3u, path=out or None, fmt="m3u"),
        )
        if not json_output:
            ch.success(f"exported {payload.get('tracks')} track(s) → {payload.get('path')}")
        _result("playlists", json_output=json_output, data=payload, transport="cdp",
                verification={"verified": True, "observed": "M3U8 written and track count reported"},
                started=started)
        return
    if import_m3u:
        payload = _guard(
            "playlists",
            json_output,
            started,
            lambda: service.playlist_import(
                import_m3u, name=as_name, confirm=yes, limit=limit
            ),
        )
        data = payload
        if not json_output:
            ch.success(
                f"imported into {data.get('playlist')!r}: {len(data.get('added') or [])} added, "
                f"{len(data.get('failed') or [])} failed"
            )
            for failure in data.get("failed") or []:
                ch.warning(f"{failure.get('entry', {}).get('title')}: "
                           f"{(failure.get('error') or {}).get('code')}")
            ch.info("Each added track is played once — the app's playlist editor acts on playback.")
        _result("playlists", json_output=json_output, data=data, transport="cdp",
                verification={"verified": True, "observed":
                              f"{len(data.get('added') or [])} track(s) added, "
                              f"{len(data.get('failed') or [])} failed"},
                started=started)
        if data.get("failed"):
            raise typer.Exit(1)
        return
    if create:
        result = _guard("playlists", json_output, started, lambda: service.playlist_create(create))
        if not json_output:
            ch.success(f"created playlist {create!r}")
        _result("playlists", json_output=json_output, data=result.data,
                verification=result.verification, warnings=result.warnings, started=started)
        return
    if rename:
        if not new_name:
            exc = MusicError("INVALID_INPUT", "--rename needs --name <new name>")
            _failure("playlists", exc, json_output=json_output, started=started)
        result = _guard(
            "playlists",
            json_output,
            started,
            lambda: service.playlist_edit(rename, new_name),
        )
        if not json_output:
            ch.success(f"renamed {rename!r} → {new_name!r}")
        _result("playlists", json_output=json_output, data=result.data,
                verification=result.verification, warnings=result.warnings, started=started)
        return
    if delete:
        result = _guard(
            "playlists", json_output, started, lambda: service.playlist_delete(delete, confirm=yes)
        )
        if not json_output:
            ch.success(f"deleted playlist {delete!r}")
        _result("playlists", json_output=json_output, data=result.data,
                verification=result.verification, warnings=result.warnings, started=started)
        return
    if add_track:
        if not to_playlist:
            exc = MusicError("INVALID_INPUT", "--add needs --to <playlist>")
            _failure("playlists", exc, json_output=json_output, started=started)
        result = _guard(
            "playlists",
            json_output,
            started,
            lambda: service.playlist_add(add_track, to_playlist),
        )
        if not json_output:
            ch.success(f"added {add_track!r} to {to_playlist!r}")
            ch.dim("playback follows the track — the app's playlist editor acts on it")
        _result("playlists", json_output=json_output, data=result.data,
                verification=result.verification, warnings=result.warnings, started=started)
        return
    if remove_track:
        if not from_playlist:
            exc = MusicError("INVALID_INPUT", "--remove needs --from <playlist>")
            _failure("playlists", exc, json_output=json_output, started=started)
        result = _guard(
            "playlists",
            json_output,
            started,
            lambda: service.playlist_remove(remove_track, from_playlist),
        )
        if not json_output:
            ch.success(f"removed {remove_track!r} from {from_playlist!r}")
        _result("playlists", json_output=json_output, data=result.data,
                verification=result.verification, warnings=result.warnings, started=started)
        return
    if show:
        payload = _guard(
            "playlists",
            json_output,
            started,
            lambda: service.playlist_show(playlist_id=show if _looks_like_id(show) else "", name=show),
        )
        if json_output:
            _result("playlists", json_output=True, data=payload, transport="cdp", started=started)
            return
        ch.subheader(payload.get("title") or payload.get("playlist_id", ""))
        ch.kv("playlist", payload.get("playlist_id", ""))
        _candidates_table(payload.get("tracks") or [])
        _result("playlists", json_output=False, data=payload, transport="cdp", started=started)
        return
    if play:
        result = _guard(
            "playlists",
            json_output,
            started,
            lambda: service.play_library_playlist(play),
        )
        if not json_output:
            ch.success(f"playing {_track_line(result.data.get('track'))}")
        _result("playlists", json_output=json_output, data=result.data,
                verification=result.verification, warnings=result.warnings, started=started)
        return
    payload = _guard("playlists", json_output, started, service.playlists)
    if json_output:
        _result("playlists", json_output=True, data=payload, transport="cdp", started=started)
        return
    ch.print_table(
        _table(
            [
                {"header": "playlist"},
                {"header": "id", "style": "dim", "no_wrap": True},
            ],
            [[row.get("title", ""), row.get("playlist_id", "")]
             for row in payload.get("playlists") or []],
            title=f"library playlists ({payload.get('count')})",
        )
    )
    _result("playlists", json_output=False, data=payload, transport="cdp", started=started)



@music_app.command("library")
def library(
    search: str = typer.Option("", "--search", "-s", help="Filter library rows by text."),
    kind: str = typer.Option("song", "--type", "-t", help="song | playlist | album."),
    limit: int = typer.Option(500, "--limit", "-n", help="Rows to read."),
    save: str = typer.Option("", "--save", help="Save an album or playlist to the library."),
    unsave: str = typer.Option("", "--unsave", help="Remove an album or playlist from the library."),
    uploads: bool = typer.Option(False, "--uploads", help="List uploaded albums/songs."),
    delete_upload: str = typer.Option(
        "", "--delete-upload", help="Delete an uploaded item by title (destructive)."
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Confirm --delete-upload."),
    json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope."),
) -> None:
    """Read the library, save/unsave albums and playlists, list or delete uploads."""
    started = _started()
    service = _service()
    if save or unsave:
        target = save or unsave
        result = _guard(
            "library",
            json_output,
            started,
            lambda: service.library_save(target, kind=kind, saved=bool(save)),
        )
        if not json_output:
            action = "saved" if save else "removed from library"
            ch.success(f"{action}: {target} ({kind})")
        _result("library", json_output=json_output, data=result.data,
                verification=result.verification, warnings=result.warnings, started=started)
        return
    if uploads:
        payload = _guard("library", json_output, started, service.library_uploads)
        if json_output:
            _result("library", json_output=True, data=payload, transport="cdp", started=started)
            return
        ch.print_table(
            _table(
                [{"header": "upload"}],
                [[row] for row in payload.get("uploads") or []],
                title=f"uploads ({payload.get('count')})",
            )
        )
        _result("library", json_output=False, data=payload, transport="cdp", started=started)
        return
    if delete_upload:
        result = _guard(
            "library",
            json_output,
            started,
            lambda: service.library_delete_upload(delete_upload, confirm=yes),
        )
        if not json_output:
            ch.success(f"deleted upload {delete_upload!r}")
        _result("library", json_output=json_output, data=result.data,
                verification=result.verification, warnings=result.warnings, started=started)
        return
    if search:
        payload = _guard(
            "library", json_output, started, lambda: service.library_search(search, kind=kind, limit=limit)
        )
        rows = payload.get("results") or []
        title = f"library search ({payload.get('count')})"
    elif kind == "playlist":
        payload = _guard("library", json_output, started, service.playlists)
        rows = payload.get("playlists") or []
        title = f"library playlists ({payload.get('count')})"
    else:
        payload = _guard("library", json_output, started, lambda: service.library_songs(limit=limit))
        rows = payload.get("songs") or []
        title = f"liked songs ({payload.get('count')})"
    if json_output:
        _result("library", json_output=True, data=payload, transport="cdp", started=started)
        return
    ch.print_table(
        _table(
            [
                {"header": "title"},
                {"header": "details"},
                {"header": "id", "style": "dim", "no_wrap": True},
            ],
            [
                [row.get("title", ""), row.get("subtitle", ""),
                 row.get("video_id") or row.get("playlist_id", "")]
                for row in rows
            ],
            title=title,
        )
    )
    _result("library", json_output=False, data=payload, transport="cdp", started=started)


# ── data commands ──────────────────────────────────────────────────────────


@music_app.command("history")
def history(
    source: str = typer.Option("auto", "--source", help="auto | app | events | both"),
    limit: int = typer.Option(200, "--limit", "-n", help="Maximum entries."),
    since: str = typer.Option("", "--since", help="Only events at/after this ISO timestamp."),
    json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope."),
) -> None:
    """Observed/rendered listening history — with honest provenance, never a false claim."""
    started = _started()
    service = _service()
    payload = _guard(
        "history", json_output, started, lambda: service.history(source=source, limit=limit, since=since)
    )
    entries = payload.get("entries") or []
    if json_output:
        _result("history", json_output=True, data=payload, transport=payload.get("source", ""),
                started=started)
        return
    ch.print_table(
        _table(
            [
                {"header": "#", "style": "dim", "no_wrap": True},
                {"header": "title"},
                {"header": "artist"},
                {"header": "when"},
            ],
            [
                [index, row.get("title", ""), row.get("artists", ""),
                 row.get("time_group", "")]
                for index, row in enumerate(entries, start=1)
            ],
            title=f"history ({payload.get('source')})",
        )
    )
    if payload.get("note"):
        ch.warning(payload["note"])
    _result("history", json_output=False, data=payload, transport=payload.get("source", ""),
            started=started)


@music_app.command("watch")
def watch(
    duration: float | None = typer.Option(None, "--duration", "-d", help="Seconds to watch."),
    max_events: int | None = typer.Option(None, "--max-events", "-n", help="Stop after N events."),
    record: bool = typer.Option(False, "--record", help="Write events to the bounded JSONL log."),
    json_output: bool = typer.Option(
        False, "--json", help="Emit one JSON event per line (JSONL), not a single envelope."
    ),
) -> None:
    """Stream normalized playback events (track_changed, playback_started, …)."""
    started = _started()
    service = _service()
    count = 0
    try:
        for event in service.watch(duration=duration, max_events=max_events, record=record):
            count += 1
            payload = event.as_dict()
            if json_output:
                ch.emit_json(payload, indent=None)
            else:
                data = payload.get("data") or {}
                if payload["type"] == "track_changed":
                    ch.info(f"{payload['type']}: {data.get('title') or data.get('track_id')}")
                elif payload["type"] in {"playback_started", "playback_paused", "playback_finished"}:
                    ch.info(
                        f"{payload['type']}: {data.get('track_id', '')} "
                        f"{float(data.get('progress_seconds') or 0):.0f}s"
                    )
                else:
                    ch.info(f"{payload['type']}: {json.dumps(data, ensure_ascii=False)}")
    except KeyboardInterrupt:  # pragma: no cover - operator stop
        pass
    except MusicError as exc:
        _failure("watch", exc, json_output=json_output, started=started)
    if not json_output:
        ch.success(f"watched {count} event(s)")
        if record:
            stats = eventsmod.EventLog().stats()
            ch.dim(f"recorded under {stats['dir']} (retention {stats['retention_days']} days)")
    if not json_output:
        _result("watch", json_output=False, data={"events": count, "recorded": record},
                transport="events", started=started)


@music_app.command("export")
def export(
    fmt: str = typer.Option("json", "--format", "-f", help="json | jsonl | csv | markdown | zip"),
    out: str = typer.Option("", "--out", "-o", help="Output file (or directory for CSV)."),
    include: str = typer.Option(
        "",
        "--include",
        help="Comma list: app,now_playing,playback_state,queue,history,events,capabilities",
    ),
    history_source: str = typer.Option("auto", "--history-source", help="auto | app | events | both"),
    json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope."),
) -> None:
    """Export state/history as JSON, JSONL, CSV, Markdown or a checksummed archive."""
    started = _started()
    service = _service()
    sections = [part.strip() for part in include.split(",") if part.strip()] or None
    payload = _guard(
        "export",
        json_output,
        started,
        lambda: service.export(
            fmt=fmt,
            out=out or None,
            include=sections,
            history_source=history_source,
        ),
    )
    if json_output:
        _result("export", json_output=True, data=payload, started=started)
        return
    ch.success(f"exported {payload.get('format')} → {payload.get('out')}")
    if payload.get("checksum"):
        ch.kv("sha256", payload["checksum"])
    for row in payload.get("files") or []:
        ch.dim(f"{row.get('path')} ({row.get('bytes')} bytes)")
    ch.info("No credentials or cookies are included in exports.")
    _result("export", json_output=False, data=payload, started=started)


@music_app.command("snapshot")
def snapshot(
    out: str = typer.Option("", "--out", "-o", help="Write the snapshot JSON to this path."),
    json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope."),
) -> None:
    """One JSON object with app, playback, queue and capability facts."""
    started = _started()
    service = _service()
    payload = _guard("snapshot", json_output, started, service.snapshot)
    if out:
        from .. import state as statemod

        target = statemod.resolve_out(out)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        payload["out"] = str(target)
    if not json_output:
        ch.success(f"snapshot: {'playing ' + _track_line((payload.get('now') or {}).get('track')) if (payload.get('now') or {}).get('track') else 'no active track'}")
        if out:
            ch.kv("written", payload.get("out", out))
    _result("snapshot", json_output=json_output, data=payload, started=started)


@music_app.command("screenshot")
def screenshot(
    out: str = typer.Option("", "--out", "-o", help="PNG path (default: NAVIG media dir)."),
    full_page: bool = typer.Option(False, "--full-page", help="Capture the full page."),
    json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope."),
) -> None:
    """Capture the YouTube Music page (never the desktop) as a PNG."""
    started = _started()
    service = _service()
    payload = _guard(
        "screenshot", json_output, started, lambda: service.screenshot(out or None, full_page=full_page)
    )
    if not json_output:
        ch.success(f"screenshot → {payload.get('path')}")
        ch.dim(payload.get("note", ""))
    _result("screenshot", json_output=json_output, data=payload, transport="cdp", started=started)


@music_app.command("download")
def download(
    query: str = typer.Argument("", help="Track to download, resolved through the app's search."),
    current: bool = typer.Option(False, "--current", "--now", help="Download the current track."),
    video_id: str = typer.Option("", "--id", help="Exact YouTube video id."),
    url: str = typer.Option("", "--url", help="Any URL yt-dlp supports."),
    playlist: str = typer.Option("", "--playlist", help="Library playlist name or id."),
    queue_source: bool = typer.Option(False, "--queue", help="Download the playback queue."),
    liked: bool = typer.Option(False, "--liked", help="Download the liked songs."),
    pick: int = typer.Option(0, "--pick", help="Choose the Nth search candidate (1-based)."),
    fmt: str = typer.Option("mp3", "--format", help="mp3 | m4a | opus | flac"),
    quality: str = typer.Option("320", "--quality", help="Audio quality for lossy formats."),
    out: str = typer.Option("", "--out", "-o", help="Directory for the files (default: NAVIG data)."),
    no_cover: bool = typer.Option(False, "--no-cover", help="Do not embed cover art."),
    limit: int = typer.Option(200, "--limit", help="Maximum tracks for queue/playlist/liked."),
    json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope."),
) -> None:
    """Download audio locally (yt-dlp + FFmpeg), tagged and verified.

    The app cannot save files, so NAVIG resolves the track through the app and downloads it
    with the tool NAVIG already ships. Files get a provenance sidecar and are refused by
    `navig music upload` — they are personal offline copies.
    """
    started = _started()
    service = _service()
    if current:
        source = "current"
    elif queue_source:
        source = "queue"
    elif liked:
        source = "liked"
    elif playlist:
        source = "playlist"
    elif video_id or url:
        source = "id"
    elif query:
        source = "query"
    else:
        source = ""
    payload = _guard(
        "download",
        json_output,
        started,
        lambda: service.download(
            source=source,
            query=query,
            video_id=video_id,
            url=url,
            playlist=playlist,
            pick=pick or None,
            fmt=fmt,
            quality=quality,
            out=out or None,
            cover=not no_cover,
            limit=limit,
        ),
    )
    if not json_output:
        if not payload.get("records"):
            ch.warning("nothing was downloaded")
        for row in payload.get("records") or []:
            track = row.get("track") or {}
            ch.success(f"{track.get('title') or 'track'} → {row.get('file')}")
            ch.dim(
                f"{row.get('format')} · {row.get('bytes')} bytes · "
                f"{row.get('duration_seconds', 0)}s · sha256 {str(row.get('sha256'))[:12]}"
            )
            for warning in row.get("warnings") or []:
                ch.warning(warning)
        for row in payload.get("failed") or []:
            error = row.get("error") or {}
            ch.error(f"{error.get('code', 'DOWNLOAD_FAILED')}: {error.get('message', '')}")
        if payload.get("manifest"):
            ch.kv("manifest", payload["manifest"])
        ch.info("Personal offline copies only — NAVIG refuses to upload these files.")
    _result("download", json_output=json_output, data=payload, transport="yt-dlp+ffmpeg", started=started)
    if payload.get("failed"):
        raise typer.Exit(1)


@music_app.command("upload")
def upload(
    paths: list[str] = typer.Argument(..., help="Audio files or directories you own."),
    owned: bool = typer.Option(
        False, "--owned", help="Attest that you own or are licensed to upload these files."
    ),
    assume_yes: bool = typer.Option(
        False, "--yes", help="Confirm writing them to your YouTube Music library."
    ),
    wait: float = typer.Option(
        60.0, "--wait", help="Seconds to wait for the library to show the upload."
    ),
    json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope."),
) -> None:
    """Upload your own audio files to the YouTube Music library.

    Drives the app's own avatar → Upload music chooser through CDP file-chooser interception.
    Requires --owned (rights attestation) and --yes; refuses files NAVIG downloaded from
    streaming. Returns verified/pending honestly — YouTube processes uploads asynchronously.
    """
    started = _started()
    service = _service()
    payload = _guard(
        "upload",
        json_output,
        started,
        lambda: service.upload(list(paths), owned=owned, assume_yes=assume_yes, wait=wait),
    )
    if not json_output:
        status = payload.get("status")
        if status == "added":
            ch.success(f"uploaded {payload.get('count')} file(s) — visible in the library")
        else:
            ch.warning(
                f"handed {payload.get('count')} file(s) to the app; the library shows them as "
                "pending (YouTube processing is asynchronous)"
            )
        for row in payload.get("files") or []:
            ch.kv("file", row.get("name"))
        if payload.get("verification", {}).get("hint"):
            ch.info(payload["verification"]["hint"])
    _result("upload", json_output=json_output, data=payload, transport="cdp", started=started)


@music_app.command("import")
def import_local(
    paths: list[str] = typer.Argument(..., help="Local audio files or a directory to inspect."),
    limit: int = typer.Option(5, "--limit", help="Candidates per file."),
    json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope."),
) -> None:
    """Match your local files against YouTube Music (read-only)."""
    started = _started()
    service = _service()
    payload = _guard(
        "import",
        json_output,
        started,
        lambda: service.import_local(list(paths), limit=limit),
    )
    if not json_output:
        ch.success(
            f"{payload.get('matched')} of {payload.get('count')} file(s) matched a YouTube Music track"
        )
        for row in payload.get("files") or []:
            if row.get("error"):
                ch.error(f"{row.get('path')}: {row['error'].get('message', '')}")
                continue
            match = (row.get("matches") or [{}])[0]
            title = match.get("title") or "no match"
            ch.info(f"{row.get('path')} → {title} ({row.get('confidence')})")
            for warning in row.get("warnings") or []:
                ch.warning(warning)
        ch.info("Read-only: nothing was played, liked or uploaded.")
    _result("import", json_output=json_output, data=payload, transport="ffprobe+cdp", started=started)


@music_app.command("speed")
def speed(
    rate: float = typer.Argument(None, help="Playback rate 0.25-2.0; omit to read it."),
    json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope."),
) -> None:
    """Read or set the player's playback speed, verified from the page."""
    started = _started()
    service = _service()
    result = _guard("speed", json_output, started, lambda: service.speed(rate))
    if not json_output:
        ch.success(f"playback speed: {result.data.get('rate') or result.data.get('after')}x")
    _result("speed", json_output=json_output, data=result.data,
            verification=result.verification, warnings=result.warnings, started=started)


@music_app.command("skip")
def skip(
    backward: bool = typer.Option(False, "--backward", help="Skip back 10 seconds instead."),
    seconds: float = typer.Option(0.0, "--seconds", help="Custom skip size in seconds."),
    json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope."),
) -> None:
    """Skip forward 30 s (or back 10 s), verified by the observed progress."""
    started = _started()
    service = _service()
    result = _guard(
        "skip",
        json_output,
        started,
        lambda: service.skip(forward=not backward, seconds=seconds or None),
    )
    if not json_output:
        ch.success(f"skipped {result.data.get('direction')} {result.data.get('seconds')}s")
    _result("skip", json_output=json_output, data=result.data,
            verification=result.verification, warnings=result.warnings, started=started)


@music_app.command("radio")
def radio(
    query: str = typer.Argument("", help="Track row to seed the mix; omit for the current track."),
    source: str = typer.Option("", "--from", help="Playlist that contains the seed track."),
    json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope."),
) -> None:
    """Start a YouTube Music mix from the current track or a page row."""
    started = _started()
    service = _service()
    result = _guard("radio", json_output, started, lambda: service.radio(query, source=source))
    if not json_output:
        ch.success(f"radio started ({result.data.get('context', 'mix')})")
    _result("radio", json_output=json_output, data=result.data,
            verification=result.verification, warnings=result.warnings, started=started)


@music_app.command("autoplay")
def autoplay(
    state: str = typer.Argument("", help="on, off, or omit to read the current state."),
    json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope."),
) -> None:
    """Read or set the Up-next autoplay switch, verified by the switch's own state."""
    started = _started()
    service = _service()
    wanted: bool | None = None
    text = (state or "").strip().lower()
    if text in {"on", "true", "1"}:
        wanted = True
    elif text in {"off", "false", "0"}:
        wanted = False
    elif text:
        exc = MusicError("INVALID_INPUT", "autoplay expects on or off")
        _failure("autoplay", exc, json_output=json_output, started=started)
    result = _guard("autoplay", json_output, started, lambda: service.autoplay(wanted))
    if not json_output:
        ch.success(f"autoplay is {'on' if result.data.get('enabled') else 'off'}")
    _result("autoplay", json_output=json_output, data=result.data,
            verification=result.verification, warnings=result.warnings, started=started)


@music_app.command("lyrics")
def lyrics(
    out: str = typer.Option("", "--out", "-o", help="Write the lyrics to this text file."),
    json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope."),
) -> None:
    """Read the player page's lyrics for the current track."""
    started = _started()
    service = _service()
    payload = _guard("lyrics", json_output, started, service.lyrics)
    if out:
        from .. import state as statemod

        target = statemod.resolve_out(out)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(payload.get("text", ""), encoding="utf-8")
        payload["out"] = str(target)
    if not json_output:
        ch.subheader("lyrics")
        for line in (payload.get("lines") or [])[:40]:
            ch.info(line)
        if payload.get("source"):
            ch.dim(f"source: {payload['source']}")
    _result("lyrics", json_output=json_output, data=payload, transport="cdp", started=started)


@music_app.command("comments")
def comments(
    limit: int = typer.Option(20, "--limit", "-n", help="Comments to read."),
    json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope."),
) -> None:
    """Read the player page's comments for the current track."""
    started = _started()
    service = _service()
    payload = _guard("comments", json_output, started, lambda: service.comments(limit=limit))
    if not json_output:
        ch.subheader(f"comments ({payload.get('count')})")
        for row in payload.get("comments") or []:
            ch.info(f"{row.get('author', '')}: {' '.join(row.get('lines') or [])[:120]}")
        ch.dim(payload.get("note", ""))
    _result("comments", json_output=json_output, data=payload, transport="cdp", started=started)


@music_app.command("stats")
def stats(
    since: str = typer.Option("", "--since", help="Only events after this ISO timestamp."),
    json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope."),
) -> None:
    """Aggregate NAVIG's locally observed listening events (not a complete history)."""
    started = _started()
    service = _service()
    payload = _guard("stats", json_output, started, lambda: service.stats(since=since))
    if not json_output:
        ch.kv("plays", payload.get("plays"))
        ch.kv("unique tracks", payload.get("unique_tracks"))
        for row in payload.get("top_tracks") or []:
            ch.info(f"{row.get('plays')}x  {row.get('title')}")
        ch.dim(payload.get("note", ""))
    _result("stats", json_output=json_output, data=payload, transport="local", started=started)


@music_app.command("stats-for-nerds")
def stats_for_nerds(
    json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope."),
) -> None:
    """Read the player's own playback diagnostics panel."""
    started = _started()
    service = _service()
    payload = _guard("stats-for-nerds", json_output, started, service.stats_for_nerds)
    if not json_output:
        for line in (payload.get("lines") or [])[:20]:
            ch.info(line)
    _result("stats-for-nerds", json_output=json_output, data=payload, transport="cdp", started=started)


@music_app.command("vibe")
def vibe(
    text: str = typer.Argument("", help="What you want, e.g. \"make me happier\" or \"cyberpunk focus\"."),
    intent: str = typer.Option("", "--intent", help="Force a recipe intent (cheer_up, focus_creative, ...)."),
    seed: str = typer.Option("", "--seed", help="Force a seed query instead of the recipe's list."),
    explain: bool = typer.Option(
        False, "--explain", help="Explain the choice without touching playback."
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Explain without touching playback (implied by --explain)."
    ),
    working: bool = typer.Option(False, "--working", help="The operator says they are working."),
    feedback: str = typer.Option("", "--feedback", help="Apply like|skip to the last vibe start."),
    forget: bool = typer.Option(False, "--forget", help="Erase the local vibe/feedback store."),
    signals: bool = typer.Option(False, "--signals", help="Show the local feedback store."),
    json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope."),
) -> None:
    """Choose music from explicit words, local time/occasion and listening behaviour."""
    started = _started()
    service = _service()
    if forget:
        payload = _guard("vibe", json_output, started, service.vibe_forget)
        if not json_output:
            ch.success(f"forgot the local vibe store ({payload.get('path')})")
        _result("vibe", json_output=json_output, data=payload, transport="local", started=started)
        return
    if signals:
        payload = _guard("vibe", json_output, started, service.vibe_store)
        if not json_output:
            ch.subheader("vibe store")
            for recipe, row in (payload.get("recipes") or {}).items():
                ch.kv(recipe, row)
            ch.dim(payload.get("path", ""))
        _result("vibe", json_output=json_output, data=payload, transport="local", started=started)
        return
    if feedback:
        payload = _guard("vibe", json_output, started, lambda: service.vibe_feedback(feedback))
        if not json_output:
            ch.success(f"recorded feedback: {payload.get('feedback')}")
        _result("vibe", json_output=json_output, data=payload, transport="local", started=started)
        return
    payload = _guard(
        "vibe",
        json_output,
        started,
        lambda: service.vibe(
            text,
            intent=intent,
            seed=seed,
            dry_run=dry_run or explain,
            working=working,
        ),
    )
    if not json_output:
        selection = payload.get("selection") or {}
        recipe = selection.get("recipe") or {}
        ch.success(f"{recipe.get('label')} (seed: {selection.get('seed')})")
        if explain or dry_run:
            for line in payload.get("why") or []:
                ch.info(line)
        if payload.get("dry_run"):
            ch.info("explain only: playback untouched (run without --explain to play)")
        else:
            playback = payload.get("playback") or {}
            ch.kv("seed", playback.get("seed_track"))
            ch.kv("mix started", playback.get("mix_started"))
        for warning in payload.get("warnings") or []:
            ch.warning(warning)
        ch.info("Next step: vibe --feedback like|skip  ·  vibe --forget to erase local data")
    _result("vibe", json_output=json_output, data=payload, transport="cdp", started=started)


@music_app.command("session-start")
def session_start(
    text: str = typer.Argument("", help="What the session is for."),
    duration: str = typer.Option("90m", "--duration", "-d", help="Session length, e.g. 90m or 1h30m."),
    working: bool = typer.Option(False, "--working", help="The operator says they are working."),
    json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope."),
) -> None:
    """Start a vibe session: one mix, a local record and feedback from behaviour."""
    started = _started()
    service = _service()
    payload = _guard(
        "session-start",
        json_output,
        started,
        lambda: service.session_start(text, duration=duration, working=working),
    )
    if not json_output:
        session = payload.get("session") or {}
        ch.success(f"session started: {session.get('recipe')} ({session.get('duration_s')}s)")
        ch.kv("seed", (payload.get("selection") or {}).get("seed"))
    _result("session-start", json_output=json_output, data=payload, transport="cdp", started=started)


@music_app.command("session-status")
def session_status(
    json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope."),
) -> None:
    """Elapsed/remaining time and observed behaviour for the local vibe session."""
    started = _started()
    service = _service()
    payload = _guard("session-status", json_output, started, service.session_status)
    if not json_output:
        if not payload.get("active"):
            ch.info(payload.get("note", "no active session"))
        else:
            session = payload.get("session") or {}
            ch.kv("recipe", session.get("recipe"))
            ch.kv("elapsed", f"{payload.get('elapsed_seconds')}s")
            ch.kv("remaining", f"{payload.get('remaining_seconds')}s")
            ch.kv("skip ratio", (payload.get("behaviour") or {}).get("skip_ratio"))
    _result("session-status", json_output=json_output, data=payload, transport="local", started=started)


@music_app.command("session-end")
def session_end(
    feedback: str = typer.Option("", "--feedback", help="Override the learned like|skip."),
    json_output: bool = typer.Option(False, "--json", help="Machine-readable envelope."),
) -> None:
    """End the local session and fold observed behaviour into the feedback store."""
    started = _started()
    service = _service()
    payload = _guard(
        "session-end", json_output, started, lambda: service.session_end(feedback=feedback)
    )
    if not json_output:
        if not payload.get("ended"):
            ch.info(payload.get("note", "no session"))
        else:
            ch.success(f"session ended (feedback: {payload.get('feedback_applied') or 'none'})")
    _result("session-end", json_output=json_output, data=payload, transport="local", started=started)


@music_app.command("version")
def version(json_output: bool = typer.Option(False, "--json")) -> None:
    """Plugin/app version information."""
    from .. import app as appmod

    identity = appmod.exe_identity(appmod.find_exe() or "")
    payload = {
        "plugin": {"name": APP_ID, "version": __version__},
        "app": identity.as_dict(),
        "transport": "standalone-cli",
    }
    if json_output:
        _result("version", json_output=True, data=payload)
        return
    ch.kv("plugin", f"{APP_ID} {__version__}")
    ch.kv("app", f"{identity.product or 'YouTube Music for Desktop'} {identity.version or 'not installed'}")


# ── helpers ────────────────────────────────────────────────────────────────


def _parse_seconds(text: str) -> float:
    raw = (text or "").strip().lstrip("+-")
    if not raw:
        raise typer.BadParameter("a position is required")
    try:
        if ":" in raw:
            parts = [float(part) for part in raw.split(":")]
            if len(parts) == 2:
                return parts[0] * 60 + parts[1]
            if len(parts) == 3:
                return parts[0] * 3600 + parts[1] * 60 + parts[2]
            raise ValueError(raw)
        return float(raw)
    except ValueError:
        raise typer.BadParameter(f"cannot read {text!r} as seconds or mm:ss") from None


def _looks_like_id(text: str) -> bool:
    return bool(text) and " " not in text and len(text) >= 10 and text[0].isalnum()
