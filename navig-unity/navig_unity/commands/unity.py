"""navig unity — build, deploy and verify a Unity Android / Meta Quest project.

The work is done by the standard-library engine in ``navig_unity.harness``; this module is the
typed command surface over it, plus a view of the Unity toolchain (editors, account, licence).
"""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
from typing import Any

import typer
from navig_sdk import console as ch

CMD = "navig unity"
app = typer.Typer(
    name="unity",
    help="Build, deploy and verify a Unity Android / Meta Quest project: doctor, editors, test, build, run, watch, smoke.",
    no_args_is_help=True,
    add_completion=False,
)

ConfigOpt = typer.Option("", "--config", "-c", help="Project config file (navig-unity.json), or a folder to search from. Default: where you are.")
ProfileOpt = typer.Option("dev", "--profile", help="Build profile from the project config.")
SerialOpt = typer.Option("", "--serial", "-s", help="The headset to deploy to (remembered afterwards).")
ForceOpt = typer.Option(False, "--force", help="Rebuild even if no input changed.")
JsonOpt = typer.Option(False, "--json", help="Print the machine-readable report.")

_MARKS = {
    "passed": "[green]● ok[/green]",
    "failed": "[red]✗ failed[/red]",
    "blocked": "[red]✗ blocked[/red]",
    "partial": "[yellow]◐ partial[/yellow]",
    "skipped": "[dim]○ skipped[/dim]",
}


def _json_out(data: Any) -> None:
    sys.stdout.write(json.dumps(data, ensure_ascii=False, indent=1) + "\n")


def _context(config: str):
    from navig_unity.harness.core import HarnessError, load_context

    try:
        return load_context(config or None)
    except HarnessError as exc:
        ch.error(str(exc))
        if exc.hint:
            ch.dim(exc.hint)
        raise typer.Exit(1) from None


def _engine(config: str, argv: list[str], *, quiet: bool = False) -> tuple[int, Any]:
    """Runs one engine command. Returns its exit code and the run report it wrote, if any."""
    from navig_unity.harness import cli as engine
    from navig_unity.harness.core import read_json

    ctx = _context(config)
    if quiet:
        with contextlib.redirect_stdout(io.StringIO()):
            code = engine.main(argv, ctx=ctx)
    else:
        code = engine.main(argv, ctx=ctx)
    return code, read_json(ctx.report_dir / "latest.json")


def _run(config: str, argv: list[str], json_out: bool = False) -> None:
    """Streams an engine command (or prints its report with --json) and exits with its code:
    0 passed, 1 failed, 3 partial, 4 blocked."""
    code, report = _engine(config, argv, quiet=json_out)
    if json_out:
        _json_out(report)
    raise typer.Exit(code)


def _with(argv: list[str], *, profile: str = "", serial: str = "", force: bool = False) -> list[str]:
    if profile:
        argv += ["--profile", profile]
    if serial:
        argv += ["--serial", serial]
    if force:
        argv.append("--force")
    return argv


# ---- toolchain ---------------------------------------------------------------------------


