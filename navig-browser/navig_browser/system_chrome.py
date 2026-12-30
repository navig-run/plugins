"""Real-Chrome login/automation engine — a launched *system* Chrome driven over CDP.

Why this exists: NAVIG's other engines are all **automation** frameworks — Patchright/Playwright
launch with ``--enable-automation`` (so ``navigator.webdriver === true``) and Camoufox can be
unstable on heavy pages. Some sites hard-block automated logins (TikTok's login "maximum attempts"
limiter) while still accepting a **real Chrome that a human drives**. A Chrome launched with only a
debug port — *no* ``--enable-automation`` — reports ``navigator.webdriver === false`` (it looks
like a normal browser), and NAVIG drives it over CDP (``connect_over_cdp``), exactly like
``navig cdp``. Live-verified: such a Chrome loads TikTok's login page with 0 region failures.

Isolation & safety:
- Uses its OWN ``--user-data-dir`` — never the user's real Chrome profile.
- Kills ONLY the process it launched (its ``Popen`` handle) — **never** a name-based ``chrome.exe``
  sweep, which would close the user's real browser.

Trade-off vs the stealth tiers: it's a genuine Chrome (webdriver=false) but is NOT
fingerprint-patched, so it suits a **human-driven** login rather than fully-headless scraping.
Selected via ``router.get_browser(engine="chrome")``.
"""

from __future__ import annotations

import socket
import subprocess
import time
from pathlib import Path

from navig_browser._paths import profile_dir
from navig_browser._compat import get_logger

logger = get_logger("browser.system_chrome")

__all__ = ["SystemChromeController", "SystemChromeUnavailable",
           "default_browser_profile", "capture_existing_cookies"]

# Resolved per call, not frozen at import: config_dir() reads NAVIG_CONFIG_DIR live.
def _default_profile() -> str:
    return profile_dir("system-chrome")
# Chromium browsers that accept --remote-debugging-port, in preference order.
_CHROME_APPS = ("chrome", "edge", "brave", "chromium")


class SystemChromeUnavailable(RuntimeError):
    """No system Chrome/Edge/Brave binary was found, or its debug port never came up."""


def _wait_for_port(port: int, timeout: float = 20.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.2)
    return False


