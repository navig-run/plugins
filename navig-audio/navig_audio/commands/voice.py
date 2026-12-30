"""Speak text and transcribe audio: ``navig voice`` inside navig, ``navig-audio voice`` on its own.

The TTS/STT engines live in this package (``navig_audio.voice``); navig mounts this Typer app on
``navig voice``, and the ``navig-audio`` console script adds it as its ``voice`` group.

No ``from __future__ import annotations`` here: navig's command manifest reads option types
from the live annotations, and a string ``"bool"`` records ``--play/--no-play`` as taking a value.
"""

from pathlib import Path

import typer

from navig_sdk import console as ch
from navig_sdk.host import command_name

_TTS_PROVIDERS_HELP = (
    "TTS Provider (edge, local, mimo, openai, elevenlabs, openrouter, google_cloud, deepgram)"
)

voice_app = typer.Typer(
    name="voice",
    help="Voice synthesis and recognition commands",
    no_args_is_help=True,
)


@voice_app.command("speak")
def speak_command(
    text: str = typer.Argument(..., help="Text to speak"),
    provider: str = typer.Option(
        None, "--provider", "-p", help=_TTS_PROVIDERS_HELP
    ),
    voice: str = typer.Option(None, "--voice", "-v", help="Voice ID/Name"),
    output: Path | None = typer.Option(None, "--output", "-o", help="Output file path (.mp3)"),
    play: bool = typer.Option(True, "--play/--no-play", help="Play audio immediately"),
    lang: str | None = typer.Option(
        None,
        "--lang",
        "-l",
        help="Language the line is spoken in (en/fr/ru): names are pronounced "
        "per its lexicon (SCHEMA → Skeema / schéma / Схема).",
    ),
    style: str | None = typer.Option(
        None,
        "--style",
        help="Delivery note for providers that take one (MiMo), e.g. "
        "'a warm, wry city pigeon'.",
    ),
    profile: str | None = typer.Option(
        None,
        "--profile",
        help="Voice profile (a speech preset id, e.g. speech/russian-deep-narrator). "
        "--provider / --voice / --lang / --style override its fields. "
        "List them: navig presets list --tool speech",
    ),
):
    """Synthesize speech from text."""
    import asyncio

    from navig_audio.voice.tts import TTSProvider, get_tts

    plan = None
    if profile:
        # Only the profile path builds a TTS itself. The engines' callers stub
        # `navig_audio.voice.tts` with get_tts/TTSProvider (the documented seam), so these
        # two must not be imported unconditionally here — see the exit-honesty tests.
        from navig_audio.voice.tts import TTS, TTSConfig

        from navig_audio.voice.profiles import apply_pronounce, load_profile

        try:
            name, plan = load_profile(profile)
        except LookupError as exc:
            ch.error(str(exc))
            raise typer.Exit(2) from exc
        except ImportError as exc:
            ch.error("Voice profiles need NAVIG (navig presets)")
            raise typer.Exit(1) from exc
        ch.dim(f"profile: {name}" + (f" · ignored here: {', '.join(plan.ignored)}" if plan.ignored else ""))
        if plan.pronounce:
            text = apply_pronounce(text, plan.pronounce)

    async def _run():
        # A profile is an explicit config (speed, pitch, model…); otherwise the default engine.
        tts = TTS(TTSConfig(**plan.config)) if plan else get_tts()

        # Resolve provider
        prov_enum = plan.provider if plan else None
        if provider:
            try:
                prov_enum = TTSProvider(provider.lower())
            except ValueError:
                ch.warning(f"Unknown provider '{provider}', using default")

        # The offline policy gates this CLI exactly as it gates every daemon client:
        # text may only go to the on-device engine, or the request is refused.
        if _policy_or_none() == "offline":
            from navig_audio.voice import catalog as vc

            try:
                prov_enum = vc.route(prov_enum, "offline").provider
            except vc.RoutingError as exc:
                ch.error(str(exc))
                raise typer.Exit(2) from exc

        ch.info(f"Synthesizing: '{text}'...")

        extra = {}
        if lang or (plan and plan.lang):
            extra["lang"] = lang or plan.lang
        if style or (plan and plan.kwargs.get("style")):
            extra["style"] = style or plan.kwargs["style"]
        use_voice = voice or (plan.voice if plan and plan.provider in (None, prov_enum) else None)
        result = await tts.synthesize(
            text, provider=prov_enum, voice=use_voice, output_path=output, **extra
        )

        if result.success:
            ch.success(f"Audio saved to: {result.audio_path}")
            if result.provider:
                ch.info(f"Provider: {result.provider.value}, Voice: {result.voice}")

            if play and result.audio_path:
                try:
                    from navig_audio.voice.playback import play_sound

                    success = await play_sound(result.audio_path)
                    if not success:
                        ch.warning(
                            "Playback failed (check audio device or ffmpeg/mpv installation)"
                        )
                except Exception as e:
                    ch.warning(f"Playback error: {e}")
        else:
            # `navig voice speak "x" -o out.mp3 && upload out.mp3` used to upload a
            # file that was never written. typer.Exit propagates out of asyncio.run.
            ch.error(f"TTS Failed: {result.error}")
            raise typer.Exit(1)

    asyncio.run(_run())


