"""navig assistant — the local voice stack: ask, say, serve, listen, timers, alarms.

The user-facing command is ``navig assistant`` (the package stays ``navig_voice``,
the standalone script stays ``navig-voice`` and config keys stay
``plugins.voice.*``): NAVIG core already owns ``navig voice``, so the plugin mounts
under a distinct verb instead of shadowing it.

Everything a script can parse has ``--json``. Human output follows NAVIG's house
style: Rich tables for lists, one-line success/error, and a "next step" nudge.
"""

from __future__ import annotations

import logging
from typing import Any

import typer
from navig_sdk import console as ch
from rich.markup import escape as _esc

from navig_voice import audio, doctor as doctor_mod, i18n, nlu, paths
from navig_voice import profile as profile_mod
from navig_voice.alarms import AlarmStore
from navig_voice.commands import devices as speaker_commands
from navig_voice.config import VoiceConfig
from navig_voice.engine import VoiceEngine
from navig_voice.home import HomeClient
from navig_voice.probes import Probe
from navig_voice.server import (
    ASK_PATH,
    CHAT_PATH,
    HEALTH_PATH,
    SKILLS_PATH,
    ChatApp,
    serve as server_serve,
)
from navig_voice.skills.alarms import due_replies as alarm_due_replies
from navig_voice.skills.timers import due_replies as timer_due_replies
from navig_voice.store import StateError
from navig_voice.timers import TimerStore
from navig_voice.tts import TtsManager

CMD = "navig assistant"

app = typer.Typer(
    name="assistant",
    help=(
        "The local voice stack: text pipeline and skills, a stdlib OpenAI-compatible "
        "endpoint for Home Assistant Assist, and an optional wake-word audio loop."
    ),
    no_args_is_help=True,
    add_completion=False,
)
timers_app = typer.Typer(
    name="timers", help="Countdown timers stored in ~/.navig/voice/timers.json.",
    no_args_is_help=True, add_completion=False,
)
alarms_app = typer.Typer(
    name="alarms", help="One-shot and daily alarms in ~/.navig/voice/alarms.json.",
    no_args_is_help=True, add_completion=False,
)
profile_app = typer.Typer(
    name="profile", help="The durable profile: only an explicit intent writes it.",
    no_args_is_help=True, add_completion=False,
)
app.add_typer(timers_app, name="timers")
app.add_typer(alarms_app, name="alarms")
app.add_typer(profile_app, name="profile")
speaker_commands.attach(app)


# ── seams (monkeypatched by tests, so no test spawns navig or binds a port) ──


def _settings() -> VoiceConfig:
    return VoiceConfig.load()


def _engine(settings: VoiceConfig) -> VoiceEngine:
    return VoiceEngine.from_config(settings)


def _tts(settings: VoiceConfig) -> TtsManager:
    home = HomeClient(navig_bin=settings.navig_bin, timeout=settings.home_timeout)
    return TtsManager(config=settings, home=home)


def _build_app(settings: VoiceConfig, token: str = "") -> ChatApp:
    return ChatApp(config=settings, auth_token=token or settings.auth_token)


def _serve(chat_app: ChatApp, host: str, port: int, log_level: int) -> int:
    return server_serve(host, port, chat_app, log_level=log_level)


def _probe() -> Probe:
    return Probe()


def _default_microphone() -> str:
    from navig_voice import endpoints  # noqa: PLC0415
    from navig_voice.devices import DeviceError  # noqa: PLC0415

    try:
        found = [e.id for e in endpoints.available() if e.kind == endpoints.INPUT and e.default]
    except DeviceError:
        found = []
    return found[0] if found else "default"


def _run_listen(
    settings: VoiceConfig,
    engine: VoiceEngine,
    tts: TtsManager,
    *,
    once: bool,
    energy: bool,
    json_out: bool,
) -> int:
    stack = audio.build_stack(settings, engine, tts, probe=_probe(), energy=energy)
    if json_out:
        printer = lambda line: _json_out({"event": "line", "text": line})  # noqa: E731
    else:
        printer = lambda line: ch.console.print(_esc(line))  # noqa: E731
    turns = audio.listen_loop(stack, engine, once=once, printer=printer)
    if json_out:
        _json_out({"event": "stopped", "turns": turns, "stack": stack.describe()})
    return 0


# ── output helpers ────────────────────────────────────────────────────────


