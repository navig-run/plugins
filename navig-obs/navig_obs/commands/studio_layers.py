"""The studio's layers: the live map, source layers, and app layouts.

    navig obs stage refresh            re-key the map source (the live stage) — door keys live 24-48 h
    navig obs layer cam off            hide a layer in the program scene
    navig obs layer cast on --all      ... or in every scene
    navig obs layer list               the layers and the sources in each
    navig obs layout windows [match]   windows OBS can capture
    navig obs layout set --left code --right chrome   bind the layout slots

These follow the show's OBS pack, as its show profile names it
(``studio.mapSource``, ``studio.fxInput``, ``cueInput``, ``studio.windowSlots``
and extra names per layer in ``studio.layers``): one shared map source, one
camera, three shared window slots. Layers are NAMES, not OBS groups — the show
bridge finds its sources at the top of each scene, and wrapping them in groups
would hide them from it.
"""

from __future__ import annotations

from typing import Annotated, Any

import typer

from navig_obs.commands._common import console, emit, fail, grid, notice, ok
from navig_obs.show import profile as profile_mod

LAYER_NAMES = profile_mod.LAYER_KEYS  # map, bg, cam, hud, cast, audio


def map_source() -> str:
    return profile_mod.active().text("studio.mapSource")


def window_slots() -> dict[str, str]:
    return dict(profile_mod.active().get("studio.windowSlots") or {})


def layers() -> dict[str, dict[str, Any]]:
    """Layer -> how to recognise its scene items (exact names, a prefix, or a suffix).

    The built-in members come from the profile's named sources; each layer's
    ``studio.layers`` entry adds names and sets its prefix/suffix."""
    prof = profile_mod.active()
    src = map_source()
    slots = window_slots()
    base: dict[str, dict[str, Any]] = {
        "map": {"names": {src} - {""}},
        "bg": {"names": ({src, "Display Capture", *slots.values()}) - {""}},
        "cam": {"names": {"Camera 1", "Camera 2"}},
        "hud": {"names": set(), "suffix": " · Overlay"},
        "cast": {"names": {prof.text("studio.fxInput")} - {""}},
        "audio": {"names": {prof.cue_input} - {""}},
    }
    for name, spec in (prof.get("studio.layers") or {}).items():
        if name not in base:
            continue
        base[name]["names"] |= set(spec.get("names") or ())
        for k in ("prefix", "suffix"):
            if spec.get(k):
                base[name][k] = spec[k]
    return base


stage_app = typer.Typer(name="stage", help="The live map source inside OBS.", no_args_is_help=True)
layer_app = typer.Typer(name="layer", help="Show or hide a layer: map, bg, cam, hud, cast, audio.",
                        no_args_is_help=True)
layout_app = typer.Typer(name="layout", help="App layouts: bind the window slots of scenes 21-23.",
                         no_args_is_help=True)


def _client():
    from navig_obs.show.bridge import _default_client

    c = _default_client()
    try:
        c.connect()
    except Exception as exc:  # noqa: BLE001
        fail(f"OBS is not reachable ({exc}) — `navig obs doctor`")
    return c


# ── stage ────────────────────────────────────────────────────────────────────
def stage_url_for(stage_url: str, portrait: bool) -> str:
    """The stage URL the map source loads: muted, portrait on a phone canvas."""
    sep = "&" if "?" in stage_url else "?"
    url = stage_url if "sound=" in stage_url else f"{stage_url}{sep}sound=0"
    if portrait and "portrait=" not in url:
        url += "&portrait=1"
    return url


def refresh_stage(client: Any, token: str) -> str:
    """Point the map source at a freshly keyed stage. Returns a status word.

    `ok` · `no-source` (this collection has no map) · `no-key` (the API minted
    none). Raises nothing an OBS or API hiccup would make fatal to a caller
    that loops (the air watcher)."""
    from navig_obs.commands import air

    source = map_source()
    inputs = {i.get("inputName") for i in client.request("GetInputList", {}).get("inputs") or []}
    if not source or source not in inputs:
        return "no-source"
    stage = air.http("GET", air._path("stagePath"), token=token)
    url, key = stage.get("stageUrl"), stage.get("key")
    if not url or not key:
        return "no-key"
    coll = client.request("GetSceneCollectionList", {}).get("currentSceneCollectionName") or ""
    client.request("SetInputSettings", {"inputName": source,
                                        "inputSettings": {"url": stage_url_for(url, "MOBILE" in coll)}})
    return "ok"


@stage_app.command("refresh")
def stage_refresh() -> None:
    """Give the live map a fresh door key (the key itself is never printed)."""
    from navig_obs.commands import air

    sec = air._secrets()
    c = _client()
    try:
        state = refresh_stage(c, sec.token)
    finally:
        c.close()
    if state == "no-source":
        fail(f"this collection has no '{map_source() or 'studio.mapSource'}' — reinstall the show's OBS pack")
    if state == "no-key":
        fail("the API minted no stage door key (no_stage_secret) — the map would show its backstage plate")
    ok(f"'{map_source()}' shows the live stage (door key valid ~24 h)")


