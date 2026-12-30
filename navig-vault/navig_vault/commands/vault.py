"""
NAVIG Vault Commands

CLI commands for managing the unified credentials vault.
Supports adding, listing, editing, deleting, testing, and cloning credentials.
"""

import json
import os
import re
import sys

import typer

from navig_vault._compat import get_console
from navig_vault._compat import lazy_import

# Lazy imports – heavy deps (rich, cryptography) deferred until command runs
_ch = lazy_import("navig.console_helper")
_vault_mod = lazy_import("navig.vault")
_validators_mod = lazy_import("navig.vault.validators")

profile_app = typer.Typer(name="profile", help="Manage credential profiles")
login_app = typer.Typer(
    name="login",
    help="Manage website logins for AI browser auto-login (add, capture, discover, list, get, remove)",
    no_args_is_help=True,
)
breach_app = typer.Typer(
    name="breach",
    help="Check vault emails for password leaks: check, list, status",
    no_args_is_help=True,
)
vault_app = typer.Typer(
    name="vault",
    help="Manage the NAVIG credentials vault (status, set, get, run, recovery, backup, devices, grant, join, …)",
    invoke_without_command=True,
    no_args_is_help=True,
)
vault_app.add_typer(profile_app, name="profile")
vault_app.add_typer(login_app, name="login")
vault_app.add_typer(breach_app, name="breach")

# Backward-compat alias — ``navig cred`` still dispatches to vault_app but a
# deprecation warning is emitted by main.py.  Do NOT register new commands here;
# add them on vault_app directly.  ``navig vault`` is the canonical noun.
cred_app = vault_app


def _record_validation_metadata(vault, credential, result) -> None:
    """Persist a validation outcome onto the credential's metadata.

    Extracted because `_run_test_by_id` and the `vault test` command carried the
    same block verbatim — two copies of "what we remember about a test" drift the
    moment one of them learns a new field.
    """
    if credential is None:
        return
    tested_at = getattr(result, "tested_at", None)
    update_meta: dict[str, object] = {
        "validation_success": bool(result.success),
        "validation_message": str(result.message or ""),
    }
    if tested_at:
        update_meta["validation_tested_at"] = tested_at.isoformat()
    if isinstance(getattr(result, "details", None), dict):
        validation_mode = result.details.get("validation_mode")
        if validation_mode:
            update_meta["validation_mode"] = validation_mode
    vault.update(credential.id, metadata=update_meta)


def _run_test_by_id(cred_id: str) -> bool:
    """Run a vault test by credential ID, print the result, and REPORT it.

    Returns True only when validation actually passed. It used to return None and
    swallow both failure paths — a failed validation and an exception both printed
    a ✗ and left the caller with nothing to act on.

    It deliberately does NOT raise: its only caller is the optional "test this
    now?" step *after* a credential has already been saved, and it runs inside that
    command's `except Exception` — and `typer.Exit` subclasses RuntimeError, so a
    raise here would be caught and relabelled "Failed to add credential: 1" for a
    credential that was in fact saved. Reporting by return value is also the shape
    the exit-honesty guard exempts by design (a helper that hands failure to its
    caller). The scripted path, `navig vault test`, exits 1 on its own.
    """
    vault = _vault_mod.get_vault()
    con = get_console()
    try:
        con.print(f"Running validation for [cyan]{cred_id}[/cyan]...")
        result = vault.test(cred_id)
        credential = vault.get_by_id(cred_id, caller="vault.test")
        _record_validation_metadata(vault, credential, result)
        if result.success:
            _ch.success("Validation successful!")
            con.print(f"[green]{result.message}[/green]")
            if result.details:
                _rprint(result.details)
            return True
        _ch.error("Validation failed.")
        con.print(f"[red]{result.message}[/red]")
        if result.details:
            _rprint(result.details)
        return False
    except Exception as exc:  # noqa: BLE001 — reported to the caller, not swallowed
        _ch.error(f"Test failed: {exc}")
        return False


def _resolve_test_target_mode(vault, target: str, provider: str | None, credential_id: str | None):
    if credential_id and provider:
        raise ValueError("Use either --id or --provider, not both.")

    normalized_target = (target or "").strip()
    normalized_provider = (provider or "").strip()
    normalized_id = (credential_id or "").strip()

    if not normalized_target and not normalized_provider and not normalized_id:
        raise ValueError("Provide a target, --provider, or --id.")

    if normalized_id:
        return "id", normalized_id

    if normalized_provider:
        return "provider", normalized_provider

    if (
        re.fullmatch(r"[0-9a-f]{8}", normalized_target.lower())
        and vault.get_by_id(normalized_target) is not None
    ):
        return "id", normalized_target

    return "provider", normalized_target


# ── Provider shortcuts: auto-detect type, data key, and label ─────────────
# Maps provider aliases → (canonical_provider, credential_type, data_key, default_label)
PROVIDER_DEFAULTS = {
    # AI providers
    "openai": ("openai", "api_key", "api_key", "OpenAI API Key"),
    "openrouter": ("openrouter", "api_key", "api_key", "OpenRouter API Key"),
    "anthropic": ("anthropic", "api_key", "api_key", "Anthropic API Key"),
    "claude": ("anthropic", "api_key", "api_key", "Anthropic API Key"),
    "groq": ("groq", "api_key", "api_key", "Groq API Key"),
    "xai": ("xai", "api_key", "api_key", "xAI API Key"),
    "grok": ("xai", "api_key", "api_key", "xAI API Key"),
    "nvidia": ("nvidia", "api_key", "api_key", "NVIDIA NIM API Key"),
    "nvidia_nim": ("nvidia", "api_key", "api_key", "NVIDIA NIM API Key"),
    "nim": ("nvidia", "api_key", "api_key", "NVIDIA NIM API Key"),
    "mistral": ("mistral", "api_key", "api_key", "Mistral API Key"),
    "cerebras": ("cerebras", "api_key", "api_key", "Cerebras API Key"),
    "gemini": ("google", "api_key", "api_key", "Google Gemini API Key"),
    "google": ("google", "api_key", "api_key", "Google Gemini API Key"),
    "ollama": ("ollama", "api_key", "api_key", "Ollama API Key"),
    "github_models": ("github_models", "token", "token", "GitHub Models Token"),
    "github-models": ("github_models", "token", "token", "GitHub Models Token"),
    "copilot": ("github_models", "token", "token", "GitHub Copilot Token"),
    # Voice providers
    "deepgram": ("deepgram", "api_key", "api_key", "Deepgram API Key"),
    "elevenlabs": ("elevenlabs", "api_key", "api_key", "ElevenLabs API Key"),
    # VCS
    "github": ("github", "token", "token", "GitHub Token"),
    "gitlab": ("gitlab", "token", "token", "GitLab Token"),
    # Generic integrations
    "telegram": ("telegram", "token", "token", "Telegram Bot Token"),
    "cloudflare": ("cloudflare", "token", "token", "Cloudflare API Token"),
    "cf": ("cloudflare", "token", "token", "Cloudflare API Token"),
    "firecrawl": ("firecrawl", "api_key", "api_key", "Firecrawl API Key"),
    "tavily": ("tavily", "api_key", "api_key", "Tavily API Key"),
    "brave": ("brave", "api_key", "api_key", "Brave Search API Key"),
    "serpapi": ("serpapi", "api_key", "api_key", "SerpAPI Key"),
    # DeepSeek SEARCH key — deliberately NOT aliased from bare "deepseek": that
    # name is the LLM key namespace (vault.get_api_key("deepseek"), providers/auth).
    "deepseek_search": ("deepseek_search", "api_key", "api_key", "DeepSeek Search API Key"),
    "hunter": ("hunter", "api_key", "api_key", "Hunter.io API Key"),
    "apollo": ("apollo", "api_key", "api_key", "Apollo.io API Key"),
}




def _rprint(*args, **kwargs):
    """Rich print (loaded on first call)."""
    from rich import print as _rp

    _rp(*args, **kwargs)


def _Table(*args, **kwargs):
    """Rich Table constructor (loaded on first call)."""
    from rich.table import Table

    return Table(*args, **kwargs)


# ============================================================================
# WEBSITE LOGINS  —  `navig vault login ...`  (AI browser auto-login, Stage 1)
# ============================================================================


@login_app.command("add")
def login_add(
    domain: str = typer.Argument(
        ..., help="Site host or URL, e.g. github.com or https://github.com/login"
    ),
    username: str = typer.Option(..., "--username", "-u", help="Account username / email"),
    password: str | None = typer.Option(
        None, "--password", "-p", help="Password (omit to be prompted securely)"
    ),
    url: str | None = typer.Option(None, "--url", help="Login page URL (defaults to the site)"),
    totp: str | None = typer.Option(
        None, "--totp", help="TOTP/2FA secret in base32 (stored with the login)"
    ),
    notes: str | None = typer.Option(None, "--notes", help="Free-text note"),
):
    """Store a website login for AI auto-login. The password is never echoed."""
    from navig.vault import WebLogin, add_login  # noqa: PLC0415
    from navig.vault.logins import normalize_host  # noqa: PLC0415

    if password is None:
        password = typer.prompt("Password", hide_input=True)

    host = normalize_host(domain)
    login = WebLogin(
        domain=host,
        username=username,
        password=password,
        url=url or (domain if "://" in domain else None),
        totp_secret=totp,
        notes=notes,
    )
    add_login(login)
    _ch.success(f"Saved login for {username} @ {host}")
    _ch.info(f"Auto-login can now sign into {host} · navig cdp login {host}")
    _ch.info(f"No password (sign in with Google/GitHub)? Use: navig vault login capture {host}")


