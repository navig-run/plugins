# Changelog — navig-youtube-music

## 1.5.3 — 2026-10-21

`vibe --explain` output polish (reported from the terminal: duplicate evidence line and a
misleading seed score).

- The intent evidence (`matched: …`) was printed twice: once as a signal and again as the
  selection reason. Reasons are now distinct (`your words selected cheer_up`, `the working
  flag selected focus_deep`, `no mood words; local occasion suggested …`, `forced recipe: …`)
  and `why` lines are de-duplicated defensively.
- `seed chosen: …` now reports the **seed's** own feedback score (`seed_score`), not the
  recipe score; the recipe score stays in `feedback_score` in JSON.
- Tests: unique `why` lines, reason/evidence separation, seed score matching the chosen
  seed's ranked score, forced-intent and occasion-only reasons.

## 1.5.2 — 2026-10-21

`vibe --explain` is now read-only (reported: it was slow and could time out).

- `--explain` used to *play and explain*, which meant a search + playback + mix start
  (and a 20 s page-state timeout when the app's renderer was wedged). It now implies
  `--dry-run`: it computes the signals/recipe/seed locally and never touches the app, so
  it returns immediately even with the app closed. Run `vibe` without `--explain` to play.
- `--dry-run` remains the explicit alias; both print the same evidence.
- CLI test: `--explain` forwards `dry_run=True`, the default forwards `False`.

## 1.5.1 — 2026-10-21

Playlist import fixes found by driving it live.

- **Empty-playlist pre-check** — `playlist_add` waited for rows in the target playlist
  before saving; a brand-new playlist has none, so the first track of every import timed
  out. The pre-check now tolerates an empty playlist (`TIMEOUT` → no rows) and the save
  remains the verification. Live: `playlists --import-m3u` added its first track
  (`complete: true`).
- **CLI import/export payload** — both branches read `.data` off a plain payload dict and
  crashed with `AttributeError` after a successful operation; they now emit the payload
  with an explicit verification.
- **Regression test** — adding to an empty playlist with a row wait that times out first
  is covered hermetically (29 service tests).

## 1.5.0 — 2026-10-21

The explainable **vibe engine** — mood and occasion to music, locally and visibly.

- **Signals** — explicit words (EN/FR/RU mood/focus vocabulary), local clock/date
  (late-night, morning, weekend, seasons, Christmas/New Year/Halloween/Valentine), NAVIG's
  opt-in event log (skip ratio/restlessness) and an explicit `--working` flag. No microphone,
  camera, biometrics or private files; everything stays on the machine.
- **Recipes** — curated `recipes.json` (cheer_up, comfort, focus_deep, cyberpunk focus_creative,
  energy_boost, wind_down, romantic, nostalgia, festive, discovery) mapped to seed queries and
  the operator's own library playlists ("Ambience" for cyberpunk focus), started as a
  verified YouTube Music mix.
- **`vibe`** — plays (seed → mix, both verified) and reports `why`: every signal with its
  evidence, the recipe, the seed choice and the feedback score. `--dry-run`/`--explain`
  explains without touching playback; `--feedback like|skip`, `--signals`, `--forget` manage
  the local store.
- **Safety** — "I'm sad" selects comfort (gentle, familiar; not a sad-song spiral, not
  therapy); "make me happier" selects cheer_up; restless skip behaviour can flip comfort to
  cheer_up and says so.
- **Sessions** — `session-start --duration 90m`, `session-status` (elapsed/remaining +
  observed behaviour), `session-end` (folds skips/likes into the store). A local record, not a
  background daemon.
- **Integration** — `vibe` + `session` capabilities, `music_vibe` MCP/agent tool, skill
  keywords and rules (EN/FR/RU), recipes shipped in the wheel.
- **Tests** — 226 hermetic (+32: multilingual intent, occasion dates, skip-ratio behaviour,
  selection/feedback weights/recent-seed avoidance, store round-trip/forget/sessions,
  duration parsing, explanation safety).

## 1.3.0 — 2026-10-21

Player extras, local analytics and playlist portability — the v1.3/v1.4 roadmap items.

- **speed** — read/set 0.25–2.0x, verified from `#movie_player.getPlaybackRate()`.
- **skip** — forward 30 s / back 10 s (player-bar semantics), verified by observed progress.
- **radio** — Start mix from the current track or a playlist row, verified by a growing
  radio queue + playing state (an already-active mix is reported, not faked).
- **autoplay** — read/set the Up-next switch, verified by its own checked state.
- **lyrics** — player-page Lyrics tab with the Musixmatch source line.
- **comments** — player-page Comments tab; paginated, so `complete: false`.
- **stats** — aggregates NAVIG's opt-in event log (plays, top tracks/artists, per-day);
  explicitly not a full listening history.
- **stats-for-nerds** — the player's own `getStatsForNerds()` data (menu click avoided:
  the measured click could open Share instead).