class SystemChromeController:
    """Launch a real system Chrome (isolated profile + debug port, no automation flags) and drive
    it over CDP. Same ``start``/``stop``/``.page``/``.context`` surface as the other controllers."""

    def __init__(self, *, headless: bool = False, proxy: str | None = None,
                 user_data_dir: str | None = None, app: str | None = None,
                 port: int | None = None):
        self.headless = headless
        self.proxy = proxy
        self.user_data_dir = user_data_dir or _default_profile()
        self.app = app  # explicit app id, else auto-detect the first available
        self.port = port
        self.engine_name = "chrome"
        self._proc: subprocess.Popen | None = None
        # What was ACTUALLY launched, filled in by start(). Distinct from `self.port` /
        # `self.user_data_dir`, which are the *requested* values: the port is usually
        # auto-allocated, and the profile path in the argv is expanded. Teardown matches on
        # the real command line, so it needs the real strings.
        self._live_port: int | None = None
        self._live_user_data_dir: str | None = None
        self._playwright = None
        self._browser = None
        self._context = None
        self._page = None

    @property
    def is_running(self) -> bool:
        return self._page is not None

    @property
    def page(self):
        return self._page

    @property
    def context(self):
        return self._context

    def _resolve_exe(self) -> tuple[str | None, str | None]:
        from navig_browser import targets as t  # noqa: PLC0415

        for app in ((self.app,) if self.app else _CHROME_APPS):
            exe = t.resolve_executable(app)
            if exe:
                return app, exe
        return None, None

    def _build_args(self, exe: str, port: int) -> list[str]:
        from navig_browser.targets import CHROMIUM_QUIET_ARGS  # noqa: PLC0415

        args = [exe, f"--remote-debugging-port={port}",
                f"--user-data-dir={Path(self.user_data_dir).expanduser()}", *CHROMIUM_QUIET_ARGS]
        if self.headless:
            args.append("--headless=new")
        if self.proxy:
            try:
                from navig_browser.proxy import ProxySpec  # noqa: PLC0415

                args.append(f"--proxy-server={ProxySpec.from_url(self.proxy).server}")
            except Exception:  # noqa: BLE001
                args.append(f"--proxy-server={self.proxy}")
        return args

    async def start(self):
        if self._page is not None:
            logger.warning("SystemChromeController already started")
            return
        from navig_browser import targets as t  # noqa: PLC0415

        app, exe = self._resolve_exe()
        if not exe:
            raise SystemChromeUnavailable(
                "no system Chrome/Edge/Brave found to launch — install one, or use "
                "`--engine firefox`.")
        self.engine_name = app or "chrome"
        # No `or 9222` fallback: find_free_port() already asks the OS for a port
        # when the 9222+ window is unusable, so a None here means no port exists
        # at all. Defaulting to 9222 in that case launches the browser on the one
        # port we just proved cannot be bound — it starts, the debug port never
        # comes up, and (because the Windows chrome.exe is a launcher that exits 0)
        # it reads as a successful launch with a dead endpoint.
        port = self.port or t.find_free_port()
        if port is None:
            raise SystemChromeUnavailable(
                "no bindable local port for the CDP endpoint — on Windows check "
                "`netsh interface ipv4 show excludedportrange protocol=tcp` for a "
                "Hyper-V/WSL reserved range covering the debug ports.")
        Path(self.user_data_dir).expanduser().mkdir(parents=True, exist_ok=True)
        args = self._build_args(exe, port)
        logger.info("[system_chrome] launching %s on CDP port %d", self.engine_name, port)
        # Remember what we ACTUALLY launched. `self.port` is often None (the port is
        # auto-allocated into this local), and `self.user_data_dir` may be unexpanded while
        # the argv carries the expanded path — teardown matches on the command line, so it
        # has to compare against the same strings that were put there.
        self._live_port = port
        self._live_user_data_dir = str(Path(self.user_data_dir).expanduser())
        self._proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if not _wait_for_port(port):
            self._terminate_proc()
            raise SystemChromeUnavailable(
                f"{self.engine_name} did not open its debug port {port} in time.")
        try:
            from playwright.async_api import async_playwright  # noqa: PLC0415

            self._playwright = await async_playwright().start()
            self._browser = await self._playwright.chromium.connect_over_cdp(
                f"http://127.0.0.1:{port}")
        except Exception as exc:  # noqa: BLE001
            await self._safe_stop_playwright()
            self._terminate_proc()
            raise SystemChromeUnavailable(
                f"couldn't attach to {self.engine_name} over CDP: {exc}") from exc
        ctx = (self._browser.contexts[0] if self._browser.contexts
               else await self._browser.new_context())
        self._context = ctx
        self._page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        from navig_browser.lenses import apply_lenses  # noqa: PLC0415

        await apply_lenses(ctx)

    async def stop(self):
        # We OWN this browser (we launched it), so close it, then hard-kill only OUR PID.
        try:
            if self._browser is not None:
                await self._browser.close()
        except Exception as exc:  # noqa: BLE001
            logger.debug("[system_chrome] browser close: %s", exc)
        await self._safe_stop_playwright()
        self._terminate_proc()
        self._browser = self._context = self._page = None

    async def _safe_stop_playwright(self):
        if self._playwright is not None:
            try:
                await self._playwright.stop()
            except Exception as exc:  # noqa: BLE001
                logger.debug("[system_chrome] playwright stop: %s", exc)
            self._playwright = None

    def _terminate_proc(self) -> None:
        """Kill ONLY the browser we launched — never a name-based sweep.

        ⚠ On Windows the ``chrome.exe`` we ``Popen`` is a **launcher**: it starts the real
        browser as a separate process and exits within ~100 ms. So ``self._proc`` is a
        corpse by the time anyone calls this, ``terminate()`` reaps nothing, and the actual
        browser — window, profile dir and all — was left running on every single stop.
        ``targets.py`` learned this the hard way and re-resolves the real PID from the debug
        port; this class never did.

        So: resolve the processes genuinely serving OUR port with OUR profile dir (that
        pairing is what makes it ours and not the operator's Chrome), kill those trees, and
        only then fall back to the recorded handle.
        """
        port = getattr(self, "_live_port", None)
        udd = getattr(self, "_live_user_data_dir", None)
        proc = self._proc
        self._proc = None
        self._live_port = None
        try:
            from navig_browser import targets as t

            # Both signals, as _debug_browser_pids requires: OUR port AND OUR profile dir.
            # The pairing is what makes a process ours rather than the operator's Chrome,
            # and that helper returns [] outright when it can attribute neither.
            if port and udd:
                for pid in t._debug_browser_pids(int(port), udd):
                    t._terminate_pid(pid)
        except Exception as exc:  # noqa: BLE001 — fall through to the handle below
            logger.debug("[system_chrome] port-scoped teardown: %s", exc)

        if proc is not None:
            try:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except Exception:  # noqa: BLE001
                    proc.kill()
            except Exception as exc:  # noqa: BLE001
                logger.debug("[system_chrome] process teardown: %s", exc)


