"""`navig obs show` — the show-events bridge by hand (setup, test, inspect).

The same moves the gateway service makes (``navig_obs.show``): a cue through
the one cue input, a toast through the overlay. Nothing here goes live — a
toast or a cue only reaches viewers if the operator is already streaming.

What the show IS comes from its show profile (``navig obs show profile``);
the verbs older releases named after one production still answer, hidden
(``show/_legacy.py``).
"""

from __future__ import annotations

import asyncio
import os
import re
from dataclasses import replace
from typing import Annotated, Any

import typer

from navig_obs.commands._common import (
    ObsErrorAll,
    console,
    emit,
    fail,
    kv_table,
    ok,
    target,
)
from navig_obs.engine.client import ObsClient
from navig_obs.engine.errors import ObsRequestError
from navig_obs.show import _legacy, actions, events, feed, voices
from navig_obs.show import profile as profile_mod
from navig_obs.show import say as say_mod
from navig_obs.show.cues import CueBook, CueBookError
from navig_obs.show.settings import ShowSettings, load_settings, state_dir

show_app = typer.Typer(
    name="show",
    help="Show events: deploy toasts, store-sale cash ring, the character's cues — from the show profile.",
    no_args_is_help=True,
)


# obs-websocket 207 = "not ready": OBS is loading a collection or a profile.
# Switching collection mid-run used to abort the whole command on that answer.
NOT_READY = 207
NOT_READY_TRIES = 6
NOT_READY_WAIT_S = 1.5


def _obs_once(move: Any) -> Any:
    """Run ``move`` on a fresh session, waiting out a collection/profile load."""
    import time

    t = target()
    for attempt in range(NOT_READY_TRIES):
        try:
            with ObsClient(t.host, t.port, t.password) as client:
                return move(client)
        except ObsRequestError as exc:
            if exc.code != NOT_READY or attempt == NOT_READY_TRIES - 1:
                raise
            time.sleep(NOT_READY_WAIT_S)
    return None


def _with_obs(move: Any) -> Any:
    try:
        return _obs_once(move)
    except ObsErrorAll as exc:
        fail(f"{exc}")
    return None


def _book() -> CueBook:
    try:
        return CueBook.load(load_settings().cues_file)
    except CueBookError as exc:
        fail(str(exc))
    return CueBook()


@show_app.command("status")
def show_status(
    as_json: Annotated[
        bool, typer.Option("--json", help="Machine-readable JSON.")
    ] = False,
) -> None:
    """Settings, the cue book and the last feed position (no OBS needed)."""
    s = load_settings()
    try:
        cues = sorted(CueBook.load(s.cues_file).cues)
        book_error = None
    except CueBookError as exc:
        cues, book_error = [], str(exc)
    st = feed.load_state(state_dir() / "feed-state.json")
    ev_state = events.load_state(_legacy.events_state_read_path(state_dir()))
    prof = profile_mod.active()
    data = _legacy.with_old_status_keys({
        "enabled": s.enabled,
        "profile": prof.source or None,
        "profileName": prof.name or None,
        "feed": s.deploy_feed or None,
        "pollSeconds": s.poll_seconds,
        "cuesFile": str(s.cues_file),
        "cues": cues,
        "cueBookError": book_error,
        "cueInput": s.cue_input,
        "toastEvent": s.toast_event,
        "feedState": st.to_json() if st else None,
        "eventsFeed": s.events_feed or None,
        "feedEvent": s.feed_event,
        "eventsState": ev_state.to_json() if ev_state else None,
    })

    def _render(d: dict) -> None:
        console.print(
            kv_table(
                "obs show",
                [
                    (
                        "enabled",
                        "[green]on[/green]"
                        if d["enabled"]
                        else "[dim]off[/dim] (obs.show.enabled)",
                    ),
                    ("profile", (d["profileName"] or "") + f" [dim]({d['profile']})[/dim]"),
                    ("feed", d["feed"] or "[dim]off[/dim]"),
                    ("cues", ", ".join(d["cues"]) or f"[red]{d['cueBookError']}[/red]"),
                    ("cue input", d["cueInput"]),
                    ("last patch", str((d["feedState"] or {}).get("seq") or "—")),
                    ("event feed", d["eventsFeed"] or "[dim]off[/dim]"),
                    ("last event", str((d["eventsState"] or {}).get("since") or "—")),
                ],
            )
        )

    emit(data, _render, as_json=as_json)


@show_app.command("setup")
def show_setup(
    scene: Annotated[
        list[str],
        typer.Option("--scene", help="Scene to carry the cue input (repeatable)."),
    ] = [],  # noqa: B006
    all_scenes: Annotated[
        bool,
        typer.Option("--all-scenes", help="Every scene of the current collection."),
    ] = False,
    as_json: Annotated[
        bool, typer.Option("--json", help="Machine-readable JSON.")
    ] = False,
) -> None:
    """Create the one cue input and place it in the scenes that go on air."""
    s = load_settings()

    def move(client: ObsClient) -> dict:
        scenes = list(scene)
        if all_scenes:
            scenes = [
                x.get("sceneName")
                for x in (client.request("GetSceneList").get("scenes") or [])
            ]
        if not scenes:
            fail("name a --scene or pass --all-scenes", code=2)
        return actions.ensure_cue_input(client, s.cue_input, [x for x in scenes if x])

    result = _with_obs(move)
    emit(
        result,
        lambda d: ok(
            f"{s.cue_input}: created in {d['created'] or '—'}, placed in {d['placed'] or '—'}"
        ),
        as_json=as_json,
    )


@show_app.command("cue")
def show_cue(
    cue_id: Annotated[
        str, typer.Argument(help="Cue id from the cue book, e.g. sale-ring.")
    ],
) -> None:
    """Play one cue now (no cooldown) through the cue input."""
    cue = _book().get(cue_id)
    if cue is None:
        fail(f"no cue {cue_id!r} in the cue book", code=2)
    s = load_settings()
    _with_obs(lambda c: actions.play_cue(c, s.cue_input, cue))
    ok(f"{cue_id} → {s.cue_input}")


@show_app.command("toast")
def show_toast(
    kind: Annotated[str, typer.Option("--kind", help="patch | compiling")] = "patch",
    seq: Annotated[int, typer.Option("--seq", help="Patch number (kind=patch).")] = 0,
    headline: Annotated[
        str, typer.Option("--headline", help="World-voiced headline (kind=patch).")
    ] = "",
    count: Annotated[int, typer.Option("--count", help="Changes in the patch.")] = 0,
) -> None:
    """Show a toast on the overlay (what a deploy would show)."""
    if kind not in ("patch", "compiling"):
        fail("--kind must be patch or compiling", code=2)
    toast: dict[str, Any] = {"kind": kind, "count": count}
    if kind == "patch":
        toast.update({"seq": seq, "headline": headline})
    s = load_settings()
    _with_obs(lambda c: actions.emit_toast(c, s.toast_event, toast))
    ok(f"toast {kind} → {s.toast_event}")


