"""`navig obs mic` — which microphone is on air, in one command.

    navig obs mic                     the mic on air and every one OBS can use
    navig obs mic use big             the studio mic (SM7B on the RODE interface)
    navig obs mic use headset         the headset mic (move around the room)
    navig obs mic use "Line (RODE"    any device, by part of its name
    navig obs mic voice on            the voice chain: noise removal, compressor, limiter
    navig obs mic hear on             hear yourself in the monitoring headset (on | off)

Switching is live — OBS's Mic/Aux input takes the new device without a restart,
and the captions engine (if running) follows. Aliases live in navig config
``obs.mic.aliases`` ({"big": "RODE", "headset": "A50 Mic"} by default).
"""

from __future__ import annotations

from typing import Annotated

import typer

from navig_obs.commands._common import console, emit, fail, ok

mic_app = typer.Typer(
    name="mic",
    help="Pick the microphone on air (studio mic / headset), its voice chain, and self-monitoring.",
    invoke_without_command=True,
)

MIC_INPUT = "Mic/Aux"
ALIASES = {"big": "RODE", "sm7b": "RODE", "studio": "RODE", "headset": "A50 Mic", "a50": "A50 Mic"}
# Built-in OBS filters only. RNNoise removes fans and keyboard rumble without
# the GPU; the compressor evens the voice (a dynamic mic close up varies a
# lot); the limiter is the safety net so a laugh never clips the stream.
VOICE_CHAIN = [
    ("Voice · noise", "noise_suppress_filter_v2", {"method": "rnnoise"}),
    ("Voice · compressor", "compressor_filter",
     {"ratio": 4.0, "threshold": -20.0, "attack_time": 6, "release_time": 60, "output_gain": 2.0}),
    ("Voice · limiter", "limiter_filter", {"threshold": -3.0, "release_time": 60}),
]
MONITOR_AND_OUTPUT = "OBS_MONITORING_TYPE_MONITOR_AND_OUTPUT"
NO_MONITOR = "OBS_MONITORING_TYPE_NONE"


def _aliases() -> dict[str, str]:
    out = dict(ALIASES)
    try:
        from navig.config import get as cfg_get

        extra = cfg_get("obs.mic.aliases", None)
        if isinstance(extra, dict):
            out.update({str(k).lower(): str(v) for k, v in extra.items()})
    except Exception:  # noqa: BLE001 — standalone
        pass
    return out


def resolve(want: str, devices: list[tuple[str, str]]) -> tuple[str, str] | None:
    """(name, id) for an alias or a name fragment; exact names win."""
    needle = _aliases().get(want.lower(), want).lower()
    exact = [d for d in devices if d[0].lower() == needle]
    if exact:
        return exact[0]
    hits = [d for d in devices if needle in d[0].lower() and d[1] != "default"]
    return hits[0] if hits else None


def _client():
    from navig_obs.show.bridge import _default_client

    c = _default_client()
    try:
        c.connect()
    except Exception as exc:  # noqa: BLE001
        fail(f"OBS is not reachable ({exc})")
    return c


def _devices(c) -> list[tuple[str, str]]:
    items = c.request("GetInputPropertiesListPropertyItems",
                      {"inputName": MIC_INPUT, "propertyName": "device_id"})["propertyItems"]
    return [(i["itemName"], i["itemValue"]) for i in items]


def _snapshot(c) -> dict:
    devs = _devices(c)
    cur = c.request("GetInputSettings", {"inputName": MIC_INPUT})["inputSettings"].get("device_id", "default")
    filters = [f["filterName"] for f in c.request("GetSourceFilterList", {"sourceName": MIC_INPUT})["filters"]
               if f.get("filterEnabled")]
    mon = c.request("GetInputAudioMonitorType", {"inputName": MIC_INPUT})["monitorType"]
    tracks = c.request("GetInputAudioTracks", {"inputName": MIC_INPUT})["inputAudioTracks"]
    return {
        "on_air": next((n for n, v in devs if v == cur), cur),
        "devices": [n for n, v in devs if v != "default"],
        "voice_chain": filters,
        "hear_yourself": mon == MONITOR_AND_OUTPUT,
        "stream_track": bool(tracks.get("1")),
    }


def _render(d: dict) -> None:
    console.print(f"[bold]on air:[/bold] {d['on_air']}"
                  + ("" if d["stream_track"] else "  [red](NOT on the stream track!)[/red]"))
    console.print(f"voice chain: {', '.join(d['voice_chain']) or 'off'} · hear yourself: "
                  f"{'on' if d['hear_yourself'] else 'off'}")
    for n in d["devices"]:
        mark = "●" if n == d["on_air"] else "○"
        console.print(f"  {mark} {n}")


@mic_app.callback()
def mic_status(ctx: typer.Context, as_json: Annotated[bool, typer.Option("--json")] = False) -> None:
    """The microphone on air and the ones available."""
    if ctx.invoked_subcommand:
        return
    c = _client()
    try:
        emit(_snapshot(c), _render, as_json=as_json)
    finally:
        c.close()