# ── capture an EXISTING logged-in session (no re-login) ────────────────────────────────
#
# The user is already logged in in their real browser. Chrome 127+ encrypts cookies with
# App-Bound Encryption (ABE), and Chrome 136+ refuses --remote-debugging-port on the *default*
# profile — so we can't read the live profile. BUT ABE's key is bound to the Windows user +
# the chrome.exe binary, NOT the profile PATH. So we COPY a minimal slice of the profile to a
# throwaway dir, launch the REAL chrome.exe against the copy over CDP, and read its OWN decrypted
# cookies (Playwright's context.cookies() == CDP Network.getAllCookies). No decryption on our
# side, no admin, no AV-flagged injection. The copy is deleted immediately; only the target host's
# cookies leave the function. Never touches the user's live browser or profile.

# The per-user "User Data" root for each Chromium browser on Windows.
def _browser_userdata_roots(app: str) -> list[Path]:
    import os

    la = Path(os.environ.get("LOCALAPPDATA", "")) if os.environ.get("LOCALAPPDATA") else None
    if la is None:
        return []
    table = {
        "chrome": [la / "Google/Chrome/User Data"],
        "edge": [la / "Microsoft/Edge/User Data"],
        "brave": [la / "BraveSoftware/Brave-Browser/User Data"],
        "chromium": [la / "Chromium/User Data"],
    }
    return table.get(app, [])


def default_browser_profile(app: str) -> Path | None:
    """The user's existing 'User Data' dir for *app* (chrome/edge/brave), or None if absent."""
    for root in _browser_userdata_roots(app):
        if root.exists():
            return root
    return None


# Only the files Chrome needs to launch + decrypt cookies — NOT History/Login Data/etc. Keeps
# the copy tiny and avoids sweeping up unrelated private data. NOTE: copy the WAL/SHM sidecars
# (recent cookies live there in WAL mode) but NOT the rollback `-journal` — a stale journal makes
# SQLite roll the DB back on open and drop cookies.
_MIN_PROFILE_FILES = (
    "Local State",                       # holds the ABE-wrapped cookie key
    "Default/Network/Cookies",           # the cookie DB
    "Default/Network/Cookies-wal",       # write-ahead log — recent cookies (if present)
    "Default/Network/Cookies-shm",       # WAL shared-memory index
    "Default/Preferences",
    "First Run",
)


def _copy_locked(src: Path, dst: Path) -> None:
    """Byte-copy a file another process may have open. Python opens with FILE_SHARE_READ on
    Windows, so a file Chrome holds open for its own use (SQLite share mode) can still be read."""
    with open(src, "rb") as r, open(dst, "wb") as w:
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            w.write(chunk)


