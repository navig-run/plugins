"""
CDP action layer — the single implementation behind both `navig cdp` (CLI) and
the ``cdp_*`` MCP tools.

Every function attaches (or reuses) a live session via
:func:`~navig.browser.session_manager.get_session_manager` and drives the target
through the public :class:`~navig.browser.controller.BrowserController` API. Both
surfaces call these, so there is exactly one code path — no duplication.

Return values are plain JSON-able dicts with an ``ok`` flag, so the CLI can
pretty-print and MCP can hand them straight to the agent.
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
from pathlib import Path
from typing import Any

from navig_browser.session_manager import get_session_manager
from navig_browser._compat import get_logger
from navig_sdk.host import command_name

logger = get_logger("browser.cdp_actions")

# The command a user types for this engine: `navig cdp` inside navig, `navig-browser` on its own.
CDP = command_name("cdp", "navig-browser")


def _no_display() -> bool:
    """True when this host has no usable graphical session (server, container, CI).

    Used to pick headless without being asked, and to refuse an OS screen capture that
    cannot work — the old failure read "OS screenshot failed: X connection failed:
    error 5", which names neither the cause nor the fix.
    """
    if sys.platform == "win32" or sys.platform == "darwin":
        return False
    return not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


async def _bridge(port: int, tab_index: int = 0):
    return await get_session_manager().get(port=port, tab_index=tab_index)


def _no_os_input(port: int) -> dict:
    """No browser to send input to, and OS input was not asked for.

    click/type/key used to fall back to the OS mouse and keyboard on their own: a
    browser that had died, or a mistyped port, sent the text and the Enter into
    whatever desktop window had focus (2026-12-10). Desktop input is now opt-in.
    """
    return {**_no_target(port), "note": "nothing was sent to the desktop — pass --os "
            "(MCP: desktop=true) to use the OS keyboard and mouse instead"}


def _no_target(port: int) -> dict:
    """The refusal every CDP verb shares when nothing is attachable on *port*.

    Attach failures used to escape as the bridge's ``RuntimeError`` and reach the CLI's
    crash handler, so a dead browser reported "💥 unexpected error" plus a crash file for
    what is an ordinary state. Verbs that already used :func:`_try_bridge` returned this
    shape instead; the ones that called :func:`_bridge` directly did not.
    """
    return {"ok": False, "error": f"no CDP target on port {port} — start one with `{CDP} new`"}


async def _try_bridge(port: int, tab_index: int = 0):
    """Return a live bridge, or None if nothing is attachable on *port*."""
    try:
        return await _bridge(port, tab_index)
    except Exception as exc:  # noqa: BLE001 (attach failure → fall back to OS)
        logger.info("[cdp.actions] No CDP target on port %d (%s); OS fallback", port, exc)
        return None


def _os_adapter():
    """Platform desktop-automation adapter (mouse/keyboard), or None."""
    import sys

    try:
        if sys.platform == "win32":
            from navig.adapters.automation.ahk import AHKAdapter

            return AHKAdapter()
        if sys.platform == "linux":
            from navig.adapters.automation.linux import LinuxAdapter

            return LinuxAdapter()
        if sys.platform == "darwin":
            from navig.adapters.automation.macos import MacOSAdapter

            return MacOSAdapter()
    except Exception:  # noqa: BLE001
        return None
    return None


async def _select(bridge, tab: int | None, url: str | None) -> dict | None:
    """Make a specific open tab active before an action, if tab/url is given.

    Returns ``None`` when the action may proceed, or the ``{"ok": False, ...}`` result to
    return instead: a stale ``--tab`` or a ``--url`` that matches nothing must fail the
    action, never let it run against whichever tab happened to be active.
    """
    if tab is None and not url:
        return None
    res = await bridge.switch_to(index=tab, url=url)
    if isinstance(res, dict) and not res.get("ok"):
        return {"ok": False, "error": res.get("error") or "no tab matched the given index/url"}
    return None


# ────────────────────────── discovery / launch (sync core, async wrappers) ──


def targets(ports=None) -> dict:
    """List live CDP endpoints on localhost."""
    from navig_browser import targets as t

    scan = tuple(ports) if ports else t.DEFAULT_SCAN_PORTS
    found = t.discover_targets(scan)
    return {"ok": True, "targets": [x.to_dict() for x in found]}


def _extension_paths(load_extension: str | None) -> list[str]:
    """The absolute folders a ``--load-extension`` value names (validation is in
    :func:`_extension_args`, which callers run first)."""
    if not load_extension:
        return []
    return [os.path.abspath(os.path.expanduser(raw.strip()))
            for raw in load_extension.split(",") if raw.strip()]


# What the browser REALLY installed, read from the page Chrome itself uses to list
# extensions. `null` = this browser has no developerPrivate (cannot tell).
_EXTENSION_PROBE_JS = """new Promise((resolve) => {
  if (!(window.chrome && chrome.developerPrivate)) return resolve(null);
  chrome.developerPrivate.getExtensionsInfo({includeDisabled: true, includeTerminated: true},
    (list) => resolve((list || []).map((e) => ({name: e.name, path: e.path || null}))));
})"""


async def _installed_extensions(port: int, *, timeout: float) -> list[dict] | None:
    """Unpacked extensions the browser on *port* actually has, or None when it can't say."""
    import aiohttp  # noqa: PLC0415 — a core dependency, imported only on this path

    base = f"http://127.0.0.1:{port}"
    deadline = asyncio.get_running_loop().time() + timeout
    budget = aiohttp.ClientTimeout(total=timeout)
    async with aiohttp.ClientSession(timeout=budget) as session:
        async with session.put(f"{base}/json/new?chrome://extensions") as resp:
            if resp.status != 200:
                return None
            info = await resp.json(content_type=None)
        try:
            async with session.ws_connect(info["webSocketDebuggerUrl"], max_msg_size=0) as ws:
                msg_id = 0
                while asyncio.get_running_loop().time() < deadline:
                    msg_id += 1
                    await ws.send_json({"id": msg_id, "method": "Runtime.evaluate", "params": {
                        "expression": _EXTENSION_PROBE_JS, "awaitPromise": True, "returnByValue": True}})
                    while True:
                        reply = await ws.receive_json()
                        if reply.get("id") == msg_id:
                            break
                    value = reply.get("result", {}).get("result", {}).get("value")
                    if value is not None:
                        return value
                    await asyncio.sleep(0.25)  # chrome://extensions still loading
                return None
        finally:
            try:
                async with session.get(f"{base}/json/close/{info['id']}") as resp:
                    await resp.read()
            except Exception:  # noqa: BLE001 — closing our probe tab is best-effort
                pass


def verify_extensions(port: int, wanted: list[str], *, timeout: float = 10.0) -> dict:
    """Did the browser on *port* really load every folder in *wanted*?

    ``verified``: True (all loaded) · False (Chrome is up and lists its extensions, and
    at least one is missing) · None (could not check — no developerPrivate, timeout).
    Runs its own event loop on a short-lived thread, so it is safe to call from sync
    code that may itself be inside a running loop (the MCP tools).
    """
    import threading  # noqa: PLC0415

    out: dict = {}

    def run() -> None:
        try:
            out["list"] = asyncio.run(_installed_extensions(port, timeout=timeout))
        except Exception as exc:  # noqa: BLE001 — reported as "could not check"
            out["error"] = str(exc)

    worker = threading.Thread(target=run, name="navig-ext-verify", daemon=True)
    worker.start()
    worker.join(timeout + 2.0)
    listed = out.get("list")
    if listed is None:
        reason = out.get("error") or ("timed out" if worker.is_alive() else "this browser cannot list extensions")
        return {"verified": None, "loaded": [], "missing": [], "reason": reason}
    norm = lambda p: os.path.normcase(os.path.normpath(p))  # noqa: E731
    have = {norm(e["path"]): e.get("name") or "" for e in listed if e.get("path")}
    loaded = [p for p in wanted if norm(p) in have]
    missing = [p for p in wanted if norm(p) not in have]
    return {"verified": not missing, "loaded": loaded, "missing": missing,
            "names": [have[norm(p)] for p in loaded], "reason": ""}


_EXTENSION_NOT_LOADED_HINT = (
    "Google Chrome 137+ ignores --load-extension. Use Chromium or Chrome for Testing "
    "(navig cdp new --app <path to its chrome.exe> -e …), or an enterprise-unmanaged Chrome "
    "where the switch still works."
)


def _extension_args(load_extension: str | None) -> list[str]:
    """Chrome flags to load unpacked extension(s) for testing/automation.

    Accepts one directory path or a comma-separated list. Also disables all other
    extensions so the loaded one(s) run in isolation (right for a fresh automation
    profile). Raises ValueError with a clear message if a path is missing or has no
    ``manifest.json`` — so a typo fails loudly instead of silently loading nothing.

    Also sets ``--disable-features=DisableLoadExtensionCommandLineSwitch``: Chrome 137+
    ignores ``--load-extension`` on the Stable channel unless that feature is disabled,
    so without it the flag is silently dropped and nothing loads.

    Caveat: an enterprise-managed Chrome ("managed by your organization") can still
    refuse unpacked extensions regardless of these flags — the extension simply never
    appears in ``chrome://extensions`` (count 0). That is a policy limit on the machine,
    not a bug here; use a userscript manager or an unmanaged Chrome to test in that case.
    """
    if not load_extension:
        return []
    paths: list[str] = []
    for raw in load_extension.split(","):
        raw = raw.strip()
        if not raw:
            continue
        p = os.path.abspath(os.path.expanduser(raw))
        if not os.path.isdir(p):
            raise ValueError(f"extension path is not a directory: {p}")
        if not os.path.exists(os.path.join(p, "manifest.json")):
            raise ValueError(f"no manifest.json in extension path: {p}")
        paths.append(p)
    if not paths:
        return []
    joined = ",".join(paths)
    return [
        f"--load-extension={joined}",
        f"--disable-extensions-except={joined}",
        # Chrome 137+ ignores --load-extension on the Stable channel unless this
        # feature is disabled (the switch was gated behind
        # DisableLoadExtensionCommandLineSwitch). Without it the flag is silently
        # dropped and the unpacked extension never loads.
        "--disable-features=DisableLoadExtensionCommandLineSwitch",
    ]