@login_app.command("capture")
def login_capture(
    domain: str = typer.Argument(
        ..., help="Site host or URL, e.g. notion.so or https://github.com/login"
    ),
    username: str | None = typer.Option(
        None, "--username", "-u", help="Account label on this site (default: --idp-user, else 'default')"
    ),
    idp: str | None = typer.Option(
        None,
        "--idp",
        help="Identity provider you sign in with: google, github, microsoft, apple… "
        "(inferred from the captured session if omitted)",
    ),
    idp_user: str | None = typer.Option(
        None, "--idp-user", help="Your email/username at the IdP (recorded as linkage — never a password)"
    ),
    url: str | None = typer.Option(None, "--url", help="Login page URL (defaults to https://<domain>)"),
    capture_only: bool = typer.Option(
        False,
        "--capture-only",
        help="Non-interactive: save the session if the profile is already signed in "
        "and on the target domain, else just open the sign-in page (used by the "
        "NAVIG OS / deck capture flow)",
    ),
    from_chrome: bool = typer.Option(
        False,
        "--from-chrome",
        help="Import the sign-in you ALREADY have in your browser — no new login. "
        "Find candidates with: navig vault login discover",
    ),
    browser: str = typer.Option(
        "chrome", "--browser", help="With --from-chrome: chrome, edge or brave"
    ),
    browser_profile: str | None = typer.Option(
        None,
        "--profile",
        help="With --from-chrome: the browser profile directory (e.g. 'Profile 4'); "
        "default: the first profile that holds a sign-in for the site",
    ),
    json_output: bool = typer.Option(False, "--json", help="Machine-readable output"),
):
    """Sign in ONCE in a visible browser (Google/GitHub buttons OK) — session saved to the vault.

    For sites where you sign in through an identity provider there is no password to
    store. This opens a persistent browser profile, you complete the sign-in yourself,
    and NAVIG captures the authenticated session plus which IdP owns the account.
    `navig cdp login <domain>` then restores the session — no password typed.
    """
    from navig.vault import add_sso_login, detect_api_ref, infer_idp  # noqa: PLC0415
    from navig.vault.logins import normalize_host  # noqa: PLC0415
    from navig.vault.sessions import save_session  # noqa: PLC0415

    try:
        from navig_browser import cdp_actions, profiles  # noqa: PLC0415
        from navig_browser.cdp_runtime import run  # noqa: PLC0415
        from navig_browser.origin_match import registrable_domain  # noqa: PLC0415
        from navig_browser.session_manager import get_session_manager  # noqa: PLC0415
    except ImportError as exc:
        _ch.error(f"login capture needs the browser engine (navig-browser): {exc}")
        raise typer.Exit(1) from exc

    host = normalize_host(domain)
    if not host:
        _ch.error("Could not determine a host from that value.")
        raise typer.Exit(1)
    login_url = url or f"https://{host}"
    acct: str | None = (username or idp_user or "").strip() or None

    if from_chrome:
        _capture_from_browser(
            host,
            acct,
            idp=idp,
            idp_user=idp_user,
            login_url=login_url,
            browser=browser,
            browser_profile=browser_profile,
            json_output=json_output,
        )
        return

    # One persistent profile per site: the SSO session (and the IdP's own cookies)
    # must survive between captures, exactly like the Epic claim profile does.
    profile_name = f"navig-login-{host}"

    if profiles.get_profile(profile_name) is None:
        created = cdp_actions.profile_new(profile_name, note=f"vault login capture — {host}")
        if not created.get("ok"):
            _ch.error(created.get("error") or f"Could not create browser profile '{profile_name}'.")
            raise typer.Exit(1)

    launch = cdp_actions.profile_open(profile_name, context="human")
    port = launch.get("port")
    if not port:
        _ch.error(launch.get("error") or "Could not open the browser. Is Chrome installed?")
        raise typer.Exit(1)

    run(cdp_actions.navigate(port, login_url))
    if not capture_only:
        # Best-effort: restore a session or fill a password login if one is already
        # stored; a pure SSO site just sits on the sign-in page, which is fine — the
        # human click is the point of this command.
        try:
            run(cdp_actions.login(port, domain=host, username=acct))
        except Exception:  # noqa: BLE001 — autofill is optional here, never fatal
            pass
        _ch.info(
            "Complete the sign-in in the opened browser window — "
            "Google / GitHub / password, whatever the site offers."
        )
        typer.confirm("Signed in?  Press Enter to capture the session", default=True)

    target_reg = registrable_domain(host)

    async def _grab() -> dict:
        bridge = await get_session_manager().get(port, 0)
        # ORIGIN GUARD: cookies may only be saved under this host when the page is
        # on the target's registrable domain. Pressing Enter while still parked on
        # the IdP (accounts.google.com mid-SSO) must never store the IdP's cookies
        # as the site's session — a cross-domain mislabel is a credential leak.
        try:
            page_url = await bridge.get_url()
        except Exception:  # noqa: BLE001
            page_url = ""
        page_reg = registrable_domain(page_url) if page_url else ""
        if page_url and target_reg and page_reg != target_reg:
            return {"wrong_domain": True, "page_url": page_url}
        # The same heuristic auto_login uses, so "verified" means exactly what a
        # later restore will conclude. Unknown = reported as unknown, never faked.
        try:
            from navig_browser.autofill import _is_logged_in  # noqa: PLC0415

            verified: bool | None = bool(await _is_logged_in(bridge))
        except Exception:  # noqa: BLE001
            verified = None
        if capture_only and verified is not True:
            # Not provably signed in — leave the sign-in page open for the human.
            return {"opened": True}
        state = await bridge.export_storage_state()
        return {"state": state, "verified": verified}

    res = run(_grab())

    if res.get("wrong_domain"):
        if capture_only:
            out = {"ok": False, "opened": True, "domain": host}
            if json_output:
                _ch.emit_json(out)
                return
            _ch.info(f"Finish the sign-in on {host}, then capture again.")
            return
        _ch.error(
            f"Still on {res.get('page_url')} — complete the sign-in and land back on "
            f"{host} before capturing (nothing was saved)."
        )
        raise typer.Exit(1)

    if res.get("opened"):
        if json_output:
            _ch.emit_json({"ok": False, "opened": True, "domain": host})
            return
        _ch.info(
            f"The sign-in page for {host} is open — sign in there, then run this again "
            "(or press Capture again in NAVIG OS)."
        )
        return

    state = res.get("state") or {}
    saved_idp = (idp or "").strip().lower() or infer_idp(state)
    # A stored API credential for this site's brand means automation can outlive
    # the cookie session — link the pointer (never the token) onto the record.
    api_ref = detect_api_ref(host)
    save_session(host, state, username=acct)

    recorded = True
    try:
        add_sso_login(
            host, acct, idp=saved_idp, idp_subject=idp_user, url=login_url, api_ref=api_ref
        )
    except ValueError as exc:
        # Only the clobber-refusal means "kept password login" — any other
        # ValueError must surface as a failure, not be relabelled as success.
        if "password login already exists" not in str(exc):
            raise
        recorded = False

    if json_output:
        _ch.emit_json(
            {
                "ok": True,
                "domain": host,
                    "username": acct or "default",
                    "idp": saved_idp,
                    "idp_subject": idp_user,
                    "api_ref": api_ref,
                    "verified": res.get("verified"),
                    "login_recorded": recorded,
                    "profile": profile_name,
                    "login_url": login_url,
                },
                default=str,
        )
        return

    if res.get("verified") is True:
        _ch.success(f"Session captured for {host} (signed-in state auto-detected).")
    elif res.get("verified") is False:
        _ch.warning(
            f"Session captured for {host}, but a signed-in state could NOT be auto-detected — "
            "restore will tell at use time; re-run this if it fails."
        )
    else:
        _ch.info(f"Session captured for {host} (signed-in state not verifiable).")

    if recorded:
        via = f" via {saved_idp}" if saved_idp else ""
        _ch.success(f"Account linked{via}: {acct or 'default'} @ {host} (SSO — no password stored)")
    else:
        _ch.info(
            f"Kept your stored password login for {acct or 'default'} @ {host} "
            "(session refreshed alongside it)."
        )
    if api_ref:
        _ch.info(
            f"API credential linked ({api_ref}) — agent-side automation keeps working "
            "even when the session expires."
        )
    _ch.info(f"Next: navig cdp login {host} restores it without typing anything.")


def _capture_from_browser(
    host: str,
    acct: str | None,
    *,
    idp: str | None,
    idp_user: str | None,
    login_url: str,
    browser: str,
    browser_profile: str | None,
    json_output: bool,
) -> None:
    """`capture --from-chrome`: import the existing sign-in from the user's real browser.

    The real browser decrypts its OWN cookies for this ONE site (a throwaway copy of the
    profile, deleted afterwards — :func:`navig_browser.system_chrome.capture_existing_cookies`);
    nothing is typed and the live browser is never touched. Only cookies for *host*'s
    registrable domain and its subdomains are kept — never a look-alike whose name merely
    contains it.
    """
    from navig.vault import add_sso_login, detect_api_ref, infer_idp  # noqa: PLC0415
    from navig.vault.sessions import save_session  # noqa: PLC0415

    try:
        from navig_browser.cdp_runtime import run  # noqa: PLC0415
        from navig_browser.origin_match import registrable_domain  # noqa: PLC0415
        from navig_browser.signed_in_sites import discover_signed_in_sites  # noqa: PLC0415
        from navig_browser.system_chrome import capture_existing_cookies  # noqa: PLC0415
    except ImportError as exc:
        _ch.error(f"capture --from-chrome needs the browser engine (navig-browser): {exc}")
        raise typer.Exit(1) from exc

    site = registrable_domain(host) or host
    if browser_profile:
        candidates = [browser_profile]
    else:
        # The profiles that hold an auth cookie for this site, best signal first; the
        # default profile last as a fallback.
        found = [
            s.profile for s in discover_signed_in_sites(browser, saved=set()) if s.domain == site
        ]
        candidates = list(dict.fromkeys([*found, "Default"]))

    def _belongs(cookie: dict) -> bool:
        d = str(cookie.get("domain") or "").lstrip(".").lower()
        return d == site or d.endswith("." + site)

    cookies: list[dict] = []
    used: str | None = None
    for prof in candidates:
        got = run(capture_existing_cookies(browser, site, profile=prof))
        mine = [c for c in (got or []) if _belongs(c)]
        if mine:
            cookies, used = mine, prof
            break

    if not cookies:
        where = f"{browser} profile '{browser_profile}'" if browser_profile else browser
        msg = (
            f"No sign-in for {site} found in {where}. Sign in there first, or use: "
            f"navig vault login capture {site}"
        )
        if json_output:
            _ch.emit_json({"ok": False, "domain": site, "error": msg})
        else:
            _ch.error(msg)
        raise typer.Exit(1)

    state = {"cookies": cookies, "origins": []}
    saved_idp = (idp or "").strip().lower() or infer_idp(state)
    api_ref = detect_api_ref(site)
    save_session(site, state, username=acct)
    recorded = True
    try:
        add_sso_login(
            site,
            acct,
            idp=saved_idp,
            idp_subject=idp_user,
            url=login_url,
            api_ref=api_ref,
            notes=f"imported from {browser} ({used})",
        )
    except ValueError as exc:
        # Only the clobber-refusal means "kept password login".
        if "password login already exists" not in str(exc):
            raise
        recorded = False

    if json_output:
        _ch.emit_json(
            {
                "ok": True,
                "domain": site,
                "username": acct or "default",
                "source": f"{browser}:{used}",
                "cookies": len(cookies),
                "idp": saved_idp,
                "api_ref": api_ref,
                "login_recorded": recorded,
                # Imported, not observed signed-in: the restore is the proof.
                "verified": None,
            }
        )
        return
    _ch.success(
        f"Imported your {browser} sign-in for {site} ({len(cookies)} cookies, profile '{used}')."
    )
    if not recorded:
        _ch.info(f"Kept your stored password login for {acct or 'default'} @ {site}.")
    _ch.info(
        f"Next: navig cdp login {site} restores it — if that says expired, sign in again in {browser}."
    )


@login_app.command("discover")
def login_discover(
    browser: str = typer.Option("chrome", "--browser", help="chrome, edge or brave"),
    browser_profile: str | None = typer.Option(
        None, "--profile", help="Only this profile directory (e.g. 'Profile 4')"
    ),
    show_saved: bool = typer.Option(False, "--all", help="Also list sites already saved"),
    json_output: bool = typer.Option(False, "--json", help="Machine-readable output"),
):
    """List sites you are ALREADY signed into in your browser, so you can save them.

    Reads only cookie NAMES and sites from a temporary copy of the browser's cookie
    database — never cookie values, never the live profile. "Looks signed in" is a
    heuristic (an unexpired session/auth-named cookie): a hint about where to look.
    """
    try:
        from navig_browser.signed_in_sites import discover_signed_in_sites  # noqa: PLC0415
    except ImportError as exc:
        _ch.error(f"login discover needs the browser engine (navig-browser): {exc}")
        raise typer.Exit(1) from exc

    sites = discover_signed_in_sites(browser, profile=browser_profile)
    shown = sites if show_saved else [s for s in sites if not s.saved]

    if json_output:
        _ch.emit_json(
            [
                {
                    "domain": s.domain,
                    "profile": s.profile,
                    "saved": s.saved,
                    "signals": len(s.auth_cookie_names),
                }
                for s in shown
            ]
        )
        return

    if not sites:
        where = f"{browser} profile '{browser_profile}'" if browser_profile else browser
        _ch.warning(f"No signed-in sites found in {where} (installed, and signed in anywhere?)")
        return
    if not shown:
        _ch.success(f"Every signed-in site in {browser} is already saved ({len(sites)}).")
        return

    con = get_console()
    table = _Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Site", style="green", no_wrap=True)
    table.add_column("Profile", style="dim", no_wrap=True)
    table.add_column("Signals", justify="right", no_wrap=True)
    table.add_column("Saved", justify="center", no_wrap=True)
    table.add_column("Next step")  # free-text column stays wrappable
    for s in shown:
        flag = f" --profile '{s.profile}'" if s.profile != "Default" else ""
        table.add_row(
            s.domain,
            s.profile,
            str(len(s.auth_cookie_names)),
            "[green]●[/green]" if s.saved else "[dim]○[/dim]",
            "[dim]—[/dim]"
            if s.saved
            else f"navig vault login capture {s.domain} --from-chrome{flag}",
        )
    con.print(table)
    hidden = len(sites) - len(shown)
    _ch.info(
        f"{len(shown)} site(s) look signed in"
        + (f" · {hidden} already saved (--all shows them)" if hidden else "")
        + " · a cookie-name heuristic, not a verified login"
    )