@show_app.command("poll")
def show_poll(
    fire: Annotated[
        bool, typer.Option("--fire", help="Show the toasts and remember the position.")
    ] = False,
    as_json: Annotated[
        bool, typer.Option("--json", help="Machine-readable JSON.")
    ] = False,
) -> None:
    """Read the deploy feed once: what WOULD show (or, with --fire, show it)."""
    s = load_settings()
    if not s.deploy_feed:
        fail("no deploy feed (obs.show.deploy_feed / profile feeds.deploys) — the deploy watcher is off", code=2)
    path = state_dir() / "feed-state.json"
    try:
        doc = feed.fetch(s.deploy_feed)
    except Exception as exc:  # noqa: BLE001 — network/JSON failure → honest exit
        fail(f"feed unreachable ({exc})")
    toasts, state = feed.diff(feed.load_state(path), doc)
    if fire:
        feed.save_state(path, state)
        for t in toasts:
            _with_obs(lambda c, t=t: actions.emit_toast(c, s.toast_event, t))
    emit(
        {"toasts": toasts, "state": state.to_json(), "fired": fire},
        lambda d: console.print(
            f"{len(d['toasts'])} toast(s) · feed at patch {d['state']['seq']}"
        ),
        as_json=as_json,
    )


# The moments of a character page's line book (any well-formed name is sent,
# so a group a production adds works before this list learns it).
CHARACTER_MOMENTS = (
    "clock", "hydrate", "posture", "stretch", "eyes", "live_start", "live_end",
    "recording", "uptime_30m", "uptime_1h", "uptime_2h", "uptime_long", "fury",
    "rageclick", "idle", "back", "lag", "resume", "late", "scene", "musing",
)
_MOMENT = re.compile(r"^[a-z][a-z0-9_]{0,39}$")


def show_character(
    act: Annotated[
        str,
        typer.Argument(
            help="A beat the character page knows: enter, exit, join, message, warning, "
            "transmission, stare, malfunction, sleep, … (the page's ?panel=1 test "
            "panel has a button for each)."
        ),
    ] = "",
    mode: Annotated[
        str, typer.Option("--mode", help="A temper the show profile lists (character.modes).")
    ] = "",
    say: Annotated[
        str,
        typer.Option(
            "--say",
            help="One of its own lines, by moment: "
            + ", ".join(CHARACTER_MOMENTS)
            + " (the page's line book; a new group there works too).",
        ),
    ] = "",
    index: Annotated[
        int | None,
        typer.Option("--index", help="With --say: that line of the group (0-based)."),
    ] = None,
    character: Annotated[
        str | None,
        typer.Option("--character", help="A cast member of the show profile instead of the host."),
    ] = None,
    sets: Annotated[
        list[str] | None,
        typer.Option(
            "--set",
            help="key=value added to the cue (repeatable), for what the page itself knows: "
            "a costume, a gadget… (value `null` sends null)",
        ),
    ] = None,
) -> None:
    """Cue the show's character by hand: one beat, one of its lines, or its temper.

        navig obs show character join            a beat
        navig obs show character --say hydrate   a line, in the stage language
        navig obs show character --say clock --index 2
        navig obs show character --mode chaos    its temper
        navig obs show character --set gear=monocle                 a field the page knows
        navig obs show character panic --character anchor           a cast member's beat
        navig obs show character --character anchor --set costume=night
    """
    modes = profile_mod.active().modes
    extra: dict[str, Any] = {}
    for item in sets or []:
        key, sep, value = item.partition("=")
        if not sep or not _MOMENT.match(key.strip()):
            fail("--set takes key=value (a key of letters, digits, _)", code=2)
        extra[key.strip()] = None if value.strip() == "null" else value.strip()
    if not act and not mode and not say and not extra:
        fail("name a beat, or pass --say, --mode or --set", code=2)
    if act and say:
        fail("a beat or a line, not both", code=2)
    if mode and modes and mode not in modes:
        fail(f"--mode must be one of {', '.join(modes)}", code=2)
    if mode and not profile_mod.NAME_RE.match(mode):
        fail("--mode takes a name (letters, digits, _ -)", code=2)
    if say and not _MOMENT.match(say):
        fail("--say takes a moment name (letters, digits, _), e.g. hydrate", code=2)
    if index is not None and not say:
        fail("--index goes with --say", code=2)
    if index is not None and index < 0:
        fail("--index starts at 0", code=2)
    data: dict[str, Any] = {}
    if act:
        data["act"] = act
    if say:
        data["say"] = say
        if index is not None:
            data["index"] = index
    if mode:
        data["mode"] = mode
    data.update(extra)
    s = load_settings()
    event = s.character_event
    if character is not None:
        cast = profile_mod.active().cast
        if character not in cast:
            fail(f"--character must be one of: {', '.join(sorted(cast)) or '(the show profile has no cast)'}",
                 code=2)
        event = cast[character]["event"]
    _with_obs(lambda c: actions.emit_event(c, event, data))
    what = act or (f"says {say}" + (f"[{index}]" if index is not None else "")) or         ", ".join(f"{k}={v}" for k, v in extra.items()) or "·"
    ok(f"character {what}{f' ({mode})' if mode else ''} → {event}")


def show_events(
    fire: Annotated[
        bool, typer.Option("--fire", help="Send the events and remember the position.")
    ] = False,
    as_json: Annotated[
        bool, typer.Option("--json", help="Machine-readable JSON.")
    ] = False,
) -> None:
    """Read the event feed once: what the character WOULD react to (--fire sends it)."""
    s = load_settings()
    if not s.events_feed:
        fail("no event feed (obs.show.events_feed / profile feeds.events) — the event watcher is off", code=2)
    # Only a run that fires moves the cursor (and adopts an old cursor file).
    path = (_legacy.events_state_path if fire else _legacy.events_state_read_path)(state_dir())
    prev = events.load_state(path)
    try:
        doc = feed.fetch(events.feed_url(s.events_feed, prev))
    except Exception as exc:  # noqa: BLE001 — network/JSON failure → honest exit
        fail(f"event feed unreachable ({exc})")
    rows, state = events.diff(prev, doc)
    if fire:
        events.save_state(path, state)
        lang = _stage_lang() if (s.events_say and rows) else None
        for ev in rows:
            _with_obs(lambda c, ev=ev: actions.emit_event(c, s.feed_event, ev))
            if s.events_say:
                _say_event(s, ev, lang)

    def _render(d: dict) -> None:
        head = (
            "first look: cursor seeded, nothing sent"
            if d["seeded"]
            else f"{len(d['events'])} event(s): {', '.join(d['events']) or '—'}"
        )
        console.print(f"{head} · cursor {d['state']['since'] or '—'}")

    emit(
        {
            "events": [e.get("kind") for e in rows],
            "state": state.to_json(),
            "fired": fire,
            "seeded": prev is None,
        },
        _render,
        as_json=as_json,
    )