def _json_out(data: Any) -> None:
    ch.emit_json(data, ensure_ascii=False)


def _fail(message: str, hint: str = "") -> None:
    ch.error(_esc(message))
    if hint:
        ch.dim(_esc(hint))
    raise typer.Exit(1)


def _configure_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(
            level=level, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s"
        )
    logging.getLogger("navig_voice").setLevel(level)


def _language_or_config(value: str, settings: VoiceConfig) -> str:
    chosen = (value or settings.language or "auto").strip().lower()
    if chosen not in (*i18n.LANGUAGES, "auto"):
        _fail(f"unsupported language {value!r}", "one of: en, fr, ru, auto")
    return chosen


# ── ask / say ────────────────────────────────────────────────────────────


@app.command("ask")
def ask(
    text: str = typer.Argument(..., help="The sentence to run through the pipeline."),
    language: str = typer.Option("", "--language", "-l", help="auto|en|fr|ru."),
    plan: bool = typer.Option(
        False, "--plan", help="Plan a state-changing action but do not execute it."
    ),
    confirm: str = typer.Option(
        "", "--confirm", help="Execute the plan with this token (from --plan or a batch plan)."
    ),
    speak: bool = typer.Option(
        False, "--speak", help="Speak the answer with the first available TTS engine."
    ),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Run one text turn: normalise → NLU → skill → reply."""
    settings = _settings()
    engine = _engine(settings)
    chosen = _language_or_config(language, settings)
    reply = engine.ask(text, chosen, force_plan=plan, confirm_token=confirm)
    payload = reply.as_dict()
    exit_code = 0
    if not reply.ok:
        exit_code = 1
    if speak and reply.speech:
        result = _tts(settings).say(reply.speech)
        payload["tts"] = result.as_dict()
        if not result.ok:
            exit_code = 1
    if json_out:
        _json_out(payload)
        if exit_code:
            raise typer.Exit(exit_code)
        return
    name = settings.persona_name
    ch.console.print(f"[bold]{_esc(name)}[/bold] {_esc(reply.speech)}")
    if reply.display_text and reply.display_text != reply.speech:
        for line in reply.display_text.splitlines():
            ch.dim(_esc(line))
    ch.dim(f"intent {reply.intent} · skill {reply.skill} · {reply.language}")
    plan_data = reply.data.get("plan") if isinstance(reply.data, dict) else None
    if reply.data.get("requires_confirmation") and isinstance(plan_data, dict):
        token = str(plan_data.get("token") or "")
        ch.warning("nothing was changed — confirm the plan to execute it")
        ch.dim(f'{CMD} ask "{text}" --confirm {token}')
    if speak and not payload.get("tts", {}).get("ok", True):
        ch.error("the answer was produced but not spoken")
        ch.dim(str(payload["tts"].get("detail") or ""))
    if exit_code:
        raise typer.Exit(exit_code)


@app.command("say")
def say(
    text: str = typer.Argument(..., help="Text to speak."),
    engine: str = typer.Option(
        "auto", "--engine", "-e", help="auto|windows-sapi|pyttsx3|piper|edge-tts|espeak|navig-home|navig-alexa"
    ),
    voice: str = typer.Option("", "--voice", help="Engine-specific voice name (substring match)."),
    room: str = typer.Option("", "--room", "-r", help="Optional room for navig home speak."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show which engine would speak."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Speak with the first available engine and report exactly which one did."""
    settings = _settings()
    manager = _tts(settings)
    result = manager.say(
        text,
        engine=engine,
        voice=voice or settings.tts_voice,
        room=room or settings.tts_room,
        dry_run=dry_run,
    )
    if json_out:
        _json_out(result.as_dict())
        if not result.ok:
            raise typer.Exit(1)
        return
    if result.dry_run:
        ch.info(f"would speak via {result.engine}" + (f" · voice {result.voice}" if result.voice else ""))
        ch.dim(result.detail)
        return
    if result.ok:
        ch.success(f"spoke via {result.engine}" + (f" · voice {result.voice}" if result.voice else ""))
        if result.detail:
            ch.dim(_esc(result.detail))
        return
    ch.error("nothing spoke")
    if result.detail:
        ch.dim(_esc(result.detail))
    if result.hint:
        ch.dim(_esc(result.hint))
    raise typer.Exit(1)


# ── serve ────────────────────────────────────────────────────────────────


@app.command("serve")
def serve(
    host: str = typer.Option("", "--host", help="Interface to bind (default: 127.0.0.1)."),
    port: int = typer.Option(0, "--port", help="Port to bind (default: 8792)."),
    token: str = typer.Option(
        "", "--token", help="Bearer token required by data endpoints (or plugins.voice.server.token)."
    ),
    verbose: bool = typer.Option(False, "--verbose", help="Debug-level logging."),
) -> None:
    """Serve the OpenAI-compatible endpoint, /ask, /health and /skills until Ctrl+C."""
    from rich.panel import Panel

    settings = _settings()
    bind_host = (host or settings.host or "127.0.0.1").strip()
    bind_port = port or settings.port
    chat_app = _build_app(settings, token)
    _configure_logging(verbose)
    loopback = bind_host in ("127.0.0.1", "localhost", "::1")
    lines = [
        f"[bold]OpenAI base URL[/bold]  http://{bind_host}:{bind_port}/v1",
        f"[bold]Chat[/bold]             POST http://{bind_host}:{bind_port}{CHAT_PATH}",
        f"[bold]Ask[/bold]              POST http://{bind_host}:{bind_port}{ASK_PATH}",
        f"[bold]Health[/bold]           GET  http://{bind_host}:{bind_port}{HEALTH_PATH}",
        f"[bold]Skills[/bold]           GET  http://{bind_host}:{bind_port}{SKILLS_PATH}",
        f"[bold]Model[/bold]            {settings.model}",
        "[bold]Auth[/bold]             "
        + ("bearer token required" if chat_app.auth_required else "no token (loopback only)"),
        "[bold]Home Assistant[/bold]   Settings → Devices & services → Add integration → "
        "OpenAI Conversation",
        f"                     Base URL http://<this-host>:{bind_port}/v1 · API key = "
        + ("the token above" if chat_app.auth_required else "any placeholder"),
    ]
    if not loopback and not chat_app.auth_required:
        lines.append(
            "[bold red]No token on a LAN bind — set plugins.voice.server.token before exposing this.[/bold red]"
        )
    ch.console.print(Panel("\n".join(lines), title="navig assistant — local voice endpoint", border_style="cyan"))
    try:
        status = _serve(chat_app, bind_host, bind_port, logging.DEBUG if verbose else logging.INFO)
    except OSError as exc:
        _fail(
            f"couldn't bind {bind_host}:{bind_port}",
            f"{exc} — try --port {bind_port + 1}, or check what already listens there",
        )
    if status:
        raise typer.Exit(status)
    ch.dim("server stopped")


# ── listen ───────────────────────────────────────────────────────────────


@app.command("listen")
def listen(
    once: bool = typer.Option(False, "--once", help="One turn, then exit (for a smoke test)."),
    energy: bool = typer.Option(
        False, "--energy", help="No wake word: any speech above the RMS threshold starts a turn."
    ),
    language: str = typer.Option("", "--language", "-l", help="auto|en|fr|ru."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Wake → record → transcribe → ask → speak, using the optional audio extras."""
    settings = _settings()
    if language:
        settings = settings.with_overrides(language=_language_or_config(language, settings))
    missing = audio.missing_capabilities(_probe(), energy=energy)
    if missing:
        ch.error("the audio loop cannot start — missing: " + ", ".join(cap.label for cap in missing))
        for capability in missing:
            if capability.hint:
                ch.dim(_esc(f"  {capability.label}: {capability.hint}"))
        ch.dim(_esc(audio.install_hint(missing)))
        raise typer.Exit(1)
    from navig_voice.locking import FileLock, LockBusy  # noqa: PLC0415
    from navig_voice.runtime import capture_lock_path  # noqa: PLC0415

    # This loop hears the default microphone, so a speaker must not be using it as well.
    microphone = FileLock(capture_lock_path(_default_microphone()), timeout=0)
    try:
        microphone.acquire()
    except LockBusy:
        _fail("this microphone is in use by a running speaker", f"stop it first: {CMD} devices disable <id>")
    engine = _engine(settings)
    tts = _tts(settings)
    try:
        stack = audio.build_stack(settings, engine, tts, probe=_probe(), energy=energy)
    except audio.ListenError as exc:
        _fail(str(exc), exc.hint)
    from rich.panel import Panel

    tts_ready = stack.describe()["tts"]
    lines = [
        f"[bold]Wake word[/bold]   {stack.wake_name}"
        + (" (no wake word — energy threshold)" if stack.wake_name == "energy" else ""),
        f"[bold]Speech to text[/bold] {stack.asr_name}",
        f"[bold]Voice out[/bold]   {', '.join(tts_ready) if tts_ready else 'printed replies only'}",
        "[bold]Stop[/bold]         Ctrl+C",
    ]
    if not tts_ready:
        lines.append(
            "[yellow]No TTS engine — replies are printed but not spoken. "
            "Run navig assistant doctor.[/yellow]"
        )
    if not json_out:
        ch.console.print(Panel("\n".join(lines), title="navig assistant — listening", border_style="cyan"))
    try:
        code = _run_listen(settings, engine, tts, once=once, energy=energy, json_out=json_out)
    except audio.ListenError as exc:
        _fail(str(exc), exc.hint)
    finally:
        microphone.release()
    raise typer.Exit(code)


# ── doctor / skills ──────────────────────────────────────────────────────


@app.command("doctor")
def doctor_cmd(json_out: bool = typer.Option(False, "--json")) -> None:
    """Which engines exist, which are missing, and the exact install command."""
    settings = _settings()
    data = doctor_mod.describe(settings)
    if json_out:
        _json_out(data)
        return
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Group", no_wrap=True)
    table.add_column("Check", no_wrap=True)
    table.add_column("State", no_wrap=True)
    table.add_column("Detail")
    table.add_column("Next step")
    for check in data["checks"]:
        table.add_row(
            _esc(doctor_mod.GROUP_LABELS.get(check["group"], check["group"])),
            _esc(check["name"]),
            "[green]● ready[/green]" if check["ok"] else "[dim]○ missing[/dim]",
            _esc(check["detail"]),
            _esc(check["hint"]) if check["hint"] else "[dim]—[/dim]",
        )
    ch.console.print(table)
    summary = data["summary"]
    if summary["listen_ready"]:
        ch.success("the wake-word audio loop is ready: navig assistant listen")
    elif summary["listen_ready_energy"]:
        ch.warning("no wake word, but the audio loop works with --energy")
    else:
        ch.warning("the audio loop is not installed (the text pipeline does not need it)")
    if summary["say_ready"]:
        ch.success("say has a speech engine: navig assistant say \"hello\"")
    else:
        ch.warning("say has no engine yet")
    for hint in summary["install"]:
        ch.dim(_esc(hint))
    for speaker in data.get("devices", []):
        ch.console.print(f"\n[bold]{_esc(speaker['label'])}[/bold] · {speaker['id']} · {speaker['status']['state']}")
        speaker_commands._show_readiness(speaker["readiness"])
    ch.dim(f"state {paths.voice_dir()} · timers, alarms and the profile live there")


@app.command("skills")
def skills(json_out: bool = typer.Option(False, "--json")) -> None:
    """The skill manifests: what the voice accepts and what each one reads."""
    settings = _settings()
    engine = _engine(settings)
    manifests = engine.skills()
    if json_out:
        _json_out({"ok": True, "model": settings.model, "skills": manifests})
        return
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Skill", no_wrap=True)
    table.add_column("What it does")
    table.add_column("Accepted intents", no_wrap=True)
    table.add_column("Reads", no_wrap=True)
    for manifest in manifests:
        table.add_row(
            _esc(manifest["name"]),
            _esc(manifest["description"]),
            _esc(", ".join(manifest["acceptedIntents"])),
            _esc(", ".join(manifest["dataSources"])) or "[dim]—[/dim]",
        )
    ch.console.print(table)
    ch.dim("add a skill: plugins/navig-voice/navig_voice/skills/ (see README)")


# ── timers ───────────────────────────────────────────────────────────────


@timers_app.command("set")
def timer_set(
    duration: str = typer.Argument(..., help='e.g. "5m", "5 minutes", "1h30", "полчаса".'),
    label: str = typer.Option("", "--label", "-l", help="What the timer is for."),
    language: str = typer.Option("", "--language", help="auto|en|fr|ru."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Set one timer."""
    settings = _settings()
    lang = _language_or_config(language, settings)
    seconds = nlu.parse_duration(duration, lang)
    if seconds is None:
        _fail(f"could not read a duration from {duration!r}", 'try: navig assistant timers set "5m"')
    store = TimerStore()
    name = nlu.clean_label(label) or i18n.t("timer_default", lang)
    try:
        timer = store.set(seconds, name, language=lang if lang in i18n.LANGUAGES else "")
    except ValueError as exc:
        _fail(str(exc))
    spoken = i18n.t("timers_set", lang, duration=i18n.format_duration(seconds, lang))
    payload = {"ok": True, "timer": timer.as_dict(), "speech": spoken}
    if json_out:
        _json_out(payload)
        return
    ch.success(_esc(spoken))
    ch.dim(_esc(f"{timer.label} · {store.path}"))


@timers_app.command("list")
def timer_list(json_out: bool = typer.Option(False, "--json")) -> None:
    """List the running timers."""
    store = TimerStore()
    try:
        timers = store.list()
    except StateError as exc:
        _fail(str(exc))
    if json_out:
        _json_out({"ok": True, "timers": [timer.as_dict() for timer in timers]})
        return
    if not timers:
        ch.warning("no timers are running")
        ch.dim(f'set one: {CMD} timers set "5m" --label tea')
        return
    from rich.table import Table

    lang = _settings().language
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Timer", no_wrap=True)
    table.add_column("Label")
    table.add_column("Left", no_wrap=True)
    for timer in timers:
        table.add_row(
            _esc(timer.id),
            _esc(timer.label),
            _esc(i18n.format_duration(timer.remaining(), lang if lang != "auto" else "en")),
        )
    ch.console.print(table)
    ch.dim(f"{len(timers)} timer(s) · {store.path}")


@timers_app.command("cancel")
def timer_cancel(
    which: str = typer.Argument("", help="Label or id fragment; omit to cancel all."),
    all_: bool = typer.Option(False, "--all", help="Cancel every running timer."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Cancel one timer (by label/id) or all of them."""
    store = TimerStore()
    target = "" if all_ else which
    cancelled = store.cancel(target)
    payload = {"ok": bool(cancelled), "cancelled": [timer.as_dict() for timer in cancelled]}
    if json_out:
        _json_out(payload)
        if not cancelled:
            raise typer.Exit(1)
        return
    if not cancelled:
        _fail("no timer matched", 'see them with: navig assistant timers list')
    ch.success(f"cancelled {len(cancelled)} timer(s)")
    for timer in cancelled:
        ch.dim(_esc(timer.label))


@timers_app.command("check")
def timer_check(json_out: bool = typer.Option(False, "--json")) -> None:
    """Print (and exit 0) the timers that came due — for cron or a supervisor."""
    settings = _settings()
    lang = settings.language if settings.language in i18n.LANGUAGES else "en"
    store = TimerStore()
    replies = timer_due_replies(store, lang)
    if json_out:
        _json_out({"ok": True, "due": [reply.as_dict() for reply in replies]})
        return
    if not replies:
        ch.dim("no timer is due")
        return
    for reply in replies:
        ch.success(_esc(reply.speech))


# ── alarms ───────────────────────────────────────────────────────────────


@alarms_app.command("set")
def alarm_set(
    time_text: str = typer.Argument(
        ..., help='e.g. "7:30", "7h30", "half past seven", "tomorrow at 7", "Monday at 8".'
    ),
    label: str = typer.Option("", "--label", "-l"),
    daily: bool = typer.Option(False, "--daily", help="Repeat every day."),
    language: str = typer.Option("", "--language"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Set one alarm for the next occurrence of a clock time."""
    settings = _settings()
    lang = _language_or_config(language, settings)
    when = nlu.parse_when(time_text, lang)
    if when is None:
        _fail(f"could not read a time from {time_text!r}", 'try: navig assistant alarms set "7:30"')
    store = AlarmStore()
    name = nlu.clean_label(label) or i18n.t("alarm_default", lang)
    daily = daily or when.daily
    try:
        alarm = store.set(when.hour, when.minute, repeat="daily" if daily else "once", label=name,
                          days=when.days, weekday=when.weekday,
                          language=lang if lang in i18n.LANGUAGES else "")
    except ValueError as exc:
        _fail(str(exc))
    time_clock = i18n.format_clock(when.hour, when.minute, lang)
    repeat_text = i18n.alarm_day(alarm.repeat, when.days, when.weekday, lang)
    spoken = i18n.t("alarms_set", lang, time=time_clock, repeat=repeat_text)
    payload = {"ok": True, "alarm": alarm.as_dict(), "speech": spoken}
    if json_out:
        _json_out(payload)
        return
    ch.success(_esc(spoken))
    ch.dim(_esc(f"{alarm.label} · next {alarm.next_at} · {store.path}"))


@alarms_app.command("list")
def alarm_list(json_out: bool = typer.Option(False, "--json")) -> None:
    """List the active alarms."""
    store = AlarmStore()
    try:
        alarms = store.list()
    except StateError as exc:
        _fail(str(exc))
    if json_out:
        _json_out({"ok": True, "alarms": [alarm.as_dict() for alarm in alarms]})
        return
    if not alarms:
        ch.warning("no alarms are set")
        ch.dim(f'set one: {CMD} alarms set "7:30" --label wake')
        return
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Alarm", no_wrap=True)
    table.add_column("Label")
    table.add_column("At", no_wrap=True)
    table.add_column("Next", no_wrap=True)
    table.add_column("Repeat", no_wrap=True)
    for alarm in alarms:
        table.add_row(_esc(alarm.id), _esc(alarm.label), _esc(alarm.at),
                      f"{alarm.due:%a %d %b}" if alarm.due else "—", _esc(alarm.repeat))
    ch.console.print(table)
    ch.dim(f"{len(alarms)} alarm(s) · {store.path}")


@alarms_app.command("cancel")
def alarm_cancel(
    which: str = typer.Argument("", help="Label or id fragment; omit to cancel all."),
    all_: bool = typer.Option(False, "--all", help="Cancel every alarm."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Cancel one alarm (by label/id) or all of them."""
    store = AlarmStore()
    target = "" if all_ else which
    cancelled = store.cancel(target)
    payload = {"ok": bool(cancelled), "cancelled": [alarm.as_dict() for alarm in cancelled]}
    if json_out:
        _json_out(payload)
        if not cancelled:
            raise typer.Exit(1)
        return
    if not cancelled:
        _fail("no alarm matched", 'see them with: navig assistant alarms list')
    ch.success(f"cancelled {len(cancelled)} alarm(s)")
    for alarm in cancelled:
        ch.dim(_esc(alarm.label))


@alarms_app.command("check")
def alarm_check(json_out: bool = typer.Option(False, "--json")) -> None:
    """Print the alarms that came due — for cron or a supervisor."""
    settings = _settings()
    lang = settings.language if settings.language in i18n.LANGUAGES else "en"
    store = AlarmStore()
    replies = alarm_due_replies(store, lang)
    if json_out:
        _json_out({"ok": True, "due": [reply.as_dict() for reply in replies]})
        return
    if not replies:
        ch.dim("no alarm is due")
        return
    for reply in replies:
        ch.success(_esc(reply.speech))


# ── profile ──────────────────────────────────────────────────────────────


@profile_app.command("show")
def profile_show(json_out: bool = typer.Option(False, "--json")) -> None:
    """Show the durable profile (empty until 'call me …' is said)."""
    store = profile_mod.ProfileStore()
    try:
        profile = store.load()
    except StateError as exc:
        _fail(str(exc), "fix or delete the profile file, then retry")
    if json_out:
        _json_out({"ok": True, "profile": profile.as_dict(), "path": str(store.path)})
        return
    ch.console.print(f"[bold]name[/bold]     {_esc(profile.name) or '[dim]—[/dim]'}")
    ch.console.print(f"[bold]room[/bold]     {_esc(profile.room) or '[dim]—[/dim]'}")
    ch.dim(f"{store.path}")


@profile_app.command("set-name")
def profile_set_name(
    name: str = typer.Argument(..., help="What NAVIG should call you."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Persist the name — the same write the 'call me …' intent performs."""
    store = profile_mod.ProfileStore()
    try:
        profile = store.set_name(name)
    except (ValueError, StateError) as exc:
        _fail(str(exc))
    if json_out:
        _json_out({"ok": True, "profile": profile.as_dict()})
        return
    ch.success(f"NAVIG will call you {profile.name}")
    ch.dim(f"{store.path}")


@profile_app.command("clear")
def profile_clear(
    yes: bool = typer.Option(False, "--yes", "-y", help="Do not ask."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Forget the durable profile."""
    if not yes and not json_out:
        typer.confirm("Forget the saved profile?", abort=True)
    profile_mod.ProfileStore().clear()
    if json_out:
        _json_out({"ok": True, "cleared": True})
        return
    ch.success("profile cleared")


__all__ = ["app", "CMD"]
