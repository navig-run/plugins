"""Show events: put what happens off-stream on the stream.

Four things reach OBS through here, and only these four:

What the show IS — its feeds, event names, character, lines, voices, scenes —
comes from the show profile (``show/profile.py``); this package names no
production.

- **A deploy** → the profile's deploy feed (``obs.show.deploy_feed``) gains a
  compiling or published patch → an on-screen toast (an ``obs-browser``
  ``emit_event`` the broadcast overlay listens for) + the ``patch-landed`` cue.
- **A store sale** → navig's ``sale`` notification (navig-msstore) → the
  ``sale-ring`` cue. Sound only: a sale never puts text on screen.
- **A feed event** -> the profile's event feed (``obs.show.events_feed``) gains
  a row -> the ``events.feed`` page event; the character reacts to its kind.
  By default no text and no sound: the character is the whole reaction. With
  ``obs.show.events_say`` on, the beat is also spoken (the line below).
- **A spoken line** (``navig obs show say``) -> a cached TTS clip -> an alert
  card + the character's ``speak`` act + the clip through the cue input.

Every sound plays through ONE media input (``obs.show.cue_input``) — the single
playback path of the broadcast cue contract (contract-04) — so two cues can
never double-trigger. Off by default (``obs.show.enabled``); an OBS that is not
running is a quiet no-op, never an error loop.
"""