def _stage_lang() -> str | None:
    """The loaded collection's language (``MY SHOW (ru)`` → ru), or None when
    OBS is closed or the collection names none."""
    t = target()
    try:
        with ObsClient(t.host, t.port, t.password) as client:
            return voices.lang_of(actions.current_collection(client))
    except ObsErrorAll:
        return None


def _say_event(s: ShowSettings, ev: dict[str, Any], lang: str | None) -> None:
    """An event-feed beat spoken (obs.show.events_say): same path as `show say`."""
    code, _ = say_mod.voice_for(s, lang)
    text = events.line(ev, code)
    if not text:
        return
    p = say_mod.prepare(
        say_mod.plan_for(
            s, text, lang=code, kicker=voices.kicker(code),
            tone=events.tone(ev),
        )
    )
    for w in p.warnings:
        console.print(f"[yellow]○[/yellow] {w}")
    _with_obs(
        lambda c: say_mod.perform(
            c,
            p,
            toast_event=s.toast_event,
            character_event=s.character_event,
            cue_input=s.cue_input,
        )
    )


show_app.command("character")(show_character)
show_app.command("events")(show_events)
for _old, _new in _legacy.VERBS.items():  # verbs older releases shipped, hidden
    show_app.command(_old, hidden=True)({"character": show_character, "events": show_events}[_new])


def templates() -> dict[str, dict[str, str]]:
    """The show profile's spoken templates (``lines.templates``)."""
    return dict(profile_mod.active().get("lines.templates") or {})



@show_app.command("segment")
def show_segment(
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Fetch and print the piece; no voice, no OBS call.")
    ] = False,
    lang: Annotated[
        str | None, typer.Option("--lang", help="en | fr | ru (with --dry-run; live uses the stage).")
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Machine-readable JSON.")] = False,
) -> None:
    """Read one radio segment NOW (the show profile's `segments`), on air or not.

    The bridge reads them on its own every `segments.everyMinutes` while on air
    (obs.show.segments_say). This is the operator's "one now": a pause to fill,
    or a check that the feeds answer.

    \b
      navig obs show segment --dry-run --lang fr
      navig obs show segment
    """
    from navig_obs.show import segments as seg_mod  # noqa: PLC0415
    from navig_obs.show.bridge import ShowBridge  # noqa: PLC0415

    prof = profile_mod.active()
    feeds = list(prof.get("segments.feeds") or [])
    if not feeds:
        fail("the show profile has no segments.feeds", code=2)
    if dry_run:
        code = voices.norm_lang(lang) or "en"
        rows = []
        for item in feeds:
            try:
                doc = feed.fetch(seg_mod.feed_url(item["url"], code))
                text = seg_mod.piece(item, doc, code)
            except Exception as exc:  # noqa: BLE001 — a dry run reports, never raises
                text = f"(unreachable: {exc})"
            rows.append({"url": seg_mod.feed_url(item["url"], code),
                         "text": seg_mod.trim(text) if text else None})
        speaker = prof.text("segments.speaker") or "host"
        emit({"speaker": speaker, "lang": code, "feeds": rows},
             lambda d: console.print(kv_table(
                 f"obs show segment — dry run ({d['speaker']}, {d['lang']})",
                 [(r["url"], r["text"] or "[dim]nothing to read[/dim]") for r in d["feeds"]],
             )),
             as_json=as_json)
        return
    said = asyncio.run(ShowBridge(load_settings()).segment_once(force=True))
    if said:
        ok(f"segment read: {said}")
    else:
        fail("no segment to read (every feed empty, repeated or unreachable)", code=1)


