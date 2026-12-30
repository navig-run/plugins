# Changelog

## Unreleased

- **Added (0.10.0)** `navig obs launch`: starts OBS Studio on this computer and
  answers only once its process runs; does nothing when it already does.
  `--check` reports without starting anything. The voice assistant uses it.
- **Fixed (0.9.1)** `show say --json` keeps the character beat (`{act, ms, text}`)
  under `character`; the chosen cast member's name is in `castMember`.
- **Fixed (0.9.1)** the air watcher takes the air only once OBS confirms it
  streams to the show's ingest, keeps the busy-ingest retry when a start and its
  failure arrive together, gives the VPS the full hand-over wait after a late
  lease, and stops its own recording when it shuts down.
- **Fixed (0.9.1)** `air take` stops the stream before the lease lapses when it
  cannot renew it, and stops the local recording even when releasing fails.
- **Fixed (0.9.1)** the outro never stops a stream started after the one it was
  ending; the go-live opening never returns to the sign-off scene and plays no
  effect after the owner cut away.
- **Fixed (0.9.1)** a long or oddly spaced feed segment is no longer re-read;
  concurrent caption status writes no longer crash; a `captions test` run no
  longer changes the live captions' language or status. Live captions install
  with `pip install "navig-obs[captions]"`.

- **Added (0.9.0)** a published clip in which the character says nothing gets
  the show's own line for what happens in it: profile
  `character.clipCaptions.<kind>.<lang>`, in the session's stage language
  (English when that language has none). Before, its post read just the
  moment's name ("celebrate"). What the character says still wins, and the card
  shows exactly the text the post will carry.
- **Fixed (0.9.0)** the character's moments are recorded again. Since the
  gateway moved to the brain host (2026-10-24), the moment route the character
  page beacons to (`POST /obs/character/moment`) existed only there, where OBS
  is not, so no moment was recorded anywhere and `navig obs clips` had nothing
  to cut. `navig obs show run` now serves the route on this machine's loopback
  (port `obs.show.moment_port`, default 8790 — the port page installers probe
  first; 0 turns it off), plus the pre-0.7 alias. `GET /api/deck/obs/show` there
  answers `{running, momentsReady}` only. A busy port costs the route, never the
  bridge.
- **Added (0.9.0)** `navig obs publish --to telegram:<chat id>`: a session's
  character clips, each waiting for your yes. Every clip (the same cut as
  `navig obs clips`) is uploaded to the brain's Studio and parked as a post that
  requires approval and expires with its card, then one Telegram review card per
  clip is created on the brain host, bound to that post's content hash. Publish
  approves it there and the brain's scheduler posts it; Skip rejects it. The
  command posts nothing itself, re-running parks nothing twice, `--resend-card`
  re-sends a waiting post's card, `--dry-run` only reads, and it refuses while
  OBS is recording. Config: `obs.publish.to`, `obs.publish.host`.
- **Fixed (0.8.1)** `navig obs air watch` runs once per machine. Two watchers
  ran side by side after a restart on 2026-12-05; both would take the air lease
  and both cut to the go-live opening and the outro. A second watcher now exits
  with code 3 ("one air watcher per machine"), using the same OS-held lock as
  `show run` (`~/.navig/obs-show/air-watch.lock`, released by the OS if the
  process dies).
- **Added (0.8.0)** the control channel: with `obs.show.control` on
  (`NAVIG_OBS_SHOW_CONTROL`, default off) the show bridge (`show run`) polls the
  show API's pending intents and is the one OBS writer for a control room —
  `set_preview`, `take` (confirmed by read-back; refused when OBS's preview is
  not what the operator saw), `emergency_cut` (first, to the profile's safe
  scene; earlier queued intents acked failed; latches this machine),
  `clear_latch` and `cue` — each acknowledged `applied` with OBS's read-back
  (program, preview, show state and its transition) or `failed` with a short
  reason. Expired intents are skipped; an intentId is applied once per process;
  OBS closed is a failed ack; a 404 on the pending route is "control off": a
  quiet backoff, logged once. New profile keys `control.{pendingPath,ackPath,
  pollSeconds}` and `scenes.emergency` (generic defaults empty: off). New verbs
  `navig obs show control status` and `show control once [--dry-run] [--api]`.
  The bridge writes `~/.navig/obs-show/control-state.json` on every change.
