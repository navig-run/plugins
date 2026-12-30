"""Browser OAuth connect flows for the social publishers.

One command connects an account: read the app credentials from the vault
(``<provider>/app_id`` / ``<provider>/client_secret`` …), run the provider's
authorization-code flow, then store the resulting ACCESS TOKEN in the vault's
``<provider>`` default slot — exactly where :mod:`.credentials` resolves it —
plus any refresh token (``<provider>/refresh_token``) and non-secret ids
(``adapters.social.<provider>.*`` config).

Two authorization modes:

- **loopback** (default): a throwaway localhost HTTP server on the same
  port/path the Cloudflare login uses (``http://localhost:8976/oauth/callback``)
  captures the redirect. Register that URL once in each provider's app
  settings (Google desktop clients and Facebook apps in dev mode accept
  localhost automatically).
- **manual** (``--manual``, forced for Threads which rejects http redirects):
  the auth URL is printed, the user authorizes, then pastes the full redirect
  URL (or bare ``code``) back into the prompt — works with ANY registered
  https redirect even if that page 404s.

Module top-level is stdlib-only; navig imports stay lazy (lazy-import law).
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import queue
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer

from navig_sdk.host import navig_available

from navig_social._hints import CMD, vault_set

CALLBACK_PORT = 8976  # same fixed port as navig's Cloudflare OAuth login
REDIRECT_URI = f"http://localhost:{CALLBACK_PORT}/oauth/callback"
GRAPH = "https://graph.facebook.com/v25.0"
THREADS_GRAPH = "https://graph.threads.net"

#: One grant for upload and management (titles, privacy, publishAt, deletion).
YOUTUBE_SCOPE = "https://www.googleapis.com/auth/youtube.force-ssl"

_FB_SCOPES = [
    "pages_show_list", "pages_read_engagement", "pages_read_user_content",
    "pages_manage_metadata", "pages_manage_posts",
]


class SocialOAuthError(Exception):
    """Authorization / token-exchange failure. Never carries a secret."""


# ── headless mode (the app drives the flow through the daemon) ────────────────


class HeadlessFlow:
    """One app-driven connect: the daemon runs the flow in a worker thread, and instead of
    opening a browser or prompting on a terminal the flow hands its authorize URL to the app
    (``auth_url``) and, for paste-back providers, waits for the pasted reply.
    """

    def __init__(self, reply_timeout: float = 600.0) -> None:
        self.auth_url: str = ""
        self.paste: bool = False
        self.url_ready = threading.Event()
        self._replies: queue.Queue[str] = queue.Queue(maxsize=1)
        self._reply_timeout = reply_timeout

    def publish(self, auth_url: str, *, paste: bool) -> None:
        self.auth_url, self.paste = auth_url, paste
        self.url_ready.set()

    def give_reply(self, reply: str) -> bool:
        try:
            self._replies.put_nowait(reply)
            return True
        except queue.Full:
            return False

    def wait_reply(self) -> str:
        try:
            return self._replies.get(timeout=self._reply_timeout)
        except queue.Empty as exc:
            raise SocialOAuthError("Timed out waiting for the pasted redirect URL.") from exc


_headless = threading.local()


def run_headless(flow: HeadlessFlow, fn, *args, **kwargs):
    """Call *fn* with *flow* active on this thread (the deck connect job's worker)."""
    _headless.flow = flow
    try:
        return fn(*args, **kwargs)
    finally:
        _headless.flow = None


def _active_flow() -> HeadlessFlow | None:
    return getattr(_headless, "flow", None)


@dataclass
class ConnectResult:
    provider: str
    account: str
    lifetime: str
    notes: list[str] = field(default_factory=list)
    # Where the account was stored: "default", or its id when it went beside another.
    slot: str = "default"


# ── vault / config helpers (lazy) ─────────────────────────────────────────────


def _vault():
    from navig_vault.core import get_vault

    return get_vault()


def secret_env_names(path: str) -> tuple[str, str]:
    """The environment variables that stand in for vault *path*: ``linkedin/client_id`` →
    ``NAVIG_LINKEDIN_CLIENT_ID`` and ``LINKEDIN_CLIENT_ID``."""
    name = path.replace("/", "_").replace("-", "_").upper()
    return f"NAVIG_{name}", name


def read_secret(path: str) -> str | None:
    """Read a secret by vault path (``linkedin/client_id``) or provider slot, then from env.

    The vault wins. The environment is the fallback because a path-labelled item can only be
    created with ``navig vault set`` — on its own (``navig-vault``) there is no command for it —
    so ``LINKEDIN_CLIENT_ID`` is how app credentials reach ``connect`` without navig.
    """
    try:
        value = _vault().get_secret(path).reveal() or None
    except Exception:  # noqa: BLE001 — absent/locked → not configured
        value = None
    if value:
        return value
    for name in secret_env_names(path):
        env = os.environ.get(name, "").strip()
        if env:
            return env
    return None


def write_provider_token(provider: str, token: str, label: str) -> None:
    """Store *token* in the ``<provider>`` default slot (what get_token reads)."""
    v = _vault()
    existing = v._store.get(provider)  # noqa: SLF001 — label-exact lookup
    if existing is not None:
        v.update(existing.id, data={"value": token}, label=label)
    else:
        v.add(provider=provider, credential_type="token",
              data={"value": token}, label=label)


def write_path_secret(path: str, value: str) -> None:
    """Store a secret at an explicit path item (e.g. ``youtube/refresh_token``)."""
    _vault().put(path, json.dumps({"value": value}).encode())


def delete_secret(path: str) -> bool:
    try:
        return bool(_vault().delete(path))
    except Exception:  # noqa: BLE001
        return False


def set_config(provider: str, key: str, value: str) -> None:
    """Persist a non-secret field at ``adapters.social.<provider>.<key>``.

    Deep-sets only the leaf in the live global config and re-saves — the same
    approach ``navig config set`` uses — so sibling keys (e.g. another provider's
    page_id) are never clobbered by a shallow dict update.
    """
    from navig_sdk.settings import set_path

    set_path(f"adapters.social.{provider}.{key}", value)


# ── http helpers (stdlib only) ────────────────────────────────────────────────


def _request_json(method: str, url: str, *, form: dict | None = None,
                  headers: dict | None = None, timeout: float = 30.0) -> dict:
    data = urllib.parse.urlencode(form).encode() if form is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            err = json.loads(body)
        except ValueError:
            err = {}
        detail = (err.get("error_description") or err.get("error_message")
                  or (err.get("error") or {}).get("message") if isinstance(err.get("error"), dict)
                  else err.get("error")) or body[:200]
        raise SocialOAuthError(f"HTTP {exc.code}: {detail}") from None
    except urllib.error.URLError as exc:
        raise SocialOAuthError(f"network error: {exc.reason}") from None
    try:
        return json.loads(body)
    except ValueError:
        # some token endpoints answer form-encoded
        return dict(urllib.parse.parse_qsl(body))


def _get_json(url: str, headers: dict | None = None) -> dict:
    return _request_json("GET", url, headers=headers)


def _post_form(url: str, form: dict, *, basic: tuple[str, str] | None = None) -> dict:
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    if basic:
        raw = f"{basic[0]}:{basic[1]}".encode()
        headers["Authorization"] = "Basic " + base64.b64encode(raw).decode()
    return _request_json("POST", url, form=form, headers=headers)


# ── authorization (loopback + manual) ─────────────────────────────────────────


def _pkce() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).rstrip(b"=").decode()
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return verifier, challenge


