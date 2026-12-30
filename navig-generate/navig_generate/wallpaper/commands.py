"""``navig generate wallpaper`` — put an image on the desktop, at the desktop's size.

This is the display half of generation, and it stays a *surface* of ``navig generate``
rather than a separate plugin: generating is the same engine (`gen.generate`) the `gen`
verb uses, and what changes is where the result goes — a monitor, not the refs library.

    navig generate wallpaper                what is on the desktop now, and what this box can do
    navig generate wallpaper generate "…"   make art, fit it to a monitor, apply it
    navig generate wallpaper set <path>     apply an image you already have (composed first)
    navig generate wallpaper make <path>    compose only — no OS write, safe on any machine
    navig generate wallpaper screens        displays + the exact pixel sizes to compose for
    navig generate wallpaper list           what this verb has produced
    navig generate wallpaper style fit|fill|span|center|stretch|tile
    navig generate wallpaper restore        put the previous wallpaper back (it toggles)

Standalone the same surface is ``navig-generate wallpaper …``.

Exit codes follow the house contract: 2 for a usage problem (bad/unknown argument, not
found, wrong OS), 1 for an operation that ran and failed. A command that prints an error
never returns 0.
"""

from __future__ import annotations

import json
from pathlib import Path

import typer

from navig_generate._typed_path import resolve_user_path
from navig_generate.wallpaper import library, winapi
from navig_generate.wallpaper.fits import ANCHORS, CORNERS, MODES

try:  # inside navig, and standalone — navig-sdk is a hard dependency of this package
    from navig_sdk import console as ch
    from navig_sdk.host import command_name
except ImportError:  # pragma: no cover - a broken install only
    from rich.console import Console

    class _Ch:
        console = Console()

        @staticmethod
        def success(message: str, details: str | None = None) -> None:
            _Ch.console.print(f"[green]✓[/green] {message}")

        @staticmethod
        def info(message: str, details: str | None = None) -> None:
            _Ch.console.print(f"[cyan]·[/cyan] {message}")

        @staticmethod
        def warning(message: str, details: str | None = None) -> None:
            _Ch.console.print(f"[yellow]![/yellow] {message}")

        @staticmethod
        def error(message: str, details: str | None = None) -> None:
            _Ch.console.print(f"[red]✗[/red] {message}")

        @staticmethod
        def dim(message: str) -> None:
            _Ch.console.print(f"[dim]{message}[/dim]")

        @staticmethod
        def create_spinner(label: str):
            class _S:
                def __enter__(self):
                    return self

                def __exit__(self, *_e):
                    return None

            return _S()

    ch = _Ch()

    def command_name(_verb: str) -> str:
        return "navig-generate"


# The verbs a user types: `navig generate wallpaper …` inside navig, `navig-generate
# wallpaper …` on its own.
CMD = f"{command_name('generate')} wallpaper"

wallpaper_app = typer.Typer(
    name="wallpaper",
    help="Compose an image for a display and set it as the Windows desktop background.",
    no_args_is_help=False,
    invoke_without_command=True,
    add_completion=False,
)


def _compose_module():
    """Import the pixel layer on demand — numpy/Pillow are extras, not import-time cost."""
    try:
        from navig_generate.wallpaper.compose import ComposeOptions, compose  # noqa: PLC0415
    except ImportError as exc:  # pragma: no cover - install hint only
        _fail(
            "wallpapers need Pillow and numpy",
            "install them: pip install 'navig-generate[wallpaper]'",
            code=2,
        )
        raise typer.Exit(2) from exc
    return ComposeOptions, compose



# ── helpers ───────────────────────────────────────────────────────────────────


def _fail(message: str, details: str | None = None, code: int = 1) -> None:
    """Print a failure and exit non-zero — see the contract in docs/plugin-spec.md."""
    ch.error(message, details=details)
    raise typer.Exit(code)


def _choice(value: str, allowed: tuple[str, ...], label: str) -> str:
    low = (value or "").strip().lower()
    if low not in allowed:
        _fail(f"unknown {label} {value!r}", f"pick one of: {', '.join(allowed)}", code=2)
    return low