def _pin_default_profile(local_state: Path) -> None:
    """Make the throwaway browser open ``Default`` — the slot the cookies were copied into.

    Chrome does NOT start in ``Default`` when ``Local State`` names other profiles: it reopens
    ``profile.last_active_profiles`` (else ``profile.last_used``). Measured on a machine whose
    profiles are all "Profile N": the copy launched eleven empty profiles, ``Default`` was never
    opened, and the capture returned 0 cookies for a site the user was signed into. The ABE
    key this file also carries (``os_crypt``) is left untouched.
    """
    import json  # noqa: PLC0415

    try:
        data = json.loads(local_state.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.debug("[system_chrome] Local State unreadable, not pinning the profile: %s", exc)
        return
    prof = data.setdefault("profile", {})
    if not isinstance(prof, dict):
        return
    prof["last_used"] = "Default"
    prof["last_active_profiles"] = ["Default"]
    try:
        local_state.write_text(json.dumps(data), encoding="utf-8")
    except OSError as exc:
        logger.debug("[system_chrome] could not pin the profile in the copy: %s", exc)


def _remove_copy(tmp: Path, attempts: int = 20, delay_s: float = 0.25) -> None:
    """Delete the throwaway profile copy, waiting for the browser to release its files.

    A plain ``rmtree(ignore_errors=True)`` raced the browser's exit: Chrome still held the
    copy for a moment after ``stop()``, the delete half-failed silently, and a copy of the
    user's cookie database stayed in %TEMP%. Retry until it is gone; say so if it is not.
    """
    import shutil  # noqa: PLC0415
    import time  # noqa: PLC0415

    for _ in range(attempts):
        shutil.rmtree(tmp, ignore_errors=True)
        if not tmp.exists():
            return
        time.sleep(delay_s)
    logger.warning("[system_chrome] could not delete the profile copy at %s — remove it by hand", tmp)


def _copy_min_profile(src: Path, dst: Path, profile: str = "Default") -> None:
    """Copy the minimal slice; *profile*'s files land as ``Default/`` in the copy.

    The throwaway browser is launched with its default profile, so a non-default source
    profile ("Profile 4") is mapped onto ``Default`` — ``Local State`` (the ABE key) is
    per User Data root and shared by every profile, so it is copied as-is.
    """
    dst.mkdir(parents=True, exist_ok=True)
    for rel in _MIN_PROFILE_FILES:
        src_rel = rel
        if profile != "Default" and rel.startswith("Default/"):
            src_rel = f"{profile}/{rel[len('Default/'):]}"
        f = src / src_rel
        if f.exists() and f.is_file():
            out = dst / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            try:
                _copy_locked(f, out)
            except Exception as exc:  # noqa: BLE001 — a locked/absent optional file is fine
                logger.debug("[system_chrome] copy %s skipped: %s", rel, exc)
    # Always: even a Default-sourced copy can name another profile as last active.
    _pin_default_profile(dst / "Local State")


async def capture_existing_cookies(app: str, host_substr: str,
                                   headless: bool = True,
                                   profile: str = "Default") -> list[dict]:
    """Capture the user's EXISTING cookies for *host_substr* from *app*'s logged-in profile, by
    copying a minimal profile slice and letting the real browser decrypt its own cookies over CDP.

    Returns Playwright-shaped cookies for the host (may be empty if not logged in, or if this
    machine hits the known ABE clone-decrypt failure). Never raises; deletes the temp copy.
    """
    import tempfile

    src = default_browser_profile(app)
    if src is None:
        logger.info("[system_chrome] no %s profile found to capture from", app)
        return []
    tmp = Path(tempfile.mkdtemp(prefix="navig_capture_"))
    try:
        _copy_min_profile(src, tmp, profile)
        ctrl = SystemChromeController(app=app, headless=headless, user_data_dir=str(tmp))
        try:
            await ctrl.start()
        except SystemChromeUnavailable as exc:
            logger.info("[system_chrome] capture launch failed: %s", exc)
            return []
        try:
            cookies = await ctrl.context.cookies()
        finally:
            await ctrl.stop()
        host = (host_substr or "").lower()
        return [c for c in cookies if host in (c.get("domain") or "").lower()]
    except Exception as exc:  # noqa: BLE001 — capture is best-effort; caller falls back
        logger.info("[system_chrome] capture failed: %s", exc)
        return []
    finally:
        _remove_copy(tmp)