# Centred by a fixed full-viewport overlay, not a 100vh flex body: an embedding
# browser that lays the tab out before its final size collapsed the old one to
# ~0 width and clipped the card off the left edge.
_DONE_HTML = (
    b"<!doctype html><html lang=en><meta charset=utf-8>"
    b"<meta name=viewport content='width=device-width,initial-scale=1'>"
    b"<title>NAVIG</title>"
    b"<body style='margin:0;background:#050505;color:#eee;"
    b"font-family:system-ui,-apple-system,Segoe UI,sans-serif'>"
    b"<main style='position:fixed;inset:0;display:grid;place-items:center;"
    b"padding:24px;box-sizing:border-box'>"
    b"<div style='text-align:center;width:min(420px,100%)'>"
    b"<div style='font-size:42px;line-height:1'>\xf0\x9f\x8c\x90</div>"
    b"<h2 style='margin:16px 0 8px'>Account connected</h2>"
    b"<p style='margin:0;color:#aaa'>You can close this tab and return to NAVIG.</p>"
    b"</div></main>"
)


class _CallbackHandler(BaseHTTPRequestHandler):
    result: dict[str, str] = {}

    def do_GET(self):  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/oauth/callback":
            self.send_response(404)
            self.end_headers()
            return
        params = urllib.parse.parse_qs(parsed.query)
        _CallbackHandler.result = {k: v[0] for k, v in params.items()}
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(_DONE_HTML)

    def log_message(self, *args):  # silence default stderr logging
        return


def build_auth_url(base: str, params: dict) -> str:
    return base + "?" + urllib.parse.urlencode(params)


