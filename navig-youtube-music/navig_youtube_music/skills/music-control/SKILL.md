---
name: music-control
description: Control the YouTube Music desktop app — see what is playing, search the app and play tracks, albums, artists or playlists, queue music, read library playlists and listening history, capture the app window and export observed state. Use for playback control of a real desktop music app.
activation_keywords: ["youtube music", "yt music", "now playing", "music playback", "playlist queue", "listening history"]
# Trigger vocabulary, not copy. Word-start stems are folded (ё→е, accents dropped, - is a
# space). Deliberately avoids the stems the audio-generation/audio-mastering skills own
# ("музык", "musique", "трек", "morceau") so this skill cannot steal their requests; the
# core language-activation test suite is the guard.
activation_keywords_ru: ["мне грустно", "подними настроение", "киберпанк", "фокус музыка", "рождественская музыка", "ютуб мьюзик", "включи трек", "включи песню", "плейлист", "очередь воспроизведен", "что играет", "история прослушиван", "лайкни"]
activation_keywords_fr: ["je suis triste", "remonte le moral", "musique de focus", "cyberpunk", "musique de noël", "youtube music", "lecture en cours", "file d'attente", "liste de lecture", "historique d'écoute", "mets la musique"]
metadata:
  version: 1.5.3
  toolsAllowed:
    - bash_exec
---

# YouTube Music control

This capability is provided by the **navig-youtube-music** plugin. It drives the operator's
installed **YouTube Music for Desktop** app (Venipa `ytmdesktop2`) through the app's own
authenticated local API, with its existing CDP debug port for reading search/library/history
pages. It never launches, restarts or kills the app, never copies cookies, and never uses
YouTube's private endpoints.

## Route every request through the CLI, then report the verified result

```bash
navig music status --json                      # installed? running? paired? what transports
navig music now --json                        # current track + playback state
navig music play "<query>" --json             # song; add --type album|artist|playlist
navig music play "<album>" --type album --json
navig music play --liked --json               # Liked Music playlist
navig music pause --json
navig music next --json
navig music queue --json                      # list
navig music queue --add "<track>" --json      # deduplicated, verified
navig music queue --add "<artist>" --limit 3 --json   # "queue three tracks by …"
navig music search "<query>" --type song --json
navig music playlists --json
navig music playlists --show "<name or id>" --json
navig music library --json                    # liked songs
navig music library --search "<text>" --type playlist --json
navig music history --source auto --json      # app-rendered + observed; provenance included
navig music export --format json --include history,now_playing --json
navig music screenshot --out shot.png --json
navig music download --current --json          # tagged local file (personal offline copy)
navig music download "<query>" --format mp3 --json
navig music upload <files> --owned --yes --json  # your own audio -> library (async)
navig music import <folder> --json             # read-only tag/match report
navig music library --save "<album>" --type album --json
navig music playlists --create "NAME" --json
navig music playlists --rename "OLD" --name "NEW" --json
navig music playlists --delete "NAME" --yes --json
navig music playlists --add "<track>" --to "PLAYLIST" --json
navig music playlists --remove "<track>" --from "PLAYLIST" --json
navig music queue --next "<track>" --from "PLAYLIST" --json
navig music queue --remove --yes --json
navig music library --delete-upload "<title>" --yes --json
navig music speed 1.5 --json              # read when omitted
navig music skip --json                   # forward 30 s; --backward for 10 s
navig music radio --json                  # mix from current; or "<track>" --from "<playlist>"
navig music autoplay on|off --json         # read when omitted
navig music lyrics --json
navig music comments --limit 10 --json
navig music stats --json                  # observed events only
navig music stats-for-nerds --json
navig music playlists --export-m3u "Name" --out list.m3u8 --json
navig music playlists --import-m3u list.m3u8 --as "Name" --yes --json
navig music vibe "make me happier" --explain --json   # read-only: explains, never plays
navig music vibe "cyberpunk focus" --working --json
navig music vibe "I'm sad" --explain --json      # comfort, not sad songs
navig music vibe --feedback like|skip --json
navig music vibe --forget --json
navig music session-start "deep focus" --duration 90m --json
navig music session-status --json
navig music session-end --json
```