def _window_size_args(window_size: str | None) -> list[str]:
    """Chrome ``--window-size=W,H`` from a ``WxH`` string (e.g. ``"1440x900"``).

    Returns ``[]`` when *window_size* is None/empty. Raises ``ValueError`` with a
    clear message on a malformed value so a typo (``"1440"``, ``"axb"``) fails loudly
    *before* any browser launches, rather than silently launching at the wrong size.

    Why it also matters headless: with ``--headless=new`` the OS window is gone, but
    Chrome still honours ``--window-size`` for the **initial rendering viewport** — so
    a headless screenshot comes out at exactly these dimensions. That is what makes a
    pixel baseline portable across machines (otherwise the shot inherits whatever the
    launcher's default window width happens to be on that box).
    """
    if not window_size:
        return []
    raw = window_size.strip().lower()
    m = re.fullmatch(r"(\d+)\s*x\s*(\d+)", raw)
    if not m:
        raise ValueError(
            f"invalid --window-size {window_size!r}: expected WIDTHxHEIGHT, e.g. 1440x900"
        )
    w, h = int(m.group(1)), int(m.group(2))
    if w <= 0 or h <= 0:
        raise ValueError(
            f"invalid --window-size {window_size!r}: width and height must both be > 0"
        )
    return [f"--window-size={w},{h}"]


def launch(app: str, port: int = 9222, *, force_restart: bool = False,
           user_data_dir: str | None = None, load_extension: str | None = None,
           headless: bool | None = None, context: str = "human") -> dict:
    """Launch a known app (or explicit path) with a debug port.

    When *force_restart* is True and a running instance holds the single-instance
    lock, the existing instance is terminated first (caller must have confirmed).
    *load_extension* loads unpacked Chrome extension(s) in isolation (a folder path,
    or a comma-separated list) — for testing an extension end-to-end over CDP.

    *headless* / *context* work as in :func:`new`. This function had **no** visibility
    control at all, so the MCP ``cdp_launch`` tool could only ever open a window; the
    default *context* is ``"human"`` because `launch` targets an app the operator names
    (and may already be using), while MCP passes ``"agent"``. Note that a headless switch
    is meaningless for the non-browser apps in the known-app table (Discord, Slack,
    VS Code), so it is applied only to actual browsers.
    """
    from navig_browser import targets as t
    from navig_browser.visibility import resolve_headless

    try:
        extra = _extension_args(load_extension)
        headless = resolve_headless(headless, context=context)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    if headless and app in t.BROWSER_APPS:
        extra = [*extra, "--headless=new"]

    # A server has no window to show: launching a visible browser there fails at the X
    # layer with a message the user cannot act on. Decide for them and say so.
    display_note = None
    if app in t.BROWSER_APPS and not headless and _no_display():
        headless = True
        extra = [*extra, "--headless=new"]
        display_note = (
            "this host has no graphical session (no DISPLAY/WAYLAND_DISPLAY) — launched "
            "headless; rerun on a machine with a desktop if you need to watch the window"
        )

    already = t.probe_port(port)
    if already is not None:
        reused = {"ok": True, "relaunched": False, "target": already.to_dict(),
                  "note": f"port {port} already serving CDP"}
        if load_extension:
            # --load-extension only applies at process startup, so the browser already on
            # this port never received it. Succeed only if it happens to have them loaded.
            check = verify_extensions(port, _extension_paths(load_extension))
            reused["extension_check"] = check
            if check["verified"] is not True:
                reused["ok"] = False
                reused["error"] = (
                    f"port {port} is already serving CDP from a browser that was not launched "
                    "with the extension(s); --load-extension only applies at startup. Use a "
                    "free --port, or close that browser first (navig cdp stop --port "
                    f"{port})."
                )
        return reused

    is_known = app in t.known_app_ids()
    # Fail with the CAUSE when there is nothing to launch. A missing browser, a typo and a
    # slow browser all used to produce the same sentence ("did not expose CDP on port 9222"),
    # so a user on a clean host could not tell "never installed" from "still starting".
    # NOTE: on Python 3.13 `os.path.isabs("/nope/chrome.exe")` is False — a rooted path with
    # no drive is drive-relative to Windows — so a separator check decides "this is a path".
    pathy = os.path.isabs(app) or (
        not is_known and any(sep in app for sep in ("/", "\\", os.sep))
    )
    exe = app if pathy else (t.resolve_executable(app) if is_known else None)
    if not exe or not os.path.exists(exe):
        if pathy:
            return {"ok": False, "missing_executable": True, "error": (
                f"{app} does not exist on this machine. Run `{CDP} status` to see what is "
                f"launchable, or point {t.BROWSER_ENV} at the browser binary.")}
        if is_known:
            return {"ok": False, "missing_executable": True, "error": t.explain_missing(app)}
        return {"ok": False, "error": (
            f"{app!r} is not an app NAVIG knows. Launchable apps: "
            f"{', '.join(t.known_app_ids())} — or pass the path to a browser binary.")}
    if is_known and force_restart and t.is_running(app):
        t.terminate_app(app)

    target = t.launch_with_cdp(app, port=port, user_data_dir=user_data_dir, extra_args=extra or None)
    if target is None:
        running = is_known and t.is_running(app)
        return {
            "ok": False,
            "error": (
                f"{app} did not expose CDP on port {port}."
                + (" It is already running — pass force_restart to relaunch it "
                   "with the debug port (this closes the current window)." if running else "")
            ),
        }
    result = {"ok": True, "relaunched": True, "target": target.to_dict()}
    if display_note:
        result["note"] = display_note
    if extra and load_extension:
        # Same honesty rule as `new`, but never close it: `launch` may be the operator's
        # own app (force_restart), so report and let them decide.
        check = verify_extensions(port, _extension_paths(load_extension))
        result["extension_check"] = check
        if check["verified"] is False:
            result["ok"] = False
            result["error"] = (f"{app} is running on port {port} but did not load the extension(s): "
                               f"{', '.join(check['missing'])}. {_EXTENSION_NOT_LOADED_HINT}")
    return result


def new(app: str = "chrome", port: int | None = None, profile: str | None = None,
        load_extension: str | None = None, headless: bool | None = None,
        window_size: str | None = None, context: str = "script") -> dict:
    """Open a **completely fresh, isolated** browser session.

    Always uses its own profile dir and its own debug port, so it never touches
    your everyday browser or the default debug profile.

    Args:
        app: chrome|edge|brave (or a browser executable path).
        port: Debug port; auto-allocated (first free from 9222) when omitted.
        profile: Named persistent profile (reusable). Omit for a throwaway
            session profile that is unique each time.
        load_extension: Unpacked extension folder(s) to load in isolation (a path,
            or a comma-separated list) — for end-to-end testing an extension over CDP.
        headless: Launch without a visible window (``--headless=new``). ``None``
            (default) means "not specified" — :func:`~navig.browser.visibility.resolve_headless`
            decides from *context* and the ``browser.headless`` config. Pass ``True``/``False``
            to force it; an explicit value always wins.
        window_size: Pin the window (and, headless, the rendering viewport) to
            ``"WxH"`` (e.g. ``"1440x900"``) via Chrome ``--window-size=W,H``. None
            (default) keeps Chrome's own default sizing. Malformed input is rejected
            before launch (see :func:`_window_size_args`).
        context: Who is launching — ``"agent"`` (MCP/LLM), ``"script"`` (CLI, cron,
            harness; the default, since a fresh isolated session is an automation
            primitive) or ``"human"``. Only consulted when *headless* is ``None``.
    """
    from navig_browser import targets as t
    from navig_browser.visibility import resolve_headless

    try:
        ext_args = _extension_args(load_extension)
        size_args = _window_size_args(window_size)
        headless = resolve_headless(headless, context=context)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    extra = [*ext_args, *size_args]
    if headless:
        # Same mechanism cdp open / profile_open use for a windowless launch.
        extra.append("--headless=new")

    # A browser with no --port binds an OS-assigned port and reports it from its own
    # profile (port 0): picking a "free" port first raced concurrent `cdp new` calls onto
    # one browser. An explicit --port, and Electron apps, keep the pick-a-port path.
    if port:
        # An explicit port is only ours if nothing holds it. Our browser cannot bind a
        # port another browser serves, yet that port still ANSWERS — so the launch below
        # would report the other browser as this session and record it as ours (`cdp stop`
        # could then aim at it). Refuse instead of adopting someone else's browser.
        if t.probe_port(port, timeout=0.4) is not None:
            return {"ok": False, "port": port,
                    "error": (f"port {port} already serves a debug browser — "
                              "omit --port for an OS-assigned one, or pick another")}
        if not t.port_is_bindable(port):
            return {"ok": False, "port": port,
                    "error": (f"port {port} cannot be bound (in use, or reserved by Windows: "
                              "netsh interface ipv4 show excludedportrange protocol=tcp) — "
                              "omit --port for an OS-assigned one")}
        chosen_port = port
    elif app in t.BROWSER_APPS:
        chosen_port = 0
    else:
        chosen_port = t.find_free_port()
    if chosen_port is None:
        return {"ok": False, "error": "no free debug port available"}
    profile_dir = t.new_session_profile_dir(profile)
    target = t.launch_with_cdp(app, port=chosen_port, user_data_dir=profile_dir, extra_args=extra or None)
    if target is None:
        where = f"on port {chosen_port}" if chosen_port else "(no debug port reported)"
        return {"ok": False, "error": f"could not start a new {app} session {where}"}
    chosen_port = target.port
    result = {
        "ok": True,
        "port": chosen_port,
        "profile": profile_dir,
        "profile_kind": "named" if profile else "throwaway",
        "app": app,
        "headless": headless,
        "target": target.to_dict(),
        "hint": f"target it with --port {chosen_port}",
    }
    if ext_args:
        # Never report a load from the FLAG: branded Chrome 137+ accepts --load-extension
        # and loads nothing (measured on 151: chrome://extensions empty, while this used to
        # print loaded_extension). Ask the browser what it installed.
        check = verify_extensions(chosen_port, _extension_paths(load_extension))
        result["extension_check"] = check
        if check["verified"] is False:
            # A session launched only to test an extension is useless without it; it is
            # ours (fresh profile + port), so close it rather than leave a browser behind.
            stopped = t.stop_launched(chosen_port)
            return {
                "ok": False,
                "error": (f"{app} started but did not load the extension(s): "
                          f"{', '.join(check['missing'])}. {_EXTENSION_NOT_LOADED_HINT}"),
                "port": chosen_port,
                "extension_check": check,
                "stopped": bool(stopped.get("ok")),
            }
        if check["verified"]:
            result["loaded_extension"] = load_extension
    if window_size:
        result["window_size"] = window_size
    return result