@voice_app.command("transcribe")
def transcribe_command(
    file: Path = typer.Argument(..., help="Audio file path"),
    provider: str = typer.Option(None, "--provider", "-p", help="STT Provider"),
):
    """Transcribe audio file to text."""
    import asyncio

    from navig_audio.voice.stt import STTProvider, get_stt

    async def _run():
        stt = get_stt()

        prov_enum = None
        if provider:
            try:
                prov_enum = STTProvider(provider.lower())
            except ValueError as exc:
                ch.error(f"Unknown provider: {provider}")
                raise typer.Exit(2) from exc  # bad input

        ch.info(f"Transcribing {file}...")
        result = await stt.transcribe(file, provider=prov_enum)

        if result.success:
            ch.success("Transcription complete:")
            ch.console.print(f"[bold]{result.text}[/bold]")
            if result.confidence:
                ch.dim(f"Confidence: {result.confidence:.2f}")
        else:
            ch.error(f"Transcription failed: {result.error}")
            raise typer.Exit(1)

    asyncio.run(_run())


@voice_app.command("list-voices")
def list_voices(
    provider: str = typer.Argument("openai", help=_TTS_PROVIDERS_HELP),
):
    """List available voices for a provider."""
    import asyncio

    from navig_audio.voice.tts import TTSProvider, get_tts

    async def _run():
        tts = get_tts()
        try:
            prov_enum = TTSProvider(provider.lower())
        except ValueError as exc:
            ch.error(f"Unknown provider: {provider}")
            raise typer.Exit(2) from exc

        voices = await tts.list_voices(prov_enum)

        if not voices:
            ch.warning(f"No voices returned for '{provider}'.")
            ch.info(f"  If that is unexpected, check its key: {command_name('vault', 'navig-vault')} list")
            return

        from rich.table import Table

        table = Table(title=f"Voices for {provider}")
        table.add_column("ID", style="cyan")
        table.add_column("Name", style="green")
        table.add_column("Language", style="yellow")

        for v in voices:
            table.add_row(v["id"], v["name"], v["language"])

        ch.console.print(table)

    asyncio.run(_run())


_POLICY_HELP = {
    "auto": "free voices; a paid one only when you name it (or a profile does)",
    "free": "never a paid voice, even when named",
    "premium": "your keyed paid voice first, within the daily budget",
    "offline": "never send text off this machine (needs an on-device voice)",
}


def _cm():
    try:
        from navig.config import get_config_manager
    except ImportError as exc:  # navig-audio on its own has no NAVIG config
        ch.error("The voice policy lives in NAVIG's config — run this as `navig voice …`")
        raise typer.Exit(1) from exc
    return get_config_manager()


def _settings() -> dict:
    from navig.core.coerce import coerce_bool, coerce_int

    cm = _cm()
    pol = str(cm.get("voice.policy", "auto") or "auto").lower()
    return {
        "policy": pol if pol in _POLICY_HELP else "auto",
        "daily_char_budget": coerce_int(cm.get("voice.daily_char_budget", 20000), 20000, minimum=0),
        "paid_fallback": coerce_bool(cm.get("voice.paid_fallback", False), default=False),
    }


def _policy_or_none() -> str | None:
    """The voice policy, or ``None`` when navig (the only store that holds one) is absent.

    ``navig-audio`` runs standalone, where ``voice.policy`` cannot exist — so read-aloud
    there is not gated. The offline gate in ``speak`` only engages when a policy can.
    """
    try:
        import navig.config  # noqa: F401 — presence check; _cm() does the real import
    except ImportError:
        return None
    pol = str(_cm().get("voice.policy", "auto") or "auto").lower()
    return pol if pol in _POLICY_HELP else "auto"


