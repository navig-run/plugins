"""``navig assistant setup`` and the speaker commands.

Exit codes, the same for every command here:

* ``0`` — done.
* ``1`` — refused or failed; ``--json`` carries ``code`` and ``hint``.
* ``2`` — wrong usage.
* ``3`` — setup is not finished: something still needs an answer or a check.
"""

from __future__ import annotations

import json
import sys
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

import typer
from navig_sdk import console as ch
from rich.markup import escape as _esc

from navig_voice import endpoints, runtime, setup_flow
from navig_voice.config import VoiceConfig
from navig_voice.devices import CAPABILITIES, DeviceError, DeviceProfile, DeviceStore
from navig_voice.setup_flow import SetupFlow

CMD = "navig assistant"
UNFINISHED = 3
#: At login a Bluetooth speaker may need a while; keep trying, but not for ever.
START_RETRIES = 10
_RETRY = frozenset({"input_missing", "output_missing", "mic_unavailable", "mic_busy"})

devices_app = typer.Typer(
    name="devices", help="The speakers and microphones the assistant uses on this computer.",
    no_args_is_help=True, add_completion=False,
)

_STATE = {
    "verified": "[green]● verified[/green]", "ready": "[cyan]● ready[/cyan]",
    "simulated": "[yellow]◌ simulated[/yellow]", "unknown": "[dim]○ not tested[/dim]",
    "unavailable": "[dim]○ unavailable[/dim]",
}
_MODES = {
    "companion": "companion · this computer listens and speaks",
    "simulated": "simulated · no real audio", "native": "native",
}


def _flow() -> SetupFlow:
    return SetupFlow()


def _emit(data: dict[str, Any]) -> None:
    ch.emit_json(data, ensure_ascii=False)


def _emit_event(event: dict[str, Any]) -> None:
    """One event, one line, sent at once: a reader on a pipe follows it live."""
    sys.stdout.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")
    sys.stdout.flush()


def _guard(json_out: bool, action: Callable[[], Any]) -> Any:
    """Run *action*; a known problem becomes one line, or one JSON object, and exit 1."""
    from navig_voice.audio import ListenError  # noqa: PLC0415
    from navig_voice.locking import LockBusy  # noqa: PLC0415

    try:
        return action()
    except DeviceError as exc:
        code, hint, message = exc.code, exc.hint, str(exc)
    except ListenError as exc:
        code, hint, message = "speech_unavailable", exc.hint, str(exc)
    except LockBusy:
        code, hint, message = "busy", "try again in a moment", "another command is changing the speakers"
    if json_out:
        _emit({"ok": False, "code": code, "error": message, "hint": hint})
    else:
        ch.error(_esc(message))
        if hint:
            ch.dim(_esc(hint))
    raise typer.Exit(1)


def _pick(device_id: str) -> str:
    """The id to act on; leaving it out works while there is only one speaker."""
    if device_id:
        return device_id
    good, _bad = DeviceStore().all()
    if len(good) == 1:
        return good[0].id
    raise DeviceError("no speaker is set up yet" if not good else "there is more than one speaker",
                      code="not_found" if not good else "id_required",
                      hint=f"{CMD} setup --device capsula" if not good else f"{CMD} devices list")


def _table(*columns: tuple[str, bool]) -> Any:
    from rich.table import Table  # noqa: PLC0415

    table = Table(box=None, show_header=True, padding=(0, 2))
    for name, no_wrap in columns:
        table.add_column(name, no_wrap=no_wrap)
    return table


def _show_readiness(rows: dict[str, dict[str, str]]) -> None:
    table = _table(("Part", True), ("State", True), ("Detail", False))
    for name, row in rows.items():
        table.add_row(name.replace("_", " "), _STATE.get(row["state"], row["state"]), _esc(row["detail"]))
    ch.console.print(table)


# ── setup ────────────────────────────────────────────────────────────────


