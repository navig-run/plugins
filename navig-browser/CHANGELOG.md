# Changelog — navig-browser

## 0.5.0 — 2026-12-28

### Added
- **Tampermonkey userscripts from the command line** (`navig cdp userscript list | export | install |
  enable | disable`, and the same under `navig-browser userscript`). It works on a browser you already
  run, on the debug port you name. Installing opens Tampermonkey's own page for you to confirm, and a
  switch is reported as done only after the script reads back that way.

## 0.4.8 — 2026-12-28

### Added
- **`navig cdp do "<task>"` has NAVIG do a whole task live in a NAVIG Browser window of its own.** It is
  signed in where you are, leaves your windows, mouse and keyboard alone, and asks you in that window
  before it buys something or sends a message. It follows the task to its end, or with `--no-wait` only
  starts it. Needs the NAVIG Browser app (Windows).

## 0.4.7 — 2026-12-28

### Fixed
- **`navig cdp profile usage` no longer steers you into deleting your logins.** For a leftover profile
  folder it now says how many saved passwords and cookie sites are inside, and offers to keep it
  (`navig cdp profile new <name>` adopts the folder, logins included) before it offers to delete it.
- `navig cdp profile prune` refuses a leftover folder that a browser is open on.
- A page that gives no answer within two minutes is reported in one line, not filed as a crash.

## 0.4.6 — 2026-12-27

### Fixed
- **The light engine waits for the whole answer, not just its headers.** It could call a page finished
  while the body of a response was still arriving, or just before slow data was drawn.
- **The light engine waits for the page's own scripts.** A page whose server sends a first draft was read
  before its scripts had replaced it.

## 0.4.5 — 2026-12-25

### Security
- **A throwaway Edge session no longer signs in as you.** Edge signs a fresh profile in with the
  Windows account and syncs passwords, history and extensions into it within seconds. Throwaway
  sessions now start with sign-in and sync off. Named profiles are unchanged.

### Fixed
- A live browser started on an automatic port (`navig cdp new`) is no longer listed as leaked, and
  `navig cdp stop --all` no longer has to be used to reclaim one leaked browser:
  `navig cdp stop --port <port>` closes just that one. The hourly cleanup deletes its throwaway profile later.
- `navig cdp stop` waits for a large browser to finish closing before it says the close failed.
- A page that does not load is reported as an error (as JSON with `--json`), not as a navig crash.

## 0.4.4 — 2026-12-25

### Fixed
- **The light engine waits for data still on its way.** It took text that held still for 250 ms as the
  end of the page, even with a `fetch` or XHR open. It now also waits for those to be quiet, within the
  same `settle_s`. A request open for over 2 s is not waited for; `LightSnapshot.pending` reports it.

## 0.4.3 — 2026-12-24

### Fixed
- Answering "no" to a `navig cdp` confirmation exits 0, like every other navig command.

## 0.4.2 — 2026-12-23

### Security
- **`ssrf_guard.install_browser_fetch_guard`** checks every request of a browser you attach to,
  redirect hops, cross-site frames, workers and popups included. Use it where `EgressProxy` cannot
  be used because the browser is already running.

### Added
- **`LightRequest.stuck_s`** — stop waiting for a loaded page that still shows only its loading
  marker. Off by default.

## 0.4.1 — 2026-12-23

### Fixed
- **OTP fill checks the page's domain** against the flow before the code is taken, and a code entered without submit is reported as such.

## 0.4.0

### Added
- **`egress.EgressProxy`** — a loopback proxy that applies the SSRF policy to every TCP connection
  a browser opens, and connects to the address it checked. Pass its `url` as
  `BrowserConfig(proxy=…)`.
- **`light_engine`** — one-shot, read-only JavaScript rendering through an optional Moli 1.1.33
  binary, supervised and isolated with bubblewrap (Linux). It refuses to run without isolation.
  Nothing is downloaded or bundled.

### Security
- **`install_ssrf_route_guard` does not cover redirect hops, and now says so.** Playwright calls a
  route handler for the first request of a redirect chain only. Measured with Chromium: page, image,
  frame and `fetch` redirects reached a denied address with the guard installed. Launch with
  `EgressProxy` to close it.

### Fixed
- **The SSRF route guard also checks WebSocket connections, and `browser_fetch` blocks service workers**; `allowed_domains` is scoped to the host.

## 0.3.5

### Added
- **`signed_in_sites.browser_found(app)`** — whether the browser has a profile with a cookie
  database on this machine, so a caller can tell "no such browser here" (a headless daemon
  host) apart from "nothing signed in".

## 0.3.4

### Fixed
- **`navig cdp new --port N` no longer adopts a browser it did not start.** When another
  browser already served port N, the new one could not bind it, but the port answered — so
  the call reported `ok`, handed back the OTHER browser as the fresh session, and recorded it
  as ours, where `cdp stop --port N` could later aim at it. An explicit port that already
  serves CDP, or cannot be bound (in use, or reserved by Windows), is now refused before
  anything launches. Without `--port` nothing changes: the OS assigns the port.