@app.command("status", rich_help_panel="Toolchain")
def status(config: str = ConfigOpt, json_out: bool = JsonOpt) -> None:
    """The Unity toolchain on this machine: CLI, account, licence, editors, and what the project pins."""
    from navig_unity import toolchain as T

    pinned = changeset = None
    with contextlib.suppress(typer.Exit), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        ctx = _context(config)
        pinned, changeset = ctx.config.get("unity_version"), ctx.config.get("unity_changeset")
    payload: dict[str, Any] = {"cli": T.cli_path(), "pinned": pinned, "changeset": changeset,
                               "account": None, "licenses": [], "editors": [], "error": None}
    try:
        payload["account"] = T.account()
        payload["licenses"] = T.licenses()
        payload["editors"] = T.editors()
    except T.ToolchainError as exc:
        payload["error"] = {"message": str(exc), "hint": exc.hint}
    has_pinned = any(e.get("version") == pinned for e in payload["editors"]) if pinned else None
    payload["ready"] = bool(payload["cli"] and payload["licenses"] and (has_pinned or pinned is None and payload["editors"]))
    if json_out:
        _json_out(payload)
        raise typer.Exit(0 if payload["ready"] else 4)

    table = ch.Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Part", no_wrap=True)
    table.add_column("State", no_wrap=True)
    table.add_column("Detail", overflow="fold")
    table.add_column("Next step", overflow="fold")
    cli = payload["cli"]
    table.add_row("Unity CLI", _MARKS["passed"] if cli else _MARKS["blocked"], cli or "not installed",
                  "" if cli else (T.INSTALL_CLI_WINDOWS if sys.platform == "win32" else T.INSTALL_CLI_POSIX))
    who = payload["account"] or {}
    table.add_row("Account", _MARKS["passed"] if who.get("signed_in") else "[dim]○ signed out[/dim]",
                  who.get("email") or "—", "" if who.get("signed_in") else "unity auth login")
    licensed = bool(payload["licenses"])
    table.add_row("Licence", _MARKS["passed"] if licensed else _MARKS["blocked"],
                  ", ".join(str(item.get("name") or item.get("type") or "licence") for item in payload["licenses"]) or "none active",
                  "" if licensed else "unity license activate --personal --accept-eula")
    if pinned:
        table.add_row("Pinned editor", _MARKS["passed"] if has_pinned else _MARKS["blocked"],
                      pinned + (f" ({changeset})" if changeset else ""), "" if has_pinned else f"{CMD} install")
    for editor in payload["editors"]:
        if editor.get("version") != pinned:
            table.add_row("Other editor", "[dim]○ installed[/dim]", str(editor.get("version")), "")
    ch.console.print(table)
    if payload["error"]:
        ch.warning(payload["error"]["message"])
        if payload["error"]["hint"]:
            ch.dim(payload["error"]["hint"])
    ch.dim(f"Ready to build: {CMD} doctor" if payload["ready"] else f"Not ready yet. After fixing the rows above: {CMD} doctor")
    raise typer.Exit(0 if payload["ready"] else 4)


@app.command("editors", rich_help_panel="Toolchain")
def editors(json_out: bool = JsonOpt) -> None:
    """Unity editors installed on this machine, with their modules."""
    from navig_unity import toolchain as T

    try:
        installed = T.editors()
    except T.ToolchainError as exc:
        ch.error(str(exc))
        if exc.hint:
            ch.dim(exc.hint)
        raise typer.Exit(4) from None
    if json_out:
        _json_out({"editors": installed})
        return
    if not installed:
        ch.info("No Unity editor is installed.")
        ch.dim(f"Install the one a project pins: {CMD} install")
        return
    table = ch.Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Version", no_wrap=True)
    table.add_column("Android", no_wrap=True)
    table.add_column("Location", overflow="fold")
    for editor in installed:
        android = "[green]● yes[/green]" if T.has_android(editor) else "[dim]○ no[/dim]"
        table.add_row(str(editor.get("version")), android, str(editor.get("location") or "—"))
    ch.console.print(table)
    ch.dim(f"Check a project against them: {CMD} doctor")


@app.command("install", rich_help_panel="Toolchain")
def install(
    config: str = ConfigOpt,
    yes: bool = typer.Option(False, "--yes", "-y", help="Run the install. Without it the command is only shown."),
) -> None:
    """Install the editor the project pins, with Android Build Support (several GB).

    Shows the exact Unity CLI command first. Nothing is downloaded without --yes. It never
    signs in and never activates a licence: do that yourself with `unity auth login`.
    """
    from navig_unity import toolchain as T

    ctx = _context(config)
    version = ctx.config["unity_version"]
    args = T.install_command(version, ctx.config.get("unity_changeset"))
    exe = T.cli_path()
    ch.info(f"Unity {version} with Android Build Support (OpenJDK, Android SDK & NDK tools):")
    ch.console.print("  unity " + " ".join(args), highlight=False, markup=False)
    if exe is None:
        ch.error("the Unity CLI is not installed")
        ch.dim(T.install_cli_hint())
        raise typer.Exit(4)
    if not yes:
        ch.dim(f"Nothing was installed. To run it: {CMD} install --yes")
        return
    code = subprocess.call([*T.argv_prefix(exe), *args])
    if code != 0:
        ch.error(f"the Unity CLI exited with code {code}")
        raise typer.Exit(1)
    ch.success(f"Unity {version} is installed.")
    ch.dim(f"Next: unity auth login, unity license activate --personal --accept-eula, then {CMD} doctor")