`--json` prints the versioned envelope (`schema_version`, `request_id`, `app`, `action`, `ok`,
`timestamp`, `selected_transport`, `data`, `error`, `verification`, `warnings`). Read the
`data` payload and say what actually happened; a non-zero exit is a failure even when the
message looks informative.

## Rules the operator relies on

1. **Ambiguity is not resolved silently.** `play`/`queue --add` either pick one exact match or
   fail `AMBIGUOUS_QUERY` with candidates. Re-run with `--pick N` (1-based) after showing the
   candidates, or ask which one. Never report a different track as the requested one.
2. **Success means verified.** Every mutation re-reads the app's state. Trust
   `verification` (track id, playing, volume read-back, queue membership) over the command's
   wording.
3. **Pairing is a human decision.** If a command exits `AUTH_REQUIRED`, ask the operator to
   run `navig music attach` and press **Allow** in the app's Authentication settings (or
   `navig music attach --approve` with their explicit consent). Never read or copy their
   YouTube credentials.
4. **Status before promises.** `navig music capabilities --json` is authoritative: it reports
   per-action `available | degraded | unsupported | authentication_required | offline |
   permission_denied`. Do not promise queue-item removal (unsupported) or a full listening
   history (the app's History page is paginated; NAVIG-observed events cover only what it saw).
5. **No destructive action without explicit confirmation.** `queue --clear` and `upload`
   require `--yes`; do not run them on your own initiative.
6. **Downloads are personal offline copies.** Never upload a file NAVIG downloaded; the
   provenance check refuses it, and working around it would be a copyright/ToS violation.
7. **UI writes can wedge the app.** After a few menu/dialog writes the app's renderer may stop
   navigating. On `APP_UNRESPONSIVE`, stop and ask the operator to reopen the app; do not
   retry destructive writes. Prefer one UI write per app session.
8. **Mood is inferred, never sensed.** Use only consented signals (the operator's words, the
   local clock/occasion, observed skips, the working flag). Show `--explain`; `--forget`
   erases local data. 'Sad' → comfort, never sad songs; never therapy.
9. **Uploads are owned-only.** `--owned` is the operator's rights attestation. Report
   `pending` as pending — YouTube processing is asynchronous and unobserved uploads are
   never reported as success.
6. **Never launch or restart the app.** If it is not running, say so — the operator opens it.
7. **Privacy.** `.json` exports never include tokens or cookies. History exports carry
   `source`/`complete`; if `complete` is false, say that rather than "your complete history".

## Failure recovery

| Code | What it means | Next action |
|---|---|---|
| `APP_NOT_RUNNING` | app closed | ask the operator to open it |
| `APP_UNRESPONSIVE` | app is wedged (its API/CDP answers nothing) | ask them to quit and reopen it; NAVIG never kills it |
| `API_DISABLED` | the local API toggle is off | Settings → API & Integrations → API |
| `AUTH_REQUIRED` / `API_UNAUTHENTICATED` | not paired / token revoked | `navig music attach` (+ `--approve` with consent) |
| `CDP_UNAVAILABLE` | app started without a debug port | search/library/history are unavailable; playback still works. Relaunching with `--remote-debugging-port` is the operator's decision |
| `AMBIGUOUS_QUERY` | several plausible matches | show candidates, use `--pick N` |
| `VERIFICATION_FAILED` | the app did not reach the requested state | re-read `navig music now --json`, report honestly, retry once |
| `USER_INTERFERENCE` | the operator changed the track mid-action | do not claim your action succeeded |
| `QUEUE_CONTEXT_MISSING` | the app's queue has no context yet | play something first, then add |

Diagnose with `navig music doctor --json` (every layer, with next steps) and
`navig music selftest --json` (read-only end-to-end checks).