def _default_session_port() -> int | None:
    """Which browser do `stop`/`detach` mean when the caller names no port?

    A literal 9222 was fine while `find_free_port()` almost always handed out 9222. It
    no longer does: on a machine whose 9222+ window is RESERVED by Windows the session
    lives on an OS-assigned port, so the old default addressed a browser that was never
    launched — `navig cdp stop` reported "unknown port" for the only session running.

    So consult the registry of what NAVIG actually launched. Exactly one entry is
    unambiguous. With several, keep 9222 when it is one of them (unchanged behaviour)
    and otherwise return None so the caller can list them instead of guessing — closing
    someone's browser is not a recoverable mistake.
    """
    from navig_browser import targets as t  # noqa: PLC0415 — lazy, like every caller here

    launched = {int(p) for p in t.get_launched()}
    if len(launched) > 1:
        # The registry keeps entries for browsers closed outside `cdp stop` (or launches
        # that timed out after being recorded). Counting those picked a dead 9222 over the
        # one live session, or reported ambiguity that was not there. Decide on the live
        # ones; if none answer, fall back to the registry as-is.
        live = {p for p in launched if t.probe_port(p, timeout=0.4) is not None}
        if live:
            launched = live
    if len(launched) == 1:
        return next(iter(launched))
    if not launched or 9222 in launched:
        return 9222
    return None


def _ambiguous_session_error(verb: str) -> dict:
    from navig_browser import targets as t  # noqa: PLC0415

    ports = sorted(int(p) for p in t.get_launched())
    return {
        "ok": False,
        "error": (
            f"several debug browsers are running ({', '.join(map(str, ports))}) — "
            f"name one with --port, or use --all to {verb} every one"
        ),
        "ports": ports,
    }


def stop(port: int | None = None, all_ports: bool = False) -> dict:
    """Close a NAVIG-launched debug browser (disables the debug port).

    Releases the live CDP session first, then terminates exactly the browser NAVIG
    started — it never kills unrelated browsers.

    Two attributed signals keep that promise, and neither is "the tracked PID" on its
    own: the recorded PID is killed only if it is still the process we recorded (it is
    usually a dead launcher whose number may have been recycled), and the sweep of
    processes serving the port selects only those matching our profile dir or the
    executable we launched. Closure is then proven by probing the port.
    """
    from navig_browser import targets as t
    from navig_browser.cdp_runtime import run as _rt
    from navig_browser.session_manager import get_session_manager

    mgr = get_session_manager()
    if all_ports:
        _rt(mgr.release_all())
        return t.stop_all_launched()
    target_port = port or _default_session_port()
    if target_port is None:
        return _ambiguous_session_error("stop")
    _rt(mgr.release(target_port))
    return t.stop_launched(target_port)


def detach(port: int | None = None, all_ports: bool = False) -> dict:
    """Disconnect NAVIG's session but LEAVE the browser running (port stays open)."""
    from navig_browser.cdp_runtime import run as _rt
    from navig_browser.session_manager import get_session_manager

    mgr = get_session_manager()
    if all_ports:
        _rt(mgr.release_all())
        return {"ok": True, "detached": "all"}
    target_port = port or _default_session_port()
    if target_port is None:
        return _ambiguous_session_error("detach")
    _rt(mgr.release(target_port))
    return {"ok": True, "detached": target_port}


def browsers() -> dict:
    """Every debug browser running on this machine, classified.

    A leaked debug browser renders no page (the harness opens its content in a tab it
    then closes), so it shows up as a blank window — or nothing at all when headless.
    Nothing ever looked for them, which is how ~24 once piled up unnoticed. Port
    scanning cannot find them either: `--remote-debugging-port=0` takes an ephemeral
    port nobody knows. Only a process scan sees them.
    """
    from navig_browser import targets as t

    found = t.list_debug_browsers()
    return {
        "ok": True,
        "browsers": found,
        "orphans": sum(1 for b in found if b["kind"] == "orphan"),
        "foreign": sum(1 for b in found if b["kind"] == "foreign"),
    }


def launched() -> dict:
    """List debug browsers NAVIG launched (and whether the port is still live)."""
    from navig_browser import targets as t

    reg = t.get_launched()
    out = []
    for port_str, entry in reg.items():
        port = int(port_str)
        out.append({
            "port": port,
            "app": entry.get("app"),
            "pid": entry.get("pid"),
            "profile": entry.get("user_data_dir"),
            "live": t.probe_port(port, timeout=0.4) is not None,
        })
    return {"ok": True, "launched": out}


# ────────────────────────── named browser profiles ──────────────────────────
#
# Different persistent, logged-in Chrome identities for different projects/cases/
# accounts, each on a STABLE port. See navig.browser.profiles.


def profile_list(include_real: bool = False, app: str = "chrome") -> dict:
    """List NAVIG automation profiles (+ optionally the user's real browser profiles)."""
    from navig_browser import profiles as p
    from navig_browser import targets as t

    effective = p.resolve_active(None)  # explicit pointer, or the sole profile
    active = effective.name if effective else None
    rows = []
    for prof in p.list_profiles():
        rows.append({
            "name": prof.name,
            "active": prof.name == active,
            "port": prof.port,
            "app": prof.app,
            "note": prof.note,
            "project": prof.project,
            "real": prof.real,
            "running": t.probe_port(prof.port, timeout=0.3) is not None,
            "last_used": prof.last_used,
        })
    out = {"ok": True, "active": active, "profiles": rows}
    if include_real:
        out["real_chrome_profiles"] = p.detect_real_chrome_profiles(app)
    return out


def profile_new(name: str, *, app: str = "chrome", note: str = "",
                project: str | None = None, real_directory: str | None = None,
                gmail: str | None = None) -> dict:
    """Create a named profile (automation by default; real-Chrome when *real_directory* is set).

    *gmail* optionally binds a default Gmail account (email) to the profile.
    """
    from navig_browser import profiles as p

    if p.get_profile(name) is not None:
        return {"ok": False, "error": f"profile '{name}' already exists"}
    if real_directory:
        prof = p.create_real_profile(name, real_directory, app=app, note=note, project=project)
        if prof is None:
            return {"ok": False, "error": f"could not find {app} User Data on this machine"}
        if p.get_profile(name) is None:  # write didn't persist (disk full / permissions)
            return {"ok": False, "error": "profile could not be saved (disk full or permissions?)"}
        return {"ok": True, "name": name, "port": prof.port, "app": app, "real": True,
                "profile_directory": real_directory,
                "note": f"real profile '{name}' registered (advanced — quit {app} before opening)"}
    prof = p.create_profile(name, app=app, note=note, project=project)
    if prof is None:  # registry locked: nothing was written (and nothing to dereference)
        return {"ok": False, "error": "profile registry is busy (locked by another navig) — retry"}
    if p.get_profile(name) is None:  # write didn't persist
        return {"ok": False, "error": "profile could not be saved (disk full or permissions?)"}
    if gmail:
        p.set_default_account(name, gmail)
    return {"ok": True, "name": name, "port": prof.port, "app": app,
            "user_data_dir": prof.user_data_dir, "gmail": gmail,
            "note": f"profile '{name}' created on port {prof.port} · open it: {CDP} open {name}"}