# ---- project -----------------------------------------------------------------------------


@app.command("doctor", rich_help_panel="Project")
def doctor(
    config: str = ConfigOpt,
    unity_path: str = typer.Option("", "--unity-path", help="Remember an explicit Unity editor executable for this project."),
    json_out: bool = JsonOpt,
) -> None:
    """What this machine can do for the project: build locally, reach the host, deploy to a headset."""
    argv = ["doctor"] + (["--unity-path", unity_path] if unity_path else [])
    code, report = _engine(config, argv, quiet=True)
    if json_out:
        _json_out(report)
        raise typer.Exit(code)
    table = ch.Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Area", no_wrap=True)
    table.add_column("Check", no_wrap=True)
    table.add_column("State", no_wrap=True)
    table.add_column("Detail", overflow="fold")
    for step in (report or {}).get("steps", []):
        area, _, name = step["name"].partition(": ")
        detail = step["detail"] + (f"\n[dim]→ {step['hint']}[/dim]" if step.get("hint") and step["status"] != "passed" else "")
        table.add_row(area, name, _MARKS.get(step["status"], step["status"]), detail)
    ch.console.print(table)
    groups = (report or {}).get("groups", {})
    ch.console.print("  ".join(f"{name}: {'[green]ready[/green]' if ok else '[red]not ready[/red]'}" for name, ok in groups.items()))
    ch.dim(f"Next: {CMD} watch" if groups.get("local build") else f"Fix the local build rows, then: {CMD} doctor")
    raise typer.Exit(code)


@app.command("test", rich_help_panel="Project")
def test(
    config: str = ConfigOpt,
    portable: bool = typer.Option(False, "--portable", help="Skip the tests that need a Unity editor."),
    json_out: bool = JsonOpt,
) -> None:
    """Harness tests, contract checks, engine-free core tests and Unity EditMode tests."""
    _run(config, ["test"] + (["--portable"] if portable else []), json_out)


@app.command("verify", rich_help_panel="Project")
def verify(config: str = ConfigOpt, json_out: bool = JsonOpt) -> None:
    """Portable checks only: no Unity editor, device or credentials needed."""
    _run(config, ["verify", "--ci"], json_out)


@app.command("build", rich_help_panel="Project")
def build(
    config: str = ConfigOpt,
    profile: str = ProfileOpt,
    force: bool = ForceOpt,
    skip_unity_tests: bool = typer.Option(False, "--skip-unity-tests", help="Build without running EditMode tests first."),
    json_out: bool = JsonOpt,
) -> None:
    """Test, then build the APK. Reuses the verified APK when no input changed."""
    argv = _with(["build"], profile=profile, force=force) + (["--skip-unity-tests"] if skip_unity_tests else [])
    _run(config, argv, json_out)


@app.command("metas", rich_help_panel="Project")
def metas(config: str = ConfigOpt) -> None:
    """Create the missing .meta file for every hand-written asset. Existing ones are never rewritten."""
    _run(config, ["metas"])


@app.command("assets", rich_help_panel="Project")
def assets(
    config: str = ConfigOpt,
    resolve: bool = typer.Option(False, "--resolve", help="Rewrite the lock from the want list (asks the source for exact files)."),
    check: bool = typer.Option(False, "--check", help="Only say what is missing; download nothing."),
    verify: bool = typer.Option(False, "--verify", help="Re-hash files that are already present."),
    json_out: bool = JsonOpt,
) -> None:
    """Download the pinned third-party art that is too large for git, verified by size and MD5."""
    argv = ["assets"] + (["--resolve"] if resolve else []) + (["--check"] if check else []) + (["--verify"] if verify else [])
    _run(config, argv, json_out)