def _monitor(spec: str | None) -> winapi.Monitor:
    try:
        return winapi.pick_monitor(spec)
    except ValueError as exc:
        _fail(str(exc), code=2)
        raise  # unreachable, keeps type checkers honest


def _apply(image: Path, style: str, monitor: winapi.Monitor, *, source: str | None = None) -> str:
    """Set the background on Windows and record it in the library index."""
    if not winapi.is_windows():
        _fail(
            "setting the desktop background needs Windows",
            f"this host is {winapi.sys.platform!r}; `{CMD} make` still writes a "
            "correctly sized file you can use anywhere",
            code=2,
        )
    try:
        applied = winapi.set_wallpaper(image, style=style)
    except (OSError, RuntimeError, ValueError) as exc:
        _fail(f"Windows refused the wallpaper: {exc}", code=1)
        raise  # unreachable
    library.set_active(image, width=monitor.width, height=monitor.height, style=style, source=source)
    return applied


def _compose_to(image: Path, monitor: winapi.Monitor, out: Path, opts: dict) -> tuple[Path, dict]:
    ComposeOptions, compose = _compose_module()
    options = ComposeOptions(
        width=monitor.width,
        height=monitor.height,
        mode=opts["mode"],
        anchor=opts["anchor"],
        grade=opts["grade"],
        sky_falloff=opts["sky"],
        mark=resolve_user_path(opts["mark"]) if opts["mark"] else None,
        mark_corner=opts["mark_corner"],
        mark_height=opts["mark_height"],
        mark_opacity=opts["mark_opacity"],
        mark_tint=opts["mark_tint"],
    )
    try:
        return compose(image, out, options), options.report
    except (OSError, ValueError) as exc:
        _fail(f"could not compose {image}: {exc}", code=1)
        raise  # unreachable



def _render_size(provider: str | None, monitor) -> str:
    """The biggest frame the provider can render for THIS display's aspect.

    Recraft takes 2048x1024 (2:1) — the closest thing to an ultrawide frame any provider
    here offers. Asking for it instead of 16:9 means a 21:9 panel crops ~5% instead of
    ~27%, and enlarges 1.68x instead of 1.89x: less stretch, more of the render kept.
    """
    aspect = monitor.width / monitor.height if monitor.height else 1.0
    if str(provider or "").lower().startswith("recraft"):
        return "2048x1024" if aspect >= 1.9 else "1820x1024"
    return "1536x1024"


def _variant_paths(prompt: str, provider: str | None, size: str, n: int) -> list[Path]:
    """Run the SAME generation the `gen` verb runs, and return the files it staged.

    No quality knob: ``navig_generate.media.generation_service.generate`` does not accept
    one, so asking here would crash at call time (it did). Provider quality needs a small
    change in that service first — until then the provider default is what we get.
    """
    from navig_generate.media import generation_service as gen  # noqa: PLC0415

    import asyncio  # noqa: PLC0415

    with ch.create_spinner(f"Generating {n} image(s) via {provider or 'the default provider'}…"):
        try:
            res = asyncio.run(
                gen.generate(
                    modality="image",
                    prompt=prompt,
                    provider=provider,
                    size=size,
                    n=n,
                    space_dir=gen.cwd_space_dir(),
                )
            )
        except Exception as exc:  # noqa: BLE001 — provider auth/quota/network all land here
            for warning in getattr(exc, "preflight", None) or []:
                ch.warning(warning)
            _fail(f"generation failed: {exc}", code=1)
            raise  # unreachable

    for warning in res.get("preflight") or []:
        ch.warning(warning)
    paths = [Path(v["path"]) for v in res.get("variants") or [] if v.get("path")]
    if not paths:
        _fail("the provider returned no image (check the key and quota)", code=1)
    return paths


def _emit(payload: dict, as_json: bool, human: str) -> None:
    if as_json:
        typer.echo(json.dumps(payload, indent=2, default=str))
    else:
        ch.success(human)


# ── status (default verb) ─────────────────────────────────────────────────────


