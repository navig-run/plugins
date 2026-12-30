# Agent contract — YouTube Music

This file is for whatever agent is driving NAVIG. It says how to use this plugin safely and
what it will refuse to pretend.

## Use it for

- "What is playing?" → `navig music now --json`
- "Play <track/album/artist/playlist>" → `navig music play "<query>" --type … --json`
- "Pause / next / previous / volume / mute / repeat / shuffle / like"
- "Queue three tracks by X" → `navig music queue --add "X" --limit 3 --json`
- "Search YouTube Music for …" → `navig music search "<query>" --json`
- "Show my playlists / what is in <playlist>" → `navig music playlists [--show …] --json`
- "What did I listen to?" → `navig music history --source auto --json`
- "Export today's observed listening history as JSON" →
  `navig music export --format json --include history --history-source events --json`
- "Take a screenshot of the app" → `navig music screenshot --out <path> --json`
- "Download this song / my queue / this playlist" → `navig music download "<query>"` (or `--current`, `--playlist …`) `--json`
- "Upload my own MP3s to YouTube Music" → `navig music upload <files> --owned --yes --json` (owned audio only)
- "What in my music folder matches YouTube Music?" → `navig music import <folder> --json`
- "Save this album / remove it from my library" → `navig music library --save|--unsave "<album>" --type album --json`
- "Create / rename / delete a playlist" → `navig music playlists --create NAME | --rename OLD --name NEW | --delete NAME --yes`
- "Add / remove a track from a playlist" → `navig music playlists --add "<query>" --to NAME` / `--remove "<track>" --from NAME`
- "Play this next / remove it from the queue" → `navig music queue --next "<track>" --from "<playlist>"` / `queue --remove --yes`
- "Delete an upload" → `navig music library --uploads` then `--delete-upload "<title>" --yes`
- "Play faster/slower / skip ahead" → `navig music speed 1.5 --json` / `navig music skip --json`
- "Put on a mix from this" → `navig music radio` (current track) or `radio "<track>" --from "<playlist>"`
- "Turn autoplay on/off" → `navig music autoplay on|off --json`
- "Show the lyrics / comments" → `navig music lyrics --json` / `comments --limit N --json`
- "What have I been listening to?" → `navig music stats --json` (observed events only)
- "Export this playlist to M3U / import one" → `playlists --export-m3u NAME --out PATH` / `--import-m3u PATH --as NAME --yes`
- "I'm sad / make me happier" → `navig music vibe "<their words>" --explain --json` (read-only; comfort vs cheer_up)
- "Put on cyberpunk focus / work music" → `navig music vibe "cyberpunk focus" --working --json` (this one plays)
- "It's Christmas / late night" → `navig music vibe --dry-run --json` first (shows occasion evidence)
- "Start a 90-minute focus session" → `navig music session-start "deep focus" --duration 90m --json`
- "That was good / skip this" → `navig music vibe --feedback like|skip --json`
- "Forget what you learned about my moods" → `navig music vibe --forget --json`

## Rules

1. **Read the envelope, not the prose.** A call succeeded only when `ok` is true and
   `verification` supports the claim. A non-zero exit is a failure.
2. **Never resolve ambiguity yourself by picking index 1.** On `AMBIGUOUS_QUERY`, show
   `error.details.candidates` and ask (or re-run with `--pick N`). Never report a different
   track as the requested one.
3. **Pairing is the operator's decision.** `AUTH_REQUIRED` → ask them to run
   `navig music attach` and press **Allow** (or `--approve` with their explicit consent).
   Never ask for, read or copy YouTube credentials or cookies.
4. **Never launch or restart the app.** If it is closed or wedged, say so; the operator
   reopens it. The plugin intentionally has no launch/kill path.
5. **Destructive actions need explicit instruction.** `queue --clear --yes` empties the
   operator's upcoming queue. Do not run it on your own initiative.
6. **Say what is unsupported.** Windows media-session control, a remote cloud API and a
   complete listening history are not available. Queue-item removal is supported through
   the player menu (`queue --remove --yes`), verified against the queue/now-playing.
7. **Privacy.** Exports contain no tokens/cookies. A history export is `complete: false` unless
   it really is complete; report that.
8. **No CDP?** Playback control still works. Search/library/history/screenshots need the app's
   existing debug port. Do not relaunch the app just to obtain one; ask the operator.
9. **Downloads are personal offline copies.** Never upload a downloaded file: the plugin
   refuses it via provenance, but do not try to work around that — it is a copyright/ToS rule.
10. **Uploads are owned-only and confirmed.** Use `--owned --yes` only when the operator says
    the files are theirs; report `pending` as pending, never as uploaded.
11. **UI writes can wedge the app.** Use one write per app session where possible. On
    `APP_UNRESPONSIVE`, stop and tell the operator to reopen YouTube Music — NAVIG never
    restarts it. Never retry a destructive UI write blindly.
12. **Delete = explicit confirmation.** `--delete-upload`, `--delete`, `queue --remove` and
    `queue --clear` need `--yes` and the operator's instruction.
13. **Mood is inferred, never sensed.** Vibe uses only consented local signals (words, clock,
    observed skips, working flag). Run `vibe --explain` so the operator sees the evidence;
    `vibe --forget` erases local data. 'Sad' means comfort, not sad songs; never present it as
    therapy or mental-health advice.
14. **Sessions are local records.** `session-start` is not a background daemon: status/end are
    explicit, and session-end learns from observed skips only when the event log is enabled.

## Failure table

See the plugin README's "Failure recovery" section and the `music-control` skill. `doctor`
first, then the typed code, then the hint — never a retry loop that mutates playback.

## Cleanup

Nothing to clean up by default. Event capture is opt-in; when you enabled `--record`, the
files live under `<NAVIG data dir>/youtube-music/events/` and expire after 7 days (or delete
that directory to remove them now).