def parse_manual_reply(reply: str, expected_state: str | None = None) -> str:
    """Extract the auth ``code`` from a pasted redirect URL (or bare code)."""
    reply = reply.strip().strip('"').strip("'")
    if not reply:
        raise SocialOAuthError("nothing pasted")
    if "://" in reply or "code=" in reply:
        query = urllib.parse.urlparse(reply).query if "://" in reply else reply
        params = dict(urllib.parse.parse_qsl(query))
        if params.get("error"):
            raise SocialOAuthError(params.get("error_description") or params["error"])
        code = params.get("code")
        if not code:
            raise SocialOAuthError("no ?code= in the pasted URL")
        if expected_state and params.get("state") and params["state"] != expected_state:
            raise SocialOAuthError("OAuth state mismatch — aborting for safety.")
        # Threads appends #_ to redirect URLs; strip any fragment leftovers.
        return code.split("#")[0]
    return reply.split("#")[0]


def _browser_authorize(auth_url: str, state: str, timeout: float) -> str:
    """Open *auth_url*, capture the loopback redirect, return the auth code."""
    _CallbackHandler.result = {}
    try:
        server = HTTPServer(("127.0.0.1", CALLBACK_PORT), _CallbackHandler)
    except OSError as exc:
        raise SocialOAuthError(
            f"Can't bind localhost:{CALLBACK_PORT} for the OAuth callback ({exc}). "
            "Close whatever is using it, or retry with --manual."
        ) from exc
    server.timeout = 1.0

    flow = _active_flow()
    if flow is not None:
        flow.publish(auth_url, paste=False)  # the app opens it
    else:
        import webbrowser

        try:
            webbrowser.open(auth_url)
        except Exception:  # noqa: BLE001
            pass

    deadline = time.monotonic() + timeout
    try:
        while not _CallbackHandler.result and time.monotonic() < deadline:
            server.handle_request()
    finally:
        server.server_close()

    result = _CallbackHandler.result
    if not result:
        raise SocialOAuthError("Timed out waiting for authorization in the browser.")
    if result.get("error"):
        raise SocialOAuthError(result.get("error_description") or result["error"])
    if result.get("state") != state:
        raise SocialOAuthError("OAuth state mismatch — aborting for safety.")
    code = result.get("code")
    if not code:
        raise SocialOAuthError("No authorization code returned.")
    return code


def _manual_authorize(auth_url: str, state: str) -> str:
    flow = _active_flow()
    if flow is not None:
        flow.publish(auth_url, paste=True)
        return parse_manual_reply(flow.wait_reply(), expected_state=state)
    import typer
    from navig_sdk import console as ch
    ch.info("Open this URL, authorize, then paste the URL you were redirected to:")
    ch.console.print(f"\n[bold cyan]{auth_url}[/bold cyan]\n")
    import webbrowser

    try:
        webbrowser.open(auth_url)
    except Exception:  # noqa: BLE001
        pass
    reply = typer.prompt("Paste the redirect URL (or just the code)")
    return parse_manual_reply(reply, expected_state=state)


def _authorize(auth_base: str, params: dict, *, manual: bool, timeout: float) -> str:
    state = secrets.token_urlsafe(24)
    params = {**params, "state": state}
    url = build_auth_url(auth_base, params)
    if manual:
        return _manual_authorize(url, state)
    return _browser_authorize(url, state, timeout)


def _require_creds(*paths: str) -> list[str]:
    vals, missing = [], []
    for p in paths:
        v = read_secret(p)
        vals.append(v)
        if not v:
            missing.append(p)
    if missing:
        how = (
            f"add with: {vault_set('<path>', '<value>')}"
            if navig_available()
            else "set " + ", ".join(f"{secret_env_names(p)[1]}=…" for p in missing)
        )
        raise SocialOAuthError(
            "missing app credentials in the vault: " + ", ".join(missing) + f"  ({how})"
        )
    return vals  # type: ignore[return-value]


# ── providers ─────────────────────────────────────────────────────────────────


def connect_facebook(*, manual: bool = False, timeout: float = 240.0,
                     page: str | None = None) -> ConnectResult:
    """Full self-serve Facebook Page connect: dialog → long-lived PAGE token."""
    app_id, app_secret = _require_creds("facebook/app_id", "facebook/app_secret")
    code = _authorize(
        "https://www.facebook.com/v25.0/dialog/oauth",
        {"client_id": app_id, "redirect_uri": REDIRECT_URI,
         "response_type": "code", "scope": ",".join(_FB_SCOPES)},
        manual=manual, timeout=timeout,
    )
    tok = _get_json(f"{GRAPH}/oauth/access_token?" + urllib.parse.urlencode({
        "client_id": app_id, "client_secret": app_secret,
        "redirect_uri": REDIRECT_URI, "code": code}))
    long = _get_json(f"{GRAPH}/oauth/access_token?" + urllib.parse.urlencode({
        "grant_type": "fb_exchange_token", "client_id": app_id,
        "client_secret": app_secret, "fb_exchange_token": tok["access_token"]}))
    user_token = long["access_token"]
    page = _pick_page(user_token, page)
    from navig_social.social.accounts import save_account

    slot = save_account("facebook", str(page["id"]), page["name"], page["access_token"],
                        token_title=f"Facebook Page token ({page['name']}, long-lived)",
                        config={"page_id": str(page["id"])})
    return ConnectResult("facebook", f"{page['name']} (page {page['id']})",
                         "long-lived (~60 days; page tokens often outlive that)", slot=slot)