def _status(as_json: bool = False) -> None:
    payload: dict = {
        "platform": "windows" if winapi.is_windows() else "unsupported",
        "style": None,
        "wallpaper": None,
        "monitors": [],
        "library": str(library.data_root()),
        "produced": 0,
        "generate": False,
    }
    if winapi.is_windows():
        payload["style"] = winapi.current_style()
        payload["wallpaper"] = winapi.current_wallpaper()
        try:
            payload["monitors"] = [
                {"index": m.index, "width": m.width, "height": m.height, "primary": m.primary}
                for m in winapi.monitors()
            ]
        except Exception as exc:  # noqa: BLE001 — a status read must not fail the verb
            payload["monitors_error"] = str(exc)
    payload["produced"] = len(library.items(limit=500))
    try:
        import navig_generate.media.generation_service  # noqa: F401,PLC0415

        payload["generate"] = True
    except Exception:  # noqa: BLE001
        payload["generate"] = False

    if as_json:
        typer.echo(json.dumps(payload, indent=2, default=str))
        return

    if not winapi.is_windows():
        ch.warning("This host is not Windows — `generate` and `make` work, `set` does not.")
    for m in winapi.monitors() if winapi.is_windows() else []:
        ch.info(f"display {m.index}: {m.label()}")
    if payload["style"]:
        ch.info(f"style: {payload['style']}")
    active = payload["wallpaper"]
    if active:
        exists = Path(active).is_file()
        ch.info(f"wallpaper: {active}" + ("" if exists else "  (file is gone!)"))
    else:
        ch.dim("no wallpaper recorded in the registry")
    ch.dim(f"library: {payload['library']}  ({payload['produced']} recorded)")
    if not payload["generate"]:
        ch.dim("image generation: unavailable (navig-generate not installed)")


@wallpaper_app.callback()
def _root(ctx: typer.Context) -> None:
    if ctx.invoked_subcommand is None:
        _status()


@wallpaper_app.command("status")
def cmd_status(json_out: bool = typer.Option(False, "--json", help="Machine-readable output.")) -> None:
    """What is on the desktop now, and what this machine supports."""
    _status(as_json=json_out)


# ── displays ──────────────────────────────────────────────────────────────────


@wallpaper_app.command("screens")
def cmd_screens(json_out: bool = typer.Option(False, "--json")) -> None:
    """List displays with the exact pixel size each wallpaper must be composed for."""
    if not winapi.is_windows():
        _fail("display enumeration needs Windows", code=2)
    rows = [
        {"index": m.index, "width": m.width, "height": m.height, "primary": m.primary,
         "x": m.x, "y": m.y}
        for m in winapi.monitors()
    ]
    if json_out:
        typer.echo(json.dumps(rows, indent=2))
        return
    for m, row in zip(winapi.monitors(), rows, strict=True):
        tag = "  ← primary" if m.primary else ""
        # No square brackets in the message: rich reads `[0]` as a markup tag and swallows it.
        ch.info(
            f"display {m.index}: {row['width']}x{row['height']}  "
            f"({row['width'] / row['height']:.2f}:1){tag}"
        )


# ── generate ──────────────────────────────────────────────────────────────────