@app.command("diagnose", rich_help_panel="Project")
def diagnose(config: str = ConfigOpt, json_out: bool = JsonOpt) -> None:
    """Explain the last run: its first actionable failure, with the log excerpt."""
    _run(config, ["diagnose", "--last"], json_out)


# ---- device ------------------------------------------------------------------------------


@app.command("devices", rich_help_panel="Device")
def devices(
    config: str = ConfigOpt,
    select: str = typer.Option("", "--select", help="Remember this headset for run, watch and smoke."),
    forget: bool = typer.Option(False, "--forget", help="Forget the remembered headset."),
    json_out: bool = JsonOpt,
) -> None:
    """Attached Android devices, and which headset is remembered."""
    from navig_unity.harness import device as D
    from navig_unity.harness.core import HarnessError

    if select or forget:
        _run(config, ["devices"] + (["--select", select] if select else []) + (["--forget"] if forget else []))
    ctx = _context(config)
    try:
        listed = D.list_devices(ctx)
    except HarnessError as exc:
        ch.error(str(exc))
        if exc.hint:
            ch.dim(exc.hint)
        raise typer.Exit(4) from None
    remembered = ctx.local().get("serial")
    if json_out:
        _json_out({"devices": listed, "remembered": remembered})
        return
    if not listed:
        ch.info("No Android devices attached.")
        ch.dim("Connect the headset over USB and accept the USB debugging prompt inside it.")
        return
    table = ch.Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Serial", no_wrap=True)
    table.add_column("State", no_wrap=True)
    table.add_column("Model", overflow="fold")
    table.add_column("Next step", overflow="fold")
    for device in listed:
        if not device["is_quest"]:
            state, step = "[dim]○ not a headset[/dim]", ""
        elif device["state"] != "device":
            state, step = f"[red]✗ {device['state']}[/red]", "accept USB debugging in the headset"
        elif device["serial"] == remembered:
            state, step = "[green]● remembered[/green]", f"{CMD} run"
        else:
            state, step = "[green]● ready[/green]", f"{CMD} devices --select {device['serial']}"
        table.add_row(device["serial"], state, device["model"] or "—", step)
    ch.console.print(table)
    ch.dim(f"Deploy to the remembered headset: {CMD} run" if remembered else "No headset remembered yet: use the Next step of a ready row.")


@app.command("run", rich_help_panel="Device")
def run(config: str = ConfigOpt, profile: str = ProfileOpt, serial: str = SerialOpt, force: bool = ForceOpt, json_out: bool = JsonOpt) -> None:
    """Test, build, install in place (saves kept), launch and smoke-test on the headset."""
    _run(config, _with(["run"], profile=profile, serial=serial, force=force), json_out)


@app.command("watch", rich_help_panel="Device")
def watch(
    config: str = ConfigOpt,
    profile: str = ProfileOpt,
    serial: str = SerialOpt,
    force: bool = ForceOpt,
    build_only: bool = typer.Option(False, "--build-only", help="Never touch a device."),
) -> None:
    """The development loop: build once, then rebuild and redeploy on every change. Ctrl+C stops it."""
    _run(config, _with(["watch"], profile=profile, serial=serial, force=force) + (["--build-only"] if build_only else []))


@app.command("smoke", rich_help_panel="Device")
def smoke(config: str = ConfigOpt, profile: str = ProfileOpt, serial: str = SerialOpt, json_out: bool = JsonOpt) -> None:
    """Launch the last verified APK and check the startup milestones of this very launch."""
    _run(config, _with(["smoke"], profile=profile, serial=serial), json_out)


@app.command("pair", rich_help_panel="Device")
def pair(
    config: str = ConfigOpt,
    serial: str = SerialOpt,
    link: str = typer.Option("", "--link", help="The pairing link from `navig os link`. Omit to be asked without echo."),
) -> None:
    """Hand a `navig os link` pairing link to the app on the headset over USB."""
    _run(config, _with(["pair"], serial=serial) + (["--link", link] if link else []))