def connect_instagram(*, manual: bool = False, timeout: float = 240.0,
                      page: str | None = None) -> ConnectResult:
    """Instagram professional account via Facebook Login (uses the Meta app)."""
    app_id, app_secret = _require_creds("facebook/app_id", "facebook/app_secret")
    scopes = _FB_SCOPES + ["instagram_basic", "instagram_content_publish"]
    code = _authorize(
        "https://www.facebook.com/v25.0/dialog/oauth",
        {"client_id": app_id, "redirect_uri": REDIRECT_URI,
         "response_type": "code", "scope": ",".join(scopes)},
        manual=manual, timeout=timeout,
    )
    tok = _get_json(f"{GRAPH}/oauth/access_token?" + urllib.parse.urlencode({
        "client_id": app_id, "client_secret": app_secret,
        "redirect_uri": REDIRECT_URI, "code": code}))
    long = _get_json(f"{GRAPH}/oauth/access_token?" + urllib.parse.urlencode({
        "grant_type": "fb_exchange_token", "client_id": app_id,
        "client_secret": app_secret, "fb_exchange_token": tok["access_token"]}))
    user_token = long["access_token"]
    pages = _get_json(f"{GRAPH}/me/accounts?" + urllib.parse.urlencode({
        "fields": "id,name,instagram_business_account{id,username}",
        "access_token": user_token})).get("data", [])
    with_ig = [p for p in pages if p.get("instagram_business_account")]
    if not with_ig:
        raise SocialOAuthError(
            "no Facebook Page with a linked Instagram professional account — "
            "link one at facebook.com/<page> → Settings → Linked accounts.")
    if page or len(with_ig) > 1:
        page = _choose("Instagram-linked Pages", with_ig, pick=page, provider="instagram")
    else:
        page = with_ig[0]
    ig = page["instagram_business_account"]
    handle = f"@{ig.get('username', ig['id'])}"
    from navig_social.social.accounts import save_account

    slot = save_account("instagram", str(ig["id"]), handle, user_token,
                        token_title=f"Instagram token ({handle}, long-lived)",
                        config={"ig_user_id": str(ig["id"])})
    return ConnectResult("instagram", f"{handle} (via {page['name']})", "long-lived (~60 days)", slot=slot)


def connect_threads(*, manual: bool = True, timeout: float = 240.0) -> ConnectResult:
    """Threads connect. Threads rejects http:// redirects, so the redirect is https —
    and whether the answer comes back on its own depends on WHERE it points:

    * the Lighthouse relay (the default) 302s the browser to this machine's
      CALLBACK_PORT, so a non-manual run signs in with no paste;
    * any other https redirect delivers nothing here → paste-back, whatever was asked.

    Register the redirect URI in the Threads app either way (`redirect-uri` prints it).
    """
    app_id, app_secret = _require_creds("threads/app_id", "threads/app_secret")
    redirect = _threads_redirect()
    if not manual and not auto_available("threads", redirect):
        manual = True
    code = _authorize(
        "https://threads.net/oauth/authorize",
        {"client_id": app_id, "redirect_uri": redirect,
         "response_type": "code",
         "scope": ",".join(["threads_basic", "threads_content_publish"])},
        manual=manual, timeout=timeout,
    )
    tok = _post_form(f"{THREADS_GRAPH}/oauth/access_token", {
        "client_id": app_id, "client_secret": app_secret,
        "grant_type": "authorization_code", "redirect_uri": redirect, "code": code})
    long = _get_json(f"{THREADS_GRAPH}/access_token?" + urllib.parse.urlencode({
        "grant_type": "th_exchange_token", "client_secret": app_secret,
        "access_token": tok["access_token"]}))
    token = long.get("access_token") or tok["access_token"]
    me = _get_json(f"{THREADS_GRAPH}/v1.0/me?" + urllib.parse.urlencode({
        "fields": "id,username", "access_token": token}))
    handle = f"@{me.get('username', me.get('id'))}"
    from navig_social.social.accounts import save_account

    slot = save_account("threads", str(me.get("id") or handle), handle, token,
                        token_title=f"Threads token ({handle}, long-lived)",
                        config={"user_id": str(me["id"])} if me.get("id") else None)
    return ConnectResult("threads", handle,
                         f"long-lived (60 days — `{CMD} refresh threads` renews)", slot=slot)