def profile_open(name: str, *, headless: bool | None = None,
                 context: str = "human") -> dict:
    """Open (or REUSE if already running) a named profile's browser on its stable port.

    *context* defaults to ``"human"`` because opening a named profile is overwhelmingly a
    person about to log into something — that is the one flow where a window is the point.
    Unattended callers (cron, batch claim jobs) must say ``context="script"``; the Epic
    claim ran on a timer through this function and left a visible browser behind every time.
    """
    from navig_browser import profiles as p
    from navig_browser import targets as t
    from navig_browser.visibility import resolve_headless

    try:
        headless = resolve_headless(headless, context=context)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    prof = p.get_profile(name)
    if prof is None:
        return {"ok": False,
                "error": f"no profile '{name}' — create it: {CDP} profile new {name}"}

    # Reuse if the stable port is already serving CDP (no relaunch, no reopen).
    if t.probe_port(prof.port, timeout=0.4) is not None:
        p.touch_profile(name)
        p.set_active(name)  # opening a profile makes it the one navig do / gmail use
        # `headless` here describes THIS call's resolution, not the running browser — we
        # did not launch it and cannot retro-fit a window onto it. Callers use it only to
        # decide whether to raise the window, which is correct either way.
        return {"ok": True, "reused": True, "name": name, "port": prof.port, "app": prof.app,
                "headless": headless,
                "note": f"profile '{name}' already open on port {prof.port}"}

    # The stable port must still be BINDABLE, not merely idle. Windows reservations move
    # across reboots, so a profile created when its port was free becomes permanently
    # unopenable once a reservation swallows it: bind() fails with PermissionError(13),
    # nothing is listening, netstat shows it free, and the only symptom is a launch that
    # times out. Repair it rather than reporting a mystery — the login lives in
    # user_data_dir, so moving the port costs nothing and recreating the profile would
    # cost the login. Recorded as an incident because a silent self-heal is how the
    # original problem stayed hidden.
    if not t.port_is_bindable(prof.port):
        new_port = p.reallocate_port(name)
        if new_port is None:
            return {"ok": False, "name": name, "port": prof.port,
                    "error": (f"port {prof.port} cannot be bound (reserved by the OS — see "
                              f"`netsh interface ipv4 show excludedportrange protocol=tcp`) "
                              f"and the profile registry could not be updated. Retry, or set "
                              f"a free port by hand.")}
        try:
            # Module-qualified, like approval/manager.py: a bare `record` here would be
            # SHADOWED by this module's own `async def record` (the CDP screen-recorder),
            # which takes (port, out, secs). The gate caught exactly that — as both a
            # discarded coroutine and a call that cannot succeed.
            # And **data, not a positional dict: `incidents.record(event, **data)`.
            from navig.core import incidents as _incidents

            _incidents.record(getattr(_incidents, "PROFILE_PORT_REALLOCATED",
                                      "PROFILE_PORT_REALLOCATED"), profile=name,
                              old_port=prof.port, new_port=new_port)
        except Exception:  # noqa: BLE001 — a health note is not worth failing the open
            pass
        logger.warning("[cdp.profiles] %s: port %d is OS-reserved; moved to %d",
                       name, prof.port, new_port)
        prof = p.get_profile(name) or prof

    # Real profile → preflight: refuse while the real browser holds the profile lock.
    if prof.real and t.is_running(prof.app):
        return {"ok": False, "name": name, "port": prof.port,
                "error": (f"quit {prof.app} first — your real profile is locked by the running "
                          f"browser. (Newest Chrome may also block debugging on the default "
                          f"profile.) Or use an automation profile: {CDP} profile new <name>")}

    # first-run/welcome + search-engine-choice suppression is applied by launch_with_cdp
    # for every browser launch; here we only add the headless switch when asked.
    extra = ["--headless=new"] if headless else []
    if prof.proxy:
        # `cdp profile proxy NAME …` persists this; without it the profile ignored its
        # own proxy. Chrome's switch takes scheme://host:port only (credentials dropped),
        # the same rendering hardened._build_args and system_chrome use.
        from navig_browser.proxy import ProxySpec  # noqa: PLC0415

        extra.append(f"--proxy-server={ProxySpec.from_url(prof.proxy).server}")
    target = t.launch_with_cdp(prof.app, port=prof.port, user_data_dir=prof.user_data_dir,
                               profile_directory=prof.profile_directory, extra_args=extra)
    if target is None:
        return {"ok": False, "name": name, "port": prof.port,
                "error": f"could not open profile '{name}' on port {prof.port}"}
    p.touch_profile(name)
    p.set_active(name)  # opening a profile makes it the one navig do / gmail use
    return {"ok": True, "reused": False, "name": name, "port": prof.port, "app": prof.app,
            "real": prof.real, "target": target.to_dict(), "headless": headless,
            "note": f"profile '{name}' open on port {prof.port}"}


def _dir_size_bytes(path: str) -> int:
    """Total size of *path*, ignoring files that vanish or refuse to be stat'd."""
    total = 0
    for root, _dirs, files in os.walk(path, onerror=lambda _e: None):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                continue  # a file being written, a permission wall — not worth failing over
    return total


def _count_rows(db: Path, sql: str) -> int | None:
    """One count from a browser's own SQLite file, or None when it cannot be read.

    ``immutable`` keeps SQLite from locking the file or writing a journal next to it.
    """
    import sqlite3
    from contextlib import closing

    try:
        uri = f"{db.resolve().as_uri()}?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as con:
            return int(con.execute(sql).fetchone()[0])
    except (sqlite3.Error, OSError, ValueError):
        return None


def saved_state(user_data_dir: str) -> dict:
    """What deleting this profile dir would lose: counts only, never a site name or a value.

    ``holds_logins`` errs towards True. A cookie may or may not be a session, and a file that
    cannot be read is not an empty one, so only a dir with nothing saved says False.
    """
    passwords: int | None = 0
    cookie_sites: int | None = 0
    base = Path(user_data_dir)
    try:
        inner = [d for d in base.iterdir()
                 if d.is_dir() and (d.name == "Default" or d.name.startswith("Profile "))]
    except OSError:
        return {"passwords": None, "cookie_sites": None, "holds_logins": True}
    for prof in inner:
        login_db = prof / "Login Data"
        if login_db.is_file():
            n = _count_rows(login_db, "SELECT COUNT(*) FROM logins WHERE blacklisted_by_user = 0")
            passwords = None if n is None or passwords is None else passwords + n
        # Chrome moved the file into Network/ in 2021; an old profile can still have the first.
        for cookie_db in (prof / "Network" / "Cookies", prof / "Cookies"):
            if cookie_db.is_file():
                n = _count_rows(cookie_db, "SELECT COUNT(DISTINCT host_key) FROM cookies")
                cookie_sites = None if n is None or cookie_sites is None else cookie_sites + n
    return {"passwords": passwords, "cookie_sites": cookie_sites,
            "holds_logins": passwords != 0 or cookie_sites != 0}


def profile_dir_in_use(user_data_dir: str) -> bool:
    """Is a browser open on this dir? For dirs with no registry entry, hence no port to probe.

    Windows Chrome holds ``lockfile`` open with no sharing for as long as it runs. Elsewhere
    ``SingletonLock`` is a symlink to ``<host>-<pid>`` that outlives a crash, so the pid decides.
    """
    lock = os.path.join(user_data_dir, "lockfile")
    if os.path.exists(lock):
        try:
            with open(lock, "rb"):
                pass
        except OSError:
            return True
    if os.name == "nt":  # no SingletonLock there, and os.kill(pid, 0) would send Ctrl+C
        return False
    try:
        pid = int(os.readlink(os.path.join(user_data_dir, "SingletonLock")).rsplit("-", 1)[-1])
    except (OSError, ValueError):
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True  # it exists and belongs to somebody else
    return True


def profile_usage() -> dict:
    """Disk used by browser profiles, newest-used first.

    Reports rather than deletes. Automation profiles are full Chrome user-data dirs — caches,
    service workers, IndexedDB — so they grow without bound and silently: on the machine this
    was written for, ``~/.navig/cdp-profiles`` had reached **12.0 GB**, of which 11.9 GB was
    two named profiles nobody had opened in weeks.
    """
    from navig_browser import profiles as p
    from navig_sdk.host import config_dir

    root = config_dir() / "cdp-profiles"
    named: list[dict] = []
    for prof in p.list_profiles():
        udd = prof.user_data_dir or ""
        if not udd or not os.path.isdir(udd):
            continue
        named.append({
            "name": prof.name,
            "user_data_dir": udd,
            "bytes": _dir_size_bytes(udd),
            "last_used": prof.last_used,
            # A "real" profile points at the operator's ACTUAL Chrome data directory, not a
            # NAVIG-made one. It is reported so the size is honest, and refused everywhere
            # deletion happens — see profile_prune.
            "real": bool(prof.real),
            "running": t_probe_is_live(prof.port),
        })
    named.sort(key=lambda r: r["last_used"] or 0, reverse=True)

    # Directories under named/ that NO registry entry points at. They exist because a
    # profile can be removed from the registry (or the registry rebuilt) without the
    # gigabytes on disk going anywhere. Reporting only registry-backed profiles made the
    # total read ~11.4 GB against 12.0 GB actually on disk — a number that is quietly wrong
    # is worse than no number, because it is the one the operator would act on.
    known_dirs = {os.path.normcase(os.path.normpath(r["user_data_dir"])) for r in named}
    orphans: list[dict] = []
    named_root = root / "named"
    if named_root.is_dir():
        for child in named_root.iterdir():
            if not child.is_dir():
                continue
            if os.path.normcase(os.path.normpath(str(child))) in known_dirs:
                continue
            orphans.append({"name": child.name, "path": str(child),
                            "bytes": _dir_size_bytes(str(child)),
                            "mtime": int(child.stat().st_mtime),
                            "running": profile_dir_in_use(str(child)),
                            **saved_state(str(child))})
    orphans.sort(key=lambda r: r["bytes"], reverse=True)

    sessions_dir = root / "sessions"
    sessions: list[dict] = []
    if sessions_dir.is_dir():
        for child in sessions_dir.iterdir():
            if child.is_dir():
                sessions.append({"path": str(child), "bytes": _dir_size_bytes(str(child)),
                                 "mtime": int(child.stat().st_mtime)})
    sessions.sort(key=lambda r: r["mtime"], reverse=True)

    return {
        "ok": True,
        "root": str(root),
        "named": named,
        "orphans": orphans,
        "sessions": sessions,
        "total_bytes": (sum(r["bytes"] for r in named)
                        + sum(r["bytes"] for r in orphans)
                        + sum(r["bytes"] for r in sessions)),
    }


def t_probe_is_live(port: int) -> bool:
    """Is a browser currently serving CDP on *port*? Never raises."""
    from navig_browser import targets as t

    try:
        return t.probe_port(int(port), timeout=0.3) is not None
    except Exception:  # noqa: BLE001
        return False


