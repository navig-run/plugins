"""`navig obs captions` — live English captions: FR / RU / off (Standard).

    navig obs captions on fr        start (or switch to) French → English
    navig obs captions on ru        Russian → English
    navig obs captions lang ru      switch language live (no restart, screen cleared)
    navig obs captions off          Standard mode: engine stops, captions cleared
    navig obs captions status       what the engine is REALLY doing (heartbeat, latency)
    navig obs captions clear        wipe the line on screen now
    navig obs captions test FILE    run a recording through the live path (latency)

The engine is its own process (``python -m navig_obs.captions.run``): a crash
there never touches OBS or the stream. Nothing here changes OBS profiles,
collections, outputs or audio devices — captions are page events to the
overlay that is already in every scene.
"""

from __future__ import annotations

import json
import subprocess
import sys
from typing import Annotated

import typer

from navig_obs.captions import control
from navig_obs.captions import state as st
from navig_obs.commands._common import console, emit, fail, kv_table, ok

captions_app = typer.Typer(
    name="captions",
    help="Live English captions from the operator's French or Russian (local Whisper on the GPU).",
    no_args_is_help=True,
)

def _clear_screen() -> bool:
    return control.clear_screen()


def _render(d: dict) -> None:
    s, c = d["status"], d["control"]
    state = s["state"] if s["alive"] else ("stopped" if s["state"] != "error" else "error")
    color = {"listening": "green", "error": "red"}.get(state, "dim")
    console.print(
        kv_table(
            "obs captions",
            [
                ("mode", f"{c['lang'].upper()} → EN" if c["enabled"] else "STANDARD (captions off)"),
                ("engine", f"[{color}]{state}[/{color}]" + (f" (pid {s['pid']})" if s["alive"] else "")),
                ("microphone", s["device"] or "—"),
                ("model", f"{s['model']} · {s['compute']}" if s["model"] else "—"),
                ("captions", str(s["captions"])),
                ("latency", f"median {s['latency_median_s']} s · p95 {s['latency_p95_s']} s"
                 if s["captions"] else "—"),
                ("last", s["last_caption"][:70] or "—"),
                ("error", f"[red]{s['error']}[/red]" if s["error"] else "—"),
            ],
        )
    )
    for w in s.get("warnings") or []:
        console.print(f"[yellow]○[/yellow] {w}")


def _snapshot() -> dict:
    return control.snapshot()


@captions_app.command("on")
def captions_on(
    lang: Annotated[str, typer.Argument(help="fr | ru — the language YOU speak.")] = "fr",
    model: Annotated[str | None, typer.Option("--model", help="Whisper model (default large-v3).")] = None,
    device: Annotated[str | None, typer.Option("--device", help="Mic name (default: OBS's Mic/Aux).")] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Turn captions on in LANG (starts the engine, or switches the running one)."""
    if lang not in st.LANGS:
        fail(f"LANG must be one of: {', '.join(st.LANGS)}", code=2)
    try:
        control.turn_on(lang, model=model, device=device)
    except control.CaptionError as exc:
        emit(_snapshot(), _render, as_json=as_json)
        fail(str(exc))
    emit(_snapshot(), _render, as_json=as_json)
    if not as_json:
        ok(f"captions on: {lang.upper()} → EN")


@captions_app.command("lang")
def captions_lang(
    lang: Annotated[str, typer.Argument(help="fr | ru")],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Switch the spoken language live: the next phrase is read in LANG."""
    if lang not in st.LANGS:
        fail(f"LANG must be one of: {', '.join(st.LANGS)}", code=2)
    control.set_lang(lang)
    if not st.Status.load().alive():
        console.print("[yellow]○[/yellow] the engine is not running — `navig obs captions on` starts it")
    emit(_snapshot(), _render, as_json=as_json)


@captions_app.command("off")
def captions_off(as_json: Annotated[bool, typer.Option("--json")] = False) -> None:
    """Standard mode: the engine stops and the screen is cleared."""
    control.turn_off()
    emit(_snapshot(), _render, as_json=as_json)
    if not as_json:
        ok("captions off (Standard)")


@captions_app.command("status")
def captions_status(as_json: Annotated[bool, typer.Option("--json")] = False) -> None:
    """What the engine is actually doing (from its own heartbeat, not a guess)."""
    emit(_snapshot(), _render, as_json=as_json)


@captions_app.command("restart")
def captions_restart(as_json: Annotated[bool, typer.Option("--json")] = False) -> None:
    """A fresh engine in the same language (recognition stuck, GPU recovered)."""
    try:
        control.restart()
    except control.CaptionError as exc:
        fail(str(exc))
    emit(_snapshot(), _render, as_json=as_json)


@captions_app.command("dock")
def captions_dock() -> None:
    """The URL to add in OBS → Docks → Custom Browser Docks (it follows the
    gateway's real port, which can move if another process holds the usual one)."""
    import json as _json
    from pathlib import Path

    try:
        g = _json.loads((Path.home() / ".navig" / "gateway.json").read_text(encoding="utf-8-sig"))
        base = str(g.get("url") or f"http://{g.get('host', '127.0.0.1')}:{g.get('port', 8789)}")
    except (OSError, ValueError):
        fail("the NAVIG gateway is not running (no ~/.navig/gateway.json) — `navig service start`")
        return
    console.print(f"{base.rstrip('/')}/api/deck/obs/captions/dock")


@captions_app.command("clear")
def captions_clear() -> None:
    """Wipe the caption on screen now."""
    if not _clear_screen():
        fail("OBS is not reachable")
    ok("caption cleared")


@captions_app.command("test")
def captions_test(
    file: Annotated[str, typer.Argument(help="A recording (any format ffmpeg reads).")],
    lang: Annotated[str, typer.Option("--lang", help="fr | ru")] = "fr",
    on_air: Annotated[bool, typer.Option("--on-air", help="Also show the captions in OBS.")] = False,
) -> None:
    """Play a recording through the live path at real-time speed; prints every
    caption with its latency (end of speech → caption)."""
    if lang not in st.LANGS:
        fail(f"--lang must be one of: {', '.join(st.LANGS)}", code=2)
    argv = [sys.executable, "-m", "navig_obs.captions.run", "--file", file, "--lang", lang]
    if not on_air:
        argv.append("--no-obs")
    res = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace")  # noqa: S603
    lines = [ln for ln in res.stdout.splitlines() if ln.startswith("{")]
    if res.returncode != 0 or not lines:
        fail((res.stderr or res.stdout).strip()[-300:] or "the test run failed")
    d = json.loads(lines[-1])
    for c in d["captions"]:
        console.print(f"  {c['latency_s']:>5.2f} s  {c['text']}")
    ok(f"{len(d['captions'])} captions · median {d['median_s']} s · p95 {d['p95_s']} s · {d['model']} {d['compute']}")