def connect_linkedin(*, manual: bool = False, timeout: float = 240.0) -> ConnectResult:
    client_id, client_secret = _require_creds("linkedin/client_id", "linkedin/client_secret")
    code = _authorize(
        "https://www.linkedin.com/oauth/v2/authorization",
        {"response_type": "code", "client_id": client_id,
         "redirect_uri": REDIRECT_URI,
         "scope": " ".join(["openid", "profile", "w_member_social"])},
        manual=manual, timeout=timeout,
    )
    tok = _post_form("https://www.linkedin.com/oauth/v2/accessToken", {
        "grant_type": "authorization_code", "code": code,
        "redirect_uri": REDIRECT_URI,
        "client_id": client_id, "client_secret": client_secret})
    token = tok["access_token"]
    me = _get_json("https://api.linkedin.com/v2/userinfo",
                   headers={"Authorization": f"Bearer {token}"})
    name = me.get("name", "member")
    from navig_social.social.accounts import save_account

    slot = save_account("linkedin", str(me.get("sub") or name), name, token,
                        token_title=f"LinkedIn token ({name})",
                        refresh=tok.get("refresh_token"),
                        config={"author_urn": f"urn:li:person:{me['sub']}"} if me.get("sub") else None)
    days = int(tok.get("expires_in", 0)) // 86400
    return ConnectResult("linkedin", name, slot=slot, lifetime=
                         f"~{days or 60} days" + (" (+refresh token stored)" if tok.get("refresh_token") else ""),
                         notes=["Register http://localhost:8976/oauth/callback as an "
                                "Authorized redirect URL in the LinkedIn app (once)."])


def connect_youtube(*, manual: bool = False, timeout: float = 240.0,
                    page: str | None = None) -> ConnectResult:
    client_id, client_secret = _require_creds("youtube/client_id", "youtube/client_secret")
    verifier, challenge = _pkce()
    code = _authorize(
        "https://accounts.google.com/o/oauth2/v2/auth",
        {"response_type": "code", "client_id": client_id,
         "redirect_uri": REDIRECT_URI,
         # force-ssl covers upload AND management: titles, descriptions,
         # privacyStatus, publishAt and deletion. Upload-only meant a published
         # card could never be corrected (403 on every videos.update).
         "scope": YOUTUBE_SCOPE,
         # Repeated connects are how another channel is added.  Consent alone can
         # silently reuse the browser's current Google session; select_account makes
         # every connect explicitly choose the Google identity it will authorize.
         "access_type": "offline", "prompt": "consent select_account",
         "code_challenge": challenge, "code_challenge_method": "S256"},
        manual=manual, timeout=timeout,
    )
    tok = _post_form("https://oauth2.googleapis.com/token", {
        "grant_type": "authorization_code", "code": code,
        "redirect_uri": REDIRECT_URI, "client_id": client_id,
        "client_secret": client_secret, "code_verifier": verifier})
    chan = _get_json(
        "https://www.googleapis.com/youtube/v3/channels?part=snippet&mine=true",
        headers={"Authorization": f"Bearer {tok['access_token']}"})
    items = chan.get("items") or []
    if not items:
        raise SocialOAuthError(
            "the selected Google identity has no YouTube channel — create or select "
            "a channel in YouTube, then connect again."
        )
    choices = [
        {**item, "name": (item.get("snippet") or {}).get("title") or item.get("id")}
        for item in items
    ]
    if page or len(choices) > 1:
        channel = _choose("YouTube channels", choices, pick=page, provider="youtube")
    else:
        channel = choices[0]
    name = str(channel["name"])
    channel_id = str(channel.get("id") or name)
    from navig_social.social.accounts import save_account

    slot = save_account("youtube", channel_id, name, tok["access_token"],
                        token_title=f"YouTube access token ({name})",
                        refresh=tok.get("refresh_token"))
    return ConnectResult(
        "youtube", name, slot=slot, lifetime=
        ("1 hour (auto-renewable: refresh token stored)" if tok.get("refresh_token")
         else "1 hour (NO refresh token returned — re-consent needed)"),
        notes=["App in Testing mode is fine — add your own Google account as a test user."])