def profile_prune(names: list[str] | None = None, *, sessions: bool = True,
                  dry_run: bool = True) -> dict:
    """Delete throwaway session profiles, and named profiles the caller NAMES explicitly.

    Deleting a browser profile destroys logins, so nothing is inferred:

    * **Named profiles are never selected automatically** — only the exact names passed in.
      "Looks unused" is not consent; a research profile untouched for two months may hold
      the one session the operator cannot easily recreate.
    * **A ``real`` profile is refused outright.** Its ``user_data_dir`` points at the
      operator's ACTUAL Chrome data — deleting it would take their real browser's history,
      cookies and passwords with it. There is no flag to override this.
    * **A running profile is refused** — closing and deleting underneath a live browser
      corrupts what is left.
    * Session (throwaway) dirs are swept only when no live browser is using them.

    ``dry_run=True`` (the default) reports exactly what would go, and is what the CLI shows
    before asking.
    """
    import shutil

    from navig_browser import profiles as p
    from navig_sdk.host import config_dir

    usage = profile_usage()
    by_name = {r["name"]: r for r in usage["named"]}
    planned: list[dict] = []
    refused: list[dict] = []

    for name in names or []:
        rec = by_name.get(name)
        if rec is None:
            refused.append({"name": name, "why": "no such profile (or its dir is gone)"})
            continue
        if rec["real"]:
            refused.append({"name": name, "why": "points at your REAL Chrome data — refused"})
            continue
        if rec["running"]:
            refused.append({"name": name, "why": "currently running — close it first "
                                                 f"({CDP} profile close {name})"})
            continue
        planned.append({"kind": "named", "name": name, "path": rec["user_data_dir"],
                        "bytes": rec["bytes"]})

    # An orphan dir may also be named explicitly. It has no registry entry, so there is no
    # `real` flag to consult — but a real profile is always registry-backed by construction
    # (the flag only exists there), so an orphan under cdp-profiles/named is NAVIG-made.
    by_orphan = {r["name"]: r for r in usage.get("orphans", [])}
    for name in names or []:
        if name in by_name or name not in by_orphan:
            continue
        rec = by_orphan[name]
        refused[:] = [r for r in refused if r.get("name") != name]  # it does exist after all
        if rec.get("running"):
            refused.append({"name": name, "why": "a browser is open on it — close that first"})
            continue
        planned.append({"kind": "orphan", "name": name, "path": rec["path"],
                        "bytes": rec["bytes"], "passwords": rec.get("passwords"),
                        "cookie_sites": rec.get("cookie_sites"),
                        "holds_logins": rec.get("holds_logins", True)})

    if sessions:
        live_dirs = {
            str(e.get("user_data_dir") or "").lower()
            for e in _launched_entries()
        }
        for rec in usage["sessions"]:
            if rec["path"].lower() in live_dirs:
                refused.append({"path": rec["path"], "why": "a launched browser is using it"})
                continue
            planned.append({"kind": "session", "path": rec["path"], "bytes": rec["bytes"]})

    freed = 0
    deleted: list[str] = []
    errors: list[str] = []
    if not dry_run:
        for item in planned:
            try:
                shutil.rmtree(item["path"])
            except OSError as exc:
                errors.append(f"{item['path']}: {exc}")
                continue
            freed += item["bytes"]
            deleted.append(item["path"])
            if item["kind"] == "named":
                try:
                    p.remove_profile(item["name"])
                except Exception as exc:  # noqa: BLE001 — the bytes are already gone
                    errors.append(f"registry entry for {item['name']}: {exc}")

    return {"ok": not errors, "dry_run": dry_run, "planned": planned, "refused": refused,
            "deleted": deleted, "freed_bytes": freed, "errors": errors,
            "root": str(config_dir() / "cdp-profiles")}


# Directories inside a Chrome user-data-dir that Chrome REBUILDS on demand. Deleting them
# loses nothing a person did: no cookie, login, saved password, bookmark, history entry,
# extension, or site setting lives in any of these. Measured on the operator's machine
# (2026-09-15): `OptGuideOnDeviceModel` alone was 4,072 MB in EACH of two profiles — the same
# on-device AI model, downloaded twice — against 6 MB and 1 MB of actual login state.
# Relative to the user-data-dir; `Default/` is Chrome's profile-within-the-dir.
_REGENERABLE_DIRS: tuple[str, ...] = (
    "OptGuideOnDeviceModel",                 # Gemini Nano (~4 GB); see CHROMIUM_DISABLED_FEATURES
    "OptGuideOnDeviceClassifierModel",       # its ~120 MB companion
    "OptGuidePredictionModels",
    "extensions_crx_cache",
    "component_crx_cache",
    "GrShaderCache",
    "ShaderCache",
    "GraphiteDawnCache",
    "Default/Cache",
    "Default/Code Cache",
    "Default/GPUCache",
    "Default/DawnCache",
    "Default/DawnGraphiteCache",
    "Default/DawnWebGPUCache",
    "Default/Service Worker/ScriptCache",
)


def profile_vacuum(names: list[str] | None = None, *, all_profiles: bool = False,
                   dry_run: bool = True) -> dict:
    """Delete REGENERABLE data inside named profiles — caches and Chrome's on-device AI
    model — and keep every login.

    This is the safe complement to :func:`profile_prune`. Prune deletes a profile (and its
    logins) and therefore never selects one on its own; vacuum deletes only what Chrome
    rebuilds, so ``--all`` is fine. What is never touched: ``Cookies``, ``Login Data``,
    ``Web Data``, ``Preferences``, ``Local Storage``, ``Session Storage``, ``IndexedDB``,
    ``Extensions``, ``History``, ``Bookmarks``, ``Local State``, and Service Worker
    ``CacheStorage`` (origin-managed; a PWA's offline copy may exist nowhere else) — none is in
    ``_REGENERABLE_DIRS``, and the list is an allowlist of paths to remove, not a denylist.

    * A ``real`` profile (the operator's actual Chrome data) is refused — it is very likely
      running, and touching the operator's own browser is a line this module never crosses.
    * A running profile is refused — Chrome holds cache files open; deleting under it
      corrupts what is left. Close it first.
    ``dry_run=True`` (the default) reports what would go, per directory.
    """
    import shutil

    from navig_sdk.host import config_dir

    usage = profile_usage()
    by_name = {r["name"]: r for r in usage["named"]}
    wanted = list(by_name) if all_profiles else list(names or [])

    planned: list[dict] = []
    refused: list[dict] = []
    for name in wanted:
        rec = by_name.get(name)
        if rec is None:
            refused.append({"name": name, "why": "no such profile (or its dir is gone)"})
            continue
        if rec["real"]:
            refused.append({"name": name, "why": "points at your REAL Chrome data — refused"})
            continue
        if rec["running"]:
            refused.append({"name": name, "why": "currently running — close it first "
                                                 f"({CDP} profile close {name})"})
            continue
        udd = rec["user_data_dir"]
        for rel in _REGENERABLE_DIRS:
            path = os.path.join(udd, *rel.split("/"))
            if not os.path.isdir(path):
                continue
            size = _dir_size_bytes(path)
            if size == 0:
                continue
            planned.append({"name": name, "rel": rel, "path": path, "bytes": size})

    freed = 0
    deleted: list[str] = []
    errors: list[str] = []
    if not dry_run:
        for item in planned:
            try:
                shutil.rmtree(item["path"])
            except OSError as exc:
                errors.append(f"{item['path']}: {exc}")
                continue
            freed += item["bytes"]
            deleted.append(item["path"])

    per_profile: dict[str, int] = {}
    for item in planned:
        per_profile[item["name"]] = per_profile.get(item["name"], 0) + item["bytes"]

    return {"ok": not errors, "dry_run": dry_run, "planned": planned, "refused": refused,
            "per_profile": per_profile, "deleted": deleted, "freed_bytes": freed,
            "errors": errors, "root": str(config_dir() / "cdp-profiles")}


def regenerable_bytes(user_data_dir: str) -> int:
    """How much of *user_data_dir* is regenerable (see ``_REGENERABLE_DIRS``) — for the
    usage report's reclaim hint. Costs a walk of those subdirs only."""
    total = 0
    for rel in _REGENERABLE_DIRS:
        path = os.path.join(user_data_dir, *rel.split("/"))
        if os.path.isdir(path):
            total += _dir_size_bytes(path)
    return total


def _launched_entries() -> list[dict]:
    from navig_browser import targets as t

    return [e for e in t.get_launched().values() if isinstance(e, dict)]


def profile_use(name: str) -> dict:
    """Set the active profile (subsequent `navig do` / `cdp` default to it)."""
    from navig_browser import profiles as p

    if p.get_profile(name) is None:
        return {"ok": False, "error": f"no profile '{name}' — create it: {CDP} profile new {name}"}
    if not p.set_active(name):  # exists but the write failed
        return {"ok": False, "error": "could not persist the active pointer (disk full or permissions?)"}
    return {"ok": True, "active": name, "note": f"active profile → {name}"}


def profile_close(name: str | None = None, all_profiles: bool = False) -> dict:
    """Close a running profile's browser (by its stable port), or all of them."""
    from navig_browser import profiles as p

    if all_profiles:
        closed = [prof.name for prof in p.list_profiles() if stop(port=prof.port).get("ok")]
        return {"ok": True, "closed": closed,
                "note": (f"closed: {', '.join(closed)}" if closed
                         else "no NAVIG-launched profiles were running")}
    if not name:
        return {"ok": False, "error": "give a profile name or --all"}
    prof = p.get_profile(name)
    if prof is None:
        return {"ok": False, "error": f"no profile '{name}'"}
    r = stop(port=prof.port)
    return {"ok": True, "name": name,
            "note": f"closed '{name}'" if r.get("ok") else f"'{name}' was not a NAVIG-launched browser"}


def profile_remove(name: str, *, delete_data: bool = False) -> dict:
    """Remove a profile from the registry (closing it first); optionally delete its on-disk data."""
    import shutil

    from navig_browser import profiles as p
    from navig_browser import targets as t

    prof = p.get_profile(name)
    if prof is None:
        return {"ok": False, "error": f"no profile '{name}'"}
    stop(port=prof.port)  # best-effort close
    p.remove_profile(name)
    deleted = False
    if delete_data and not prof.real and prof.user_data_dir:
        # Never rmtree a profile whose browser is still up — Windows locks the files
        # and a half-deleted profile results. Refuse if the port is still live.
        if t.probe_port(prof.port, timeout=0.3) is not None:
            return {"ok": True, "removed": name, "data_deleted": False,
                    "note": f"removed '{name}' from the registry — its browser is still running, "
                            f"so on-disk data was NOT deleted (close it, then re-run with --delete-data)"}
        try:
            shutil.rmtree(prof.user_data_dir, ignore_errors=True)
            deleted = True
        except Exception:  # noqa: BLE001
            pass
    return {"ok": True, "removed": name, "data_deleted": deleted,
            "note": f"removed profile '{name}'" + (" (data deleted)" if deleted else "")}


# ────────────────────────── page actions ──────────────────────────