@login_app.command("list")
def login_list(
    json_output: bool = typer.Option(False, "--json", help="Output raw JSON"),
):
    """List stored website logins (no passwords are shown)."""
    from navig.vault import list_logins  # noqa: PLC0415

    infos = list_logins()

    if json_output:
        import dataclasses  # noqa: PLC0415

        _ch.emit_json([dataclasses.asdict(i) for i in infos], default=str)
        return

    if not infos:
        _ch.warning("No website logins stored.")
        _ch.info("Add one with: navig vault login add <domain> -u <user>")
        return

    def _via(i) -> str:
        if i.auth_method == "sso":
            return i.idp or "sso"
        return "password"

    con = get_console()
    table = _Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Domain", style="green", no_wrap=True)
    table.add_column("Username", style="cyan", no_wrap=True)
    table.add_column("Sign-in", style="dim", no_wrap=True)
    table.add_column("2FA", justify="center", no_wrap=True)
    table.add_column("Last used", style="dim", no_wrap=True)
    table.add_column("URL")  # free-text column stays wrappable
    for i in sorted(infos, key=lambda x: (x.domain, x.username)):
        table.add_row(
            i.domain,
            i.username,
            _via(i),
            "[green]●[/green]" if i.has_totp else "[dim]○[/dim]",
            str(i.last_used_at.date()) if i.last_used_at else "[dim]—[/dim]",
            i.url or "[dim]—[/dim]",
        )
    con.print(table)
    _ch.info(f"{len(infos)} login(s) · sign in with navig cdp login <domain>")


@login_app.command("get")
def login_get(
    domain: str = typer.Argument(..., help="Site host or URL"),
    username: str | None = typer.Option(
        None, "--username", "-u", help="Account (needed when a site has several)"
    ),
    reveal: bool = typer.Option(False, "--reveal", help="Show the password in clear text"),
    json_output: bool = typer.Option(False, "--json", help="Output raw JSON (implies --reveal)"),
):
    """Show a stored login. The password is masked unless --reveal/--json is given."""
    from navig.vault import resolve_login  # noqa: PLC0415

    login, status = resolve_login(domain, username)
    if status == "needs_disambiguation":
        _ch.warning("Several accounts for this site — pass --username to pick one:")
        from navig.vault import find_logins_for_domain  # noqa: PLC0415

        for i in find_logins_for_domain(domain):
            _rprint(f"  • {i.username}")
        raise typer.Exit(1)
    if login is None:
        _ch.error(f"No stored login for {domain}" + (f" / {username}" if username else ""))
        raise typer.Exit(1)

    if json_output:
        import dataclasses  # noqa: PLC0415

        _ch.emit_json(dataclasses.asdict(login), default=str)
        return

    is_sso = getattr(login, "auth_method", "password") == "sso"
    con = get_console()
    t = _Table(box=None, show_header=False, padding=(0, 2))
    t.add_column("k", style="dim", no_wrap=True)
    t.add_column("v")
    t.add_row("Domain", login.domain)
    t.add_row("Username", login.username)
    if is_sso:
        t.add_row("Sign-in", f"via {login.idp}" if login.idp else "SSO (browser session)")
        t.add_row("Password", "— (SSO-linked account, none stored)")
        if login.idp_subject:
            t.add_row("IdP account", login.idp_subject)
    else:
        t.add_row("Password", login.password if reveal else "••••••••")
    t.add_row("2FA", "configured" if login.totp_secret else "—")
    if getattr(login, "api_ref", None):
        t.add_row("API access", f"stored · navig vault {login.api_ref}")
    if login.url:
        t.add_row("URL", login.url)
    if login.notes:
        t.add_row("Notes", login.notes)
    con.print(t)
    if not reveal and not is_sso:
        _ch.info("Pass --reveal to show the password.")
    if is_sso:
        _ch.info("Session-based: navig cdp login restores it — re-capture when it expires.")


@login_app.command("remove")
def login_remove(
    domain: str = typer.Argument(..., help="Site host or URL"),
    username: str = typer.Option(..., "--username", "-u", help="Account to remove"),
):
    """Delete a stored website login."""
    from navig.vault import remove_login  # noqa: PLC0415
    from navig.vault.logins import normalize_host  # noqa: PLC0415

    if remove_login(domain, username):
        _ch.success(f"Removed login for {username} @ {normalize_host(domain)}")
    else:
        _ch.warning("No matching login found.")


# ============================================================================
# VAULT COMMANDS
# ============================================================================


@vault_app.command("list")
def vault_list(
    provider: str | None = typer.Option(None, "--provider", "-p", help="Filter by provider"),
    profile: str | None = typer.Option(None, "--profile", "-P", help="Filter by profile ID"),
    show_disabled: bool = typer.Option(False, "--disabled", "-d", help="Show disabled credentials"),
    category: str | None = typer.Option(None, "--category", "-c", help="Only this category (ai, social, infra, …)"),
    tag: str | None = typer.Option(None, "--tag", "-t", help="Only items carrying this tag"),
    search: str | None = typer.Option(None, "--search", "-s", help="Text in the name, path, provider, issuer, website, tags or notes"),
    json_output: bool = typer.Option(False, "--json", help="Output in JSON format"),
):
    """List credentials in the vault (organise them with `navig vault classify`)."""
    # Typer keeps its OptionInfo defaults when this is called directly (tests, library
    # use): a sentinel is truthy, so an unpassed `--category` would filter every row out
    # and `search.casefold()` would raise AttributeError. Normalise the filters added
    # here to what the CLI would actually pass (the pre-existing options are untouched).
    category = category if isinstance(category, str) else None
    tag = tag if isinstance(tag, str) else None
    search = search if isinstance(search, str) else None

    vault = _vault_mod.get_vault()
    creds = vault.list_creds(provider=provider, profile_id=profile)

    if not show_disabled:
        creds = [c for c in creds if c.enabled]

    # Organisation metadata (category / issuer / tags) lives on the raw VaultItem.
    vault_items = {i.id: i for i in vault.list()}

    def _meta(c):
        raw = vault_items.get(c.id)
        return raw.metadata if raw else {}

    if category:
        creds = [c for c in creds if (_meta(c).get("category") or "") == category]
    if tag:
        creds = [c for c in creds if tag in (_meta(c).get("tags") or [])]
    if search:
        needle = search.casefold()

        def _haystack(c) -> str:
            m = _meta(c)
            raw = vault_items.get(c.id)
            parts = [getattr(c, "label", ""), getattr(c, "provider", ""),
                     raw.label if raw else "", m.get("label"), m.get("issuer"),
                     m.get("website"), m.get("notes"), " ".join(m.get("tags") or [])]
            return " ".join(str(p) for p in parts if p).casefold()

        creds = [c for c in creds if needle in _haystack(c)]

    if json_output:
        import dataclasses

        _ch.emit_json([dataclasses.asdict(c) for c in creds], default=str)
        return

    if not creds:
        if provider or profile or category or tag or search:
            _ch.warning("No credentials found matching filters.")
        else:
            _ch.warning("Vault is empty.")
            _ch.info("Use 'navig vault add' to add a credential.")
            _print_keys_outside_vault([], vault_items.values())
        return

    table = _Table(title="NAVIG Credentials Vault")
    table.add_column("ID", style="cyan", no_wrap=True)
    table.add_column("", justify="center", no_wrap=True)  # ⭐ active indicator
    table.add_column("Provider", style="green")
    table.add_column("Profile", style="magenta")
    table.add_column("Type", style="yellow")
    table.add_column("Category", style="blue", no_wrap=True)
    table.add_column("Issuer", no_wrap=True)
    table.add_column("Label")
    table.add_column("Last Used", style="dim")

    for c in creds:
        short_id = c.id[:8]
        raw = vault_items.get(c.id)
        is_active = bool(raw and raw.metadata.get("active", False))
        star = "⭐" if is_active else ""
        last_used = c.last_used_at.strftime("%Y-%m-%d %H:%M") if c.last_used_at else "-"

        table.add_row(
            short_id,
            star,
            c.provider,
            c.profile_id,
            c.credential_type.value,
            (raw.metadata.get("category") if raw else "") or "-",
            (raw.metadata.get("issuer") if raw else "") or "-",
            c.label,
            last_used,
        )

    con = get_console()
    con.print(table)

    active_profile = vault.get_active_profile()
    con.print(f"[dim]Active Profile: [bold]{active_profile}[/bold][/dim]")

    if not (provider or profile or category or tag or search):
        _print_keys_outside_vault(creds, vault_items.values())


# (vault provider id, env vars, config keys) that mean "a key for this provider exists".
_EXTERNAL_SIGNALS: list[tuple[str, tuple[str, ...], tuple[str, ...]]] = [
    ("openrouter", ("OPENROUTER_API_KEY",), ("openrouter_api_key",)),
    ("openai", ("OPENAI_API_KEY",), ("openai_api_key",)),
    ("anthropic", ("ANTHROPIC_API_KEY", "CLAUDE_API_KEY"), ("anthropic_api_key",)),
    ("groq", ("GROQ_API_KEY",), ("groq_api_key",)),
    ("google", ("GEMINI_API_KEY", "GOOGLE_API_KEY"), ("google_api_key", "gemini_api_key")),
    ("nvidia", ("NVIDIA_API_KEY", "NIM_API_KEY"), ("nvidia_api_key", "nim_api_key")),
    ("xai", ("XAI_API_KEY", "GROK_KEY"), ("xai_api_key", "grok_key")),
    ("mistral", ("MISTRAL_API_KEY",), ("mistral_api_key",)),
    ("github_models", ("GITHUB_TOKEN", "GH_TOKEN"), ("github_token", "gh_token")),
    ("deepgram", ("DEEPGRAM_API_KEY", "DEEPGRAM_KEY"), ("deepgram_api_key",)),
    ("elevenlabs", ("ELEVENLABS_API_KEY", "XI_API_KEY"), ("elevenlabs_api_key",)),
]


def _print_keys_outside_vault(creds, items) -> None:
    """Name provider keys found in the environment or the config but not in the vault."""
    import os  # noqa: PLC0415

    # An entry stored as "gemini" and one stored as "google" are the same provider.
    in_vault = set()
    for entry in (*creds, *items):
        name = str(getattr(entry, "provider", "") or "")
        if name:
            in_vault.add(PROVIDER_DEFAULTS.get(name, (name,))[0])
    if "github" in in_vault:  # the same GitHub token, filed under its other name
        in_vault.add("github_models")

    try:
        from navig.config import get_config_manager  # noqa: PLC0415

        cfg = get_config_manager().global_config
    except Exception:  # noqa: BLE001
        cfg = {}

    external: list[tuple[str, str]] = []
    for prov_id, env_keys, cfg_keys in _EXTERNAL_SIGNALS:
        if prov_id in in_vault:
            continue
        found = [f"env:{k}" for k in env_keys if os.environ.get(k, "").strip()]
        found += [f"config:{k}" for k in cfg_keys if str(cfg.get(k) or "").strip()]
        if found:
            external.append((prov_id, found[0]))
    if not external:
        return

    con = get_console()
    con.print("\n[dim]Credentials detected outside vault:[/dim]")
    for prov_id, source in external:
        con.print(
            f"  [yellow]•[/yellow] [cyan]{prov_id}[/cyan] [dim]({source})[/dim] — not synced to vault"
        )
    con.print("[dim]  → Sync with: navig vault set <provider> <value>[/dim]")