@show_app.command("say")
def show_say(
    text: Annotated[
        str | None,
        typer.Argument(help="What the character says (and the card shows). "
                       "Omit it with --template."),
    ] = None,
    title: Annotated[
        str | None, typer.Option("--title", help="Card title (default: TEXT).")
    ] = None,
    kicker: Annotated[
        str, typer.Option("--kicker", help="Small line above the title.")
    ] = "",
    tone: Annotated[
        str, typer.Option("--tone", help="deploy | game | live | info, or a tone the show profile adds")
    ] = "info",
    lang: Annotated[
        str | None,
        typer.Option(
            "--lang",
            help="en | fr | ru. Default: the loaded collection's language "
            "(MY SHOW (ru) → ru), else obs.show.say_lang.",
        ),
    ] = None,
    template: Annotated[
        str | None,
        typer.Option("--template", help="A line from the show profile (lines.templates), in the stage's language."),
    ] = None,
    image: Annotated[
        str | None,
        typer.Option("--image", help="https URL of a picture for the card (e.g. a game's art)."),
    ] = None,
    provider: Annotated[
        str | None,
        typer.Option(
            "--provider",
            help="TTS provider for this line (default: the language's voice, "
            "obs.show.say_voices).",
        ),
    ] = None,
    voice: Annotated[
        str | None, typer.Option("--voice", help="Voice id/name for the provider.")
    ] = None,
    fresh: Annotated[
        bool, typer.Option("--fresh", help="Ignore a cached clip and synthesize again.")
    ] = False,
    no_voice: Annotated[
        bool, typer.Option("--no-voice", help="Card + character only, no synthesis.")
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Print the plan; no synthesis, no OBS call."),
    ] = False,
    as_json: Annotated[
        bool, typer.Option("--json", help="Machine-readable JSON.")
    ] = False,
    character: Annotated[
        str | None,
        typer.Option(
            "--character",
            help="A cast member of the show profile (`cast`) speaks it instead of the "
            "host: its own page event and voices; a card only if it asks for one.",
        ),
    ] = None,
) -> None:
    """Speak a line on stream: alert card + the character talks + the clip plays.

    The voice follows the stage: the loaded collection's language picks the
    voice and how names are said (navig-audio's lexicon). The clip is cached
    and never re-synthesized (--fresh forces it). A failed synthesis still
    shows the card (warning, exit 0). --character NAME hands the line to a cast
    member of the show profile.

    \b
      navig obs show say "Good evening." --character anchor
      navig obs show say "We deployed." --tone deploy
      navig obs show say --template deploy
      navig obs show say "Bad Cheese is free" --tone game --image https://…/art.jpg
    """
    tones = say_mod.tones()
    if tone not in tones:
        fail(f"--tone must be one of: {', '.join(tones)}", code=2)
    if lang is not None and not voices.norm_lang(lang):
        fail(f"--lang must be one of: {', '.join(voices.LANGS)}", code=2)
    known = templates()
    if template is not None and template not in known:
        fail(f"--template must be one of: {', '.join(known) or '(the show profile has none)'}", code=2)
    if image and not say_mod.clean_image(image):
        fail("--image must be an https:// URL", code=2)
    if not template and not (text or "").strip():
        hint = next(iter(known), "NAME")
        fail('say what? give the line in quotes — navig obs show say "We deployed." '
             f"— or use --template {hint}", code=2)
    member = None
    if character is not None:
        cast = profile_mod.active().cast
        member = cast.get(character)
        if member is None:
            fail(f"--character must be one of: {', '.join(sorted(cast)) or '(the show profile has no cast)'}",
                 code=2)
    s = load_settings()
    # A dry run never touches OBS: it uses --lang or obs.show.say_lang.
    stage = voices.norm_lang(lang) or (None if dry_run else _stage_lang())
    code, _ = say_mod.voice_for(s, stage, member=member)
    if template is not None:
        variants = known[template]
        text = text or variants.get(code) or variants.get("en") or ""
        own = (profile_mod.active().get("lines.templateTones") or {}).get(template)
        tone = own if (own and tone == "info") else tone
    plan = say_mod.plan_for(
        s,
        (text or "").strip(),
        lang=code,
        provider=provider,
        voice=voice,
        title=title,
        kicker=kicker,
        tone=tone,
        image=image,
        voiced=not no_voice,
        fresh=fresh,
        member=member,
    )
    speaker_event = member["event"] if member else s.character_event
    card = bool(member.get("card", False)) if member else True
    if not dry_run:
        plan = say_mod.prepare(plan)
        for w in plan.warnings:
            console.print(f"[yellow]○[/yellow] {w}")
        if plan.voiced and plan.clip is None:
            console.print("[yellow]○[/yellow] no voice could speak it — showing the card silently")
        _with_obs(
            lambda c: say_mod.perform(
                c,
                plan,
                toast_event=s.toast_event,
                character_event=speaker_event,
                cue_input=s.cue_input,
                card=card,
            )
        )
    data = {
        **plan.to_json(),
        "dryRun": dry_run,
        "cueInput": s.cue_input,
        "stageLang": stage,
        # Not "character": that key is the beat plan.to_json() already carries.
        "castMember": character,
        "event": speaker_event,
        "card": card,
    }

    def _render(d: dict) -> None:
        clip = d["clip"] or "[dim]none[/dim]"
        if d["clip"]:
            clip += (
                " (cached)"
                if d["cached"]
                else (" (new)" if not dry_run else " (to synthesize)")
            )
        console.print(
            kv_table(
                "obs show say" + (" — dry run" if dry_run else ""),
                [
                    ("speaker", f"{d['castMember'] or 'host'} → {d['event']}"),
                    ("card", f"{d['toast']['tone']} · {d['toast']['title']}"
                     if d["card"] else "[dim]none (the speaker captions itself)[/dim]"),
                    ("language", f"{d['lang']}"
                     + ("" if d["stageLang"] else " [dim](no stage language — default)[/dim]")),
                    (
                        "voice",
                        f"{d['provider']}/{d['voice'] or 'default'}"
                        + (f" · fx {d['fx']}" if d["fx"] else "")
                        if d["voiced"]
                        else "[dim]off[/dim]",
                    ),
                    ("image", d["image"] or "[dim]none[/dim]"),
                    ("clip", clip),
                    ("ms", str(d["ms"])),
                ],
            )
        )
        if not dry_run:
            ok(
                "said → "
                + (f"{s.toast_event} + " if d["card"] else "")
                + d["event"]
                + (f" + {s.cue_input}" if d["clip"] else "")
            )

    emit(data, _render, as_json=as_json)


# ── voices: hear the candidates, keep one ────────────────────────────────────
ELEVEN_MALE = "N2lVS1w4EtoT3dr4eOWO"  # "Callum — Husky Trickster", premade


def sample_line(lang: str) -> str:
    """The line a voice sample says (profile ``lines.voiceSample``)."""
    return profile_mod.active().lang_text("lines.voiceSample", lang) or "Testing the voice, one, two."


def _sample_directions() -> dict[str, dict[str, voices.Voice]]:
    """The four character-voice directions, per language (the owner picks by ear)."""
    warm = {k: voices.defaults()[k] for k in voices.LANGS}
    out: dict[str, dict[str, voices.Voice]] = {
        "A-warm": warm,
        "B-cartoon": {k: replace(v, fx="pitch=+3,tempo=1.08") for k, v in warm.items()},
        "C-street": {
            k: replace(
                v,
                fx="pitch=-2,tempo=0.96",
                style=(v.style + " Low, raspy, a night-street voice.") if v.style else None,
            )
            for k, v in warm.items()
        },
        # A premade multilingual MALE voice every ElevenLabs account has (the
        # provider's own default is "Janet", a woman's English voice). For a
        # native French or Russian voice from your library, use --try.
        "D-eleven": {k: voices.Voice("elevenlabs", ELEVEN_MALE) for k in voices.LANGS},
    }
    return out