def _follow_captions(device_name: str) -> str:
    """Point the captions engine at the new mic; restart it only if running."""
    try:
        from navig_obs.captions import control
        from navig_obs.captions import state as st
    except ImportError:
        return ""
    ctl = st.Control.load()
    ctl.device = device_name
    ctl.save()
    if st.Status.load().alive():
        try:
            control.restart()
            return " · captions follow"
        except Exception:  # noqa: BLE001
            return " · captions: restart them (`navig obs captions restart`)"
    return ""


@mic_app.command("use")
def mic_use(want: Annotated[str, typer.Argument(help="big | headset | part of a device name")]) -> None:
    """Put this microphone on air (live; the stream track stays on)."""
    c = _client()
    try:
        hit = resolve(want, _devices(c))
        if hit is None:
            fail(f"no microphone matches {want!r} — `navig obs mic` lists them")
        name, dev_id = hit
        c.request("SetInputSettings", {"inputName": MIC_INPUT, "inputSettings": {"device_id": dev_id},
                                       "overlay": True})
        # The mic on air must be ON the stream track (it used to be on none).
        c.request("SetInputAudioTracks", {"inputName": MIC_INPUT,
                                          "inputAudioTracks": {"1": True, "2": True}})
    finally:
        c.close()
    ok(f"on air: {name}{_follow_captions(name)}")


@mic_app.command("voice")
def mic_voice(state: Annotated[str, typer.Argument(help="on | off")] = "on") -> None:
    """The voice chain on the mic: noise removal, compressor, limiter."""
    if state not in ("on", "off"):
        fail("on | off", code=2)
    c = _client()
    try:
        have = {f["filterName"] for f in c.request("GetSourceFilterList", {"sourceName": MIC_INPUT})["filters"]}
        for name, kind, settings in VOICE_CHAIN:
            if name not in have:
                c.request("CreateSourceFilter", {"sourceName": MIC_INPUT, "filterName": name,
                                                 "filterKind": kind, "filterSettings": settings})
            c.request("SetSourceFilterEnabled", {"sourceName": MIC_INPUT, "filterName": name,
                                                 "filterEnabled": state == "on"})
    finally:
        c.close()
    ok(f"voice chain {state}")


@mic_app.command("hear")
def mic_hear(state: Annotated[str, typer.Argument(help="on | off")] = "on") -> None:
    """Hear yourself in the monitoring device (the headset). Adds a small delay."""
    if state not in ("on", "off"):
        fail("on | off", code=2)
    c = _client()
    try:
        c.request("SetInputAudioMonitorType", {"inputName": MIC_INPUT,
                                               "monitorType": MONITOR_AND_OUTPUT if state == "on" else NO_MONITOR})
    finally:
        c.close()
    ok(f"hear yourself {state}" + (" (in OBS's monitoring device — the headset after install)" if state == "on" else ""))


def peak_db(levels_mul: list[list[float]]) -> float:
    """The loudest channel's peak, in dBFS, from OBS's InputVolumeMeters."""
    import math

    peaks = [ch[1] for ch in levels_mul if ch and len(ch) > 1 and ch[1] > 0]
    return 20 * math.log10(max(peaks)) if peaks else -120.0


@mic_app.command("level")
def mic_level(seconds: Annotated[float, typer.Option("--seconds", help="How long to listen.")] = 5.0) -> None:
    """Talk now: the mic's loudest moment. Aim for -18 to -6 dBFS while speaking."""
    import time

    from navig_obs.engine.client import ObsClient
    from navig_obs.engine.config import resolve_target

    t = resolve_target()
    c = ObsClient(t.host, t.port, t.password)
    try:
        c.connect(event_subscriptions=1 << 16)  # InputVolumeMeters (high volume)
        peak, end = -120.0, time.monotonic() + seconds
        console.print(f"[dim]listening {seconds:.0f} s — speak normally…[/dim]")
        while True:
            ev = c.stream_events(deadline=end)
            if ev is None:
                break
            for i in ev["eventData"].get("inputs", []):
                if i.get("inputName") == MIC_INPUT:
                    peak = max(peak, peak_db(i.get("inputLevelsMul") or []))
    except Exception as exc:  # noqa: BLE001
        fail(f"OBS is not reachable ({exc})")
    finally:
        c.close()
    if peak < -50:
        verdict = "[red]silent[/red] — is the mic muted, or the interface gain down?"
    elif peak < -24:
        verdict = "[yellow]quiet[/yellow] — raise the interface gain"
    elif peak > -3:
        verdict = "[red]too hot[/red] — lower the gain (the limiter saves you, but it squashes)"
    else:
        verdict = "[green]good[/green]"
    console.print(f"peak {peak:.1f} dBFS — {verdict}")