async def snapshot(port: int = 9222, tab: int | None = None, url: str | None = None) -> dict:
    """Accessibility snapshot with numeric refs for element selection."""
    b = await _try_bridge(port)
    if b is None:
        return _no_target(port)
    if (err := await _select(b, tab, url)) is not None:
        return err
    text, ref_map = await b.get_a11y_snapshot_with_refs()
    refs = [
        {"ref": rid, "role": node.get("role", ""), "name": node.get("name", "")}
        for rid, node in ref_map.items()
    ]
    return {"ok": True, "active_url": b._page.url if b._page else None, "snapshot": text, "refs": refs}


async def record(port: int = 9222, out: str | None = None, secs: float = 5.0,
                 width: int | None = None, height: int | None = None,
                 fps: int = 30, quality: int = 90,
                 tab: int | None = None, url: str | None = None) -> dict:
    """Record the attached page to an mp4 — the moving-picture sibling of `screenshot`.

    Uses CDP's screencast, which pushes a frame whenever the page paints. That means the
    frames arrive at a *variable* rate (a burst during an animation, almost nothing while
    static), so their real timestamps are carried through to the encoder rather than
    assumed — see :func:`navig.media.video_edit.from_frames`.

    ⚠ Every frame must be acknowledged. Chrome stops after a couple of unacknowledged
    frames, which looks exactly like "the page had nothing to draw" rather than a
    protocol mistake.
    """
    import asyncio
    import base64 as _b64
    import tempfile
    from pathlib import Path

    from navig_browser._compat import spawn
    from navig_media_core.media.video_edit import VideoEditError, from_frames
    from navig_sdk.host import media_dir

    if secs <= 0:
        return {"ok": False, "error": "--secs must be greater than 0"}

    bridge = await _try_bridge(port)
    if bridge is None:
        return {
            "ok": False,
            "error": f"no CDP target on port {port} — start one with `{CDP} new`",
        }
    if (err := await _select(bridge, tab, url)) is not None:
        return err
    page = getattr(bridge, "page", None)
    if page is None:
        return {"ok": False, "error": "the CDP bridge has no live page to record"}

    if width and height:
        # A headless window of WxH has a SMALLER viewport — measured: `--window-size
        # 1080x1920` gives 1062x1824, the scrollbar and window frame come off it — so a page
        # laid out for the frame was filmed cropped on two sides and then scaled up to fill
        # it. Pin the viewport to the frame for the length of the recording.
        try:
            await page.set_viewport_size({"width": int(width), "height": int(height)})
        except Exception as exc:  # noqa: BLE001 — record what we can, but say the frame is off
            logger.warning("[cdp.record] could not pin the viewport to %sx%s: %s", width, height, exc)

    captured: list[tuple[float, bytes]] = []
    session = await page.context.new_cdp_session(page)

    async def _ack(session_id) -> None:
        try:
            await session.send("Page.screencastFrameAck", {"sessionId": session_id})
        except Exception:  # noqa: BLE001 — the stream is ending; a lost ack is harmless
            pass

    def _on_frame(params: dict) -> None:
        try:
            captured.append((
                float(params["metadata"]["timestamp"]),
                _b64.b64decode(params["data"]),
            ))
        except (KeyError, TypeError, ValueError):
            return
        finally:
            # Ack even a frame we failed to decode, or the stream stalls entirely.
            #
            # `spawn`, not `loop.create_task`: asyncio holds only a WEAK reference to a
            # task, so a bare create_task can be garbage-collected before it runs. Losing
            # an ack is not a cosmetic loss — it is exactly the stall this ack exists to
            # prevent, and it would present as "the page stopped painting".
            session_id = params.get("sessionId")
            if session_id is not None:
                spawn(_ack(session_id), name="cdp-screencast-ack")

    options: dict = {"format": "jpeg", "quality": quality, "everyNthFrame": 1}
    if width:
        options["maxWidth"] = int(width)
    if height:
        options["maxHeight"] = int(height)

    session.on("Page.screencastFrame", _on_frame)
    try:
        await session.send("Page.startScreencast", options)
        await asyncio.sleep(secs)
        await session.send("Page.stopScreencast")
        # Frames already in flight land after stopScreencast returns.
        await asyncio.sleep(0.25)
    finally:
        try:
            await session.detach()
        except Exception:  # noqa: BLE001 — the page may already be gone
            pass

    if not captured:
        return {
            "ok": False,
            "error": "the page produced no frames — it may be backgrounded or blank "
                     "(a minimised or occluded window stops painting)",
        }

    captured.sort(key=lambda item: item[0])
    target = Path(out) if out else media_dir("videos") / "cdp_record.mp4"
    if target.suffix.lower() != ".mp4":
        target = target.with_suffix(".mp4")

    with tempfile.TemporaryDirectory(prefix="navig-cast-") as tmp:
        work = Path(tmp)
        pairs: list[tuple[Path, float]] = []
        spanned = 0.0
        for i, (stamp, blob) in enumerate(captured):
            frame_path = work / f"f{i:06d}.jpg"
            frame_path.write_bytes(blob)
            if i + 1 < len(captured):
                gap = max(captured[i + 1][0] - stamp, 0.0)
                spanned += gap
                pairs.append((frame_path, gap))
            else:
                # The last frame is HELD to the end of the requested window rather than
                # given a single tick. A page only emits a frame when it paints, so a
                # static one goes quiet after its first burst — and measuring only the
                # span between frames would then return a fraction of a second of video
                # for a multi-second request. That silently desynchronises anything cut
                # against it (measured: 0.27s of picture for 6.69s of narration).
                pairs.append((frame_path, max(secs - spanned, 1.0 / fps)))
        try:
            result = from_frames(pairs, target, fps=fps, width=width, height=height)
        except (VideoEditError, ValueError) as exc:
            return {"ok": False, "error": str(exc)}

    return {
        "ok": True, "via": "cdp-screencast", "path": str(result.path),
        "frames": len(captured), "seconds": round(result.duration_s, 3),
        "width": result.width, "height": result.height,
    }


async def record_stepped(port: int = 9222, url: str = "", out: str | None = None,
                         secs: float = 5.0, width: int = 1080, height: int = 1920,
                         fps: int = 30, quality: int = 92,
                         seek: str = "window.__stage.seek({t})",
                         ready: str = "document.body.dataset.ready === '1'") -> dict:
    """Render a page that is a function of time to an mp4, one exact frame per tick.

    :func:`record` films whatever the page paints in real time: its first frame lands only
    once navigation has returned, so the opening of an animation is already gone, and its
    rate follows the machine — fine idle (measured ~45 frames/s at 1080x1920), but nothing
    guarantees it under load. A page that can draw any instant on demand does not need
    filming: navigate, then for every ``1/fps`` evaluate ``seek`` with ``{t}`` filled in and
    screenshot. Slower than real time, starts at exactly t=0, identical on every run.

    ``seek`` may return a promise; it is awaited before the frame is taken.
    """
    import asyncio
    import tempfile
    from pathlib import Path

    from navig_media_core.media.video_edit import VideoEditError, from_frames
    from navig_sdk.host import media_dir

    if secs <= 0:
        return {"ok": False, "error": "secs must be greater than 0"}
    bridge = await _try_bridge(port)
    page = getattr(bridge, "page", None) if bridge is not None else None
    if page is None:
        return {"ok": False, "error": f"no CDP target on port {port} — start one with `{CDP} new`"}

    try:
        await page.set_viewport_size({"width": int(width), "height": int(height)})
        await page.goto(url)
        for _ in range(100):  # ~10s for fonts and layout, then render with what loaded
            if await page.evaluate(f"() => !!({ready})"):
                break
            await asyncio.sleep(0.1)
    except Exception as exc:  # noqa: BLE001 — navigation/viewport errors carry the reason
        return {"ok": False, "error": f"could not open {url}: {exc}"}

    count = max(1, round(secs * fps))
    target = Path(out) if out else media_dir("videos") / "cdp_record.mp4"
    if target.suffix.lower() != ".mp4":
        target = target.with_suffix(".mp4")
    with tempfile.TemporaryDirectory(prefix="navig-step-") as tmp:
        work = Path(tmp)
        pairs: list[tuple[Path, float]] = []
        try:
            for i in range(count):
                t = i / fps
                await page.evaluate(f"async () => {{ await ({seek.replace('{t}', repr(round(t, 6)))}); }}")
                frame = work / f"f{i:06d}.jpg"
                await page.screenshot(path=str(frame), type="jpeg", quality=quality)
                pairs.append((frame, 1.0 / fps))
        except Exception as exc:  # noqa: BLE001 — a page error mid-render is a failed render
            return {"ok": False, "error": f"frame {len(pairs)} of {count}: {exc}"}
        try:
            result = from_frames(pairs, target, fps=fps, width=width, height=height)
        except (VideoEditError, ValueError) as exc:
            return {"ok": False, "error": str(exc)}
    return {
        "ok": True, "via": "cdp-stepped", "path": str(result.path), "frames": count,
        "seconds": round(result.duration_s, 3), "width": result.width, "height": result.height,
    }