- **Fixed (0.7.1)** `navig obs show run` no longer dies silently. The windowless
  bridge stopped on 2026-12-03 with nothing in its log and nothing to restart
  it. Uncaught errors (main thread, other threads, the event loop) now go to
  `show-run.log`, native faults to `show-run.faults`, an hourly
  `obs-show: alive` line dates the last sign of life, and the sign-in entry
  (`--install`) runs `show run --supervise`, which starts the bridge again
  whenever it exits (5 s → 300 s backoff; it stops when the bridge is switched
  off or another bridge already holds the machine). Re-run
  `navig obs show run --install` to move an existing entry onto the supervisor.
- **Changed (0.7.0)** navig-obs names no production. Everything one show
  brought to the stage — its feed URLs, page-event names, on-stage character
  and its lines and voices, scene names, studio source names, camera filter
  names, fx folder, air-lease API and vault entries, QR doors, caption fixes
  and dock title, voice-remote pages and replies, and its API action — now
  comes from a **show profile**: one JSON file the show keeps in its own
  repository (`navig_obs/show/profile.py` documents and validates the shape).
  `navig obs show profile` shows the active one; `profile check FILE`
  validates a file; `profile use FILE` copies it under
  `~/.navig/obs-show/profiles/` and sets `obs.show.profile`
  (`NAVIG_OBS_SHOW_PROFILE` overrides). A configured profile runs on neutral
  generic defaults for what it leaves out.
- **Compatibility:** with **no profile configured** the built-in compatibility
  profile (`show/_legacy.py`) reproduces 0.6 exactly, so a running
  `air watch` / `show run` behaves the same after the upgrade. Renamed, still
  answering (read after the new name, never written):
  - config keys `obs.show.patch_feed` → `obs.show.deploy_feed`,
    `obs.show.civic_feed` → `obs.show.events_feed`, `obs.show.civic_event` →
    `obs.show.feed_event`, `obs.show.pigeon_event` → `obs.show.character_event`,
    `obs.show.civic_say` → `obs.show.events_say`;
  - env vars `NAVIG_OBS_SHOW_PATCH_FEED` → `NAVIG_OBS_SHOW_DEPLOY_FEED`,
    `NAVIG_OBS_SHOW_CIVIC_FEED` → `NAVIG_OBS_SHOW_EVENTS_FEED`,
    `NAVIG_OBS_SHOW_CIVIC_SAY` → `NAVIG_OBS_SHOW_EVENTS_SAY`;
  - verbs `show pigeon` → `show character`, `show civic` → `show events`,
    `show flash ZONE` → `show action flash ZONE` (hidden aliases);
    `camera preset schema` → `camera preset studio`;
  - gateway route `POST /obs/pigeon/moment` → `POST /obs/character/moment`
    (both mounted);
  - cursor file `civic-state.json` → `events-state.json` (adopted once, by
    rename);
  - `show say --json` carries the beat under `character` and `pigeon`; the
    status JSON (`show status --json`, `/api/deck/obs/show`) carries
    `eventsFeed`/`feedEvent`/`eventsState`/`eventsSay`/`eventsRunning` and
    their old `civic*` keys.
- **Added** `navig obs show action NAME [ARG] [--api URL]`: calls only the
  profile's declared `actions` (https or loopback base; credential from the
  env var or vault entry it names, never printed).
- **Added** `tests/test_no_product_coupling.py`: fails the build when a
  production's vocabulary returns to the package or README (only
  `show/_legacy.py` is exempt, with its reason); tests run against a neutral
  fixture profile (`tests/fixtures/show-profile.json`) as well as the
  compatibility profile.

- **Added** `navig obs show run [--install|--uninstall]`: the show bridge as its
  own process beside OBS (`navig_obs/show/runner.py`). Since the gateway moved to
  the brain host it could not reach OBS, so deploy toasts, civic pigeon beats and
  tally events had stopped (feed state frozen since 2026-10-22). A lock file keeps
  it to one per machine; logs go to `~/.navig/obs-show/show-run.log`. The air
  watcher's sign-in helper now takes the verb it starts.
- **Added** the go-live opening: when `navig obs air watch` takes the air and OBS
  is first `live`, OBS plays signal lost → `15 Opening Title` → back to the
  owner's scene (`navig_obs/show/opening.py`, `AirKeeper.on_air`, once per take).
  `obs.show.opening` tunes or disables it; `navig obs show opening [--dry-run]`
  rehearses it. `actions.play_fx` is the shared fx move behind `show fx`.