@voice_app.command("usage")
def usage_command(
    days: int = typer.Option(7, "--days", "-d", min=1, max=62, help="How many days back."),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable result."),
):
    """Paid read-aloud characters per day, against the daily budget."""
    import json as _json

    from navig_audio.voice.usage import recent, spent_today

    s = _settings()
    spent = spent_today()
    rows = recent(days)
    if as_json:
        ch.raw_print(_json.dumps({**s, "paid_chars_today": spent, "recent": rows}, indent=2))
        return

    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Day", no_wrap=True)
    table.add_column("Characters", justify="right", no_wrap=True)
    table.add_column("Requests", justify="right", no_wrap=True)
    table.add_column("≈ USD", justify="right", no_wrap=True)
    table.add_column("Providers")
    for r in rows:
        table.add_row(
            r["day"], f"{r['chars']:,}", str(r["requests"]), f"{r['usd']:.4f}" if r["usd"] else "[dim]—[/dim]",
            ", ".join(f"{p} {v['chars']:,}" for p, v in sorted(r["providers"].items())),
        )
    budget = s["daily_char_budget"]
    ch.console.print(
        f"Policy [bold]{s['policy']}[/bold] · today {spent:,} of {budget:,} paid characters"
        + (" · [yellow]paid voices off[/yellow]" if budget == 0 else "")
        + (" · paid fallback [green]on[/green]" if s["paid_fallback"] else "")
    )
    if rows:
        ch.console.print(table)
    else:
        ch.dim("No paid speech recorded — free voices cost nothing and are not listed.")
    ch.dim("Change: navig voice policy <auto|free|premium|offline> · navig voice budget <chars>")


@voice_app.command("policy")
def policy_command(
    policy: str | None = typer.Argument(None, help="auto · free · premium · offline (omit to show)"),
    paid_fallback: bool | None = typer.Option(
        None, "--paid-fallback/--no-paid-fallback",
        help="Let Auto retry a failed free voice on your keyed paid one (within the budget).",
    ),
):
    """Show or set which voices read-aloud may use."""
    cm = _cm()
    if policy is not None:
        pol = policy.strip().lower()
        if pol not in _POLICY_HELP:
            ch.error(f"Unknown policy {policy!r}", "use one of: " + ", ".join(_POLICY_HELP))
            raise typer.Exit(2)
        cm.set_global("voice.policy", pol)
    if paid_fallback is not None:
        cm.set_global("voice.paid_fallback", paid_fallback)
    s = _settings()
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("", no_wrap=True)
    table.add_column("Policy", no_wrap=True)
    table.add_column("What it means")
    for name, meaning in _POLICY_HELP.items():
        on = name == s["policy"]
        table.add_row("[green]●[/green]" if on else "[dim]○[/dim]", f"[bold]{name}[/bold]" if on else name, meaning)
    ch.console.print(table)
    ch.dim(
        f"paid fallback {'on' if s['paid_fallback'] else 'off'} · daily budget "
        f"{s['daily_char_budget']:,} characters · next: navig voice usage"
    )


@voice_app.command("budget")
def budget_command(
    chars: int | None = typer.Argument(None, min=0, max=10_000_000, help="Paid characters per day (0 = no paid voices). Omit to show."),
):
    """Show or set the daily budget for paid read-aloud voices."""
    cm = _cm()
    if chars is not None:
        cm.set_global("voice.daily_char_budget", int(chars))
    s = _settings()
    from navig_audio.voice.usage import spent_today

    spent = spent_today()
    budget = s["daily_char_budget"]
    if budget == 0:
        ch.success("Paid voices are off", "read-aloud uses free voices only (0 characters a day)")
    else:
        ch.success("Daily paid-voice budget", f"{budget:,} characters · {spent:,} used today")
    ch.dim("ElevenLabs bills about $0.08 per 1,000 characters (v2 Multilingual) — see navig voice usage")


# ── offline packs: the models `provider=local` and the offline policy speak with ──

packs_app = typer.Typer(
    name="packs",
    help="Offline voice packs — the on-device Piper models `local` speaks with",
    no_args_is_help=True,
)
voice_app.add_typer(packs_app, name="packs")