@wallpaper_app.command("generate")
def cmd_generate(
    prompt: str = typer.Argument(..., help="What the art should show."),
    provider: str | None = typer.Option(None, "--provider", help="Generation provider id."),
    size: str = typer.Option(
        "1792x1024", "--size", help="Requested generation size (composed to the display after)."
    ),
    n: int = typer.Option(1, "--n", help="How many candidates to generate."),
    pick: int = typer.Option(1, "--pick", help="Which candidate to use (1-based)."),
    monitor: str = typer.Option("primary", "--monitor", help="primary | display index."),
    mode: str = typer.Option("cover", "--mode", help="cover | blur | contain | stretch."),
    anchor: str = typer.Option("center", "--anchor", help="center | top | bottom | left | right."),
    style: str = typer.Option("fill", "--style", help="Windows fit: fill | fit | span | center."),
    mark: str | None = typer.Option(None, "--mark", help="PNG/SVG-raster mark to stamp."),
    mark_corner: str = typer.Option("br", "--mark-corner", help="br | bl | tr | tl."),
    mark_height: int = typer.Option(108, "--mark-height", help="Mark height in pixels."),
    mark_opacity: float = typer.Option(0.92, "--mark-opacity", help="0–1."),
    mark_tint: str | None = typer.Option(None, "--mark-tint", help="Recolour the mark, e.g. #EDF0F5."),
    hires: str = typer.Option(
        "off",
        "--hires",
        help="off | sr — run the in-process super-resolution model before composing.",
    ),
    sky: float = typer.Option(0.0, "--sky", help="Deepen the sky 0–0.9 (navy falloff)."),
    grade: bool = typer.Option(True, "--grade/--no-grade", help="Sharpen, grain, vignette."),
    set_it: bool = typer.Option(True, "--set/--no-set", help="Apply it after composing."),
    keep_source: bool = typer.Option(False, "--keep-source", help="Copy the raw render too."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Generate an image, compose it for the display, and set it as the wallpaper."""
    mode = _choice(mode, MODES, "mode")
    anchor = _choice(anchor, ANCHORS, "anchor")
    winapi_style = _choice(style, tuple(winapi.STYLES), "style")
    mark_corner = _choice(mark_corner, CORNERS, "mark corner")
    target_monitor = _monitor(monitor)

    paths = _variant_paths(prompt, provider, size or _render_size(provider, target_monitor), max(1, n))
    if not 1 <= pick <= len(paths):
        _fail(f"--pick {pick} is out of range (generated {len(paths)})", code=2)
    source = paths[pick - 1]

    out = library.target_for(prompt)
    image, report = _compose_to(
        source,
        target_monitor,
        out,
        {"mode": mode, "anchor": anchor, "grade": grade, "sky": max(0.0, min(0.9, sky)),
         "hires": hires,
         "mark": mark, "mark_corner": mark_corner, "mark_height": mark_height,
         "mark_opacity": mark_opacity, "mark_tint": mark_tint},
    )

    if keep_source:
        kept = out.with_name(out.stem + "-source" + source.suffix)
        kept.write_bytes(source.read_bytes())
        report["source_copy"] = str(kept)

    applied = _apply(image, winapi_style, target_monitor, source=str(source)) if set_it else None
    payload = {"prompt": prompt, "generated": [str(p) for p in paths], "chosen": str(source),
               "wallpaper": str(image), "applied": applied, "report": report}
    _emit(payload, json_out,
          f"Wallpaper set — {image.name}" if applied else f"Composed (not applied) — {image}")


# ── set / make ────────────────────────────────────────────────────────────────


def _resolve_source(target: str) -> Path:
    if target.strip().lower() == "latest":
        found = library.discover(limit=1)
        if not found:
            _fail("no wallpapers in the library yet", f"looked in {library.data_root()}", code=2)
        return found[0]
    path = resolve_user_path(target)
    if not path.is_file():
        _fail(f"no such image: {path}", code=2)
    return path


@wallpaper_app.command("set")
def cmd_set(
    image: str = typer.Argument(..., help="Image path, or 'latest' from the library."),
    monitor: str = typer.Option("primary", "--monitor"),
    mode: str = typer.Option("cover", "--mode", help="cover | blur | contain | stretch."),
    anchor: str = typer.Option("center", "--anchor"),
    style: str = typer.Option("fill", "--style"),
    raw: bool = typer.Option(False, "--raw", help="Skip composing; hand the file to Windows as-is."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Compose an existing image for the display and apply it."""
    mode = _choice(mode, MODES, "mode")
    anchor = _choice(anchor, ANCHORS, "anchor")
    winapi_style = _choice(style, tuple(winapi.STYLES), "style")
    target_monitor = _monitor(monitor)
    source = _resolve_source(image)

    if raw:
        applied = _apply(source, winapi_style, target_monitor, source=str(source))
        _emit({"wallpaper": str(source), "applied": applied}, json_out, f"Wallpaper set — {source.name}")
        return

    out = library.target_for(source.stem)
    composed, report = _compose_to(
        source, target_monitor, out,
        {"mode": mode, "anchor": anchor, "grade": True, "sky": 0.0, "mark": None,
         "mark_corner": "br", "mark_height": 108, "mark_opacity": 0.92, "mark_tint": None},
    )
    applied = _apply(composed, winapi_style, target_monitor, source=str(source))
    _emit({"source": str(source), "wallpaper": str(composed), "applied": applied, "report": report},
          json_out, f"Wallpaper set — {composed.name}")


@wallpaper_app.command("make")
def cmd_make(
    image: str = typer.Argument(..., help="Image to compose."),
    monitor: str = typer.Option("primary", "--monitor"),
    out: str | None = typer.Option(None, "--out", "-o", help="Destination (default: the library)."),
    width: int | None = typer.Option(None, "--width", help="Override the target width."),
    height: int | None = typer.Option(None, "--height", help="Override the target height."),
    mode: str = typer.Option("cover", "--mode"),
    anchor: str = typer.Option("center", "--anchor"),
    mark: str | None = typer.Option(None, "--mark"),
    mark_corner: str = typer.Option("br", "--mark-corner"),
    mark_height: int = typer.Option(108, "--mark-height"),
    mark_opacity: float = typer.Option(0.92, "--mark-opacity"),
    mark_tint: str | None = typer.Option(None, "--mark-tint"),
    sky: float = typer.Option(0.0, "--sky"),
    grade: bool = typer.Option(True, "--grade/--no-grade"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Compose a wallpaper file without touching the desktop (works on any OS)."""
    mode = _choice(mode, MODES, "mode")
    anchor = _choice(anchor, ANCHORS, "anchor")
    mark_corner = _choice(mark_corner, CORNERS, "mark corner")
    source = _resolve_source(image)

    if width and height:
        geometry = (width, height)
    elif winapi.is_windows():
        m = _monitor(monitor)
        geometry = (m.width, m.height)
    else:
        geometry = (2560, 1440)
        ch.warning("not on Windows — composing at 2560x1440; pass --width/--height to choose")

    target = resolve_user_path(out) if out else library.target_for(source.stem)
    ComposeOptions, compose = _compose_module()
    options = ComposeOptions(
        width=geometry[0], height=geometry[1], mode=mode, anchor=anchor, grade=grade,
        sky_falloff=max(0.0, min(0.9, sky)),
        mark=resolve_user_path(mark) if mark else None,
        mark_corner=mark_corner, mark_height=mark_height, mark_opacity=mark_opacity,
        mark_tint=mark_tint,
    )
    try:
        written = compose(source, target, options)
    except (OSError, ValueError) as exc:
        _fail(f"could not compose: {exc}", code=1)
        raise  # unreachable

    if json_out:
        typer.echo(json.dumps({"out": str(written), "report": options.report}, indent=2, default=str))
    else:
        ch.success(f"Wrote {written}")
        ch.dim(f"  {geometry[0]}x{geometry[1]} · {mode} · scale {options.report.get('scale')}x")


# ── library / style / restore ─────────────────────────────────────────────────


@wallpaper_app.command("list")
def cmd_list(
    limit: int = typer.Option(20, "--limit", "-n"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """What this verb has produced, newest first."""
    rows = library.items(limit=limit)
    if json_out:
        typer.echo(json.dumps(rows, indent=2, default=str))
        return
    if not rows:
        ch.dim(f"nothing yet — {library.data_root()}")
        return
    for row in rows:
        mark = "●" if row.get("path") == (library.active() or {}).get("path") else " "
        ch.info(f"{mark} {Path(row['path']).name}  {row.get('set_at', '')}")
    ch.dim(f"{len(rows)} item(s) · {library.data_root()}")


@wallpaper_app.command("style")
def cmd_style(fit: str = typer.Argument(..., help="fill | fit | span | center | stretch | tile.")) -> None:
    """Change how Windows fits the current image to the screen."""
    if not winapi.is_windows():
        _fail("wallpaper style is a Windows registry setting", code=2)
    fit = _choice(fit, tuple(winapi.STYLES), "style")
    try:
        winapi.set_style(fit)
    except (OSError, ValueError) as exc:
        _fail(f"could not set the style: {exc}", code=1)
    ch.success(f"Style → {fit}")


@wallpaper_app.command("restore")
def cmd_restore(json_out: bool = typer.Option(False, "--json")) -> None:
    """Put the wallpaper that was active before the last `set`/`generate` back."""
    if not winapi.is_windows():
        _fail("restoring a wallpaper needs Windows", code=2)
    prev = library.previous()
    if not prev or not Path(prev.get("path", "")).is_file():
        _fail("no previous wallpaper recorded (or its file is gone)", code=2)
    style = prev.get("style") or "fill"
    try:
        applied = winapi.set_wallpaper(Path(prev["path"]), style=style)
    except (OSError, RuntimeError, ValueError) as exc:
        _fail(f"Windows refused the wallpaper: {exc}", code=1)
        raise  # unreachable
    # Swap the two slots so `restore` is a toggle, not a one-way trip.
    data = library.load()
    data["active"], data["previous"] = prev, data.get("active")
    library.save(data)
    if json_out:
        typer.echo(json.dumps({"restored": applied, "style": style}, indent=2))
    else:
        ch.success(f"Restored {Path(applied).name}")


# ── rotation: settings, the cron job, and the tick it runs ─────────────────────


@wallpaper_app.command("schedule")
def cmd_schedule(
    prompt: str | None = typer.Option(None, "--prompt", help="The prompt every rotation uses."),
    every: str | None = typer.Option(None, "--every", help="off | day | week."),
    at: str | None = typer.Option(None, "--at", help="Local time HH:MM (default 08:00)."),
    monitor: str | None = typer.Option(None, "--monitor", help="primary | display index."),
    style: str | None = typer.Option(None, "--style", help="fill | fit | span | center."),
    mode: str | None = typer.Option(None, "--mode", help="cover | blur | contain | stretch."),
    mark: str | None = typer.Option(None, "--mark", help="Corner mark for every rotation."),
    count: int | None = typer.Option(None, "--n", help="Candidates per rotation."),
    pool: str | None = typer.Option(
        None, "--pool", help="Several prompts separated by ; — one is used per rotation."
    ),
    vary: bool | None = typer.Option(
        None, "--vary/--no-vary", help="Add a changing scene clause so runs differ."
    ),
    provider: str | None = typer.Option(
        None, "--provider", help="Generation provider every rotation uses (e.g. recraft)."
    ),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Rotate the wallpaper on a cadence: set the prompt, the day and the clock.

    Stored in navig's config (`generate.wallpaper.*`), so the OS reads the same values.
    The cron job runs one fixed command — `navig generate wallpaper tick` — and the tick
    reads these settings when it fires, so changing the prompt never re-registers the job.
    """
    from navig_generate.wallpaper import schedule as sched

    patch: dict[str, object] = {
        "prompt": prompt,
        "every": (every.strip().lower() if every else None),
        "at": at,
        "monitor": monitor,
        "style": (style.strip().lower() if style else None),
        "mode": (mode.strip().lower() if mode else None),
        "mark": mark,
        "n": count,
        "pool": ([part.strip() for part in pool.split(";") if part.strip()] if pool else None),
        "vary": vary,
        "provider": provider,
    }
    patch = {k: v for k, v in patch.items() if v is not None}

    if patch.get("every") is not None and str(patch["every"]) not in sched.EVERY:
        _fail(
            f"unknown --every {patch['every']!r}",
            f"pick one of {', '.join(sched.EVERY)}",
            code=2,
        )
    if patch.get("style") is not None:
        patch["style"] = _choice(str(patch["style"]), tuple(winapi.STYLES), "style")
    if patch.get("mode") is not None:
        patch["mode"] = _choice(str(patch["mode"]), MODES, "mode")
    if patch:
        if patch.get("at") is not None:
            sched.cron_expression("day", str(patch["at"]))  # validates HH:MM before saving
        sched.save(**patch)

    data = sched.load()
    try:
        if data["every"] == "off":
            sched.uninstall()
        else:
            sched.install(str(data["every"]), str(data["at"]))
    except sched.ScheduleError as exc:
        _fail(str(exc), code=1)

    state = sched.status()
    if json_out:
        typer.echo(json.dumps(state, indent=2, default=str))
        return

    s = state["settings"]
    if s.get("pool"):
        upcoming, _i, _v = sched.next_prompt(s)
        ch.info(f"pool: {len(s['pool'])} prompt(s) · next up: {upcoming[:90]}")
    cadence = state["cadence"]
    expression = f"  ({state['expression']})" if state["expression"] else ""
    ch.info(f"cadence: {cadence}{expression}")
    ch.info(f"prompt: {s['prompt'] or '(unset — set one with --prompt)'}")
    ch.info(
        f"display: {s['monitor']} · style {s['style']} · mode {s['mode']} · n {s['n']}"
        + (f" · provider {s['provider']}" if s.get("provider") else "")
    )
    if s.get("mark"):
        ch.info(f"mark: {s['mark']}")
    if state.get("error"):
        ch.warning(state["error"])
    elif state["job"]:
        ch.dim(f"job {state['job'].get('id')} · next run {state['job'].get('next_run') or '?'}")
    elif s["every"] != "off":
        ch.warning("no rotation job found — the daemon may have been offline when it was set")
    if s["every"] != "off" and not state["navig_on_path"]:
        ch.dim(
            "registered the runnable form (NAVIG_EXEC) because `navig` is not on PATH "
            "for the daemon"
        )
    if s["last_run"]:
        ch.dim(f"last rotation: {s['last_run']}")


@wallpaper_app.command("tick", hidden=True)
def cmd_tick(
    no_set: bool = typer.Option(False, "--no-set", help="Compose but do not apply."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Run one rotation now — the exact command the cron job runs."""
    from navig_generate.wallpaper import schedule as sched

    data = sched.load()
    if data["every"] == "off":
        # Cron must stay quiet when rotation is off: this is not a failure.
        if json_out:
            typer.echo(json.dumps({"skipped": "rotation is off"}, indent=2))
        else:
            ch.dim("rotation is off — nothing to do")
        return
    prompt, next_index, variation = sched.next_prompt(data)
    if not prompt.strip():
        _fail(
            "rotation is on but no prompt is set",
            f'run: {CMD} schedule --prompt "…" (or --pool "a; b; c")',
            code=2,
        )
    if variation >= 0:
        ch.dim(f"variation {variation + 1}/{len(sched.VARIATIONS)}")

    target_monitor = _monitor(str(data["monitor"]))
    # The scene is the pool's job; this clause only says what kind of picture a wallpaper is.
    rotation_provider = str(data.get("provider") or "") or None
    paths = _variant_paths(
        f"{prompt}. {sched.WALLPAPER_CLAUSE}",
        rotation_provider,
        _render_size(rotation_provider, target_monitor),
        max(1, int(data["n"])),
    )
    source = paths[0]
    out = library.target_for(prompt)
    image, report = _compose_to(
        source,
        target_monitor,
        out,
        {
            "mode": str(data["mode"]),
            "anchor": "center",
            "grade": True,
            "sky": 0.0,
            "hires": str(data.get("hires") or "off"),
            "mark": str(data["mark"]) or None,
            "mark_corner": "br",
            "mark_height": 108,
            "mark_opacity": 0.92,
            "mark_tint": None,
        },
    )
    applied = (
        None if no_set else _apply(image, str(data["style"]), target_monitor, source=str(source))
    )
    sched.save(index=next_index)
    sched.mark_ran()
    payload = {
        "prompt": prompt,
        "candidates": [str(p) for p in paths],
        "wallpaper": str(image),
        "applied": applied,
        "report": report,
    }
    _emit(
        payload,
        json_out,
        f"Rotated — {image.name}" if applied else f"Composed (not applied) — {image}",
    )


__all__ = ["wallpaper_app"]