def connect_pinterest(*, manual: bool = False, timeout: float = 240.0) -> ConnectResult:
    app_id, app_secret = _require_creds("pinterest/app_id", "pinterest/app_secret")
    code = _authorize(
        "https://www.pinterest.com/oauth/",
        {"response_type": "code", "client_id": app_id,
         "redirect_uri": REDIRECT_URI,
         "scope": ",".join(["boards:read", "pins:read", "pins:write", "user_accounts:read"])},
        manual=manual, timeout=timeout,
    )
    tok = _post_form("https://api.pinterest.com/v5/oauth/token", {
        "grant_type": "authorization_code", "code": code,
        "redirect_uri": REDIRECT_URI}, basic=(app_id, app_secret))
    me = _get_json("https://api.pinterest.com/v5/user_account",
                   headers={"Authorization": f"Bearer {tok['access_token']}"})
    username = me.get("username", "account")
    from navig_social.social.accounts import save_account

    slot = save_account("pinterest", username, username, tok["access_token"],
                        token_title=f"Pinterest access token ({username})",
                        refresh=tok.get("refresh_token"))
    days = int(tok.get("expires_in", 0)) // 86400
    return ConnectResult("pinterest", username, slot=slot, lifetime=
                         f"~{days or 30} days (+refresh token stored)"
                         if tok.get("refresh_token") else f"~{days or 30} days")


def connect_devto(*, manual: bool = False, timeout: float = 240.0) -> ConnectResult:
    """dev.to has no OAuth — the stored API key IS the token; just validate it."""
    key = read_secret("devto")
    if not key:
        raise SocialOAuthError(f"no dev.to API key — {vault_set('devto', '<API_KEY>')}")
    me = _get_json("https://dev.to/api/users/me", headers={"api-key": key})
    return ConnectResult("devto", f"@{me.get('username', 'me')}", "does not expire")


def _pick_page(user_token: str, page: str | None = None) -> dict:
    pages = _get_json(f"{GRAPH}/me/accounts?" + urllib.parse.urlencode({
        "fields": "id,name,access_token", "access_token": user_token})).get("data", [])
    if not pages:
        raise SocialOAuthError("this Facebook user manages no Pages.")
    if page or len(pages) > 1:
        return _choose("Pages you manage", pages, pick=page, provider="facebook")
    return pages[0]


def _item_keys(it: dict) -> set[str]:
    """What a user may type to name a Page: its id, its name, or its linked IG handle."""
    keys = {str(it.get("id", "")), str(it.get("name", ""))}
    ig = it.get("instagram_business_account") or {}
    if ig.get("username"):
        keys |= {ig["username"], f"@{ig['username']}"}
    if ig.get("id"):
        keys.add(str(ig["id"]))
    return {k.strip().casefold() for k in keys if k and k.strip()}


def _choose(title: str, items: list[dict], *, pick: str | None = None,
            provider: str = "facebook") -> dict:
    names = ", ".join(str(it.get("name", it.get("id"))) for it in items[:5])
    if pick:
        want = pick.strip().casefold()
        hits = [it for it in items if want in _item_keys(it)]
        if len(hits) == 1:
            return hits[0]
        raise SocialOAuthError(f"{title}: no single match for '{pick}' — choose one of: {names}")
    if _active_flow() is not None:
        # No terminal to prompt on. Naming the choices is honest; picking one silently is not.
        raise SocialOAuthError(
            f"{title}: you manage several ({names}). Choose one with "
            f"`{CMD} connect {provider} --page <name>`."
        )
    import typer
    from navig_sdk import console as ch
    ch.info(f"{title}:")
    for i, it in enumerate(items, 1):
        ch.console.print(f"  {i}. {it.get('name', it.get('id'))}")
    idx = typer.prompt("Number", type=int)
    if not 1 <= idx <= len(items):
        raise SocialOAuthError("selection out of range")
    return items[idx - 1]


# The Lighthouse route (`GET /oauth/callback` in services/lighthouse) 302s the browser
# straight to this machine's CALLBACK_PORT, which is how a provider that insists on an
# https redirect can still finish a sign-in HERE — no pasted URL, no tunnel. Pointing
# threads.redirect_uri at anything else means nothing delivers the answer to this
# machine, so the flow keeps asking for the pasted URL instead of hanging.
_THREADS_RELAY = "https://navig-lighthouse.studio-2bf.workers.dev/oauth/callback"


def _threads_redirect() -> str:
    """Threads needs a registered https redirect. Defaults to our relay, which hands
    the browser back to this machine; configurable for anyone's own front door."""
    try:
        from navig_social.social.credentials import get_config

        return get_config("threads", "redirect_uri") or _THREADS_RELAY
    except Exception:  # noqa: BLE001
        return _THREADS_RELAY


def auto_available(name: str, redirect: str | None = None) -> bool:
    """Whether *name*'s sign-in can finish without the user pasting a URL back.

    Threads is the one provider whose redirect must be https: it can finish on its
    own only when that redirect is OUR relay (which hands the browser to this
    machine), and needs the pasted URL for any other https front door. Every other
    provider is governed by MANUAL_ONLY. One predicate, so the CLI, the deck and the
    flow itself can never disagree about how a sign-in completes.
    """
    if name == "threads":
        return (redirect or _threads_redirect()).rstrip("/") == _THREADS_RELAY.rstrip("/")
    return name not in MANUAL_ONLY