async def screenshot(port: int = 9222, out: str | None = None,
                     full_page: bool = False, as_base64: bool = False,
                     tab: int | None = None, url: str | None = None,
                     allow_desktop: bool = False) -> dict:
    """Capture the current page — to a file (default) or as base64.

    No CDP target → an error and NOTHING captured, unless ``allow_desktop`` asks for the
    full-screen OS capture. It used to fall back on its own: a browser that had died between
    two calls turned "screenshot the test page" into a picture of the operator's whole
    desktop, every private window on it, written to the requested file with ``ok: True``
    (2026-12-10). A warning after the fact does not undo a capture.

    With ``allow_desktop`` the fallback still SAYS SO.
    The fallback result carries ``fallback: True`` and a ``note`` naming what was captured,
    because a desktop capture handed back as "the page" is a phantom success: a pixel
    harness diffed two 7282x4320 desktop shots against 1422x804 page baselines and
    reported *size mismatch* (#1515), and a blanket recapture once BAKED one in as a
    baseline (#1231) — the attach had blipped for one call, the browser was fine, and the
    only signal was ``via`` in ``--json`` output nobody read. A desktop shot also contains
    every other window on the screen, which is not what a caller asking for a page gets to
    receive silently.
    """
    b = await _try_bridge(port)
    if b is not None:
        if (err := await _select(b, tab, url)) is not None:
            return err
        if as_base64:
            return {"ok": True, "via": "cdp", "base64": await b.screenshot_base64()}
        path = await b.screenshot(name=out, full_page=full_page)
        return {"ok": True, "via": "cdp", "path": path}
    if not allow_desktop:
        return {"ok": False, "error": (
            f"no CDP target on port {port} — nothing was captured. Start a browser "
            f"(`{CDP} new`), or pass --desktop to capture the whole screen (every window on it).")}
    # OS fallback — full-screen capture, opted into and flagged as such.
    if _no_display():
        return {"ok": False, "error": (
            f"no CDP target on port {port} and this host has no display to capture, so the "
            f"OS fallback cannot work. Start a browser first: `{CDP} launch chrome` "
            f"(headless on this host) or `{CDP} new --headless`.")}
    fallback_note = (
        f"no CDP target on port {port} — captured the FULL SCREEN (every window on the "
        "desktop), not a page; retry once the browser is attachable if you wanted the page"
    )
    try:
        import base64 as _b64
        import io
        from datetime import datetime
        from pathlib import Path

        from navig.adapters.automation.screenshot import capture_full_screen
        from navig_sdk.host import config_dir

        img, backend = capture_full_screen()
        if as_base64:
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            return {"ok": True, "via": "os-automation", "backend": backend, "fallback": True,
                    "note": fallback_note,
                    "base64": _b64.b64encode(buf.getvalue()).decode()}
        name = out or f"cdp_screen_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
        if not name.endswith(".png"):
            name += ".png"
        dest = Path(config_dir()) / "screenshots"
        dest.mkdir(parents=True, exist_ok=True)
        path = str(dest / name)
        img.save(path)
        return {"ok": True, "via": "os-automation", "backend": backend, "fallback": True,
                "note": fallback_note, "path": path}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"no CDP target and OS screenshot failed: {exc}"}


async def click(port: int = 9222, ref: int | None = None,
                x: float | None = None, y: float | None = None,
                button: str = "left", tab: int | None = None, url: str | None = None,
                allow_os: bool = False) -> dict:
    """Click by a11y ref, or at viewport/screen coordinates (x, y).

    Ref clicks require CDP. With no CDP target, coordinate clicks use the OS
    mouse only when ``allow_os`` asks for it.
    """
    b = await _try_bridge(port)
    if b is not None:
        if (err := await _select(b, tab, url)) is not None:
            return err
        if ref is not None:
            _text, ref_map = await b.get_a11y_snapshot_with_refs()
            result = await b.click_by_ref(ref, ref_map)
            return {"ok": bool(result.get("ok")), "via": "cdp", **result}
        if x is not None and y is not None:
            await b.click_xy(x, y, button=button)
            return {"ok": True, "via": "cdp", "clicked": {"x": x, "y": y, "button": button}}
        return {"ok": False, "error": "provide either ref or (x, y)"}
    # OS fallback (coordinates only).
    if ref is not None:
        return {"ok": False, "error": "ref click requires an attached CDP target"}
    if x is None or y is None:
        return {"ok": False, "error": "provide either ref or (x, y)"}
    if not allow_os:
        return _no_os_input(port)
    adapter = _os_adapter()
    if adapter is None:
        return {"ok": False, "error": "no CDP target and no OS automation adapter"}
    res = adapter.click(int(x), int(y), button=button)
    return {"ok": bool(getattr(res, "success", False)), "via": "os-automation",
            "clicked": {"x": x, "y": y, "button": button}}


async def type_text(port: int = 9222, text: str = "", tab: int | None = None,
                    url: str | None = None, allow_os: bool = False) -> dict:
    """Type text into the focused element (CDP), or — only with ``allow_os`` — the OS keyboard."""
    b = await _try_bridge(port)
    if b is not None:
        if (err := await _select(b, tab, url)) is not None:
            return err
        await b._page.keyboard.type(text)  # noqa: SLF001 (same-package public intent)
        return {"ok": True, "via": "cdp", "typed": len(text)}
    if not allow_os:
        return _no_os_input(port)
    adapter = _os_adapter()
    if adapter is None:
        return {"ok": False, "error": "no CDP target and no OS automation adapter"}
    res = adapter.type_text(text)
    return {"ok": bool(getattr(res, "success", False)), "via": "os-automation", "typed": len(text)}


async def key(port: int = 9222, combo: str = "Enter", tab: int | None = None,
              url: str | None = None, allow_os: bool = False) -> dict:
    """Press a key / combination (CDP), or — only with ``allow_os`` — the OS keyboard."""
    b = await _try_bridge(port)
    if b is not None:
        if (err := await _select(b, tab, url)) is not None:
            return err
        await b.key_press(combo)
        return {"ok": True, "via": "cdp", "key": combo}
    if not allow_os:
        return _no_os_input(port)
    adapter = _os_adapter()
    if adapter is None or not hasattr(adapter, "send_keys"):
        return {"ok": False, "error": "no CDP target and no OS automation adapter"}
    res = adapter.send_keys(combo)
    return {"ok": bool(getattr(res, "success", False)), "via": "os-automation", "key": combo}


async def upload(port: int = 9222, selector: str = "input[type=file]",
                 paths: list[str] | str | None = None, tab: int | None = None,
                 url: str | None = None) -> dict:
    """Attach local files to a file input in the attached page.

    There is no OS-level fallback: a file chooser cannot be driven reliably from
    outside the page, so an unattached target is a refusal rather than a guess.
    Every path must be an existing regular file, so a typo can never look like a
    successful upload.
    """
    from pathlib import Path

    wanted = [paths] if isinstance(paths, str) else list(paths or [])
    if not wanted:
        return {"ok": False, "error": "no files given"}
    resolved: list[str] = []
    missing: list[str] = []
    for raw in wanted:
        candidate = Path(str(raw)).expanduser()
        if candidate.is_file():
            resolved.append(str(candidate.resolve()))
        else:
            missing.append(str(raw))
    if missing:
        return {"ok": False, "error": f"file(s) not found: {', '.join(missing[:5])}"}
    if not selector:
        return {"ok": False, "error": "a file input selector is required"}
    b = await _try_bridge(port)
    if b is None:
        return {"ok": False, "error": "no attached CDP target; file upload needs a live page"}
    if (err := await _select(b, tab, url)) is not None:
        return err
    await b._page.set_input_files(selector, resolved)  # noqa: SLF001 (same-package public intent)
    return {"ok": True, "via": "cdp", "selector": selector, "files": resolved}


# ─────────────────────────────── downloads ──────────────────────────────

#: Types a page can hand over that run code when opened. Saved like any other file, but
#: flagged so a caller never opens one by reflex.
_RISKY_DOWNLOAD_SUFFIXES = frozenset({
    ".exe", ".msi", ".bat", ".cmd", ".com", ".scr", ".ps1", ".vbs", ".js", ".jse", ".wsf",
    ".jar", ".lnk", ".dll", ".hta", ".reg", ".apk", ".dmg", ".pkg", ".sh",
})
_DEFAULT_MAX_DOWNLOAD_BYTES = 100 * 1024 * 1024


class _DownloadTriggerFailed(Exception):
    """The element that should have started the download could not be clicked."""

    def __init__(self, detail: dict) -> None:
        super().__init__(str(detail.get("error") or "trigger failed"))
        self.detail = detail


def _safe_download_name(suggested: str) -> str:
    """A file name a page chose, made safe to write: no folders, no reserved characters.

    The server picks ``suggested_filename``; ``..\\..\\x.exe`` must land as a plain
    name inside the chosen folder, never outside it.
    """
    from pathlib import PurePosixPath, PureWindowsPath

    text = str(suggested or "")
    name = PurePosixPath(PureWindowsPath(text).name).name  # drop either separator style
    name = re.sub(r'[\x00-\x1f<>:"/\\|?*]', "_", name).strip(" .")
    return name[:150] or "download"


def _unique_path(directory, name: str):
    """``directory/name``, or ``name (2).ext`` when that exists — never overwrites."""
    from pathlib import Path

    target = Path(directory) / name
    stem, suffix = target.stem, target.suffix
    counter = 2
    while target.exists():
        target = Path(directory) / f"{stem} ({counter}){suffix}"
        counter += 1
    return target


def _redact_source(url: str) -> str:
    """Where a file came from, without the query string or fragment (they carry tokens)."""
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(str(url or ""))
    except ValueError:
        return ""
    if not parts.scheme or not parts.netloc:
        return ""
    return f"{parts.scheme}://{parts.netloc}{parts.path}"


