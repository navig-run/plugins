---
id: music
name: Music Control
version: 1.0.0
category: media
tags: [music, youtube-music, playback, voice]
platforms: [windows, macos]
tools: [music_play, music_pause, music_next]
safety: safe
user_invocable: true
command: navig companion music play
description: >
  Play, pause and skip music through the YouTube Music plugin so the operator can
  say "play some jazz", "pause", or "next track". Never closes or relaunches the
  app; if the app is unavailable, say so instead of pretending.
---

# Music Control Skill

## Behaviour

- `navig companion music play "<query>"` → delegates to `navig music play`.
- `pause`, `next`, `now` mirror the YouTube Music verbs.
- If the YouTube Music plugin is not installed or the app is not paired, report
  that — never claim music is playing when the plugin says otherwise.