@vault_app.command("add")
def add_credential(
    provider: str = typer.Argument(
        ..., help="Provider name (openai, github_models, openrouter, etc.)"
    ),
    credential_type: str = typer.Option(
        None, "--type", "-t", help="Credential type (auto-detected if omitted)"
    ),
    profile: str = typer.Option("default", "--profile", "-P", help="Profile namespace"),
    label: str = typer.Option(None, "--label", "-l", help="Human-readable label"),
    api_key: str = typer.Option(None, "--key", help="API key value"),
    token: str = typer.Option(None, "--token", help="Token value"),
    password: str = typer.Option(None, "--password", help="Password value"),
    email: str = typer.Option(None, "--email", help="Email address (for metadata)"),
    from_stdin: bool = typer.Option(
        False, "--stdin", help="Read secret from stdin (pipe-friendly, no history)"
    ),
    interactive: bool = typer.Option(
        True, "--interactive/--no-interactive", "-i/-I", help="Prompt for secrets"
    ),
    force: bool = typer.Option(
        False, "--force", "-f", help="Replace existing credential without prompting"
    ),
):
    """Add a new credential to the vault.

    \b
    Smart defaults — just provide the provider name:
      navig vault add github_models   # prompts securely for token
      navig vault add openrouter      # prompts securely for API key
      navig vault add copilot         # alias for github_models

    \b
    Pipe-friendly (no shell history):
      cat ~/token.txt | navig vault add github_models --stdin
      echo $TOKEN | navig vault add openai --stdin
    """
    vault = _vault_mod.get_vault()

    # ── Resolve provider defaults ─────────────────────────────
    defaults = PROVIDER_DEFAULTS.get(provider.lower())
    if defaults:
        canonical, default_type, default_key, default_label = defaults
        provider = canonical
        if credential_type is None:
            credential_type = default_type
        if label is None:
            label = default_label
    else:
        if credential_type is None:
            credential_type = "api_key"

    # ── Duplicate guard ───────────────────────────────────────
    # Exact profile only: the read-side fallback to `default` made every `--profile X`
    # look taken whenever a default credential existed. And replace by the found
    # credential's ID — `vault.delete(provider)` deletes the label `provider`, which
    # is always the DEFAULT profile's credential, whatever profile was asked for.
    existing = _credential_in_profile(vault, provider, profile, caller="vault.add")
    if existing is not None:
        short_id = existing.id[:8]
        if force:
            vault.delete(existing.id)
        elif interactive and not from_stdin:
            _ch.warning(
                f"A credential for [cyan]{provider}[/cyan] already exists in profile "
                f"[magenta]{profile}[/magenta] (ID: {short_id})."
            )
            if not _ch.confirm_action("Replace it with the new key?", default=False):
                _ch.dim("Aborted — existing credential kept.")
                raise typer.Exit(0)
            vault.delete(existing.id)
        else:
            _ch.error(
                f"Credential for '{provider}' already exists (ID: {short_id}). "
                "Use --force to replace it."
            )
            raise typer.Exit(1)

    # ── Read from stdin if requested ──────────────────────────
    if from_stdin:
        if not sys.stdin.isatty():
            secret = sys.stdin.read().strip()
        else:
            _ch.error(
                "--stdin requires piped input (e.g. echo TOKEN | navig vault add provider --stdin)"
            )
            raise typer.Exit(1)
        if not secret:
            _ch.error("No data received from stdin.")
            raise typer.Exit(1)
        # Assign to the correct key based on type
        if credential_type == "token":
            token = secret
        elif credential_type == "api_key":
            api_key = secret
        else:
            password = secret

    # Determine data payload based on type
    data = {}

    if interactive and not from_stdin and not (api_key or token or password):
        # Prompt for secret if not provided — hidden input, no shell history
        if credential_type == "api_key":
            api_key = typer.prompt("Enter API Key", hide_input=True)
        elif credential_type == "token":
            token = typer.prompt("Enter Token", hide_input=True)
        elif credential_type == "email":
            if not email:
                email = typer.prompt("Email Address")
            password = typer.prompt("Enter App Password", hide_input=True)

    if api_key:
        data["api_key"] = api_key
    if token:
        data["token"] = token
    if password:
        data["password"] = password

    if not data:
        _ch.error(
            "No secret data provided. Use --key, --token, --password, --stdin, or interactive mode."
        )
        raise typer.Exit(1)

    if provider == "firecrawl":
        _ch.dim("Optional — free tier includes 500 pages/month. Add a key for higher limits.")
        firecrawl_key = str(data.get("api_key") or "").strip()
        if firecrawl_key:
            try:
                from navig.integrations.firecrawl import FirecrawlClient

                is_valid, message = FirecrawlClient().validate_api_key(firecrawl_key)
            except Exception as e:  # noqa: BLE001
                _ch.error(f"Firecrawl key validation failed: {e}")
                raise typer.Exit(1) from e
            if not is_valid:
                _ch.error(f"Firecrawl API key rejected: {message}")
                raise typer.Exit(1)
            _ch.success(message)

    # Metadata
    metadata = {}
    if email:
        metadata["email"] = email

    try:
        cred_id = vault.add(
            provider=provider,
            credential_type=credential_type,
            data=data,
            profile_id=profile,
            label=label,
            metadata=metadata,
        )
        short_id = cred_id[:8]
        display_label = label or provider
        _ch.success(
            f"[bold]{display_label}[/bold] saved to vault  "
            f"[dim](ID: {short_id} · profile: {profile})[/dim]"
        )

        # Ask to test immediately (skip in non-interactive / stdin mode)
        if interactive and not from_stdin and _ch.confirm_action("Test this credential now?"):
            if not _run_test_by_id(cred_id):
                # The add succeeded; only the optional check failed. Say so plainly
                # rather than let a ✗ scroll past as if it were part of a success.
                _ch.warning(
                    f"  Credential saved, but validation did not pass — "
                    f"re-check it with: navig vault test {short_id}"
                )

    except Exception as e:
        _ch.error(f"Failed to add credential: {e}")
        raise typer.Exit(1) from e


@vault_app.command("info")
def info_credential(
    credential_id: str = typer.Argument(..., help="Credential ID (or first 8 chars), or a provider name with --profile"),
    profile: str = typer.Option(None, "--profile", "-P", help="Profile, when looking up by provider name"),
    test: bool = typer.Option(False, "--test/--no-test", help="Run a live connection test"),
    reveal: bool = typer.Option(False, "--reveal", help="Reveal secret values (DANGER!)"),
):
    """Show a full information panel for a credential.

    \b
    Displays identity, stored secret keys, last validation result, and recent
    audit history in a structured panel layout.

    \b
    Use --test to run a live connection probe against the provider API and
    refresh the cached validation result.

    \b
    Examples:
      navig vault info d08ae821
      navig vault info d08ae821 --test
      navig vault info d08ae821 --test --reveal
    """
    from rich.console import Group
    from rich.panel import Panel
    from rich.table import Table
    from rich.text import Text

    vault = _vault_mod.get_vault()

    # ── Resolve: short-ID prefix, full ID, or provider name (+ --profile) ───
    target_id = credential_id.strip()
    if len(target_id) <= 8:
        matches = [i for i in vault.list() if i.id.startswith(target_id)]
        if len(matches) > 1:
            _ch.error(
                f"Ambiguous short ID '{target_id}' matches {len(matches)} credentials — use more chars."
            )
            raise typer.Exit(1)
        if len(matches) == 1:
            target_id = matches[0].id

    # ── Load data ────────────────────────────────────────────────────────────
    cred = vault.get_by_id(target_id)
    if cred is None:
        # Fall back to a provider-name lookup (honours --profile), so e.g.
        # `navig vault info partner_center --profile connector` works.
        cred = vault.get(credential_id.strip(), profile_id=profile, caller="vault.info")
        if cred is not None:
            target_id = cred.id
    if cred is None:
        _ch.error(f"Credential '{credential_id}' not found (by id or provider).")
        raise typer.Exit(1)

    raw = vault._store.get_by_id(target_id)  # VaultItem — full metadata, no decrypt

    # ── Optional live test ───────────────────────────────────────────────────
    test_result = None
    if test:
        con = get_console()
        con.print(f"[dim]Running live test for [cyan]{cred.provider}[/cyan]…[/dim]")
        try:
            test_result = vault.test(target_id)
            # Write validation metadata back (same as cred test command)
            update_meta: dict = {
                "validation_success": bool(test_result.success),
                "validation_message": str(test_result.message or ""),
            }
            tested_at = getattr(test_result, "tested_at", None)
            if tested_at:
                update_meta["validation_tested_at"] = tested_at.isoformat()
            if isinstance(getattr(test_result, "details", None), dict):
                if test_result.details.get("validation_mode"):
                    update_meta["validation_mode"] = test_result.details["validation_mode"]
            vault.update(cred.id, metadata=update_meta)
            # Refresh raw item so panels show the updated metadata
            raw = vault._store.get_by_id(target_id)
        except Exception as exc:
            _ch.warning(f"Live test failed: {exc}")

    raw_meta = (raw.metadata if raw else {}) or {}
    con = get_console()

    # ── Section 1: Identity ──────────────────────────────────────────────────
    id_table = Table(box=None, show_header=False, padding=(0, 1))
    id_table.add_column("Key", style="dim", no_wrap=True)
    id_table.add_column("Value")

    active_flag = raw_meta.get("active", False)
    enabled_flag = cred.enabled

    id_table.add_row("ID", f"[cyan]{cred.id[:8]}[/cyan]  [dim]({cred.id})[/dim]")
    id_table.add_row("Provider", f"[green]{cred.provider}[/green]")
    id_table.add_row("Profile", f"[magenta]{cred.profile_id}[/magenta]")
    id_table.add_row("Label", cred.label or "[dim]—[/dim]")
    id_table.add_row("Type", cred.credential_type.value)
    id_table.add_row("Kind", raw.kind.value if raw else "[dim]?[/dim]")
    id_table.add_row("Version", str(raw.version) if raw else "[dim]?[/dim]")
    id_table.add_row("Active", "⭐ yes" if active_flag else "[dim]—[/dim]")
    id_table.add_row("Enabled", "✅ yes" if enabled_flag else "❌ no")
    id_table.add_row("Created", str(cred.created_at.strftime("%Y-%m-%d %H:%M:%S %Z")).strip())
    id_table.add_row(
        "Updated",
        str(cred.updated_at.strftime("%Y-%m-%d %H:%M:%S %Z")).strip() if cred.updated_at else "—",
    )
    id_table.add_row(
        "Last Used",
        str(cred.last_used_at.strftime("%Y-%m-%d %H:%M:%S %Z")).strip()
        if cred.last_used_at
        else "[dim]Never[/dim]",
    )

    identity_panel = Panel(id_table, title="[bold]Identity[/bold]", border_style="cyan")

    # ── Section 2: Secret Keys ───────────────────────────────────────────────
    keys_table = Table(box=None, show_header=False, padding=(0, 1))
    keys_table.add_column("Key", style="dim", no_wrap=True)
    keys_table.add_column("Value")

    if cred.data:
        for k, v in cred.data.items():
            if reveal:
                keys_table.add_row(k, f"[yellow]{v}[/yellow]")
            else:
                short = str(v)[:4] + "…" if v and len(str(v)) > 4 else "…"
                keys_table.add_row(
                    k, f"[dim]{short}[/dim]  [dim italic](--reveal to show)[/dim italic]"
                )
    else:
        keys_table.add_row("", "[dim italic]no secret data stored[/dim italic]")

    if reveal:
        keys_panel = Panel(
            keys_table,
            title="[bold yellow]⚠ Secret Keys (REVEALED)[/bold yellow]",
            border_style="yellow",
        )
    else:
        keys_panel = Panel(keys_table, title="[bold]Secret Keys[/bold]", border_style="blue")

    # ── Section 3: Validation ────────────────────────────────────────────────
    val_table = Table(box=None, show_header=False, padding=(0, 1))
    val_table.add_column("Key", style="dim", no_wrap=True)
    val_table.add_column("Value")

    v_success = raw_meta.get("validation_success")
    v_message = raw_meta.get("validation_message", "")
    v_tested_at = raw_meta.get("validation_tested_at", "")
    v_mode = raw_meta.get("validation_mode", "")

    if v_success is None and test_result is None:
        val_table.add_row("Status", "[dim italic]Never tested — run with --test[/dim italic]")
    else:
        # If we just ran a live test, use that result directly
        if test_result is not None:
            ok = test_result.success
            msg = test_result.message or ""
            details = getattr(test_result, "details", {}) or {}
        else:
            ok = bool(v_success)
            msg = v_message
            details = {}

        status_icon = "✅ passed" if ok else "❌ failed"
        val_table.add_row(
            "Status", f"[green]{status_icon}[/green]" if ok else f"[red]{status_icon}[/red]"
        )
        if msg:
            val_table.add_row("Message", msg)
        if v_tested_at:
            val_table.add_row("Tested At", v_tested_at.replace("T", " ").split(".")[0])
        if v_mode:
            val_table.add_row("Mode", v_mode)
        for dk, dv in details.items():
            if dk not in ("validation_mode",):
                val_table.add_row(dk, str(dv))

    val_color = "green" if v_success else ("red" if v_success is False else "dim")
    val_panel = Panel(val_table, title="[bold]Last Validation[/bold]", border_style=val_color)

    # ── Section 4: Recent Audit ──────────────────────────────────────────────
    audit_table = Table(box=None, show_header=True, padding=(0, 1))
    audit_table.add_column("Time", style="dim", no_wrap=True)
    audit_table.add_column("Action", style="bold")
    audit_table.add_column("Actor", style="dim")

    audit_logs = vault.get_audit_log(target_id, limit=5)
    if audit_logs:
        for entry in audit_logs:
            action = entry.get("action", "?")
            action_style = (
                "green"
                if action in ("created", "enabled", "activated")
                else "red"
                if action in ("deleted", "disabled")
                else "yellow"
            )
            audit_table.add_row(
                entry.get("timestamp", "")[:19],
                f"[{action_style}]{action}[/{action_style}]",
                entry.get("accessed_by", "—"),
            )
    else:
        audit_table.add_row("[dim]—[/dim]", "[dim italic]no audit entries[/dim italic]", "")

    audit_panel = Panel(audit_table, title="[bold]Recent Audit[/bold]", border_style="magenta")

    # ── Render ───────────────────────────────────────────────────────────────
    title_text = Text(
        f"  Credential Info — {cred.provider} / {cred.profile_id}  ",
        style="bold white on dark_blue",
    )
    con.print()
    con.print(title_text, justify="left")
    con.print(
        Panel(
            Group(identity_panel, keys_panel, val_panel, audit_panel), border_style="bright_black"
        )
    )