@packs_app.command("list")
def packs_list(
    as_json: bool = typer.Option(False, "--json", help="Machine-readable result."),
):
    """Installed and available offline packs — engine state, size, license, status."""
    import json as _json

    from navig_audio.voice import local_tts, packs as pk

    sherpa = local_tts.sherpa_available()
    ready, why = local_tts.readiness()
    installed = set(pk.installed_names())
    rows: list[dict] = []
    for spec in pk.registry():
        is_in = spec.name in installed
        if is_in:
            status, plain = "[green]●[/green] installed", "installed"
        elif not sherpa:
            status = "[dim]○[/dim] available — needs the extra: pip install 'navig-audio[local-tts]'"
            plain = "available (needs local-tts extra)"
        else:
            status, plain = "[dim]○[/dim] available", "available"
        rows.append(
            {
                "name": spec.name,
                "lang": spec.lang,
                "voice_id": spec.voice_id,
                "display": spec.display,
                "bytes": spec.bytes,
                "license": spec.license,
                "license_url": spec.license_url,
                "url": spec.url,
                "source": spec.source,
                "note": spec.note,
                "installed": is_in,
                "status": plain,
                "_rich": status,
            }
        )
    if as_json:
        ch.raw_print(
            _json.dumps(
                {
                    "root": str(pk.packs_root()),
                    "engine": {"sherpa_installed": sherpa, "ready": ready, "reason": why},
                    # presentation-only keys (``_rich``) never reach a script's JSON
                    "packs": [{k: v for k, v in r.items() if not k.startswith("_")} for r in rows],
                },
                indent=2,
            )
        )
        return

    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Pack", no_wrap=True)
    table.add_column("Lang / voice", no_wrap=True)
    table.add_column("Size", justify="right", no_wrap=True)
    table.add_column("License", no_wrap=True)
    table.add_column("Status")
    for spec, row in zip(pk.registry(), rows):
        table.add_row(
            spec.name,
            f"{spec.lang} · {spec.display}",
            pk.fmt_bytes(spec.bytes),
            spec.license,
            row.pop("_rich"),
        )
    ch.console.print(table)
    if ready:
        ch.success("Offline engine ready", f"{len(installed)} pack(s) installed")
    else:
        ch.warning(why)
    ch.dim(
        "Install: navig voice packs install <pack> · go offline: navig voice policy offline "
        "· speak: navig voice speak \"…\" -p local"
    )


@packs_app.command("install")
def packs_install(
    name: str = typer.Argument(..., help="Pack to install (see `navig voice packs list`)."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation."),
):
    """Download, checksum-verify and install one offline voice pack."""
    import time

    from navig_audio.voice import packs as pk
    from rich.table import Table

    try:
        spec = pk.get_pack(name)
    except pk.PackError as exc:
        ch.error(str(exc))
        raise typer.Exit(2) from exc

    table = Table(box=None, show_header=False, padding=(0, 2))
    table.add_column("", no_wrap=True)
    table.add_column("")
    table.add_row("Pack", f"{spec.name} · {spec.lang} · {spec.display} ({spec.gender})")
    table.add_row("Download", pk.fmt_bytes(spec.bytes) + " · about 81 MB on disk")
    table.add_row("License", f"{spec.license}  {spec.license_url}")
    table.add_row("Source", spec.url)
    table.add_row(
        "Hardware",
        "sherpa-onnx runs CPU-only, no GPU — measured 430–560 MB of RAM peak while a "
        "voice is loaded (bench on this repo, see .dev/reports/voice/)",
    )
    table.add_row("Note", spec.note or "—")
    ch.console.print(table)
    if not yes:
        typer.confirm(f"Install {spec.name}?", abort=True)

    t0 = time.monotonic()
    ch.info(f"Downloading {spec.name} ({pk.fmt_bytes(spec.bytes)}) …")
    try:
        dest = pk.install(spec.name)
    except pk.PackError as exc:
        ch.error(str(exc))
        raise typer.Exit(1) from exc
    ch.success(
        f"{spec.name} installed",
        f"{time.monotonic() - t0:.1f}s → {dest}",
    )
    ch.dim("Offline speech: navig voice policy offline · then: navig voice speak \"…\" -p local")


@packs_app.command("remove")
def packs_remove(
    name: str = typer.Argument(..., help="Installed pack to remove (see `navig voice packs list`)."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation."),
):
    """Delete one installed pack from disk (re-install downloads it again)."""
    from navig_audio.voice import packs as pk

    try:
        pk.get_pack(name)
    except pk.PackError as exc:
        ch.error(str(exc))
        raise typer.Exit(2) from exc
    if not pk.is_installed(name):
        ch.error(f"{name} is not installed", "list them: navig voice packs list")
        raise typer.Exit(1)
    if not yes:
        typer.confirm(
            f"Remove {name}? Offline speech needs a re-download after this.", abort=True
        )
    try:
        pk.remove(name)
    except pk.PackError as exc:
        ch.error(str(exc))
        raise typer.Exit(1) from exc
    ch.success(f"{name} removed")
    ch.dim(f"Other packs and shared files are untouched · re-install: navig voice packs install {name}")