CONNECTORS = {
    "facebook": connect_facebook,
    "instagram": connect_instagram,
    "threads": connect_threads,
    "linkedin": connect_linkedin,
    "youtube": connect_youtube,
    "pinterest": connect_pinterest,
    "devto": connect_devto,
}

# Providers whose auth dialog can't redirect to http://localhost, so the answer would
# otherwise have to be pasted back. `auto_available()` is the one place that relaxes
# this: Threads pointed at OUR relay finishes on its own (the edge 302s the browser to
# CALLBACK_PORT). Membership here still means "the deck shows the paste box".
MANUAL_ONLY = {"threads"}


# ── refresh ───────────────────────────────────────────────────────────────────


def refresh_provider(provider: str, account: str | None = None) -> str:
    """Renew one account's access token in place (the default account when None).

    Each account renews from its own refresh token and writes back to its own slot, so
    renewing a second channel never overwrites the first (see social/accounts.py).
    """
    from navig_social.social.accounts import refresh_label, store_token, token_label

    token = read_secret(token_label(provider, account))
    rt_label = refresh_label(provider, account)
    if provider in ("facebook", "instagram"):
        app_id, app_secret = _require_creds("facebook/app_id", "facebook/app_secret")
        if not token:
            raise SocialOAuthError(f"no {provider} token to refresh — connect first.")
        long = _get_json(f"{GRAPH}/oauth/access_token?" + urllib.parse.urlencode({
            "grant_type": "fb_exchange_token", "client_id": app_id,
            "client_secret": app_secret, "fb_exchange_token": token}))
        store_token(provider, account, long["access_token"],
                    f"{provider.title()} token (long-lived, refreshed)")
        return "exchanged for a fresh long-lived token (~60 days)"
    if provider == "threads":
        if not token:
            raise SocialOAuthError("no threads token to refresh — connect first.")
        new = _get_json(f"{THREADS_GRAPH}/refresh_access_token?" + urllib.parse.urlencode({
            "grant_type": "th_refresh_token", "access_token": token}))
        store_token("threads", account, new["access_token"], "Threads token (refreshed)")
        return "refreshed (~60 days)"
    if provider == "youtube":
        client_id, client_secret = _require_creds("youtube/client_id", "youtube/client_secret")
        rt = read_secret(rt_label)
        if not rt:
            raise SocialOAuthError(f"no stored refresh token — run `{CMD} connect youtube`.")
        tok = _post_form("https://oauth2.googleapis.com/token", {
            "grant_type": "refresh_token", "refresh_token": rt,
            "client_id": client_id, "client_secret": client_secret})
        store_token("youtube", account, tok["access_token"], "YouTube access token (refreshed)")
        return "refreshed (1 hour)"
    if provider == "pinterest":
        app_id, app_secret = _require_creds("pinterest/app_id", "pinterest/app_secret")
        rt = read_secret(rt_label)
        if not rt:
            raise SocialOAuthError(f"no stored refresh token — run `{CMD} connect pinterest`.")
        tok = _post_form("https://api.pinterest.com/v5/oauth/token", {
            "grant_type": "refresh_token", "refresh_token": rt}, basic=(app_id, app_secret))
        store_token("pinterest", account, tok["access_token"], "Pinterest token (refreshed)")
        if tok.get("refresh_token"):
            write_path_secret(rt_label, tok["refresh_token"])
        return "refreshed"
    if provider == "linkedin":
        client_id, client_secret = _require_creds("linkedin/client_id", "linkedin/client_secret")
        rt = read_secret(rt_label)
        if not rt:
            raise SocialOAuthError(f"no stored refresh token — run `{CMD} connect linkedin`.")
        tok = _post_form("https://www.linkedin.com/oauth/v2/accessToken", {
            "grant_type": "refresh_token", "refresh_token": rt,
            "client_id": client_id, "client_secret": client_secret})
        store_token("linkedin", account, tok["access_token"], "LinkedIn token (refreshed)")
        return "refreshed"
    raise SocialOAuthError(f"no refresh flow for '{provider}'")


# ── status ────────────────────────────────────────────────────────────────────

_APP_CRED_PATHS = {
    "facebook": ("facebook/app_id", "facebook/app_secret"),
    "instagram": ("facebook/app_id", "facebook/app_secret"),
    "threads": ("threads/app_id", "threads/app_secret"),
    "linkedin": ("linkedin/client_id", "linkedin/client_secret"),
    "youtube": ("youtube/client_id", "youtube/client_secret"),
    "pinterest": ("pinterest/app_id", "pinterest/app_secret"),
    "devto": (),
}