## 0.3.3

### Fixed
- **`navig cdp click/type/key` no longer drive your real desktop when no browser is attached.**
  With no CDP target they fell back to the OS mouse and keyboard on their own, so a mistyped
  `--port` or a browser that had died sent the text — and the Enter — into whatever window had
  focus. They now fail and send nothing; `--os` (MCP: `desktop: true`) asks for desktop input on
  purpose. `scroll` and `move` already refused.

## 0.3.2

### Fixed
- **Two `navig cdp new` calls at once no longer land on one browser.** Each picked a "free"
  port and launched on it; both found 9223 free, the second browser could not bind, but the
  port answered — the FIRST browser — so both calls reported `ok` on 9223 and two automation
  runs drove one browser, navigating each other's pages (two pixel batches refused every
  shot). The loser also recorded its PID under the winner's port, so `cdp stop --port` could
  aim at the wrong browser. A browser launched without `--port` now binds an OS-assigned port
  and reports it from its OWN profile (`DevToolsActivePort`); measured after the fix, two
  concurrent launches came up on 30168 and 24599 and each stopped cleanly by its port. An
  explicit `--port`, and Electron apps, keep the previous path. `launch_with_cdp(port=0)`
  is the action-layer form.
- **Throwaway session profiles are unique per call.** Two launches in the same millisecond
  shared one `sessions/s<ms>` dir, and Chromium is single-instance per profile — the second
  handed off to the first browser. The name now adds the PID and a random suffix.

## 0.3.1

### Fixed
- **`navig cdp screenshot` no longer captures your whole desktop when the browser is gone.**
  With no CDP target it used to fall back to a full-screen OS capture, written to the requested
  file with `ok: true` (flagged, but already taken): a browser that died between two calls turned
  "screenshot the test page" into a picture of every private window on the screen. It now fails
  and captures nothing; `--desktop` (MCP: `desktop: true`) asks for the full-screen capture on
  purpose. The OS pixel harness retries a failed attach once, as it did for a desktop shot.
- **`navig cdp inject` no longer claims persistence it does not have.** It answered
  `persisted: true`, but the script lives on the CDP connection that registered it: the next
  `navig cdp` command opens a new connection and its navigations run without it. The result now
  says `persisted: false`, `scope: "connection"`, and names `navig lens add` — Lenses are the
  stored kind. The MCP `cdp_inject` description says the same.
- **`navig cdp inject <path>`** without the `@` prefix used to evaluate the path as JavaScript
  ("Invalid regular expression flags"). A bare existing file path is now refused with
  `pass it as @<path>`.

## 0.3.0

### Added
- **`navig cdp download`** — capture a file download from the attached page. A bare
  automation browser cannot hand a download to its caller (the click starts it, nothing
  collects it), so exports and attachments behind a page button were unreachable. The verb
  waits for the page's download event and returns the saved path, size and SHA-256.
  - Trigger: `--ref N` (from `cdp snapshot`), `--selector CSS`, or neither (start it by hand).
  - Lands in `--out-dir` (default `<config>/downloads`), under a sanitised name — a hostile
    `Content-Disposition` such as `..\..\x.exe` stays inside the folder — and never
    overwrites (`name (2).ext`). `--max-mb` (default 100) deletes and refuses an oversized file.
  - Nothing is opened or run; code-bearing types are saved but flagged `risky_type`. The result
    names the source without its query string, which carries tokens.
  - Action layer: `cdp_actions.download(...)`. No new dependency — it uses the existing bridge.


## 0.3.0 — 2026-10-25
### Added
- `navig_browser.webflow_runner.WebflowRunner` — replays a recorded `navig.webflow/1` procedure
  on a Playwright page with no model in the loop: one-visible-element locators with fallbacks,
  observed-condition waits with deadlines, origin pinning, and a verdict that is `verified`
  only when a check passed (`completed` otherwise). `run(…, vault_params=, secret_provider=)`
  asks for a vault-backed secret just in time, on the page it goes into; a refusal fails the
  step closed. Core drives it as `navig webflow run`.
- Resume and repair knobs on the same `run(...)`: `repair=`/`max_repairs=` accept a bounded,
  provable locator repair for a failed acting step (never a check; evidence in
  `report.repairs`), and `start_index=`/`start_url=` continue an interrupted run with
  page-aware verdicts (`resume_boundary` / `resume_verdict`: skip what the restored page
  proves, restore what is idempotent, refuse `stale` otherwise).
- `navig_browser.webflow_repair` — the observation, the ordered proposal rules and the
  live re-match repair is built on; pure `propose()` so the rules are unit-testable.

## 0.2.1 — 2026-10-14

### Fixed
- **`record_stepped` imported the media engine from its pre-extraction path.** #1908 moved
  `video_edit` to `navig-media-core` and repointed `record()`, but missed this newer
  function, so every stepped stage render died with `No module named
  'navig_generate.media.video_edit'` — the render path the Reel Stage depends on.