# ── layers ───────────────────────────────────────────────────────────────────
def in_layer(layer: str, item_name: str) -> bool:
    spec = layers()[layer]
    return (
        item_name in spec["names"]
        or bool(spec.get("prefix") and item_name.startswith(spec["prefix"]))
        or bool(spec.get("suffix") and item_name.endswith(spec["suffix"]))
    )


def _scenes(c: Any, scene: str | None, every: bool) -> list[str]:
    if every:
        return [s["sceneName"] for s in c.request("GetSceneList", {}).get("scenes") or []]
    if scene:
        return [scene]
    return [c.request("GetCurrentProgramScene", {})["currentProgramSceneName"]]


def set_layer(c: Any, layer: str, visible: bool, scenes: list[str]) -> int:
    """Show/hide every item of `layer` in `scenes`. Returns how many changed."""
    changed = 0
    for scene in scenes:
        for it in c.request("GetSceneItemList", {"sceneName": scene}).get("sceneItems") or []:
            if in_layer(layer, str(it.get("sourceName") or "")) and bool(it.get("sceneItemEnabled")) != visible:
                c.request("SetSceneItemEnabled", {"sceneName": scene, "sceneItemId": it["sceneItemId"],
                                                  "sceneItemEnabled": visible})
                changed += 1
    return changed


@layer_app.command("list")
def layer_list(as_json: Annotated[bool, typer.Option("--json")] = False) -> None:
    """The layers and what each one switches."""
    data = {
        k: sorted(v["names"])
        + ([f"{v['prefix']}*"] if v.get("prefix") else [])
        + ([f"*{v['suffix']}"] if v.get("suffix") else [])
        for k, v in layers().items()
    }

    def render(d: dict) -> None:
        grid("layers", [("layer", True), ("sources", False)], [[k, ", ".join(v)] for k, v in d.items()],
             empty="no layers")

    emit(data, render, as_json=as_json)


def _layer_cmd(layer: str):
    def cmd(
        state: Annotated[str, typer.Argument(help="on | off")],
        scene: Annotated[str | None, typer.Option("--scene", help="One scene (default: the program scene).")] = None,
        every: Annotated[bool, typer.Option("--all", help="Every scene.")] = False,
    ) -> None:
        if state not in ("on", "off"):
            fail("on | off", code=2)
        c = _client()
        try:
            scenes = _scenes(c, scene, every)
            n = set_layer(c, layer, state == "on", scenes)
        finally:
            c.close()
        where = "every scene" if every else repr(scenes[0])
        (ok if n else notice)(f"layer {layer} {state} in {where} ({n} item{'s' if n != 1 else ''} changed)")

    cmd.__doc__ = f"Show or hide the {layer} layer."
    return cmd


for _name in LAYER_NAMES:
    layer_app.command(_name)(_layer_cmd(_name))


# ── layouts ──────────────────────────────────────────────────────────────────
def _windows(c: Any) -> list[tuple[str, str]]:
    items = c.request("GetInputPropertiesListPropertyItems",
                      {"inputName": window_slots()["main"], "propertyName": "window"})["propertyItems"]
    return [(i["itemName"], i["itemValue"]) for i in items if i.get("itemValue")]


def pick_window(windows: list[tuple[str, str]], match: str) -> tuple[str, str]:
    """The ONE window whose title contains `match` (case-insensitive)."""
    hits = [w for w in windows if match.lower() in w[0].lower()]
    if not hits:
        fail(f"no window matches {match!r} — `navig obs layout windows` lists them")
    if len(hits) > 1:
        exact = [w for w in hits if w[0].lower() == match.lower()]
        if len(exact) == 1:
            return exact[0]
        fail(f"{len(hits)} windows match {match!r}: " + "; ".join(w[0] for w in hits[:6]) + " — be more specific")
    return hits[0]


@layout_app.command("windows")
def layout_windows(match: Annotated[str, typer.Argument(help="Filter by title.")] = "",
                   as_json: Annotated[bool, typer.Option("--json")] = False) -> None:
    """Windows OBS can capture right now."""
    c = _client()
    try:
        wins = [n for n, _v in _windows(c) if match.lower() in n.lower()]
    finally:
        c.close()

    def render(d: list) -> None:
        grid("windows", [("window", False)], [[n] for n in d], empty="no window matches")

    emit(wins, render, as_json=as_json)


@layout_app.command("set")
def layout_set(
    left: Annotated[str | None, typer.Option("--left", help="Title match for the left slot (21 Duo, 22 Code + Web).")] = None,
    right: Annotated[str | None, typer.Option("--right", help="Title match for the right slot.")] = None,
    main: Annotated[str | None, typer.Option("--main", help="Title match for the single slot (23 Focus).")] = None,
) -> None:
    """Bind the layout slots to real windows (shared by every layout scene)."""
    wanted = {k: v for k, v in (("left", left), ("right", right), ("main", main)) if v}
    if not wanted:
        fail("name at least one slot: --left, --right or --main", code=2)
    c = _client()
    try:
        wins = _windows(c)
        for slot, match in wanted.items():
            title, value = pick_window(wins, match)
            c.request("SetInputSettings", {"inputName": window_slots()[slot], "inputSettings": {"window": value}})
            ok(f"{slot:5} → {title}")
    finally:
        c.close()
    console.print("[dim]A window never shows keys, tokens or client data on air — check before you cut to it.[/dim]")