_CHECK_CALLS = {
    "facebook": (f"{GRAPH}/me?fields=name", "query"),
    "instagram": (f"{GRAPH}/me?fields=name", "query"),
    "threads": (f"{THREADS_GRAPH}/v1.0/me?fields=username", "query"),
    "linkedin": ("https://api.linkedin.com/v2/userinfo", "bearer"),
    "youtube": ("https://www.googleapis.com/youtube/v3/channels?part=snippet&mine=true", "bearer"),
    "pinterest": ("https://api.pinterest.com/v5/user_account", "bearer"),
    "devto": ("https://dev.to/api/users/me", "api-key"),
}


# Providers whose access token lives about an hour and can only be renewed
# with a refresh token. Without one the connection works for the hour after
# `connect` and then every unattended run (a scheduled upload) fails — so
# "connected" alone is not "ready" for these.
_REFRESH_PATHS = {"youtube": "youtube/refresh_token"}


def provider_status(check: bool = False) -> list[dict]:
    """Connection state per provider (optionally live-verified).

    ``refresh`` is True/False for providers that need a refresh token to keep
    working unattended, None for the rest.
    """
    out = []
    for name in CONNECTORS:
        paths = _APP_CRED_PATHS[name]
        missing = [p for p in paths if not read_secret(p)]
        token = read_secret(name)
        default_refresh = (bool(read_secret(_REFRESH_PATHS[name]))
                           if name in _REFRESH_PATHS else None)
        row = {
            "provider": name,
            "app_creds": "—" if not paths else ("missing: " + ", ".join(missing) if missing else "ok"),
            "token": bool(token),
            "live": "",
            "refresh": default_refresh,
        }
        if default_refresh is not None:
            # Every connected account must be renewable, not just the default slot:
            # a second channel without its own refresh token stops working in an hour.
            from navig_social.social.accounts import list_accounts, refresh_label

            lacking = [a["id"] for a in list_accounts(name)
                       if not (default_refresh if a["default"]
                               else read_secret(refresh_label(name, a["id"])))]
            if lacking:
                row["refresh"] = False
                row["refresh_missing"] = lacking
        if check and token:
            row["live"] = _probe(name, token)
            # An hour-long access token that expired is not a broken connection when a
            # refresh token is stored: renew it in place (what every upload does first)
            # and check again, instead of sending the user to re-consent. The probe
            # checks the default slot, so the default's own refresh token decides.
            if row["live"].startswith("FAIL") and default_refresh:
                try:
                    refresh_provider(name)
                except SocialOAuthError as exc:
                    row["live"] = f"FAIL: refresh failed — {str(exc)[:44]}"
                else:
                    row["live"] = _probe(name, read_secret(name) or "")
                    row["renewed"] = not row["live"].startswith("FAIL")
        out.append(row)
    return out


def _probe(name: str, token: str) -> str:
    """One live call with *token*: the account's name, or ``FAIL: <reason>``."""
    url, style = _CHECK_CALLS[name]
    if name == "instagram":
        # /me on this token is the Facebook USER ("Serio Mize"); the account posts go
        # to is the IG business id the publisher uses — verify that one.
        try:
            from navig_social.social.accounts import account_setting

            ig_id = account_setting("instagram", "ig_user_id", None)
        except Exception:  # noqa: BLE001 — settings unreadable: keep the /me probe
            ig_id = None
        if ig_id:
            url = f"{GRAPH}/{ig_id}?fields=username"
    try:
        if style == "query":
            sep = "&" if "?" in url else "?"
            data = _get_json(f"{url}{sep}access_token={urllib.parse.quote(token)}")
        elif style == "bearer":
            data = _get_json(url, headers={"Authorization": f"Bearer {token}"})
        else:
            data = _get_json(url, headers={"api-key": token})
    except SocialOAuthError as exc:
        return f"FAIL: {str(exc)[:60]}"
    if name == "instagram" and data.get("username"):
        return f"@{data['username']}"
    return (data.get("name") or data.get("username")
            or (data.get("items") or [{}])[0].get("snippet", {}).get("title", "")
            or "ok")


def app_credential_paths(provider: str) -> tuple[str, ...]:
    """The vault paths of *provider*'s app credentials (empty for key-only providers)."""
    return _APP_CRED_PATHS.get(provider, ())


def forget_provider(provider: str, account: str | None = None) -> bool:
    """Disconnect one account (the default when None): its token and refresh token go, app
    credentials stay so connecting again is one click. True when a token was removed."""
    from navig_social.social.accounts import remove_account

    return remove_account(provider, account)