def setup(
    device: str = typer.Option("capsula", "--device", help="capsula|generic."),
    device_id: str = typer.Option("", "--id", help="Change this speaker."),
    mode: str = typer.Option("", "--mode", help="companion (this computer's audio) | simulated."),
    label: str = typer.Option(None, "--label"),
    room: str = typer.Option(None, "--room"),
    output: str = typer.Option(None, "--output", help="Speaker id from `devices list`."),
    input_: str = typer.Option(None, "--input", help="Microphone id from `devices list`."),
    language: str = typer.Option(None, "--language", help="auto|en|fr|ru."),
    wake: str = typer.Option(None, "--wake", help="push-to-talk|wake-word."),
    allow: str = typer.Option(None, "--allow", help=f"Comma-separated: {', '.join(CAPABILITIES)}."),
    chat_model: str = typer.Option(None, "--chat-model", help="provider:model for spoken questions."),
    cloud_chat: bool = typer.Option(
        None, "--cloud-chat/--no-cloud-chat", help="May the text of a question leave this computer?"),
    volume: float = typer.Option(None, "--volume-limit", help="Loudest allowed level, 0.05 to 1."),
    autostart: bool = typer.Option(None, "--autostart/--no-autostart", help="Start when you log in."),
    download_model: bool = typer.Option(False, "--download-model", help="Fetch the local speech model."),
    no_input: bool = typer.Option(False, "--no-input", help="Never ask; exit 3 if something is missing."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would change; save nothing."),
    restart: bool = typer.Option(False, "--restart", help="Forget an unfinished setup first."),
    cancel: bool = typer.Option(False, "--cancel", help="Drop an unfinished setup."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Add or change a speaker. Stopping half-way is safe: run it again to continue."""
    flow = _flow()
    if cancel:
        dropped = _guard(json_out, flow.cancel)
        if json_out:
            _emit({"ok": True, "cancelled": dropped})
        else:
            ch.success("the unfinished setup was dropped; your speakers are unchanged" if dropped
                       else "no setup was in progress")
        return
    if device not in ("capsula", "generic"):
        raise typer.BadParameter("choose capsula or generic", param_hint="--device")
    answers = {key: value for key, value in {
        "label": label, "room": room, "output_id": output, "input_id": input_, "language": language,
        "wake": wake, "chat_model": chat_model, "cloud_chat": cloud_chat, "volume_limit": volume,
        "autostart": autostart,
        "allow": None if allow is None else [a.strip() for a in allow.split(",") if a.strip()],
    }.items() if value is not None}
    interactive = not (no_input or json_out or dry_run) and sys.stdin.isatty()

    def work() -> dict[str, Any]:
        before = flow.draft()
        try:
            flow.begin(kind=device, device_id=device_id, mode=mode, restart=restart)
            state = flow.answer(**answers)
            if dry_run:
                return state
            if download_model:
                ch.dim("downloading the speech model…") if not json_out else None
                flow.download_model()
            if interactive:
                _wizard(flow)
            elif state["blockers"]:
                return state
            return {"saved": flow.save()}
        finally:
            if dry_run:
                _restore(flow, before)

    try:
        result = _guard(json_out, work)
    except (KeyboardInterrupt, typer.Abort):
        ch.console.print()
        ch.warning("setup paused; nothing was changed yet")
        ch.dim(f"continue: {CMD} setup · drop it: {CMD} setup --cancel")
        raise typer.Exit(UNFINISHED) from None
    if "saved" in result:
        profile = result["saved"]
        view = flow.describe(profile)
        if json_out:
            _emit({"ok": True, "saved": True, "device": view})
            return
        ch.success(_esc(f"{profile.label} is set up ({profile.id})"))
        if interactive:
            _prove(flow, profile)
        _show_readiness(flow.readiness(profile))
        ch.dim(f"start it: {CMD} run {profile.id} · stop listening at once: {CMD} mute")
        return
    done = not result["blockers"]
    if json_out:
        _emit({"ok": done, "saved": False, "dry_run": dry_run, **result})
    else:
        _show_changes(result["changes"])
        for blocker in result["blockers"]:
            ch.warning(_esc(blocker["message"]))
            ch.dim(_esc(blocker["hint"]))
        if not dry_run:
            ch.dim(f"your answers are kept; finish with: {CMD} setup")
    if not done:
        raise typer.Exit(UNFINISHED)


def _restore(flow: SetupFlow, before: dict[str, Any]) -> None:
    if before:
        flow._write(before)
    else:
        flow.path.unlink(missing_ok=True)


def _show_changes(changes: list[dict[str, Any]]) -> None:
    if not changes:
        ch.dim("no changes")
        return
    table = _table(("Setting", True), ("Now", False), ("New", True))
    for item in changes:
        table.add_row(item["field"].replace("_", " "), _esc(_plain(item["from"])), _esc(_plain(item["to"])))
    ch.console.print(table)


def _plain(value: Any) -> str:
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, (list, tuple)):
        return ", ".join(value) or "nothing"
    return str(value) if value not in (None, "") else "—"


# ── the guided part ──────────────────────────────────────────────────────


def _wizard(flow: SetupFlow) -> None:
    steps: dict[str, Callable[[SetupFlow], None]] = {
        "location": _step_location, "speaker": _step_speaker, "audio": _step_audio, "behavior": _step_behavior,
    }
    names = setup_flow.STEPS
    for number, name in enumerate(names[:-1], 1):
        if names.index(flow.state()["step"]) > number - 1:
            continue
        ch.console.print(f"\n[bold cyan]{number}/{len(names)}[/bold cyan] [bold]{name.capitalize()}[/bold]")
        steps[name](flow)
        flow.answer(names[number])
    ch.console.print(f"\n[bold cyan]{len(names)}/{len(names)}[/bold cyan] [bold]Review[/bold]")
    _show_changes(flow.changes())
    if not typer.confirm("Save this?", default=True):
        raise typer.Abort()


def _step_location(flow: SetupFlow) -> None:
    ch.console.print("This computer will listen and speak. The speaker works only while this computer is on;\n"
                     "for one that is always there, run this setup on an always-on computer instead.")
    if flow.profile().kind == "capsula":
        ch.dim("The Capsula's own microphones, touch keys and light ring cannot be used: its stock software "
               "offers no supported access. It can still be the Bluetooth speaker of this computer, if it "
               "offers Bluetooth audio.")
    flow.answer(room=typer.prompt("Room (optional)", default=flow.profile().room or "", show_default=False))


def _step_speaker(flow: SetupFlow) -> None:
    if flow.profile().mode == "simulated":
        ch.dim("a simulated speaker uses no real devices")
        return
    profile = flow.profile()
    output = _choose("speaker", endpoints.OUTPUT, profile.output_id,
                     preview=lambda eid: flow.play_chime(flow.profile(), eid))
    ch.console.print("\nThe microphone is this computer's, not the Capsula's. Choose which one may listen:")
    chosen = _choose("microphone", endpoints.INPUT, profile.input_id)
    flow.answer(output_id=output, input_id=chosen)


def _choose(what: str, kind: str, current: str, preview: Callable[[str], Any] | None = None) -> str:
    options = [e for e in endpoints.available() if e.kind == kind]
    if not options:
        raise DeviceError(f"this computer has no {what}", code=f"{kind}_missing",
                          hint="connect or pair it in the system settings, then run setup again")
    table = _table(("#", True), (what.capitalize(), False), ("", True))
    for number, option in enumerate(options, 1):
        notes = [n for n, on in (("default", option.default), ("current", option.id == current),
                                 ("same name as another", option.same_name)) if on]
        table.add_row(str(number), _esc(option.name), f"[dim]{', '.join(notes)}[/dim]")
    ch.console.print(table)
    known = next((i for i, o in enumerate(options, 1) if o.id == current), None)
    while True:
        number = typer.prompt("Number", type=int, default=known)
        if not 1 <= number <= len(options):
            continue
        option = options[number - 1]
        if preview is not None and option.same_name:
            ch.dim("two speakers carry this name, so this one now plays a short chime")
            preview(option.id)
            if not typer.confirm("Did the right one play?", default=True):
                continue
        return option.id


def _step_audio(flow: SetupFlow) -> None:
    profile = flow.profile()
    if profile.mode == "simulated":
        return
    while typer.confirm(f"Play a short chime on {profile.output_name}?", default=True):
        flow.play_chime(profile)
        heard = typer.confirm("Did you hear it from that speaker?", default=True)
        flow.confirm_output(profile, heard)
        if heard:
            break
        ch.dim("check that it is on and connected, then try again")
    if flow.readiness(profile)["speech_recognition"]["state"] != "ready":
        detail = flow.readiness(profile)["speech_recognition"]["detail"]
        if "not downloaded" not in detail:
            ch.warning(_esc(f"speech recognition is not installed: {detail}"))
            return
        if not typer.confirm(f"Download the speech model '{flow.config.asr_model}'? It then works offline",
                             default=True):
            return
        flow.download_model()
    ch.console.print(f"The microphone check opens [bold]{_esc(profile.input_name)}[/bold] for one sentence. "
                     "Nothing is stored or sent.")
    while typer.confirm("Listen now?", default=True):
        result = _listen_with_meter(flow, profile)
        if result["heard"]:
            ch.success(_esc(f"heard: {result['text']}"))
            if typer.confirm("Is that what you said?", default=True):
                break
        else:
            ch.warning(_esc(result["hint"]))


def _listen_with_meter(flow: SetupFlow, profile: DeviceProfile) -> dict[str, Any]:
    from rich.live import Live  # noqa: PLC0415

    from navig_voice.adapters import HostMicrophone  # noqa: PLC0415

    endpoints.refresh()
    host = HostMicrophone(profile, flow.config)
    with Live("[cyan]speak now…[/cyan]", console=ch.console, transient=True) as live:

        class Metered:
            def capture(self, cancel: threading.Event, on_level: Callable[[float], None]) -> Any:
                def shown(level: float) -> None:
                    on_level(level)
                    live.update("[cyan]speak now[/cyan] " + "█" * int(level * 30))

                audio = host.capture(cancel, shown)
                live.update("[blue]understanding…[/blue]")
                return audio

        return flow.check_microphone(profile, microphone=Metered())


def _step_behavior(flow: SetupFlow) -> None:
    profile = flow.profile()
    language = typer.prompt("Language (auto, en, fr, ru)", default=profile.language)
    allow = []
    ch.dim("Anyone in the room can use what you allow here.")
    for name, question in (("notes", "Save notes by voice?"), ("timers", "Set timers and alarms?"),
                           ("home", "Control home devices?"), ("media", "Play music and radio?"),
                           ("pc", "Control this PC (open OBS, volume, pause)?"),
                           ("chat", "Answer open questions with AI?")):
        if typer.confirm(question, default=name in profile.allow):
            allow.append(name)
    values: dict[str, Any] = {"language": language, "allow": allow, "cloud_chat": False}
    if "chat" in allow:
        ch.console.print("The recording stays here. The [bold]text[/bold] of a question goes to the AI provider "
                         "configured in NAVIG.")
        values["cloud_chat"] = typer.confirm("Allow that?", default=profile.cloud_chat)
        if values["cloud_chat"]:
            values["chat_model"] = typer.prompt("Provider and model (empty: NAVIG chooses)",
                                                default=profile.chat_model, show_default=bool(profile.chat_model))
    values["autostart"] = typer.confirm("Start it whenever you log in?", default=profile.autostart)
    flow.answer(**values)


def _prove(flow: SetupFlow, profile: DeviceProfile) -> None:
    if "notes" not in profile.allow or not typer.confirm("Save a test note to prove it works?", default=True):
        return
    result = flow.note_test(profile, keep=True)
    if not result["ok"]:
        ch.warning(_esc(f"the test note was not saved: {result['error']}"))
        return
    ch.success(_esc(f"test note saved and read back: {result['path']}"))
    if typer.confirm("Remove the test note again?", default=True):
        removed = flow.remove_test_note(result["note_id"])
        (ch.success if removed else ch.warning)("removed" if removed else "it could not be removed")


# ── devices ──────────────────────────────────────────────────────────────


@devices_app.command("list")
def list_(json_out: bool = typer.Option(False, "--json")) -> None:
    """Configured speakers, and the audio devices of this computer. Opens nothing."""

    def work() -> dict[str, Any]:
        view = _flow().overview()
        try:
            view["endpoints"] = [e.as_dict() for e in endpoints.available()]
        except DeviceError as exc:
            view["endpoints"], view["endpoints_problem"] = [], {"code": exc.code, "hint": exc.hint}
        return view

    view = _guard(json_out, work)
    if json_out:
        _emit({"ok": True, **view})
        return
    if view["devices"] or view["problems"]:
        table = _table(("Speaker", True), ("Id", True), ("State", True), ("Mode", True), ("Next step", False))
        for row in view["devices"]:
            state = row["blocked"]["code"] if row["blocked"] else row["status"]["state"]
            step = row["blocked"]["hint"] if row["blocked"] else (
                f"{CMD} talk" if row["status"]["running"] else f"{CMD} run {row['id']}")
            table.add_row(_esc(row["label"]), row["id"], state, row["mode"], _esc(step))
        for row in view["problems"]:
            table.add_row("[red]damaged[/red]", _esc(row["id"]), "[red]✗ error[/red]", "",
                          _esc(f"{row['message']} · {CMD} devices remove {row['id']}"))
        ch.console.print(table)
    else:
        ch.warning("no speaker is set up yet")
    table = _table(("Kind", True), ("Audio device on this computer, and its id", False))
    for row in view["endpoints"]:
        table.add_row("microphone" if row["kind"] == "input" else "speaker", f"{_esc(row['name'])}\n[dim]{_esc(row['id'])}[/dim]")
    ch.console.print(table)
    if view.get("endpoints_problem"):
        ch.dim(_esc(view["endpoints_problem"]["hint"]))
    ch.dim(f"add a speaker: {CMD} setup --device capsula")


@devices_app.command("show")
def show(device_id: str = typer.Argument(""), json_out: bool = typer.Option(False, "--json")) -> None:
    """One speaker: settings, live state and what is really proven."""
    flow = _flow()
    view = _guard(json_out, lambda: flow.describe(flow.store.get(_pick(device_id))))
    if json_out:
        _emit({"ok": True, "device": view})
        return
    ch.console.print(f"[bold]{_esc(view['label'])}[/bold] · {view['id']} · {_MODES[view['mode']]}")
    ch.console.print(f"state {view['status']['state']} · may: {_esc(_plain(view['allow']))} · "
                     f"language {view['language']} · {view['wake']}")
    if view["blocked"]:
        ch.warning(_esc(view["blocked"]["message"]))
        ch.dim(_esc(view["blocked"]["hint"]))
    if view["status"]["last_error"]:
        ch.warning(_esc(view["status"]["last_error"]))
    _show_readiness(view["readiness"])


@devices_app.command("test")
def test(
    device_id: str = typer.Argument(""),
    check: str = typer.Option(..., "--check", help="output|microphone|note."),
    heard: str = typer.Option("", "--heard", help="After --check output: yes or no."),
    keep: bool = typer.Option(False, "--keep", help="Keep the test note."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Prove one part: play a short chime, hear one sentence, or save a test note."""
    if check not in ("output", "microphone", "note"):
        raise typer.BadParameter("choose output, microphone or note", param_hint="--check")
    if heard not in ("", "yes", "no"):
        raise typer.BadParameter("say yes or no", param_hint="--heard")
    flow = _flow()

    def work() -> dict[str, Any]:
        draft = flow.draft()
        in_setup = bool(draft) and device_id in ("", draft["profile"]["id"])
        profile = flow.profile() if in_setup else flow.store.get(_pick(device_id))
        if profile.revoked:
            raise profile.blocked() or DeviceError("this speaker was revoked", code="revoked")
        if profile.mode == "simulated" and check != "note":
            raise DeviceError("a simulated speaker has no real audio", code="simulated",
                              hint=f'{CMD} simulate --text "what time is it"')
        if check == "note":
            return flow.note_test(profile, keep=keep)
        if check == "microphone":
            result = flow.check_microphone(profile) if json_out else _listen_with_meter(flow, profile)
            return {"ok": result["heard"], **result}
        if not heard:
            played = flow.play_chime(profile)
            if json_out or not sys.stdin.isatty():
                return {"ok": True, **played, "confirm": f"{CMD} devices test {profile.id} --check output --heard yes"}
            answer = typer.confirm(f"Did you hear it from {played['output']}?")
        else:
            answer = heard == "yes"
        flow.confirm_output(profile, answer)
        return {"ok": answer, "confirmed": answer}

    result = _guard(json_out, work)
    if json_out:
        _emit({"check": check, **result})
    elif check == "note":
        if result["ok"]:
            ch.success(_esc(f"note {result['note_id']} saved and read back: {result['path']}"))
            ch.dim("removed again" if result["removed"] else "kept")
        else:
            ch.error(_esc(result["error"]))
    elif check == "microphone":
        (ch.success if result["ok"] else ch.warning)(_esc(f"heard: {result['text']}" if result["ok"] else result["hint"]))
    elif "confirm" in result:
        ch.success(_esc(f"played on {result['output']}"))
        ch.dim(f"heard it? {result['confirm']}")
    else:
        (ch.success if result["ok"] else ch.warning)("the speaker is confirmed" if result["ok"] else "not confirmed")
    if not result["ok"]:
        raise typer.Exit(1)


def _lifecycle(name: str, help_text: str, action: Callable[[SetupFlow, str], str]) -> None:
    @devices_app.command(name, help=help_text)
    def command(device_id: str = typer.Argument(""), json_out: bool = typer.Option(False, "--json")) -> None:
        def work() -> tuple[str, str]:
            chosen = _pick(device_id)
            return chosen, action(_flow(), chosen)

        chosen, message = _guard(json_out, work)
        if json_out:
            _emit({"ok": True, "id": chosen, "message": message})
        else:
            ch.success(_esc(message))


def _enable(flow: SetupFlow, device_id: str) -> str:
    return f"{flow.set_enabled(device_id, True).label} is on; start it: {CMD} run {device_id}"


def _disable(flow: SetupFlow, device_id: str) -> str:
    return f"{flow.set_enabled(device_id, False).label} is off and no longer listens"


def _revoke(flow: SetupFlow, device_id: str) -> str:
    return f"{flow.revoke(device_id).label} was revoked; set it up again to use it"


_lifecycle("enable", "Allow a speaker to run again.", _enable)
_lifecycle("disable", "Stop listening now, and keep the settings.", _disable)
_lifecycle("revoke", "Withdraw every permission until setup is done again.", _revoke)


@devices_app.command("remove")
def remove(
    device_id: str = typer.Argument(...),
    yes: bool = typer.Option(False, "--yes", "-y", help="Do not ask."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Remove a speaker and its login entry. Notes, models and other speakers stay."""
    if not yes and (json_out or not sys.stdin.isatty()):
        _guard(json_out, lambda: _refuse("removing a speaker needs a confirmation", "add --yes"))
    if not yes and not typer.confirm(f"Remove speaker {device_id}?"):
        raise typer.Exit(1)
    if not _guard(json_out, lambda: _flow().remove(device_id)):
        _guard(json_out, lambda: _refuse(f"no speaker has the id '{device_id}'", f"{CMD} devices list", "not_found"))
    if json_out:
        _emit({"ok": True, "id": device_id, "removed": True})
    else:
        ch.success("removed; your notes and the other speakers are untouched")


def _refuse(message: str, hint: str, code: str = "confirmation_required") -> None:
    raise DeviceError(message, code=code, hint=hint)


@devices_app.command("repair")
def repair(
    device_id: str = typer.Argument(""),
    output: str = typer.Option("", "--output", help="Use this speaker from now on."),
    input_: str = typer.Option("", "--input", help="Use this microphone from now on."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Bind a speaker to this computer again, optionally with other audio devices."""
    result = _guard(json_out, lambda: _flow().repair(_pick(device_id), input_id=input_, output_id=output))
    if json_out:
        _emit({"ok": not result["problems"], **result})
    elif result["problems"]:
        for problem in result["problems"]:
            ch.warning(_esc(problem["message"]))
            ch.dim(_esc(problem["hint"]))
    else:
        ch.success("the speaker is ready")
        _show_readiness(result["readiness"])
    if result["problems"]:
        raise typer.Exit(1)


@devices_app.command("purge-cache")
def purge(yes: bool = typer.Option(False, "--yes", "-y"), json_out: bool = typer.Option(False, "--json")) -> None:
    """Delete test results, turn history and temporary state. Speakers and notes stay."""
    if not yes and (json_out or not sys.stdin.isatty() or not typer.confirm("Delete the speakers' cached state?")):
        _guard(json_out, lambda: _refuse("nothing was deleted", "add --yes"))
    gone = _guard(json_out, setup_flow.purge_cache)
    if json_out:
        _emit({"ok": True, "removed": gone})
    else:
        ch.success(f"{len(gone)} files deleted")


# ── running ──────────────────────────────────────────────────────────────


def run(
    device_id: str = typer.Argument("", help="Leave out while there is only one speaker."),
    detach: bool = typer.Option(False, "--detach", help="Start it in the background and return."),
    background: bool = typer.Option(False, "--background", hidden=True),
    json_out: bool = typer.Option(False, "--json", help="One JSON event per line."),
) -> None:
    """Run a speaker here. Enter talks or stops, m mutes, q quits."""
    if detach:
        status = _guard(json_out, lambda: _flow().start(_pick(device_id)))
        if json_out:
            _emit({"ok": True, "status": status})
        else:
            ch.success(f"running · {CMD} talk · {CMD} mute")
        return
    if background:
        raise typer.Exit(_background(device_id))

    def work() -> str:
        profile = DeviceStore().get(_pick(device_id))
        speaker = _build(profile, _printer(json_out))
        if not json_out and sys.stdin.isatty():
            ch.console.print(f"[bold]{_esc(profile.label)}[/bold] · microphone {_esc(profile.input_name)} · "
                             f"speaker {_esc(profile.output_name)}")
            ch.dim("Enter: talk / stop · m: mute · q: quit")
            threading.Thread(target=_keys, args=(profile.id,), daemon=True).start()
        try:
            return speaker.serve()
        except KeyboardInterrupt:
            return "stopped"

    reason = _guard(json_out, work)
    if json_out:
        _emit_event({"event": "ended", "reason": reason})
    elif reason != "stopped":
        ch.warning(f"the speaker stopped: {reason.replace('_', ' ')}")


def _build(profile: DeviceProfile, on_event: Callable[[dict[str, Any]], None]) -> Any:
    from navig_voice.adapters import build_runtime  # noqa: PLC0415
    from navig_voice.engine import VoiceEngine  # noqa: PLC0415
    from navig_voice.home import HomeClient  # noqa: PLC0415
    from navig_voice.tts import TtsManager  # noqa: PLC0415

    config = VoiceConfig.for_speaker()
    tts = TtsManager(config=config, home=HomeClient(navig_bin=config.navig_bin, timeout=config.home_timeout))
    speaker = build_runtime(profile, config, engine=VoiceEngine.from_config(config), tts=tts, on_event=on_event)
    speaker.transcriber.load()  # now, so the first sentence is not the slow one
    return speaker


def _keys(device_id: str) -> None:
    for line in sys.stdin:
        word = line.strip().lower()
        state = runtime.status(device_id)["state"]
        if word == "q":
            runtime.send(device_id, "quit")
            return
        if word == "m":
            runtime.send(device_id, "unmute" if state == "muted" else "mute")
        elif not word:
            runtime.send(device_id, "talk" if state in ("idle", "error") else "stop")


def _printer(json_out: bool) -> Callable[[dict[str, Any]], None]:
    def show_event(event: dict[str, Any]) -> None:
        if event["event"] == "level":
            return
        if json_out:
            _emit_event(event)
        elif event["event"] == "state":
            ch.dim(_esc(f"· {event['state']}" + (f": {event['error']}" if event.get("error") else "")))
        elif event["event"] == "heard":
            ch.console.print(f"[cyan]you[/cyan]   {_esc(event['text'])}")
        elif event["event"] == "reply":
            ch.console.print(f"[green]navig[/green] {_esc(event['display_text'] or event['speech'])}")
        elif event["event"] == "refused":
            ch.warning("the microphone is muted")

    return show_event


def _background(device_id: str) -> int:
    """No console: problems go to the state file, and a missing speaker gets time to appear."""
    stop = threading.Event()
    for attempt in range(START_RETRIES + 1):
        try:
            _build(DeviceStore().get(device_id), lambda event: None).serve()
            return 0
        except DeviceError as exc:
            if not runtime.is_running(device_id):
                runtime.record_problem(device_id, f"{exc} {exc.hint}".strip())
            if exc.code == "already_running":
                return 0
            if exc.code not in _RETRY or attempt == START_RETRIES:
                return 1
        except Exception as exc:  # noqa: BLE001 - there is no console to print a traceback on
            runtime.record_problem(device_id, f"{type(exc).__name__}: {exc}")
            return 1
        stop.wait(min(60, 5 * 2**attempt))
    return 1


def _remote(command: str, done: str) -> Callable[..., None]:
    def handler(device_id: str = typer.Argument(""), json_out: bool = typer.Option(False, "--json")) -> None:
        def work() -> tuple[str, bool]:
            chosen = _pick(device_id)
            DeviceStore().get(chosen)
            reached = runtime.send(chosen, command)
            if not reached and command != "mute":
                raise DeviceError("the speaker is not running", code="not_running", hint=f"{CMD} run {chosen}")
            if command == "unmute" and runtime.status(chosen)["state"] == "muted":
                raise DeviceError("the microphone's own switch is off", code="hardware_mute",
                                  hint="only the switch can turn it back on")
            return chosen, reached

        chosen, reached = _guard(json_out, work)
        if json_out:
            _emit({"ok": True, "id": chosen, "reached": reached, "status": runtime.status(chosen)})
        else:
            ch.success(done if reached else f"{done}; it is not running, and stays muted when it starts")

    return handler


def status(json_out: bool = typer.Option(False, "--json")) -> None:
    """What each speaker is doing right now."""
    view = _guard(json_out, lambda: _flow().overview())
    rows = [{"id": d["id"], "label": d["label"], "room": d["room"], "mode": d["mode"], "input": d["input_name"],
             "output": d["output_name"], "blocked": d["blocked"], **d["status"]} for d in view["devices"]]
    if json_out:
        _emit({"ok": True, "devices": rows})
        return
    if not rows:
        ch.warning("no speaker is set up yet")
        ch.dim(f"{CMD} setup --device capsula")
        return
    table = _table(("Speaker", True), ("State", True), ("Microphone", False), ("Last error", True))
    for row in rows:
        colour = {"muted": "red", "error": "red", "offline": "dim"}.get(row["state"], "green")
        table.add_row(_esc(row["label"]), f"[{colour}]● {row['state']}[/{colour}]", _esc(row["input"] or "simulated"),
                      _esc(row["last_error"]) or "[dim]—[/dim]")
    ch.console.print(table)
    ch.dim(f"stop listening at once: {CMD} mute · talk: {CMD} talk")


def simulate(
    device_id: str = typer.Argument("", help="Whose permissions to use."),
    text: list[str] = typer.Option([], "--text", help="A sentence; repeat it for a conversation."),
    wav: list[Path] = typer.Option([], "--wav", help="A 16-bit WAV recording; repeat for more turns."),
    turn_id: str = typer.Option("", "--turn-id", help="Repeat an earlier turn (it must have no second effect)."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Send fixture speech through the real recogniser, rules and permissions. No audio is used.

    The effects are real: a simulated note is a real note.
    """
    if bool(text) == bool(wav):
        raise typer.BadParameter("give --text or --wav")
    events: list[dict[str, Any]] = []

    def work() -> Any:
        from navig_voice.adapters import build_runtime  # noqa: PLC0415
        from navig_voice.engine import VoiceEngine  # noqa: PLC0415

        profile = replace(DeviceStore().get(_pick(device_id)), mode="simulated")
        show_event = _printer(False)

        def on_event(event: dict[str, Any]) -> None:
            events.append(event)
            if not json_out:
                show_event(event)

        config = VoiceConfig.for_speaker()
        speaker = build_runtime(profile, config, engine=VoiceEngine.from_config(config), tts=None,
                                sources=list(text) or list(wav), on_event=on_event)
        if turn_id:
            speaker.new_turn_id = lambda: turn_id
        try:
            while speaker.microphone.sources and speaker.talk() and speaker.wait(300) and not speaker.last_error:
                pass
        finally:
            speaker.close()
        return speaker

    speaker = _guard(json_out, work)
    replies = [{k: v for k, v in e.items() if k != "event"} for e in events if e["event"] == "reply"]
    refused = any(e["event"] == "refused" for e in events)
    ok = bool(replies) and all(r["ok"] for r in replies) and not speaker.last_error
    if json_out:
        _emit({"ok": ok, "simulated": True, "recognition": "typed" if text else "local",
               "heard": [{"text": e["text"], "language": e["language"]} for e in events if e["event"] == "heard"],
               "replies": replies, "states": [e["state"] for e in events if e["event"] == "state"],
               "timing": speaker.last_turn, "error": "muted" if refused else speaker.last_error})
    elif speaker.last_error:
        ch.error(_esc(speaker.last_error))
    if not ok:
        raise typer.Exit(1)


def attach(app: typer.Typer) -> None:
    """Add the speaker commands to ``navig assistant``."""
    app.command("setup")(setup)
    app.command("run")(run)
    app.command("status")(status)
    app.command("simulate")(simulate)
    for name, done, text in (
        ("talk", "listening", "Push to talk: the speaker listens for one sentence."),
        ("stop", "stopped; the speaker stays on (turn it off: navig assistant devices disable)", "Stop listening, thinking, speaking and music."),
        ("mute", "muted", "Close the microphone at once and keep it closed. Timers and alarms still sound."),
        ("unmute", "the microphone is on again", "Allow the microphone again."),
    ):
        app.command(name, help=text)(_remote(name, done))
    app.add_typer(devices_app, name="devices")


__all__ = ["attach", "devices_app"]