@vault_app.command("show")
def show_credential(
    credential_id: str = typer.Argument(..., help="Credential ID"),
    reveal: bool = typer.Option(False, "--reveal", help="Reveal secret values (DANGER!)"),
):
    """Show details of a credential (legacy — prefer `vault info` for the rich view)."""
    vault = _vault_mod.get_vault()
    cred = vault.get_by_id(credential_id)

    if not cred:
        _ch.error(f"Credential {credential_id} not found")
        raise typer.Exit(1)

    con = get_console()
    con.print(f"[bold cyan]Credential Details: {cred.id}[/bold cyan]")
    con.print(f"Provider: [green]{cred.provider}[/green]")
    con.print(f"Profile:  [magenta]{cred.profile_id}[/magenta]")
    con.print(f"Type:     {cred.credential_type.value}")
    con.print(f"Label:    {cred.label}")
    con.print(f"Enabled:  {'✅' if cred.enabled else '❌'}")
    con.print(f"Created:  {cred.created_at}")
    con.print(f"Updated:  {cred.updated_at}")
    con.print(f"Used:     {cred.last_used_at or 'Never'}")

    con.print("\n[bold]Metadata:[/bold]")
    _rprint(cred.metadata)

    con.print("\n[bold]Data:[/bold]")
    if reveal:
        _ch.warning("Revealing secrets!")
        _rprint(cred.data)
    else:
        masked = dict.fromkeys(cred.data.keys(), "***")
        _rprint(masked)
        _ch.info("Use --reveal to see secret values")
    _ch.dim("Tip: `navig vault info` shows the full rich inspector panel.")


@vault_app.command("edit")
def edit_credential(
    credential_id: str = typer.Argument(..., help="Credential ID"),
    label: str = typer.Option(None, "--label", "-l", help="New label"),
    api_key: str = typer.Option(None, "--key", help="New API key value"),
    token: str = typer.Option(None, "--token", help="New token value"),
    password: str = typer.Option(None, "--password", help="New password value"),
    category: str = typer.Option(None, "--category", "-c", help="Set the category (ai, social, infra, …)"),
    issuer: str = typer.Option(None, "--issuer", help="Who issued it (e.g. 'Meta (Graph API)')"),
    website: str = typer.Option(None, "--website", help="Where it is managed (e.g. developers.facebook.com)"),
    note: str = typer.Option(None, "--note", help="A short note (stored unencrypted — no secrets)"),
    add_tag: list[str] = typer.Option(None, "--tag", "-t", help="Add a tag (repeatable)"),
    remove_tag: list[str] = typer.Option(None, "--untag", help="Remove a tag (repeatable)"),
):
    """Edit an existing credential — its value, or its name / organisation only.

    Name and organisation changes never touch the secret itself.
    """
    vault = _vault_mod.get_vault()

    data = {}
    if api_key:
        data["api_key"] = api_key
    if token:
        data["token"] = token
    if password:
        data["password"] = password

    meta: dict = {}
    for key, val in (("category", category), ("issuer", issuer),
                     ("website", website), ("notes", note)):
        if val is not None:
            meta[key] = val
    if add_tag or remove_tag:
        item = vault.store().get_by_id(credential_id)
        if item is None:
            _ch.error(f"Credential {credential_id} not found.")
            raise typer.Exit(1)
        tags = [t for t in (item.metadata.get("tags") or []) if t not in (remove_tag or [])]
        tags += [t for t in (add_tag or []) if t not in tags]
        meta["tags"] = tags

    if not (label or data or meta):
        _ch.warning("Nothing to update.")
        return

    if data and (label or meta):
        # one call for the value, one for metadata — the value path never sees
        # metadata, and the metadata path never rewrites the secret
        if not vault.update(credential_id, data=data):
            _ch.error(f"Credential {credential_id} not found, or its value could not be merged.")
            raise typer.Exit(1)
        data = {}

    if vault.update(credential_id, data=data if data else None, label=label,
                    metadata=meta or None):
        _ch.success(f"Credential {credential_id} updated.")
    else:
        _ch.error(f"Credential {credential_id} not found.")
        raise typer.Exit(1)


def _resolve_cred_for_deletion(vault, target: str):
    """Resolve a provider name or credential ID to a Credential object.

    Tries in order:
    1. Exact provider name  (e.g. ``openai``, ``github_models``)
    2. Credential UUID / short-ID via ``get_by_id``
    3. Case-insensitive provider scan across all credentials
    """
    # 1. provider name
    cred = vault.get(target)
    if cred:
        return cred

    # 2. credential ID
    cred = vault.get_by_id(target)
    if cred:
        return cred

    # 3. fuzzy: scan all credentials, match provider or label case-insensitively
    target_lower = target.lower()
    for c in vault.list_creds():
        if (c.provider or "").lower() == target_lower or (c.label or "").lower() == target_lower:
            return vault.get_by_id(c.id)

    return None


@vault_app.command("delete")
def delete_credential(
    target: str = typer.Argument(..., help="Provider name (e.g. openai) or credential ID"),
    force: bool = typer.Option(False, "--force", "-f", help="Skip confirmation prompt"),
):
    """Delete a vault credential by provider name or credential ID.

    Examples:

        navig vault delete openai

        navig vault delete github_models

        navig vault delete 6a858358 --force
    """
    vault = _vault_mod.get_vault()
    cred = _resolve_cred_for_deletion(vault, target)

    if not cred:
        _ch.error(f"No vault entry found for '{target}'. Run `navig vault list` to see available entries.")
        raise typer.Exit(1)

    provider_display = cred.provider or cred.label or cred.id
    label_display = cred.label or "(no label)"

    if not force:
        _ch.warning(f"About to permanently delete: [bold]{label_display}[/bold] (provider: {provider_display}, id: {cred.id})")
        if not _ch.confirm_action("Delete this credential?"):
            raise typer.Abort()

    if vault.delete(cred.id):
        _ch.success(f"Deleted '{provider_display}' from vault.")
    else:
        _ch.error("Failed to delete credential.")
        raise typer.Exit(1)


@vault_app.command("classify")
def vault_classify(
    apply: bool = typer.Option(False, "--apply", help="Write the proposed names/categories/tags"),
    category: str | None = typer.Option(None, "--category", "-c", help="Only show this category"),
    json_output: bool = typer.Option(False, "--json", help="Output in JSON format"),
):
    """Organise the vault: name, category, issuer, website and tags for every item.

    Dry-run by default — prints what each item is and where it comes from (issuer
    and website inferred from the value's SHAPE, e.g. `EAA…` → Meta). `--apply`
    writes METADATA ONLY: names only items that have none, never overwrites an
    existing name/category/issuer/website, merges tags, and tags byte-identical
    values `duplicate-of:<other>`. Secret values are read in memory and never
    printed (the Hint column shows at most 4 characters). Logins, sessions, host
    passwords and personal items are classified by path alone — never read.
    """
    from navig_vault import classify as _cls  # noqa: PLC0415

    vault = _vault_mod.get_vault()
    records = []
    for item in vault.list():
        value = None
        if not _cls.is_sensitive(item.label):
            try:
                value = _cls.value_of(vault.get_bytes(item.label))
            except Exception:  # noqa: BLE001 — unreadable: classify by path only
                value = None
        records.append({"id": item.id, "label": item.label, "provider": item.provider,
                        "metadata": dict(item.metadata), "value": value})
    rows = _cls.plan_items(records)
    del records  # drop the in-memory values as soon as the plan exists
    if category:
        rows = [r for r in rows if r["category"] == category]

    applied = 0
    if apply:
        for r in rows:
            ch = dict(r["changes"])
            if not ch:
                continue
            new_label = ch.pop("label", None)
            if vault.update(r["id"], label=new_label, metadata=ch or None):
                applied += 1

    if json_output:
        _ch.emit_json({"applied": applied if apply else None,
                       "items": [{k: v for k, v in r.items() if k != "id"} for r in rows]},
                      ensure_ascii=False, indent=2)
        return

    table = _Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Category", style="blue", no_wrap=True)
    table.add_column("Name", no_wrap=True)
    table.add_column("Storage path", style="dim", no_wrap=True)
    table.add_column("Issuer · website", no_wrap=True)
    table.add_column("Hint", style="dim", no_wrap=True)
    table.add_column("Tags", style="yellow")
    for r in sorted(rows, key=lambda r: (r["category"], r["name"].lower())):
        name = r["name"]
        if "label" in r["changes"]:
            name = f"[green]{name}[/green]" + ("" if apply else " [dim](new)[/dim]")
        site = " · ".join(x for x in (r["issuer"], r["website"]) if x) or "-"
        table.add_row(r["category"], name, r["label"], site, r["hint"] or "-",
                      ", ".join(r["tags"]) or "")
    con = get_console()
    con.print(table)
    pending = sum(1 for r in rows if r["changes"])
    named = sum(1 for r in rows if "label" in r["changes"])
    if apply:
        _ch.success(f"Organised {applied} item(s) — metadata only, no secret was rewritten.")
    else:
        _ch.info(f"{len(rows)} item(s) · {named} would get a name · {pending} would change",
                 "Apply with:  navig vault classify --apply")