## Unreleased

### Changed
- **`record`'s mp4 encode comes from `navig-media-core`** (the ffmpeg primitives extracted
  from navig-generate). The dependency was repointed accordingly — same code, same behaviour.

### Added
- **`signed_in_sites` — which sites is the user already signed into?** Reads a throwaway copy
  of the browser's cookie database (Chrome/Edge/Brave) and returns the sites holding an
  unexpired session/auth-named cookie — only `host_key` and `name`, never cookie values,
  never the live profile. Backs `navig vault login discover`.
- **auto-login refuses to form-fill an SSO-linked credential.** A login captured by
  `navig vault login capture` holds no password; when its session no longer restores,
  `navig cdp login` now returns `session_expired` naming the re-capture command instead
  of submitting an empty password field. When the record carries a linked API credential
  (`api_ref`), the message also says so — the cookie session was never the only channel,
  so agent-side automation keeps working without the browser.
- **Lenses run in every browser the engine starts or attaches.** Each controller
  (`BrowserController`, `CDPBridge`, stealth, system Chrome, Firefox/Camoufox) registers the
  user's enabled Lenses (navig core's `navig lens`, `docs/lenses.md`) as init scripts, and
  every fresh CDP attach re-registers them. It is best-effort: standalone, against a core
  without Lenses, or with `NAVIG_LENSES=0` nothing is registered and the browser works as
  before.
- `navig cdp inject @file.user.js` honours the `==UserScript==` header (`@match`, `@run-at`,
  `@grant`, `@require`) through the Lens runtime, instead of running the file on every page.

### Fixed
- **`navig cdp launch` silently failed for Electron apps started from a VS Code terminal.**
  Such a shell exports `ELECTRON_RUN_AS_NODE=1` (and `VSCODE_*` IPC variables); a `Code.exe`,
  `Discord.exe` or `Notion.exe` launched with it runs as plain Node, rejects every flag
  (`bad option: --user-data-dir=…`), never opens its debug port, and the launch just timed out
  with no hint why. `launch_with_cdp` now hands the app a scrubbed environment (`VSCODE_PORTABLE`,
  which is set on purpose, is kept). Verified against a real VS Code from a polluted shell:
  before — no CDP target, after — up.

- **`capture_existing_cookies` launched the wrong profile and left a copy behind.** On a
  machine whose profiles are all "Profile N", the throwaway copy inherited `Local State`'s
  `last_active_profiles` and Chrome opened those instead of the `Default` slot the cookies
  were copied into — a 0-cookie capture. The copy now pins `Default` (the App-Bound-Encryption
  key is left untouched), and a non-`Default` source profile can be captured with the new
  `profile=` argument. Cleanup also waits for the browser to release the files instead of a
  one-shot `rmtree(ignore_errors=True)` that raced its exit and left a cookie-DB copy in %TEMP%.
- **The login-wall check no longer calls a logged-out homepage "signed in".** It only
  looked for password/OTP fields and a sign-in URL, so a logged-out home page with
  neither (measured live: `github.com/`) passed — `navig vault login capture` saved a
  junk session as `verified: true`, and a later restore would have claimed success on a
  logged-out page. The wall now also counts an exact-text **Sign in / Log in** CTA:
  anchors must point at an auth-ish path (a footer "Sign in to our newsletter" is
  marketing), while a button with that exact text is auth outright. For password logins
  the effect is strictly conservative — a page still offering sign-in reports
  `filled`/not-restored rather than a false success.
- **`navig cdp new -e` / `launch -e` reported an extension as loaded when the browser loaded
  nothing.** Google Chrome 137+ accepts `--load-extension` and silently ignores it (measured
  on 151: `chrome://extensions` empty while the command printed `loaded_extension`). The
  browser is now asked what it installed (`chrome.developerPrivate` on chrome://extensions):
  a miss fails with exit 1 and a hint to use Chromium / Chrome for Testing, and `new` closes
  the throwaway session it opened; `launch` reports but never closes. When the browser can't
  answer, the result says "not confirmed" instead of "loaded".

## 0.1.0 — 2026-09-30

### Added
- **First release: navig's browser engine as its own package.** `navig/browser/` (launch,
  CDP bridge and actions, named profiles, stealth, hardened Chromium, Camoufox, proxies,
  autofill from the vault, recipes, templates) moved here from navig core, with
  `navig.browser.<module>` left as identity aliases. `navig cdp` moved with it and is also the
  `navig-browser` console script.
- Runs without navig: paths, settings, JSON and SSRF through navig-sdk; logins and sessions
  through navig-vault; `record`'s mp4 encode through navig-generate. `drive`, `stealth` and
  `firefox` extras.
- Launch records (`cdp-launched.json`), profiles (`cdp-profiles.json`) and the signer cache keep
  their paths in navig's config folder, and the leak rules are unchanged: `stop` only closes a
  recorded browser that is still the same process.