- **M3U** — `playlists --export-m3u NAME --out PATH` and `--import-m3u PATH --as NAME --yes`
  (import creates the playlist and adds each track, each add verified; failures reported).
- **cast** — a typed `UNSUPPORTED` capability with evidence: the app renders a Cast button
  but no device/session API exists; NAVIG refuses to fake cast control.
- **Robustness** — lyrics reads the longest lyrics panel (the nested shelf can report zero
  rects while its parent tab is visible); player-page tabs are re-selected during polling.
- **Integration** — 11 new capabilities, `music_player` MCP/agent tool, playlist export/import
  actions on `music_playlists`, skill/AGENTS commands.
- **Tests** — 194 hermetic (+12: M3U round-trip, stats aggregation, speed/autoplay state,
  lyrics/comments parsing, duration parsing) and live evidence on NEURON: speed 1.0→1.5→1.0,
  skip +30 s, lyrics (16 lines, Musixmatch), comments (5), radio (50-item mix), autoplay
  on→off→on, stats-for-nerds, M3U export (13 tracks).

## 1.2.0 — 2026-10-21

Verified UI writes — the app's local API cannot save, edit playlists or edit the queue, so
these drive the app's own rendered controls and verify the observed state.

- **Library** — `library --save/--unsave "<album|playlist>" --type …`: clicks the header
  Save-to-library control and verifies the `aria-pressed`/label flip (artists use Subscribe).
- **Playlists** — `playlists --create`, `--rename OLD --name NEW`, `--delete NAME --yes`:
  New playlist/Edit playlist/Delete playlist dialogs, verified against the rendered rows
  (with a reload when the SPA keeps a stale title).
- **Playlist tracks** — `playlists --add "<query>" --to NAME` (plays the track, then the
  player menu's Save-to-playlist; membership pre-check prevents duplicates, verification
  reads only the real `ytmusic-playlist-shelf-renderer` rows and polls across reloads),
  `--remove "<track>" --from NAME` (row menu Remove from playlist).
- **Queue** — `queue --next "<track>" --from "<playlist>"` (row menu Play next; requires an
  active queue and reports `behavior: queued_next | started_now`) and `queue --remove --yes`
  (player menu Remove from queue, verified by queue/now-playing change). `queue_remove` is
  no longer `unsupported`.
- **Uploads** — `library --uploads` and `--delete-upload "<title>" --yes` via the uploads
  row menu Delete album, verified by the row disappearing.
- **Robustness** — protocol event subscription + JS/mouse hybrid activation for Polymer
  menu items; recommendation shelves excluded from playlist reads; a detected renderer
  wedge raises `APP_UNRESPONSIVE` with the restart hint instead of a false success.
- **Integration** — new capabilities (`library_save`, `playlist_create/edit/delete`,
  `playlist_track_add/remove`, `queue_next`, `upload_delete`), new `UI_CONTROL_NOT_FOUND`
  error, `music_library` MCP/agent tool, extended `music_playlists`/`music_queue` actions,
  skill/AGENTS rules for one-write-per-session and confirmation.
- **Tests** — 182 hermetic (+9 UI-write tests: state flips, row removal/creation, wedged
  renderer, menu evidence) and live evidence on NEURON: save/unsave, create/rename/delete
  playlist, add/remove track, queue remove, queue next (`started_now`).