@vault_app.command("test")
def test_credential(
    target: str | None = typer.Argument(None, help="Credential ID OR Provider Name"),
    profile: str | None = typer.Option(
        None, "--profile", "-P", help="Profile (if target is provider)"
    ),
    provider: str | None = typer.Option(
        None,
        "--provider",
        help="Force provider mode (fixes ambiguous short names)",
    ),
    credential_id: str | None = typer.Option(
        None,
        "--id",
        help="Force credential ID mode",
    ),
):
    """Test a credential against the provider API."""
    vault = _vault_mod.get_vault()
    try:
        mode, resolved = _resolve_test_target_mode(vault, target or "", provider, credential_id)
    except ValueError as exc:
        _ch.error(str(exc))
        raise typer.Exit(1) from None

    con = get_console()
    con.print(f"Running validation for [cyan]{resolved}[/cyan]...")

    try:
        if mode == "id":
            result = vault.test(resolved)
            credential = vault.get_by_id(resolved, caller="vault.test")
        else:
            result = vault.test_provider(resolved, profile_id=profile)
            credential = vault.get(resolved, profile_id=profile, caller="vault.test")
    except Exception as exc:
        exc_name = exc.__class__.__name__
        if exc_name == "VaultEncryptionError":
            _ch.error(
                "Vault decryption failed for this credential. Re-import the key (or reset broken entry) and try again."
            )
            con.print(
                "[yellow]Tip:[/yellow] Use `navig vault list`, delete the broken provider entry, then add it again from your backup .env."
            )
            raise typer.Exit(1) from None
        raise

    _record_validation_metadata(vault, credential, result)

    if result.success:
        _ch.success("Validation successful!")
        con.print(f"[green]{result.message}[/green]")
        if result.details:
            _rprint(result.details)
    else:
        _ch.error("Validation failed.")
        con.print(f"[red]{result.message}[/red]")
        if result.details:
            _rprint(result.details)
        raise typer.Exit(1)



@vault_app.command("disable")
def disable_credential(credential_id: str = typer.Argument(..., help="Credential ID")):
    """Disable a credential."""
    vault = _vault_mod.get_vault()
    if vault.disable(credential_id):
        _ch.success(f"Credential {credential_id} disabled.")
    else:
        _ch.error(f"Credential {credential_id} not found.")
        raise typer.Exit(1)


@vault_app.command("enable")
def enable_credential(credential_id: str = typer.Argument(..., help="Credential ID")):
    """Enable a credential."""
    vault = _vault_mod.get_vault()
    if vault.enable(credential_id):
        _ch.success(f"Credential {credential_id} enabled.")
    else:
        _ch.error(f"Credential {credential_id} not found.")
        raise typer.Exit(1)


@vault_app.command("clone")
def clone_credential(
    credential_id: str = typer.Argument(..., help="Source Credential ID"),
    profile: str = typer.Argument(..., help="Target Profile ID"),
    label: str | None = typer.Option(None, "--label", "-l", help="New label"),
):
    """Clone a credential to a different profile."""
    vault = _vault_mod.get_vault()
    new_id = vault.clone(credential_id, profile, label)

    if new_id:
        _ch.success(f"Credential cloned to profile '{profile}'. New ID: {new_id}")
    else:
        _ch.error(f"Source credential {credential_id} not found.")
        raise typer.Exit(1)


@vault_app.command("providers")
def list_providers():
    """List supported providers with built-in validation."""
    providers = _validators_mod.list_supported_validators()
    con = get_console()
    con.print("Supported Providers (with validation):")
    for p in providers:
        con.print(f"  • {p}")


def _audit_row(log: dict) -> dict[str, str]:
    """One audit entry in the table's terms, whichever store wrote it.

    The v2 vault store names its columns ``ts`` / ``item_id`` / ``actor``; the
    legacy store used ``timestamp`` / ``credential_id`` / ``accessed_by``.
    Reading only the legacy names made ``navig vault audit`` crash with
    ``KeyError: 'timestamp'`` on every v2 vault.
    """
    return {
        "timestamp": str(log.get("timestamp") or log.get("ts") or ""),
        "credential_id": str(log.get("credential_id") or log.get("item_id") or ""),
        "action": str(log.get("action") or ""),
        "accessed_by": str(log.get("accessed_by") or log.get("actor") or ""),
    }


@vault_app.command("audit")
def show_audit_log(
    credential_id: str | None = typer.Argument(None, help="Optional Credential ID"),
    limit: int = typer.Option(50, "--limit", "-n", help="Number of entries"),
):
    """Show audit log for credentials."""
    vault = _vault_mod.get_vault()
    logs = vault.get_audit_log(credential_id, limit)

    table = _Table(title="Credential Audit Log")
    table.add_column("Time", style="dim")
    table.add_column("Credential", style="cyan")
    table.add_column("Action", style="bold")
    table.add_column("Accessed By")

    for log in logs:
        row = _audit_row(log)
        action_style = (
            "green"
            if row["action"] in ("created", "enabled")
            else (
                "red"
                if row["action"] in ("deleted", "disabled")
                else "yellow"
                if row["action"] == "updated"
                else "white"
            )
        )

        table.add_row(
            row["timestamp"],
            row["credential_id"],
            f"[{action_style}]{row['action']}[/{action_style}]",
            row["accessed_by"],
        )

    get_console().print(table)


@vault_app.command("activate")
def activate_credential(
    credential_id: str = typer.Argument(
        ..., help="Credential ID (or first 8 chars) to mark as active"
    ),
):
    """Set a credential as the active (preferred) one for its provider.

    \b
    When two credentials share a provider (e.g. two openai keys on different
    profiles), this pins which one get_api_key() returns when no profile is
    explicitly specified.

    \b
    Example:
      navig vault activate d08ae821
    """
    vault = _vault_mod.get_vault()

    target_id = credential_id.strip()
    if len(target_id) <= 8:
        all_items = vault.list()
        matches = [i for i in all_items if i.id.startswith(target_id)]
        if not matches:
            _ch.error(f"No credential found with ID starting with '{target_id}'.")
            raise typer.Exit(1)
        if len(matches) > 1:
            _ch.error(
                f"Ambiguous short ID '{target_id}' matches {len(matches)} credentials — use more chars."
            )
            raise typer.Exit(1)
        target_id = matches[0].id

    ok = vault.activate(target_id)
    if not ok:
        _ch.error(f"Credential '{target_id}' not found.")
        raise typer.Exit(1)

    item = next((i for i in vault.list() if i.id == target_id), None)
    provider = item.provider if item else "?"
    _ch.success(f"\\[{provider}] Credential {target_id[:8]} is now active.")
    _ch.dim("Use 'navig vault list' to confirm  ⭐")


# ============================================================================
# PROFILE COMMANDS
# ============================================================================


@profile_app.command("list")
def list_profiles():
    """List all credential profiles."""
    vault = _vault_mod.get_vault()
    profiles = vault.list_profiles()
    active = vault.get_active_profile()

    if active not in profiles:
        profiles.append(active)

    con = get_console()
    con.print("Available Profiles:")
    for p in profiles:
        is_active = p == active
        marker = "⭐" if is_active else "  "
        style = "bold green" if is_active else "white"
        con.print(f"{marker} [{style}]{p}[/{style}]")


@profile_app.command("use")
def use_profile(profile_id: str = typer.Argument(..., help="Profile ID to activate")):
    """Set the active profile."""
    vault = _vault_mod.get_vault()
    vault.set_active_profile(profile_id)
    _ch.success(f"Active profile set to: {profile_id}")


def _credential_in_profile(vault, provider: str, profile: str, *, caller: str):
    """The credential stored under EXACTLY *profile*, or None.

    ``vault.get()`` falls back to the ``default`` profile when *profile* has
    nothing — right for a READ, wrong for anything about to write or delete:
    "is there a ``sandbox`` credential?" was answered with the default one, so
    ``vault set stripe <key> --profile sandbox`` overwrote the default stripe key
    in place (2026-10-10), ``vault add --profile X`` refused because X looked
    taken, and ``vault delete --profile X`` would have deleted the default.
    Checked here on the credential's own ``profile_id`` so it holds for every
    navig-vault version, with no new engine API to keep in step.
    """
    cred = vault.get(provider, profile_id=profile, caller=caller)
    if cred is None and _stored_but_unreadable(vault, provider, profile):
        # get() answers None for an UNREADABLE credential too (a transient SQLite
        # lock, a DEK sealed under another key). Every caller here takes None as
        # "absent" and writes a fresh credential under the same label — which
        # replaces the live secret and drops the fields this write did not name.
        _ch.error(
            f"The stored '{provider}' credential (profile {profile or 'default'}) "
            "exists but cannot be read right now — nothing was written. Retry; if it "
            "stays unreadable, check `navig vault status`."
        )
        raise typer.Exit(1)
    if cred is None or getattr(cred, "profile_id", "default") != (profile or "default"):
        return None
    return cred


def _stored_but_unreadable(vault, provider: str, profile: str) -> bool:
    """True when the label-direct credential for *provider*/*profile* exists and is
    enabled — i.e. a ``None`` from ``vault.get()`` meant UNREADABLE, not absent.

    A disabled credential is excluded: get() hides those by design.
    """
    p = (profile or "default").strip()
    label = provider.lower().strip() if p == "default" else f"{provider.lower().strip()}/{p}"
    try:
        version = vault.version_of(label)
    except Exception:  # noqa: BLE001 — an engine without version_of cannot tell; keep old behaviour
        return False
    if not isinstance(version, int) or version <= 0:
        return False
    try:
        item = vault.store().get(label)
    except Exception:  # noqa: BLE001
        return True
    return item is not None and bool(item.metadata.get("enabled", True))


def _parse_vault_path(path: str) -> tuple[str, str]:
    """Parse a vault key path into (provider, data_key).

    Supports:
      nvidia/api_key     → ("nvidia", "api_key")
      openai/api_key     → ("openai", "api_key")
      openai             → ("openai", "api_key")  via PROVIDER_DEFAULTS
      openai_api_key     → ("openai", "api_key")  underscore heuristic
      openai/api-key     → ("openai", "api_key")  hyphen spelling (provider manifests use it)
    """
    if "/" in path:
        provider, _, data_key = path.partition("/")
        data_key = data_key.strip().lower()
        # `openai/api-key` is the spelling provider manifests advertise; it must reach
        # the credential's `api_key`, not become an own-path secret nothing reads.
        if data_key.replace("-", "_") in _CREDENTIAL_FIELDS:
            data_key = data_key.replace("-", "_")
        return provider.strip().lower(), data_key

    lower = path.lower()
    # Known provider shortcut (e.g. "openai", "nvidia")
    if lower in PROVIDER_DEFAULTS:
        canonical, _, default_key, _ = PROVIDER_DEFAULTS[lower]
        return canonical, default_key

    # Heuristic: provider_api_key / provider_token / provider_secret
    for suffix in ("_api_key", "_token", "_secret", "_password"):
        if lower.endswith(suffix):
            provider = lower[: -len(suffix)]
            data_key = suffix.lstrip("_")
            return provider, data_key

    # Fall back: treat whole path as provider with api_key
    return lower, "api_key"


#: The fields a provider credential holds. Any other sub-key in a slash path is
#: a separate secret stored at that path (see `vault set`).
_CREDENTIAL_FIELDS = frozenset({"api_key", "token", "password", "secret"})