async def download(port: int = 9222, ref: int | None = None, selector: str | None = None,
                   out_dir: str | None = None, timeout: float = 30.0,
                   max_bytes: int = _DEFAULT_MAX_DOWNLOAD_BYTES, tab: int | None = None,
                   url: str | None = None) -> dict:
    """Capture a file download from the attached page and save it to disk.

    A bare automation browser cannot hand a download to its caller: the click starts it,
    nothing collects it, and the file is lost (or lands wherever Chrome's profile points).
    This waits for the page's download event, so the caller names the trigger and gets the
    saved path back with a size and a SHA-256 to verify it.

    The trigger is one of: an a11y ``ref`` (from ``snapshot``), a CSS ``selector``, or
    neither — then it waits for a download the operator starts by hand within *timeout*.

    The file lands in *out_dir* (default ``<config>/downloads``) under a sanitised name that
    never overwrites an existing file. Over *max_bytes* it is deleted and refused. Nothing is
    opened or executed; a code-bearing type is flagged ``risky_type`` instead of blocked.
    """
    from pathlib import Path

    if ref is not None and selector:
        return {"ok": False, "error": "give a ref or a selector, not both"}
    if selector is not None and not str(selector).strip():
        return {"ok": False, "error": "the selector is empty"}
    if timeout <= 0:
        return {"ok": False, "error": "the timeout must be positive"}
    if max_bytes <= 0:
        return {"ok": False, "error": "max_bytes must be positive"}

    b = await _try_bridge(port)
    if b is None:
        return _no_target(port)
    await _select(b, tab, url)

    from navig_sdk.host import config_dir

    directory = Path(out_dir).expanduser() if out_dir else Path(config_dir()) / "downloads"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            os.chmod(directory, 0o700)
    except OSError as exc:
        return {"ok": False, "error": f"cannot use {directory}: {exc}"}

    page = b._page  # noqa: SLF001 (same-package public intent)
    try:
        async with page.expect_download(timeout=int(timeout * 1000)) as waiting:
            if ref is not None:
                _text, ref_map = await b.get_a11y_snapshot_with_refs()
                clicked = await b.click_by_ref(ref, ref_map)
                if not clicked.get("ok"):
                    raise _DownloadTriggerFailed(clicked)
            elif selector:
                try:
                    await page.click(str(selector), timeout=int(min(timeout, 10.0) * 1000))
                except Exception as exc:  # noqa: BLE001 (a bad selector is a result)
                    first_line = (str(exc).splitlines() or [type(exc).__name__])[0]
                    raise _DownloadTriggerFailed({"error": first_line[:200]}) from exc
        started = await waiting.value
    except _DownloadTriggerFailed as exc:
        return {"ok": False, "via": "cdp", **exc.detail}
    except Exception as exc:  # noqa: BLE001
        if type(exc).__name__ == "TimeoutError":
            how = "the click started none" if (ref is not None or selector) else "none was started"
            return {"ok": False, "via": "cdp",
                    "error": f"no download began within {timeout:g}s ({how})"}
        return {"ok": False, "via": "cdp", "error": f"download failed: {str(exc)[:200]}"}

    failure = await started.failure()
    if failure:
        return {"ok": False, "via": "cdp", "error": f"the browser reported: {failure}"}

    name = _safe_download_name(started.suggested_filename)
    target = _unique_path(directory, name)
    await started.save_as(str(target))

    import hashlib

    size = target.stat().st_size
    if size > max_bytes:
        target.unlink(missing_ok=True)
        return {"ok": False, "via": "cdp",
                "error": f"{name} is {size} bytes, over the {max_bytes}-byte limit; deleted"}
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    return {
        "ok": True, "via": "cdp", "path": str(target), "filename": target.name,
        "bytes": size, "sha256": digest, "source": _redact_source(started.url),
        "risky_type": target.suffix.lower() in _RISKY_DOWNLOAD_SUFFIXES,
    }


async def scroll(port: int = 9222, delta_y: float = 300, delta_x: float = 0,
                 tab: int | None = None, url: str | None = None) -> dict:
    """Scroll by a wheel delta (positive delta_y scrolls down)."""
    b = await _try_bridge(port)
    if b is None:
        return _no_target(port)
    if (err := await _select(b, tab, url)) is not None:
        return err
    await b.scroll_wheel(delta_x, delta_y)
    return {"ok": True, "scrolled": {"x": delta_x, "y": delta_y}}


async def move(port: int = 9222, x: float = 0, y: float = 0,
               tab: int | None = None, url: str | None = None) -> dict:
    """Move the mouse to viewport coordinates (x, y)."""
    b = await _try_bridge(port)
    if b is None:
        return _no_target(port)
    if (err := await _select(b, tab, url)) is not None:
        return err
    await b.move_mouse(x, y)
    return {"ok": True, "moved": {"x": x, "y": y}}


async def eval_js(port: int = 9222, expression: str = "",
                  tab: int | None = None, url: str | None = None) -> dict:
    """Evaluate a JavaScript expression and return the result."""
    b = await _try_bridge(port)
    if b is None:
        return _no_target(port)
    if (err := await _select(b, tab, url)) is not None:
        return err
    try:
        result: Any = await b.eval_js(expression)
        return {"ok": True, "active_url": b._page.url if b._page else None, "result": result}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


async def navigate(port: int = 9222, url: str = "", tab: int | None = None,
                   select_url: str | None = None) -> dict:
    """Navigate a page to *url*. Optionally pick which tab first (tab/select_url)."""
    b = await _try_bridge(port)
    if b is None:
        return _no_target(port)
    if (err := await _select(b, tab, select_url)) is not None:
        return err
    info = await b.navigate(url)
    return {"ok": True, **info}


async def tabs(port: int = 9222) -> dict:
    """List every open page in the browser (authoritative, from raw /json/list).

    This is the full inventory of what is open — so NAVIG knows everything in the
    browser, even before/without attaching Playwright.
    """
    from navig_browser import targets as t

    pages = t.list_page_targets(port)
    if not pages:
        # Port unreachable or no pages — say so rather than silently empty.
        if t.probe_port(port) is None:
            return {"ok": False, "error": f"no CDP target on port {port}"}
    return {"ok": True, "count": len(pages), "tabs": pages}


async def switch(port: int = 9222, tab: int | None = None, url: str | None = None) -> dict:
    """Make a specific open tab the active target for subsequent actions.

    Select by *tab* index (from `tabs`) or *url* substring. The choice sticks on
    the persistent session, so the agent can `switch` once then act repeatedly.
    """
    b = await _try_bridge(port)
    if b is None:
        return _no_target(port)
    return await b.switch_to(index=tab, url=url)


async def login(port: int = 9222, domain: str | None = None, username: str | None = None,
                open_url: str | None = None, tab: int | None = None, url: str | None = None,
                allow_insecure: bool = False, auto_submit: bool = True) -> dict:
    """Auto-login on the attached page using a vaulted website credential.

    Session-first: restores a saved authenticated session if one exists, else
    fills the login form heuristically. Strictly origin-bound and https-only
    (see :mod:`navig.browser.origin_match`). The password is injected
    server-side and is NEVER returned in the result.
    """
    from navig_browser.autofill import auto_login as _auto_login

    b = await _try_bridge(port)
    if b is None:
        return _no_target(port)
    if (err := await _select(b, tab, url)) is not None:
        return err
    if open_url:
        await b.navigate(open_url)
        await b.wait_for_stable()
    return await _auto_login(b, domain=domain, username=username,
                             allow_insecure=allow_insecure, auto_submit=auto_submit)


async def bring_to_front(port: int = 9222, tab: int | None = None, url: str | None = None) -> dict:
    """Raise the attached browser window to the foreground (so the user sees it)."""
    b = await _try_bridge(port)
    if b is None:
        return {"ok": False, "error": f"no CDP target on port {port}"}
    if (err := await _select(b, tab, url)) is not None:
        return err
    return {"ok": bool(await b.bring_to_front())}


async def gmail_compose(port: int = 9222, *, to: str = "", subject: str = "", body: str = "",
                        cc: str = "", bcc: str = "", send: bool = False, account: int | str = 0,
                        tab: int | None = None, url: str | None = None) -> dict:
    """Compose (and optionally send) a Gmail message on the attached profile via the deep-link.

    Requires the profile to be signed into Gmail. Sending is off unless *send* is True.
    *account* selects which Gmail account (email address or index) for a multi-account profile.
    """
    from navig_browser.recipes import gmail as _gmail

    b = await _try_bridge(port)
    if b is None:
        return _no_target(port)
    if (err := await _select(b, tab, url)) is not None:
        return err
    return await _gmail.compose(b, to=to, subject=subject, body=body, cc=cc, bcc=bcc,
                                send=send, account=account)


# What `inject` really guarantees. `add_init_script` lives on the CDP connection that
# registered it: a `navig cdp` command's connection ends when the command exits, so the next
# command's navigation does NOT run the script (measured 2026-12-10). The agent's MCP tool keeps
# a longer-lived connection, but it is still not stored anywhere. Lenses are the stored kind.
_INJECT_SCOPE_NOTE = (
    "registered on this connection only — it re-runs on navigations made while this "
    "connection stays attached; a later `navig cdp` command does not keep it. "
    "To run a script on every attach, install it as a Lens: navig lens add <file.user.js>"
)


async def inject_script(port: int = 9222, script: str = "", tab: int | None = None,
                        url: str | None = None) -> dict:
    """Register a *userscript* on the attached browser, for this connection.

    Uses CDP ``Page.addScriptToEvaluateOnNewDocument`` (via Playwright
    ``add_init_script``) so the script re-runs at document-start on every
    navigation, in current and future pages — a real userscript, unlike the
    one-shot :func:`eval_js`. Also runs once on the current page so it takes
    effect immediately.
    """
    if not (script or "").strip():
        return {"ok": False, "error": "empty script"}
    # A `.user.js` (==UserScript== header) is compiled with the Lens runtime, so its
    # @match / @run-at / @grant are honoured instead of running the file on every page.
    from navig_browser.lenses import compile_userscript  # noqa: PLC0415

    try:
        compiled = compile_userscript(script)
    except ValueError as exc:
        return {"ok": False, "error": f"invalid userscript header: {exc}"}
    b = await _try_bridge(port)
    if b is None:
        return _no_target(port)
    if (err := await _select(b, tab, url)) is not None:
        return err
    if compiled is not None:
        await b.add_init_script(compiled)
        try:
            # Same code on the current page (the runtime checks @match itself). Spliced in,
            # not eval'd: an inner eval() would be refused by a strict CSP.
            await b._page.evaluate("() => {\n" + compiled + "\n}")
        except Exception as exc:  # noqa: BLE001
            return {"ok": True, "persisted": False, "scope": "connection", "note": _INJECT_SCOPE_NOTE,
                    "userscript": True, "immediate_run_error": str(exc)}
        return {"ok": True, "persisted": False, "scope": "connection", "note": _INJECT_SCOPE_NOTE,
                "userscript": True, "active_url": b._page.url if b._page else None}
    await b.add_init_script(script)
    try:
        await b._page.evaluate("() => {" + script + "}")  # immediate run on current page
    except Exception as exc:  # noqa: BLE001
        return {"ok": True, "persisted": False, "scope": "connection", "note": _INJECT_SCOPE_NOTE,
                "immediate_run_error": str(exc)}
    return {"ok": True, "persisted": False, "scope": "connection", "note": _INJECT_SCOPE_NOTE,
            "active_url": b._page.url if b._page else None}