## 1.1.0 — 2026-10-21

Local files, both directions — the app streams music but has neither a save-file API nor an
upload endpoint.

- **`navig music download`** — current track, query, playlist, queue, liked songs, explicit
  id or any yt-dlp-supported URL → tagged local audio (mp3/m4a/opus/flac), embedded cover,
  ffprobe duration check, sha256 manifest, provenance sidecar. Whole-attempt yt-dlp client
  rotation (the default client 403s; `android` measured working). Personal offline copies.
- **`navig music upload`** — the operator's own audio → YouTube Music library through the
  app's own avatar → **Upload music** chooser, driven by CDP file-chooser interception
  (`Page.setInterceptFileChooserDialog` → `DOM.setFileInputFiles`). Requires `--owned` and
  `--yes`; refuses files with `ytm-download` provenance; reports `pending` (verified=false)
  until the library page renders the title.
- **`navig music import`** — local tags/durations + catalog matching, read-only.
- **CDP primitives** — protocol event subscription (`Page.fileChooserOpened`), real mouse
  input (Polymer menus ignore synthetic `.click()`), `DOM.setFileInputFiles`.
- **Capabilities** — `download`, `upload`, `import_local`, plus a `local-engine` transport;
  typed errors (`DOWNLOADS_FAILED`, `UPLOAD_REFUSED`, `UPLOAD_UNAVAILABLE`, `ENGINE_MISSING`,
  `FFMPEG_MISSING`, …).
- **Integration** — 3 new agent tools and MCP tools (`music_download`, `music_upload`,
  `music_import`); skill updated with ownership/provenance rules.
- **Tests** — 173 hermetic tests (25 new) and live evidence on NEURON: an owned MP3 uploaded
  and observed on Library → Uploads; a real track downloaded as a 11.2 MB tagged MP3 with a
  verified manifest; a downloaded file refused for upload with `UPLOAD_REFUSED`.

## 1.0.0 — 2026-10-20

First complete release: the first fully implemented NAVIG music-app automation plugin.

- **Transports** — the app's authenticated local HTTP/WebSocket API (playback, queue, likes,
  navigation, events) plus a no-Origin CDP client for the app's existing debug port
  (search, library, playlists, history, screenshots). Identity is verified by executable
  metadata + process command line + endpoint self-identification; loopback only.
- **Pairing** — the app's own `/auth/requestcode` + `/auth/request` flow; token stored in NAVIG
  vault; `attach --approve` clicks the app's Allow button only when asked. `detach` forgets it.
- **Verified control** — play/pause/toggle/next/previous/seek/volume/mute/repeat/shuffle/like,
  each re-reading app state; previous follows YouTube's restart-track semantics; repeat/shuffle
  verify the exact mode from the player bar; volume read-back; mute remembers/restores level.
- **Music** — typed search; deterministic resolution with `AMBIGUOUS_QUERY` instead of silent
  substitution; play track/album/artist/playlist/liked; deduplicated queue additions with
  canonical-counterpart reporting; queue list/clear (destructive, `--yes`); library playlists,
  liked songs and filtered library search; rendered app history with `complete: false`.
- **Data** — normalized playback events from the app's WebSocket (reconnect + dedupe, opt-in
  bounded JSONL), JSON/JSONL/CSV/Markdown and checksummed ZIP export with verified manifests and
  secret redaction. History provenance; never a false "complete history".
- **Integration** — `navig music` command, standalone `navig-youtube-music`, module registry row,
  nine agent tools on toolset `music`, the `music-control` skill with EN/FR/RU activation,
  core-owned MCP bundle (`music_*`), read-only deck API routes.
- **Diagnostics** — versioned JSON envelope, typed error registry, `doctor` (per layer + next
  step, including API exposure), `selftest` (read-only), `capabilities` with one status per
  action and evidence.
- **Tests** — 148 hermetic tests (fake native API state machine, scripted CDP, schema
  validation, CLI, exports, events, integration contracts) plus a 7-test read-only live suite.