def _secret_from_sources(
    value: str | None, from_env: str | None, from_file: str | None, use_stdin: bool
) -> str:
    """The secret for `vault set`, from exactly one source — argv only as a last resort.

    A value typed on the command line lands in shell history and, while the
    command runs, in every process listing. stdin / a hidden prompt / an env var /
    a file do not. The positional value keeps working (CLI contract) with a warning.
    """
    sources = [s for s in (value is not None, bool(from_env), bool(from_file), use_stdin) if s]
    if len(sources) > 1:
        _ch.error("Give the secret ONE way: a value, --from-env, --from-file or --stdin.")
        raise typer.Exit(2)
    if from_env:
        secret = os.environ.get(from_env, "")
        if not secret:
            _ch.error(f"Environment variable {from_env} is empty or unset.")
            raise typer.Exit(1)
        return secret
    if from_file:
        from navig.platform.paths import resolve_user_path

        try:
            return resolve_user_path(from_file).read_text(encoding="utf-8").rstrip("\r\n")
        except OSError as exc:
            _ch.error(f"Cannot read {from_file} ({type(exc).__name__})")
            raise typer.Exit(1) from None
    if value is not None:
        print(  # noqa: T201 — a warning on stderr, stdout untouched
            "warning: a secret on the command line is kept in shell history; "
            "prefer --stdin or the prompt (run without a value).",
            file=sys.stderr,
        )
        return value
    if use_stdin or sys.stdin is None or not sys.stdin.isatty():
        # Not a hidden prompt on a pipe: on Windows that blocks forever (msvcrt).
        # The whole stream: a private key is several lines, and keeping only the first
        # one reported success over a destroyed secret.
        secret = (sys.stdin.read() if sys.stdin is not None else "").rstrip("\r\n")
    else:
        secret = typer.prompt("Secret value", hide_input=True)
    if not secret:
        _ch.error("No secret given.")
        raise typer.Exit(1)
    return secret


def _set_vault_ref(path: str, value: str, expect_version: int | None) -> None:
    """`navig vault set vault://…` — one item at the reference's label, CAS-aware."""
    from navig_vault.refs import parse_ref
    from navig_vault.store import VaultConflict

    try:
        ref = parse_ref(path)
    except ValueError as exc:
        _ch.error(str(exc))
        raise typer.Exit(2) from None
    if ref.field or ref.version is not None:
        _ch.error("`vault set` writes a whole item: drop the #field / ?v= part.")
        raise typer.Exit(2)
    vault = _vault_mod.get_vault()
    try:
        vault.put(ref.label, json.dumps({"value": value}).encode(), expected_version=expect_version)
    except VaultConflict as exc:
        _ch.error(str(exc))
        raise typer.Exit(1) from None
    _ch.success(f"Stored {ref.uri()} (version {vault.version_of(ref.label)})")


@vault_app.command("set")
def vault_set(
    path: str = typer.Argument(
        ...,
        help="Key path: provider/data_key  (e.g. nvidia/api_key, openai, telegram/token) or vault://…",
    ),
    value: str = typer.Argument(
        None, help="Secret value (prefer the prompt or --stdin: argv lands in shell history)"
    ),
    profile: str = typer.Option("default", "--profile", "-P", help="Credential profile"),
    label: str = typer.Option(None, "--label", "-l", help="Human-readable label"),
    use_stdin: bool = typer.Option(False, "--stdin", help="Read the secret from stdin"),
    from_env: str = typer.Option(None, "--from-env", help="Read the secret from this environment variable"),
    from_file: str = typer.Option(None, "--from-file", help="Read the secret from this file"),
    expect_version: int = typer.Option(
        None, "--expect-version", help="vault:// only — fail unless the item is still at this version (0 = new)"
    ),
):
    """Set (add or update) a credential in the vault.

    \b
    Examples:
      navig vault set openai                       # prompts, hidden
      printf %s "$TOKEN" | navig vault set telegram/token --stdin
      navig vault set vault://hosts/cybesis-vps/ssh --from-env SSH_PW
      navig vault set nvidia/api_key nvapi-xxxx    # works, but stays in history
    """
    value = _secret_from_sources(value, from_env, from_file, use_stdin)
    if path.startswith("vault://"):
        _set_vault_ref(path, value, expect_version)
        return
    if expect_version is not None:
        _ch.error("--expect-version applies to vault:// paths.")
        raise typer.Exit(2)
    # NAVIG itself used to print this name; the split below would file the token under a
    # provider called "telegram_bot", which nothing reads.
    if path.strip().lower() == "telegram_bot_token":
        path = "telegram/token"
    vault = _vault_mod.get_vault()
    provider, data_key = _parse_vault_path(path)

    # A slash path that names its OWN sub-key (`schema/architect_seal_key`) is a
    # separate secret stored at that path, nothing more. It used to be normalised
    # to `api_key` and merged into the provider's credential as well — so it
    # silently REPLACED an unrelated secret (and its label) that happened to share
    # the provider name. Only the credential's own fields reach the credential.
    if "/" in path and data_key not in _CREDENTIAL_FIELDS:
        vault.put(path, json.dumps({"value": value}).encode())
        _ch.success(f"Stored [bold]{path}[/bold] (its own secret; no provider credential touched)")
        return

    # A label is changed only when asked: `vault set openai sk-new` rotates the key,
    # it does not rename the credential to the provider's default title.
    explicit_label = label is not None

    # Map data_key to the correct field
    if data_key in ("token",):
        cred_type = "token"
    elif data_key in ("password", "secret"):
        cred_type = "password"
    else:
        cred_type = "api_key"
        data_key = "api_key"  # normalise

    data = {data_key: value}

    # Resolve display label from PROVIDER_DEFAULTS if not given
    if label is None:
        defaults = PROVIDER_DEFAULTS.get(provider)
        label = defaults[3] if defaults else provider.title()

    # Check if a credential already exists for this EXACT provider+profile → update
    # (see _credential_in_profile: a fallback match is another profile's key).
    existing = _credential_in_profile(vault, provider, profile, caller="vault.set")
    if existing is not None:
        if not vault.update(existing.id, data=data, label=label if explicit_label else None):
            # update() refuses (returns False) when the existing secret could not be
            # read or is not a JSON object to merge into — the new value was NOT stored.
            _ch.error(
                f"Could not update credential for {provider} (ID: {existing.id}): the "
                "existing secret is unreadable or not mergeable. Retry, or delete and re-add it."
            )
            raise typer.Exit(1)
        _ch.success(f"Updated credential for [bold]{provider}[/bold] (ID: {existing.id})")
    else:
        cred_id = vault.add(
            provider=provider,
            credential_type=cred_type,
            data=data,
            profile_id=profile,
            label=label,
        )
        _ch.success(f"Stored credential for [bold]{provider}[/bold] (ID: {cred_id})")

    # Direct label write for dot/slash-notation paths (e.g. telegram.user_id)
    # vault.add() above stores using provider/profile credential model; also store
    # under the exact path label so that get_secret(path) works for path resolvers.
    # That label is unscoped (path resolvers have no profile), and for a dotted path
    # it IS the default credential's label — so only the default profile writes it.
    # A `--profile sandbox` mirror used to overwrite the default's value.
    if ("." in path or "/" in path) and (profile or "default") == "default":
        try:
            vault.put(path, json.dumps({"value": value}).encode())
        except Exception:
            pass  # best-effort; the provider/profile record above is the canonical store


def _get_vault_ref(path: str, *, reveal: bool, raw: bool) -> None:
    """`navig vault get vault://…` — through the federation client (local vault first)."""
    from navig.vault.federation_client import resolve

    try:
        secret = resolve(path)
    except ValueError as exc:  # bad reference / no such field
        if not raw:
            _ch.error(str(exc))
        raise typer.Exit(2 if "reference" in str(exc) else 1) from None
    except KeyError:
        if not raw:
            _ch.error(f"Nothing stored at {path}")
        raise typer.Exit(1) from None
    except Exception as exc:  # noqa: BLE001 — locked / authority down: the class, never a value
        if not raw:
            _ch.error(f"Could not read {path} ({type(exc).__name__}: {exc})")
        raise typer.Exit(1) from None
    if raw:
        print(secret)  # noqa: T201 — clean machine-readable output
    elif reveal:
        _ch.warning("Revealing secret!")
        _rprint(secret)
    else:
        _rprint(f"[dim]{path}:[/dim] {'*' * min(len(secret), 12)} (use --reveal to show)")


@vault_app.command("get")
def vault_get(
    path: str = typer.Argument(..., help="Key path: provider or provider/data_key"),
    reveal: bool = typer.Option(False, "--reveal", "-r", help="Show the actual secret value"),
    raw: bool = typer.Option(
        False, "--raw", help="Print ONLY the secret to stdout (machine-readable; implies --reveal). "
        "Exits non-zero if not found. Used by clients (e.g. navig-echo) to resolve secrets."
    ),
    profile: str = typer.Option("default", "--profile", "-P", help="Credential profile"),
):
    """Get a credential value from the vault (masked unless --reveal / --raw)."""
    if path.startswith("vault://"):
        _get_vault_ref(path, reveal=reveal, raw=raw)
        return
    vault = _vault_mod.get_vault()
    provider, data_key = _parse_vault_path(path)
    cred = vault.get(provider, profile_id=profile, caller="vault.get")

    # For dot-notation or slash paths try a direct label lookup in the unified vault.
    # A slash path naming its own sub-key is read from its path record even when a
    # credential for the same provider exists (that is where `vault set` keeps it).
    # The label is the unscoped (default-profile) mirror, so another profile reads
    # its own credential instead — the label answered `--profile sandbox` with the
    # default's value, silently.
    own_sub_key = "/" in path and data_key not in _CREDENTIAL_FIELDS
    path_like = "." in path or "/" in path
    if own_sub_key or (path_like and (cred is None or (profile or "default") == "default")):
        try:
            from navig.vault.core import reveal_secret

            # reveal_secret unwraps the SecretStr; the old bare .strip() raised and
            # was swallowed, so `navig vault get a/b` never resolved slash-path labels.
            resolved_secret = reveal_secret(vault, path)
            if resolved_secret:
                if raw:
                    print(resolved_secret)  # noqa: T201 — clean machine-readable output
                elif reveal:
                    _ch.warning("Revealing secret!")
                    _rprint(resolved_secret)
                else:
                    _rprint(
                        f"[dim]{path}:[/dim] {'*' * min(len(resolved_secret), 12)} (use --reveal to show)"
                    )
                return
        except (KeyError, Exception):
            pass  # path not found as label; fall through to provider credential lookup

    if cred is None:
        if raw:
            raise typer.Exit(1)  # silent non-zero exit for machine callers
        _ch.error(f"No credential found for provider '{provider}' in profile '{profile}'.")
        _ch.info("Use 'navig vault set <path> <value>' to add one.")
        raise typer.Exit(1)

    secret = cred.data.get(data_key, "")
    if not secret and path_like:
        # A dotted path's default credential shares its label with the mirror, which
        # stores `{"value": …}`.
        secret = cred.data.get("value", "")
    if not secret:
        # A present provider but an absent/empty data_key is "not found" — exit
        # non-zero in EVERY mode so existence probes are reliable. Previously masked
        # and --reveal printed an empty value and exited 0; only --raw signalled.
        if not raw:
            _ch.error(f"No value for '{provider}/{data_key}' in profile '{profile}'.")
        raise typer.Exit(1)
    # vault.get() falls back to the default profile when the one asked for is empty.
    # Reads keep that (keys stored before a profile switch still resolve), but it
    # must not be silent: `vault get stripe --profile sandbox` returned the DEFAULT
    # stripe key with no hint, and a caller took it for the sandbox one (2026-10-10).
    # --raw keeps stdout to the bare secret for machine callers; the note goes to stderr.
    found_in = getattr(cred, "profile_id", None) or "default"
    if found_in != (profile or "default"):
        note = (
            f"Profile '{profile}' has no '{provider}' credential; "
            f"this is the '{found_in}' profile's value."
        )
        if raw:
            print(f"warning: {note}", file=sys.stderr)  # noqa: T201 — stdout stays the secret
        else:
            _ch.warning(note)
    if raw:
        print(secret)  # noqa: T201 — clean machine-readable output
    elif reveal:
        _ch.warning("Revealing secret!")
        _rprint(secret)
    else:
        _rprint(
            f"[dim]{provider}/{data_key}:[/dim] {'*' * min(len(secret), 12)} (use --reveal to show)"
        )