- **Changed** the `bg` layer also takes every `SCHEMA · Texture · …` source.
- **Added** `navig obs session archive [--to DIR] [--clip] [--pre 8] [--post 20] [--kind …]`:
  copies a closed session (recording + `session.json` + `markers.jsonl`) to
  `obs.archive_dir/<sessionId>/` and verifies it by sha256 before trusting it (a
  mismatching copy is deleted, never kept); writes `edl.json` — one clip per marker,
  `[tOffset-pre, tOffset+post]` clamped to the recording — and `archive.json`; `--clip`
  then renders the clips with `navig video cut`. `session.json` (contract 7) is copied
  byte-for-byte, never extended. Nothing local is deleted; a re-run is a no-op.

## 0.5.0 — 2026-10-15

- **Added** `navig obs show say TEXT`: the Grid Pigeon speaks a line — TTS
  through `navig voice speak` (any `--provider`, default edge) cached under
  `~/.navig/obs-show/tts/<sha16>.mp3` and never re-synthesized, length via
  ffprobe; then in one OBS session a `schema-toast` alert card, the `pigeon`
  `{act:"speak", ms}` event and the clip through the one cue input
  (`actions.play_file`, shared with `play_cue`). A failed synthesis still shows
  the card (warning, exit 0). `--dry-run` touches nothing.
- **Added** `obs.show.civic_say` (default off — TTS can bill): a civic beat is
  also spoken (`"SAINT PETERSBURG has ignited."`) through the same say path, by
  the bridge and by `show civic --fire`. `obs.show.say_provider` / `say_voice`.
- **Added** `navig obs request TYPE [--data JSON]` (raw obs-websocket v5
  passthrough), `navig obs sources refresh NAME` (browser source reload without
  cache), `navig obs audio monitor NAME [--type none|monitor|both]`.

## 0.4.0 — 2026-10-15

- **Added** the civic feed to the show bridge: Schema's public
  `/api/civic/events` → a `pigeonCivic` obs-browser `emit_event` per new row
  (seed-first, cursor never backwards, at most three after downtime), run by
  the same gateway service as the patch feed (`obs.show.civic_feed`).
- **Added** `navig obs show pigeon <beat> [--mode]` (the `pigeon` page event)
  and `navig obs show civic [--fire]`.
- **Changed** `actions.emit_event` is the one page-event move;
  `emit_toast` now calls it.

## 0.3.0 — 2026-10-15

- **Added** show events (`navig_obs.show`, `navig obs show status|setup|cue|toast|poll`):
  Schema's Source log feed → an on-screen `schema-toast` (obs-browser
  `emit_event`) + the `patch-landed` cue; navig's `sale` notification → the
  `sale-ring` cue. Runs inside the gateway (`gateway:register_routes` hook) when
  `obs.show.enabled` is on; `GET /api/deck/obs/show` reports it. Cues come from a
  contract-04 cue book and play through one media input (one playback path).

## 0.2.0 — 2026-10-14

- **Added** `navig obs session start|stop`: on-disk recording sessions —
  `session.json` anchors the recording clock (scene, collection, canvas,
  portrait flag, lang) and `session.json`/`markers.jsonl` are the writer of
  SCHEMA broadcast **contract 7** (`design/broadcast/contracts/`).
  `stop` sets `endEpoch` and locates the recording file written since
  `startEpoch`. Sessions live under `~/.navig/obs-sessions/<id>/` (media never
  enters a repository); `--dir` / `NAVIG_OBS_SESSIONS` override the root.
- **Added** `navig obs marker <label> --kind …`: appends
  `{tOffset, wallClock, label, kind}` to the session's `markers.jsonl` while
  OBS is recording (tOffset from `GetRecordStatus.outputDuration`);
  `--session <dir>` or `NAVIG_OBS_SESSION` selects the session.
  Usage errors (no session, bad kind, empty label) exit 2; "not recording" and
  missing records exit 1.

## 0.1.0 — 2026-10-14

- **Added** `navig obs` / `navig-obs`: full obs-websocket v5 controller —
  scenes, scene items, sources, filters, transitions, stream, record, replay
  buffer, virtual camera, studio mode, scene collections, profiles, media
  playback, hotkeys, screenshots, and live event streaming (`events --json`).
- **Added** `navig obs doctor`: read-only local health check — OBS install,
  websocket server state, plugin binaries vs configs, newest-log error lines,
  and scene-collection file references that no longer exist (the OBS
  "Missing Files" dialog).
- **Added** target resolution: flags > `NAVIG_OBS_*` env > navig `obs.*` config >
  OBS's own local websocket config (loopback) > defaults; stream key masked
  everywhere except an explicit `--reveal`.
