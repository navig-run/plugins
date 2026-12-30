# Changelog — navig-video

## 0.4.3 — 2026-12-28

### Added
- **`navig video shrink`** re-encodes videos to HEVC when that saves space. Dry run by default;
  duration, streams and a full decode are checked; `--replace` moves originals to a trash folder.
- **`navig video convert`** and **`navig video thumb`**.

### Changed
- **The kinetic title open carries no SCHEMA wordmark.** The network prints the channel's name
  over every Story already, so the open now shows the mark alone, with the TX · coordinates line
  raised to sit under it (y 1010). Matches the workspace renderer the scheduled jobs use, so the
  mirror check draws byte-identical stills again.

## 0.4.2 — 2026-12-22

### Fixed
- **An explicit `-C` workspace resolves against the invocation directory.**

## 0.4.1 — 2026-12-20

### Fixed
- **The kinetic title open is heard.** The 3-second ASCII open shipped silent; the kit's glitch
  one-shot now lands on its two picture beats (the glyph flood at 0.0 s, the slice-glitch shear
  at 1.4 s), each trimmed to sit under the voice (`OPEN_CUES`, `open_cues()`).

## 0.4.0 — 2026-12-13

### Added
- **Video Lab.** `tighten` (podcast cut list applied to picture and sound together, so sync
  cannot drift), `captions` (SRT/VTT/burned, plain · box · kinetic, optional AI translation of
  the cues), `reframe` (face-following 9:16 / 1:1 / 4:5), `beat-cut` (montage on the beat grid),
  `broll` (cutaway suggestions; `--generate` lays them in), `color-match` (Reinhard Lab
  transfer to a reusable `.cube`), `recap` (energy + motion windows), `stabilize` (two-pass
  vid.stab with corner-tracked shake measurement and a flicker figure), `export-check` (platform
  table, `--fix`, `--safe-areas` frame) and `lipsync` (LatentSync on Replicate, pinned model).
  New `navig_video/lab/`; sources are never written.

- **`navig video take`** — one recorded take to every network × language.
- **`navig video variant`** — cuts one master into a distinct, passing file per network.
- **Kinetic episodes read narrator, redaction and live end cards from data.**

### Fixed
- **`kinetic render` fails when ffmpeg exits non-zero** instead of reporting the file written, and
  resolves its fonts from `<workspace>/fonts` and the platform font folders.
- **`cut` renders each output beside it and moves it into place only on success**, refuses an
  output that resolves onto a source or another output, keeps its audio through the re-encode
  fallback, and reports a non-numeric or non-finite segment bound as an EDL error.
- **`parity` fails a candidate whose audio is shorter than the reference**, reports a missing
  render extra and a resolution mismatch cleanly, and `--frames 1` samples the middle frame.
- **The video skill ships inside `navig_video`**, so the wheel carries it.
- **A transcriber's subtitle-house credit never reaches the picture.**

## 0.3.0 — 2026-10-18

### Changed (0.3.0)
- **Loudness and durations use navig-media-core's shared meter** (ADR-0002): `parity` and
  the kinetic mix read integrated loudness through `media.loudness.integrated_lufs` (the same
  `ebur128` Summary parse) and durations through `audio_edit.probe_duration`. The mix's
  probes had no timeout; a stuck ffmpeg/ffprobe hung the render. navig-media-core (>= 0.2.0,
  light) is now a base dependency, since `parity` is a base command.

## 0.2.2 — 2026-10-14

### Added
- **`navig video cut <edl>` — the EDL renderer.** Plan 21's editable timeline as a
  command: sources[] + outputs[] of `{src, t0, t1}` segments in, rendered outputs out —
  multi-take assemblies hard-cut, audio mastered per output's target, captions burned
  when the EDL says so. Non-destructive (sources read-only, intermediates in `_cut/`),
  existing outputs kept unless `--force`, usage problems exit 2 and ffmpeg failures
  exit 1. Uses the media-core `excerpt`/`master` twins (render extra).

## 0.2.1 — 2026-10-14

### Changed
- **`kinetic render` refuses up front when a font is missing.** The frame engine has no
  fallback, so a missing `BebasNeue Bold` / `JetBrainsMono-*` face used to surface as a
  traceback mid-frames (after voice synth had already run); now `missing_fonts()` is
  checked right after the workspace check — before bind, before `_vals`, before any
  synth — and the exit names the faces and the install directory (exit 1). `plan` never
  needs fonts. SKILL.md documents the font contract.

## 0.2.0 — 2026-10-14

### Added
- **`navig video kinetic render|plan` — the kinetic episode engine.** A monologue cut word
  by word the way the narrator says it: timing from ElevenLabs word timestamps (via
  `navig audio voice-line`'s shared cache), cuts snapped to the bed's grid, plates that
  move, the HUD/end-card/loading-bar set, VOICE_FX/ambience direction and the −14 LUFS
  master gate — ported from the channel workspace's `kinetic.py` at **render parity**:
  stills byte-identical, duration and frame count exact, decoded audio bit-exact, video
  within the x264 codec floor. `plan` dumps the timeline (beat times, words, plates)
  without rendering. Live numbers come from the workspace's own board fetch; `--still`
  writes one frame; `--stills` forces still plates.

## 0.1.0 — 2026-10-13

### Added
- Skeleton: `navig video status|doctor` — honest wired/planned verb table, workspace layout,
  ffmpeg and engine checks (exit 1 when a required piece is missing), entry points,
  standalone mode, SKILL.md.