@vault_app.command("validate")
def vault_validate(
    provider: str = typer.Argument(..., help="Provider name (e.g. nvidia, openai)"),
    profile: str = typer.Option(None, "--profile", "-P", help="Credential profile"),
):
    """Validate a credential against the provider's API."""
    vault = _vault_mod.get_vault()
    con = get_console()
    con.print(f"Running validation for [cyan]{provider}[/cyan]...")
    try:
        result = vault.test_provider(provider, profile_id=profile)
        cred = vault.get(provider, profile_id=profile, caller="vault.validate")
        if cred is not None:
            tested_at = getattr(result, "tested_at", None)
            meta = {
                "validation_success": bool(result.success),
                "validation_message": str(result.message or ""),
            }
            if tested_at:
                meta["validation_tested_at"] = tested_at.isoformat()
            vault.update(cred.id, metadata=meta)
    except Exception as exc:
        _ch.error(f"Validation error: {exc}")
        raise typer.Exit(1) from exc

    if result.success:
        _ch.success("Validation successful!")
        con.print(f"[green]{result.message}[/green]")
        if result.details:
            _rprint(result.details)
    else:
        _ch.error("Validation failed.")
        con.print(f"[red]{result.message}[/red]")
        if result.details:
            _rprint(result.details)
        raise typer.Exit(1)


@vault_app.command("check-all")
def vault_check_all(
    json_output: bool = typer.Option(False, "--json", help="Output results as JSON"),
    profile: str = typer.Option(None, "--profile", "-P", help="Filter by profile"),
) -> None:
    """Validate every stored credential and print a status table.

    Exits with code 1 if any credential fails validation.
    Use --json for machine-readable output (CI-friendly).
    """
    vault = _vault_mod.get_vault()
    creds = vault.list_creds(profile_id=profile)
    creds = [c for c in creds if c.enabled]

    if not creds:
        _ch.warning("Vault is empty — nothing to check.")
        return

    con = get_console()
    results: list[dict] = []
    any_failed = False

    for cred in creds:
        validator = _validators_mod.get_validator(cred.provider)
        try:
            result = validator.validate(cred)
        except Exception as exc:  # noqa: BLE001
            from navig.vault.types import TestResult  # noqa: PLC0415

            result = TestResult(success=False, message=f"Unexpected error: {exc}")

        if not result.success:
            any_failed = True

        is_generic = type(validator).__name__ == "GenericValidator"
        validation_mode = "presence" if is_generic else "remote"

        results.append(
            {
                "id": cred.id,
                "provider": cred.provider,
                "label": cred.label,
                "success": result.success,
                "message": result.message or "",
                "details": result.details or {},
                "validation_mode": validation_mode,
            }
        )

    if json_output:
        _ch.emit_json(results, default=str)
        if any_failed:
            raise typer.Exit(1)
        return

    table = _Table(title="Vault Key Health Check")
    table.add_column("Provider", style="cyan")
    table.add_column("Label")
    table.add_column("Status", justify="center")
    table.add_column("Mode", style="dim")
    table.add_column("Details")

    for r in results:
        icon = "\u2705 OK" if r["success"] else "\u274c FAIL"
        details_str = ""
        if r["details"]:
            details_str = "  ".join(f"{k}={v}" for k, v in list(r["details"].items())[:3])
        elif r["message"]:
            details_str = r["message"][:60]
        table.add_row(
            r["provider"],
            r["label"],
            icon,
            r["validation_mode"],
            details_str,
        )

    con.print(table)
    total = len(results)
    passed = sum(1 for r in results if r["success"])
    failed = total - passed

    if any_failed:
        con.print(f"[red]\u274c {failed}/{total} credential(s) failed.[/red]")
        raise typer.Exit(1)
    else:
        con.print(f"[green]\u2705 All {total} credential(s) passed.[/green]")


@vault_app.command("remove")
def vault_delete(
    path: str = typer.Argument(..., help="Provider name or provider/data_key"),
    profile: str = typer.Option("default", "--profile", "-P", help="Credential profile"),
    force: bool = typer.Option(False, "--force", "-f", help="Skip confirmation"),
):
    """Delete a credential by provider path (`provider` or `provider/data_key`)."""
    vault = _vault_mod.get_vault()
    provider, _ = _parse_vault_path(path)
    # Exact profile: `vault delete stripe --profile sandbox` with no sandbox
    # credential must report "not found", never resolve to — and delete — the default.
    cred = _credential_in_profile(vault, provider, profile, caller="vault.delete")

    if cred is None:
        _ch.error(f"No credential found for provider '{provider}' in profile '{profile}'.")
        raise typer.Exit(1)

    if not force and not _ch.confirm_action(f"Delete credential for '{provider}' ({cred.id})?"):
        raise typer.Abort()

    if vault.delete(cred.id):
        _ch.success(f"Deleted credential for '{provider}'.")
    else:
        _ch.error("Failed to delete credential.")
        raise typer.Exit(1)


# `navig vault export --svg | open | import | opener` — sealed SVG exports (own module).
from navig_vault.commands.vault_svg import register as _register_svg  # noqa: E402

_register_svg(vault_app)

# `navig vault status | run | rotate | backup | restore | recovery` — key custody (own module).
from navig_vault.commands.vault_keys import register as _register_keys  # noqa: E402

_register_keys(vault_app)

# `navig vault resolve | adopt | doctor | inject` — Secret Resolution in config files (own module).
from navig_vault.commands.vault_refs import register as _register_refs  # noqa: E402

_register_refs(vault_app)

# `navig vault devices | grant | revoke | join | leave | sync` — federation (own module).
from navig_vault.commands.vault_federation import register as _register_federation  # noqa: E402

_register_federation(vault_app)


# ============================================================================
# BREACH CHECK  —  `navig vault breach ...`  (external pwned-email lookups)
# ============================================================================


def _breach_state() -> dict:
    from navig.notify.monitors.breach import load_state

    try:
        return load_state()
    except RuntimeError as exc:  # BreachStateUnreadable: never shown as "no findings"
        _ch.error(f"{exc} — the stored findings exist but could not be read; check `navig vault status`")
        raise typer.Exit(1) from exc


def _breach_findings_table(findings: dict, *, email: str | None, reveal: bool, title: str):
    """One row per leak record; passwords masked unless --reveal (one free column)."""
    from navig.notify.monitors.breach import mask_password

    table = _Table(title=title, box=None, show_header=True, padding=(0, 2))
    table.add_column("Email", no_wrap=True)
    table.add_column("Found", no_wrap=True)
    table.add_column("Source", no_wrap=False)
    table.add_column("Password", no_wrap=True)
    rows = 0
    for addr in sorted(findings):
        if email and addr != email.lower():
            continue
        records = findings.get(addr) or []
        for rec in records:
            if not isinstance(rec, dict):
                continue
            pw = str(rec.get("password") or "")
            table.add_row(
                addr,
                str(rec.get("createdAt") or "?"),
                str(rec.get("databaseName") or "unknown"),
                pw if reveal else (mask_password(pw) or "—"),
            )
            rows += 1
    return table, rows


@breach_app.command("check")
def breach_check(
    email: str | None = typer.Option(
        None, "--email", help="Check only this email (default: every email login in the vault)"
    ),
    limit: int = typer.Option(
        0, "--limit", min=0, help="Scan at most N emails (0 = all); each hit costs a scan credit"
    ),
    reveal: bool = typer.Option(False, "--reveal", help="Show leaked passwords unmasked"),
):
    """Scan emails against leak dumps now and store the findings.

    Stores without notifying — the breach monitor announces anything not yet
    seen on its next cycle. Hits cost a scan credit; clean emails
    are free.
    """
    import asyncio

    from navig.notify.monitors.breach import extract_emails, scan_once

    if email:
        targets = [email.strip().lower()]
    else:
        targets = extract_emails()
        if limit > 0:
            targets = targets[:limit]

    if not targets:
        _ch.warning("No emails to check — add a website login with an email username first.")
        raise typer.Exit(0)

    summary = asyncio.run(scan_once(emails=targets, notify=False))
    if summary.get("error"):
        _ch.error(f"Breach check failed: {summary['error']}")
        raise typer.Exit(1)

    state = _breach_state()
    findings = state.get("findings") or {}
    table, rows = _breach_findings_table(
        findings, email=targets[0] if email else None, reveal=reveal,
        title="Breach findings",
    )
    if rows:
        _ch.console.print(table)
    else:
        _ch.success("No leak records found for the checked emails.")
    _ch.info(
        f"Checked {summary['checked']} email(s); "
        f"{len(summary['new_emails'])} with new records "
        f"({summary['new_records']} total). Full list: navig vault breach list"
    )


@breach_app.command("list")
def breach_list(
    email: str | None = typer.Option(None, "--email", help="Only this email"),
    reveal: bool = typer.Option(False, "--reveal", help="Show leaked passwords unmasked"),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
):
    """Show stored breach findings (passwords masked unless --reveal)."""
    state = _breach_state()
    findings = state.get("findings") or {}
    if email:
        findings = {k: v for k, v in findings.items() if k == email.strip().lower()}

    if as_json:
        # --json is for scripts: findings as stored (passwords included ONLY with
        # --reveal, so a stray `| tee` cannot leak them by default).
        from navig.notify.monitors.breach import mask_password

        out = {}
        for addr, records in findings.items():
            out[addr] = [
                {
                    **(r if isinstance(r, dict) else {}),
                    "password": r.get("password") if (reveal and isinstance(r, dict)) else mask_password((r or {}).get("password")),
                }
                if isinstance(r, dict)
                else r
                for r in (records or [])
            ]
        _ch.console.print_json(json.dumps(out, ensure_ascii=False))
        return

    table, rows = _breach_findings_table(
        findings, email=email, reveal=reveal, title="Breach findings"
    )
    if rows:
        _ch.console.print(table)
        _ch.info(f"{rows} record(s) stored. Unmask with --reveal; rescan with: navig vault breach check")
    else:
        _ch.info("No stored findings. Run: navig vault breach check")


@breach_app.command("status")
def breach_status():
    """Show connector config, monitor state and the last scan cycle."""
    from navig.core.coerce import coerce_bool

    state = _breach_state()
    findings = state.get("findings") or {}

    try:
        from navig.connectors.breach.connector import (
            BREACH_API_BASE_URL,
            BREACH_API_TOKEN,
            resolve,
        )

        token_ok = bool(resolve(BREACH_API_TOKEN))
        # No baked-in default: the endpoint is whatever THIS operator connected
        # (vault/env); show it only here, never as a shipped fallback.
        base_url = resolve(BREACH_API_BASE_URL) or "(not configured)"
    except Exception:  # noqa: BLE001 — an import failure still deserves a status view
        token_ok, base_url = False, "unavailable"

    try:
        from navig.config import get_config_manager

        monitors = (get_config_manager().global_config or {}).get("monitors", {}) or {}
        raw = (monitors.get("breach", {}) or {}).get("enabled")
        monitor_on = coerce_bool(raw, default=False) if raw is not None else False
    except Exception:  # noqa: BLE001 — unreadable config = unknown, shown honestly
        monitor_on = False

    table = _Table(title="Breach check", box=None, show_header=True, padding=(0, 2))
    table.add_column("", no_wrap=True)
    table.add_column("", no_wrap=False)
    table.add_row("Token", "connected" if token_ok else "[red]not configured[/red]")
    table.add_row("Base URL", str(base_url))
    table.add_row(
        "Monitor",
        "[green]on[/green]" if monitor_on else "[yellow]off[/yellow]",
    )
    table.add_row("Last run", str(state.get("last_run") or "never"))
    last_error = state.get("last_error")
    table.add_row(
        "Last error",
        f"[red]{last_error}[/red]" if last_error else "—",
    )
    table.add_row("Stored emails", str(len(findings)))
    table.add_row(
        "Stored records",
        str(sum(len(v or []) for v in findings.values())),
    )
    _ch.console.print(table)

    if not token_ok:
        _ch.info("Next step: store your breach API token — navig connector connect breach")
    elif not monitor_on:
        _ch.info("Next step: turn on the daily scan — navig config set monitors.breach.enabled true")
    else:
        _ch.info("Next step: run an on-demand scan — navig vault breach check")