@show_app.command("voices")
def show_voices(
    sample: Annotated[
        bool,
        typer.Option("--sample", help="Render one line per direction × language."),
    ] = False,
    play: Annotated[
        bool,
        typer.Option("--play", help="Play the samples on stream, one by one, with a card."),
    ] = False,
    lang: Annotated[
        list[str], typer.Option("--lang", help="Only these languages (repeatable).")
    ] = [],  # noqa: B006
    direction: Annotated[
        list[str], typer.Option("--direction", help="Only these directions (repeatable).")
    ] = [],  # noqa: B006
    use: Annotated[
        str | None,
        typer.Option("--use", help="Keep a direction as the stage voice (writes obs.show.say_voices)."),
    ] = None,
    try_voice: Annotated[
        list[str],
        typer.Option("--try", help="Hear any voice: PROVIDER[:VOICE] (repeatable), e.g. elevenlabs:<id>."),
    ] = [],  # noqa: B006
    set_voice: Annotated[
        list[str],
        typer.Option(
            "--set",
            help="Keep one language's voice: LANG=PROVIDER[:VOICE] (repeatable); "
            "its free Edge voice stays the fallback.",
        ),
    ] = [],  # noqa: B006
    as_json: Annotated[
        bool, typer.Option("--json", help="Machine-readable JSON.")
    ] = False,
) -> None:
    """The character's voice per language: show it, sample candidates, keep one.

    \b
      navig obs show voices                      the voice each language uses now
      navig obs show voices --sample --play      hear every candidate on stream
      navig obs show voices --use B-cartoon      keep a direction for all languages
    """
    import time

    s = load_settings()
    table = voices.table(s.say_voices)
    dirs = _sample_directions()
    langs = [voices.norm_lang(x) for x in lang] or list(voices.LANGS)
    if any(x is None for x in langs):
        fail(f"--lang must be one of: {', '.join(voices.LANGS)}", code=2)
    def _parse_pv(raw: str) -> voices.Voice:
        provider, _, voice = raw.partition(":")
        if not provider.strip():
            fail(f"'{raw}': expected PROVIDER[:VOICE]", code=2)
        return voices.Voice(provider.strip(), voice.strip() or None)

    if set_voice:
        chosen: dict[str, dict[str, Any]] = {}
        for item in set_voice:
            code, _, pv = item.partition("=")
            code = voices.norm_lang(code) or ""
            if not code or not pv:
                fail(f"--set '{item}': expected LANG=PROVIDER[:VOICE] with LANG en|fr|ru", code=2)
            chosen[code] = _parse_pv(pv).to_json()
        use = "--set"
    elif use:
        if use not in dirs:
            fail(f"--use must be one of: {', '.join(dirs)}", code=2)
        chosen = {k: v.to_json() for k, v in dirs[use].items() if k in langs}
    if use:
        merged = {k: v.to_json() for k, v in table.items()}
        merged.update(chosen)
        import json as _json
        import shutil
        import subprocess

        exe = shutil.which("navig")
        if not exe:
            fail("navig is not on PATH — set obs.show.say_voices by hand")
        res = subprocess.run(  # noqa: S603 — fixed argv, no shell
            [exe, "config", "set", "obs.show.say_voices",
             _json.dumps(merged, ensure_ascii=False)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60,
        )
        if res.returncode != 0:
            fail(f"navig config set failed: {(res.stderr or res.stdout).strip()[-200:]}")
        ok(f"kept {use} for {', '.join(sorted(chosen))} → obs.show.say_voices")
        return
    rows: list[dict[str, Any]] = []
    if not sample:
        for code in langs:
            v = table[code]
            rows.append({"lang": code, **v.to_json()})
    else:
        if try_voice:
            dirs = {raw: {k: _parse_pv(raw) for k in voices.LANGS} for raw in try_voice}
            direction = list(dirs)
        names = direction or list(dirs)
        for name in names:
            if name not in dirs:
                fail(f"--direction must be one of: {', '.join(dirs)}", code=2)
            for code in langs:
                v = dirs[name][code]
                p = say_mod.plan(
                    sample_line(code), title=f"VOICE {name}", kicker=code.upper(),
                    provider=v.provider, voice=v.voice, lang=code, style=v.style, fx=v.fx,
                )
                p = say_mod.prepare(p)
                rows.append({
                    "direction": name, "lang": code, **v.to_json(),
                    "clip": str(p.clip) if p.clip else None, "ms": p.ms,
                    "warnings": p.warnings,
                })
                if play and p.clip is not None:
                    # One refused clip (OBS busy loading) never ends the run.
                    try:
                        _obs_once(
                            lambda c, p=p: say_mod.perform(
                                c, p, toast_event=s.toast_event,
                                character_event=s.character_event, cue_input=s.cue_input,
                            )
                        )
                        time.sleep(p.ms / 1000 + 1.2)
                    except ObsErrorAll as exc:
                        rows[-1]["warnings"] = [*rows[-1]["warnings"], f"not played: {exc}"]

    def _render(d: dict) -> None:
        for r in d["rows"]:
            head = f"{r.get('direction', 'now'):>9} · {r['lang']}"
            v = f"{r['provider']}/{r['voice'] or 'default'}" + (f" · fx {r['fx']}" if r["fx"] else "")
            tail = ""
            if "clip" in r:
                tail = f" → {r['clip'] or '[red]' + '; '.join(r['warnings']) + '[/red]'}"
                if r["clip"] and r["warnings"]:
                    tail += f" [yellow]({'; '.join(r['warnings'])})[/yellow]"
            console.print(f"{head}  {v}{tail}")

    emit({"rows": rows}, _render, as_json=as_json)


# ── action: a named API call the show profile declares ─────────────────────
def _credential(a: profile_mod.Action) -> str | None:
    """The action's bearer: its env var, else its vault entry (never printed)."""
    if a.auth_env:
        env = os.environ.get(a.auth_env)
        if env:
            return env.strip()
    if not a.auth_vault:
        return None
    try:
        from navig_vault.core import get_vault  # lazy: standalone has no navig

        key = get_vault().get_api_key(a.auth_vault)
        return str(key).strip() or None if key else None
    except Exception:  # noqa: BLE001
        return None


def _fill(value: Any, arg: str) -> Any:
    if isinstance(value, str):
        return value.replace("{arg}", arg)
    if isinstance(value, dict):
        return {k: _fill(v, arg) for k, v in value.items()}
    if isinstance(value, list):
        return [_fill(v, arg) for v in value]
    return value


def run_action(name: str, arg: str = "", *, base: str = "", as_json: bool = False) -> None:
    """Call one of the show profile's ``actions`` — only those; an operator's act."""
    import json as _json
    import urllib.error
    import urllib.request

    acts = profile_mod.active().actions
    a = acts.get(name)
    if a is None:
        fail(f"the show profile declares no action {name!r} — "
             f"one of: {', '.join(acts) or '(none)'}", code=2)
        return
    if a.arg and not arg:
        fail(f"{name} needs its {a.arg}", code=2)
    token = _credential(a)
    if (a.auth_env or a.auth_vault) and not token:
        where = " or ".join(x for x in (
            f"`navig vault set {a.auth_vault} --key api_key`" if a.auth_vault else "",
            f"${a.auth_env}" if a.auth_env else "",
        ) if x)
        fail(f"no credential for {name}: store one with {where}", code=2)
    url = (base.strip().rstrip("/") or a.base) + a.path
    headers = {"Content-Type": "application/json", "User-Agent": "navig-obs/action"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = _fill(a.body, arg) if a.body is not None else None
    req = urllib.request.Request(  # noqa: S310 — https/loopback base validated by the profile
        url,
        data=_json.dumps(body).encode("utf-8") if body is not None else None,
        method=a.method,
        headers=headers,
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as res:  # noqa: S310
            reply = _json.loads(res.read().decode("utf-8") or "{}")
            status = res.status
    except urllib.error.HTTPError as exc:
        status = exc.code
        try:
            reply = _json.loads(exc.read().decode("utf-8") or "{}")
        except ValueError:
            reply = {}
    except (urllib.error.URLError, OSError) as exc:
        fail(f"{name}: the API is unreachable ({exc})")
        return
    data = {"action": name, "status": status, "arg": arg, **(reply if isinstance(reply, dict) else {})}

    def _render(d: dict) -> None:
        if 200 <= d["status"] < 300:
            ok(f"{name} done" + (f" ({arg})" if arg else ""))
        elif a.refusal_field and d.get(a.refusal_field):
            reason = str(d.get(a.refusal_field) or "")
            console.print(f"[yellow]○[/yellow] refused: {a.refusal_messages.get(reason, reason)}")
        elif d["status"] in (401, 403, 404):
            console.print(f"[red]✗[/red] {name} answered {d['status']} — not found, or this credential may not call it")
        else:
            console.print(f"[red]✗[/red] {name} answered {d['status']}")

    emit(data, _render, as_json=as_json)
    if not 200 <= status < 300:
        raise typer.Exit(1)


@show_app.command("action")
def show_action(
    name: Annotated[str, typer.Argument(help="An action the show profile declares (`show profile` lists them).")],
    arg: Annotated[str, typer.Argument(help="Its argument, when it takes one.")] = "",
    api: Annotated[str, typer.Option("--api", help="Another API base for this call (default: the action's).")] = "",
    as_json: Annotated[bool, typer.Option("--json", help="Machine-readable JSON.")] = False,
) -> None:
    """Call a named API action of the show profile — an operator's act, never automatic."""
    run_action(name, arg, base=api, as_json=as_json)


def _action_alias(action: str):
    def alias(
        arg: Annotated[str, typer.Argument(help="The action's argument.")] = "",
        api: Annotated[str, typer.Option("--api", help="Another API base for this call.")] = "",
        as_json: Annotated[bool, typer.Option("--json", help="Machine-readable JSON.")] = False,
    ) -> None:
        run_action(action, arg, base=api, as_json=as_json)

    alias.__doc__ = f"`show action {action}` (an older release's verb)."
    return alias


for _verb in _legacy.ACTION_VERBS:  # verbs older releases shipped, hidden
    show_app.command(_verb, hidden=True)(_action_alias(_verb))


# ── doors: a QR card on screen, a code in the character's bubble ─────────────
@show_app.command("qr")
def show_qr(
    target: Annotated[str, typer.Argument(help="A door (the show profile's, or yours in doors.json), a URL, or 'off'.")] = "",
    label: Annotated[str | None, typer.Option("--label", help="Override the small red line above the link.")] = None,
    seconds: Annotated[int, typer.Option("--seconds", help="Hide after N seconds (0 = stays until 'off').")] = 0,
) -> None:
    """Show a scannable QR card in every scene (or hide it with `off`)."""
    from navig_obs.show import doors

    if not target:
        target = next(iter(doors.all_doors()), "")
        if not target:
            fail("no doors: the show profile declares none — name a URL, or add doors.json", code=2)
    if target == "off":
        _with_obs(lambda c: actions.emit_event(c, doors.qr_event(), {"rows": []}))
        ok("qr hidden")
        return
    try:
        door = doors.resolve(target)
    except KeyError:
        fail(f"no door {target!r} — one of: {', '.join(doors.all_doors())}, or a URL", code=2)
        return
    if label:
        door = {**door, "label": label}
    payload = doors.qr_payload(door, ms=max(0, seconds) * 1000)
    _with_obs(lambda c: actions.emit_event(c, doors.qr_event(), payload))
    ok(f"qr on: {door['url']}" + (f" for {seconds} s" if seconds else ""))


@show_app.command("bubble")
def show_bubble(
    text: Annotated[str, typer.Argument(help="What the character says (up to 220 characters).")],
    code: Annotated[str | None, typer.Option("--code", help="A code under it: a door name or literal text.")] = None,
    seconds: Annotated[float, typer.Option("--seconds", help="How long the bubble stays.")] = 7.0,
) -> None:
    """The character delivers your message, optionally with a code (a door's, e.g. EXAMPLE.COM/JOIN)."""
    from navig_obs.show import doors

    shown = ""
    if code:
        try:
            shown = doors.resolve(code)["code"] or code
        except KeyError:
            shown = code
    s = load_settings()
    data = {"bubble": text[:220], "code": shown.upper()[:48], "ms": int(seconds * 1000)}
    _with_obs(lambda c: actions.emit_event(c, s.character_event, data))
    ok("bubble sent" + (f" with {shown.upper()}" if shown else ""))


# ── fx: a screen-blend overlay clip over the whole scene ─────────────────────
fx_dir = actions.fx_dir  # the command reads it through this module (tests swap it)


@show_app.command("fx")
def show_fx(
    clip: Annotated[str, typer.Argument(help="A clip name (rgb-flare, film-burn, static-burst, tracking-line…) or 'list'.")] = "list",
) -> None:
    """Flash an overlay clip over the scene (black drops out: OBS Screen blend)."""
    d = fx_dir()
    clips = actions.fx_clips(d)
    if clip == "list":
        console.print(", ".join(clips) or f"no clips in {d} — run the show's OBS pack installer")
        return
    if clip not in clips:
        fail(f"no clip {clip!r} — one of: {', '.join(clips) or '(none installed)'}", code=2)
    _with_obs(lambda c: actions.play_fx(c, clip, root=d))
    ok(f"fx {clip}")


# ── outro: end the show on the sign-off scene ───────────────────────────────
@show_app.command("outro")
def show_outro() -> None:
    """End the show: cut to the outro scene; the air watcher plays the outro and stops OBS."""
    from navig_obs.show import outro

    s = outro.load_outro(load_settings().outro)
    if not s.scene:
        fail("no outro scene: set the show profile's scenes.outro (or obs.show.outro.scene)", code=2)
    _with_obs(lambda c: c.request("SetCurrentProgramScene", {"sceneName": s.scene}))
    ok(f"cut to '{s.scene}' — the air watcher hands the air back and stops OBS in "
       f"{s.hold_s + s.handback_s:g} s (cut away within {s.hold_s:g} s to cancel)")


# ── opening: the go-live sequence the air watcher plays on the injection ─────
@show_app.command("opening")
def show_opening(
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Print the steps for the current stage; touch nothing.")] = False,
) -> None:
    """Rehearse the go-live opening: signal lost → opening title → back to the scene."""
    from navig_obs.show import opening

    from navig_obs.show.outro import load_outro

    settings = load_settings()
    s = opening.clear_of_outro(opening.load_opening(settings.opening), load_outro(settings.outro))
    if dry_run:
        try:
            current, scenes = _obs_once(opening.read_stage)
        except ObsErrorAll as exc:
            console.print(f"[yellow]○[/yellow] OBS not reachable ({exc}) — planning for an unknown stage")
            current, scenes = None, None
        steps = opening.plan_opening(current, scenes, s)
        console.print(f"[bold]opening — dry run[/bold] (on air now: {current or 'unknown'})")
        if not steps:
            console.print("  nothing — " + ("off in obs.show.opening" if not s.enabled else f"'{current}' is never left"))
        for i, step in enumerate(steps, 1):
            console.print(f"  {i}. {step.describe()}")
        return

    def run(c: Any) -> list[Any]:
        return opening.run_opening(c, s, log=lambda m: console.print(f"[yellow]○[/yellow] {m}"),
                                   play_fx=lambda cl, clip: actions.play_fx(cl, clip, root=fx_dir()))

    done = _with_obs(run) or []
    for i, step in enumerate(done, 1):
        console.print(f"  {i}. {step.describe()}")
    ok(f"opening played ({len(done)} steps)" if done else "opening: nothing to play")


# ── run: the bridge as its own process, on the OBS machine ──────────────────
SHOW_RUN_TASK = "NAVIG OBS show bridge"


@show_app.command("run")
def show_run(
    install: Annotated[bool, typer.Option("--install", help="Start the bridge at every sign-in, and now (Windows).")] = False,
    uninstall: Annotated[bool, typer.Option("--uninstall", help="Stop starting it at sign-in.")] = False,
    supervise: Annotated[bool, typer.Option("--supervise", help="Keep the bridge running: start it again whenever it exits.")] = False,
) -> None:
    """Run the show bridge here: deploy toasts, event-feed character beats, tally — no gateway needed.

    The gateway cannot reach OBS on another machine's loopback, so the bridge
    runs beside OBS instead. One per machine (a lock refuses a second). OBS
    closed is fine: each beat is a quiet no-op and the feeds keep their place.
    Gateway-only, not carried here: the store-sale ring and the character
    page's moment beacon.
    """
    from navig_obs.show import runner

    if install or uninstall:
        from navig_obs.commands.air import _autostart

        _autostart(install=install, task=SHOW_RUN_TASK, verb="show run --supervise",
                   label="the show bridge", log_path=runner.log_path())
        return
    s = load_settings()
    if not s.enabled:
        fail("obs.show.enabled is off — nothing to run (navig config set obs.show.enabled true)", code=2)
    if supervise:
        import sys

        runner.attach_log_file()
        runner.install_crash_logging()
        raise typer.Exit(runner.supervise([sys.executable, "-m", "navig", "obs", "show", "run"]))
    lock = runner.RunLock(runner.lock_path())
    try:
        lock.acquire()
    except runner.AlreadyRunning as exc:
        fail(f"{exc} — one bridge per machine", code=3)
    import asyncio

    runner.attach_log_file()
    runner.install_crash_logging()
    ok(f"show bridge running (feed={s.deploy_feed or 'off'}, events={s.events_feed or 'off'}) — "
       f"log: {runner.log_path()} (Ctrl+C to quit)")
    try:
        asyncio.run(runner.run_bridge(s))
    except KeyboardInterrupt:
        pass
    finally:
        lock.release()


# ── profile: which show this is ─────────────────────────────────────────────
profile_app = typer.Typer(
    name="profile",
    help="The show profile: which show this OBS plays (feeds, character, lines, scenes, air).",
    invoke_without_command=True,
)
show_app.add_typer(profile_app)


def _profile_render(d: dict) -> None:
    rows = [
        ("source", d["source"] or "—"),
        ("name", d["name"] or "—"),
        ("cue input", d["cueInput"]),
        ("events", ", ".join(f"{k}={v}" for k, v in d["events"].items())),
        ("deploy feed", d["feeds"]["deploys"] or "[dim]off[/dim]"),
        ("event feed", d["feeds"]["events"] or "[dim]off[/dim]"),
        ("languages", ", ".join(d["languages"]) or "—"),
        ("event lines", ", ".join(d["eventLines"]) or "—"),
        ("scenes", ", ".join(f"{k}={v}" for k, v in d["scenes"].items()) or "—"),
        ("air lease", "yes" if d["air"] else "[dim]none[/dim]"),
        ("control", "yes" if d.get("control") else "[dim]none[/dim]"),
        ("doors", ", ".join(d["doors"]) or "—"),
        ("pages", ", ".join(d["pages"]) or "—"),
        ("actions", ", ".join(d["actions"]) or "—"),
    ]
    console.print(kv_table("show profile" + (" (built-in compatibility)" if d["legacy"] else ""), rows))
    for w in d["warnings"]:
        console.print(f"[yellow]○[/yellow] {w}")


@profile_app.callback()
def profile_status(
    ctx: typer.Context,
    as_json: Annotated[bool, typer.Option("--json", help="Machine-readable JSON.")] = False,
) -> None:
    """The active show profile (no profile configured = the built-in compatibility one)."""
    if ctx.invoked_subcommand is not None:
        return
    emit(profile_mod.active().summary(), _profile_render, as_json=as_json)


@profile_app.command("check")
def profile_check(
    file: Annotated[str, typer.Argument(help="A show profile JSON file.")],
    as_json: Annotated[bool, typer.Option("--json", help="Machine-readable JSON.")] = False,
) -> None:
    """Validate a show profile; exit 1 when it breaks the contract."""
    from pathlib import Path

    try:
        prof = profile_mod.load(Path(file).expanduser())
    except profile_mod.ProfileError as exc:
        if as_json:
            emit({"ok": False, "error": str(exc)}, lambda _d: None, as_json=True)
            raise typer.Exit(1) from None
        fail(str(exc))
        return
    emit({"ok": True, **prof.summary()}, lambda d: (_profile_render(d), ok(f"{file}: a valid show profile")),
         as_json=as_json)


def _config_set(key: str, value: str) -> None:
    """``navig config set KEY VALUE`` (the operator's config, not this process's)."""
    import shutil
    import subprocess

    exe = shutil.which("navig")
    if not exe:
        fail(f"navig is not on PATH — set {key} by hand to {value}")
    res = subprocess.run(  # noqa: S603 — fixed argv, no shell
        [exe, "config", "set", key, value],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
    )
    if res.returncode != 0:
        fail(f"navig config set failed: {(res.stderr or res.stdout).strip()[-200:]}")


@profile_app.command("use")
def profile_use(
    file: Annotated[str, typer.Argument(help="The show profile to put on air (validated, then copied).")],
) -> None:
    """Store a show profile and make it the active one (obs.show.profile).

    The file is copied under ~/.navig/obs-show/profiles/, so editing or
    switching branches in the production's repository never changes what is on
    air until `profile use` runs again. Running bridges and watchers read it at
    their next start."""
    from pathlib import Path

    try:
        dest, prof = profile_mod.install(Path(file).expanduser())
    except profile_mod.ProfileError as exc:
        fail(str(exc))
        return
    _config_set(profile_mod.CONFIG_KEY, str(dest))
    profile_mod.reset_cache()
    for w in prof.warnings:
        console.print(f"[yellow]○[/yellow] {w}")
    ok(f"{prof.name or dest.stem} → {dest} (obs.show.profile); restart `air watch` / `show run` to pick it up")


# ── control: the control room's intents, applied by this machine's OBS ─────
control_app = typer.Typer(
    name="control",
    help="The control channel: the show API's intents (preview, take, cut, cue) applied here.",
    no_args_is_help=True,
)
show_app.add_typer(control_app)


def _control_status_path() -> Any:
    return state_dir() / "control-state.json"


def _check_api(url: str) -> str:
    u = url.strip().rstrip("/")
    if u and not (u.startswith("https://") or u.startswith("http://127.0.0.1")
                  or u.startswith("http://localhost")):
        fail("--api must be https:// (or a loopback http:// URL)", code=2)
    return u


@control_app.command("status")
def control_status(
    as_json: Annotated[bool, typer.Option("--json", help="Machine-readable JSON.")] = False,
) -> None:
    """Is the control channel on, where does it poll, and what did the running bridge last do?

    Reads the bridge's status file (written by `show run` on every change); it
    never calls the API."""
    import json as _json

    from navig_obs.show import control

    s = load_settings()
    cfg = control.load_config()
    last: dict[str, Any] = {}
    path = _control_status_path()
    try:
        doc = _json.loads(path.read_text(encoding="utf-8"))
        last = doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        last = {}
    data = {
        "enabled": s.control,
        "configured": cfg.configured,
        "api": cfg.api or None,
        "pendingPath": cfg.pending_path or None,
        "ackPath": cfg.ack_path or None,
        "pollSeconds": cfg.poll_seconds,
        "safeScene": cfg.safe_scene or None,
        "statusFile": str(path),
        "bridge": last or None,
    }

    def _render(d: dict) -> None:
        b = d["bridge"] or {}
        ack = b.get("lastAck") or {}
        rows = [
            ("enabled", "on" if d["enabled"] else "[dim]off[/dim] (navig config set obs.show.control true)"),
            ("configured", "yes" if d["configured"] else "[dim]no — profile control.* + air.api[/dim]"),
            ("polls", f"{d['api'] or '—'}{d['pendingPath'] or ''} every {d['pollSeconds']:g}s"),
            ("safe scene", d["safeScene"] or "[dim]none — emergency_cut will fail[/dim]"),
            ("state", str(b.get("state") or "—") + (f" ({b['detail']})" if b.get("detail") else "")),
            ("reachable", "—" if b.get("reachable") is None else ("yes" if b["reachable"] else "no")),
            ("last revision", str(b.get("since", "—"))),
            ("latched", "yes" if b.get("latched") else "no"),
            ("last ack", f"{ack.get('intentId')} {ack.get('result')} → {ack.get('status')}"
             + (f" ({ack['error']})" if ack.get("error") else "") if ack else "—"),
        ]
        console.print(kv_table("show control", rows))

    emit(data, _render, as_json=as_json)


@control_app.command("once")
def control_once(
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Fetch and plan only: no OBS move, no ack.")] = False,
    api: Annotated[str, typer.Option("--api", help="Another API base (https, or loopback for a fake).")] = "",
    as_json: Annotated[bool, typer.Option("--json", help="Machine-readable JSON.")] = False,
) -> None:
    """One control pass in this terminal: fetch pending intents, apply in OBS, ack.

    Refused while `show run` holds this machine (it is the one OBS writer);
    `--dry-run` only reads the pending list and prints the plan."""
    from navig_obs.show import control, runner
    from navig_obs.show.bridge import _default_client

    cfg = control.load_config(_check_api(api))
    if not cfg.configured:
        fail("the show profile declares no control.pendingPath/ackPath + air.api", code=2)
    lock = None
    if not dry_run:
        lock = runner.RunLock(runner.lock_path())
        try:
            lock.acquire()
        except runner.AlreadyRunning:
            fail("the show bridge is running here — it is the one OBS writer; use --dry-run", code=2)
    try:
        book = CueBook()
        try:
            book = CueBook.load(load_settings().cues_file)
        except CueBookError:
            pass
        cue_input = load_settings().cue_input

        def cue(c: Any, cue_id: str) -> None:
            found = book.get(cue_id)
            if found is None:
                raise control.ControlRefused("unknown_cue")
            actions.play_cue(c, cue_input, found)

        loop = control.ControlLoop(cfg, client_factory=_default_client, cue=cue)
        poll = loop.poll_once(dry_run=dry_run)
    finally:
        if lock is not None:
            lock.release()
    data = {"dryRun": dry_run, "state": loop.state, "detail": loop.detail or None,
            "since": loop.since, "decisions": poll.decisions}

    def _render(d: dict) -> None:
        if d["state"] != "ok":
            console.print(f"[yellow]○[/yellow] control {d['state']}" + (f": {d['detail']}" if d["detail"] else ""))
            return
        if not d["decisions"]:
            ok("nothing pending")
        for x in d["decisions"]:
            if x["action"] == "apply":
                label = x.get("result") or "would apply"
            else:
                label = x["action"] + (f" → {x['result']}" if x.get("result") else "")
            err = f" — {x['error']}" if x.get("error") else ""
            console.print(f"  r{x['revision']} {x['kind']} {x['intentId']}: {label}{err}")

    emit(data, _render, as_json=as_json)
    if loop.state != "ok":
        raise typer.Exit(1)
