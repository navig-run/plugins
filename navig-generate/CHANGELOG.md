# Changelog — navig-generate

## 0.6.0 — unreleased

### Added
- **`navig generate symmetry` — symmetrical pictures from your own photos.** 14 local effects: mirrors on
  any side, kaleidoscopes, endless tilings, sliding strips, little planets, tunnels and more. `--variants`
  draws different centres, angles and slides from a seed, and an overview sheet shows every picture with
  the options that make it again. HEIC photos open when `pillow-heif` is installed.

## 0.5.7 — 2026-12-24

### Fixed
- The logo rules in the style templates no longer contradict each other: generated pixels carry no logo,
  and the mark is added afterwards only in the ways LOGO LAW allows.

## 0.5.6 — 2026-12-23

### Fixed
- A spent OpenAI-style key is recognised from the error body (429 and DALL-E responses).

## 0.5.5 — unreleased
### Fixed
- **The import paths published before the media-engine split work again**
  (`navig_generate.media.video_edit`, `.types`, `.fx`, `navig_generate.generated_media`, ...):
  each one now aliases its `navig_media_core` module.
- **`--provider elevenlabs` images work again.** Flows retired `gpt-image-1`, the default model, and rejects any field a model does not list. The default is now `gpt-image-2.5-sunburst` at medium quality, and `resolution`, `quality` and `seed` are sent only to the models that take them.

## 0.5.4 — unreleased
### Added
- **`navig generate app-icons <spec.json>` — a desktop app's whole icon set from its SVG
  sources.** `tauri icon` takes one drawing for every size, so a 16px frame was the 1024px art
  scaled down and macOS got the same tile as Windows. The spec names up to four drawings (main,
  small frames, the macOS Apple-grid tile, the tray glyph); each is rendered by the app's own
  Tauri CLI, packed into `icon.ico` (16–256) and `icon.icns` (all eleven `iconutil` slots, which
  Pillow's writer leaves short of 1x 16/32/64), read back frame by frame, and only then copied
  over the app's icons. First user: NAVIG Echo, whose `icon.icns` was Anchor's.
### Fixed
- **`statement` no longer wraps a `*red phrase*` line early.** `wrap()` measured the invisible colour-switch marker as a ~35 px notdef box, so every line with a red phrase lost ~70 px of measure; the Russian outro "НИ БОГОВ. НИ КОРОЛЕЙ. *ТОЛЬКО ГРАЖДАНЕ.*" (900 px in a 960 px measure) broke inside its red phrase. Lines that already fitted render unchanged.
- **Image Lab — provider edits are never stretched.** `remove`, `product-set` and a prompted `bg-swap` now send the picture on the edit model's own canvas (1024², 1536×1024 or 1024×1536), unstretched with padding, and crop the answer back. A 4:3 photo used to come back 3:2 and be stretched to fit — when the provider crops rather than squashes, the new content landed ~25 px off the mask (measured: 49 levels of error inside the masked area).
- **`stamp` claims only what it knows.** The comment no longer says `provider=unknown`, and no longer records the day of the stamp as `created=`: provider, prompt hash and creation day come from the command line or the file's own `<name>.json` record (read per file), and the stamp's day is `stamped=`. JSON entries say `from_sidecar`.

## 0.5.3 — 2026-12-20
### Fixed
- **Image Lab — `bg-swap` keeps the cut-out it paid for when the new background fails.** A generated background refused by the provider (no credits, 402) used to throw away the Recraft cut-out made a moment before; it is now saved as `<name>.cutout.png` and the error names it, so a re-run with `--bg file.jpg` does not buy it again.
- **Image Lab — the rim of `bg-swap` and `product-set` is exact and twice as fast.** The edge un-mix ran over the subject's whole bounding box with float32 running sums, which drifted by up to 18 levels on a 2 MP frame; it now works in small tiles along the rim only (within 1 level of an exact float64 blend, about half the work on a 12 MP photo).
- **Image Lab — review fixes.** A 16-bit greyscale scan (or mask) is scaled to 8 bits instead of clipping to white; `bg-swap` with no background refuses before it pays for the Recraft cut-out (and names `--bg-prompt`); your own `--bg` picture is cover-cropped to the photo's shape instead of squashed; `remove` refuses a mask of a different shape (e.g. drawn on the un-rotated file) before the paid edit; `character` sends an EXIF-rotated reference upright, and exits 1 (JSON `met_threshold: false`) when `--min-similarity` is never reached; `look-check --palette --preset` and `stamp --alt --describe` are refused instead of silently dropping one.

## 0.5.2 — 2026-12-19
### Added
- **A daily budget for paid image calls, and `navig generate spend`.** Every paid generate,
  edit, Recraft background removal and image-to-image call — including scripts that drive
  `ImageGenerator` directly — books its estimated price first and is refused once the day would
  pass `generate.daily_budget_usd` (default $10, `0` = no cap). A failed call is refunded.
  On 2026-12-05 a script edited a character's poses with Gemini Pro in a parallel loop with
  `save=False`: nothing reported a cost and €31 of prepay went in one morning.
### Fixed
- **Tests no longer write into the real media library.** Every test now gets its own
  `NAVIG_DATA_DIR`; `character` tests had added "Kai" rows to `generated_media.db` on every run.
- **`statement` keeps its frame out of the platforms' own UI.** The corner brackets, readout and mark sat in the top and bottom 44 px of the 1080x1920 frame, under the header Reels, Stories and Shorts lay over the top ~240 px and the caption bar below `FLOOR`. The HUD now starts at `HUD_TOP` (242 px) and the bottom brackets close on `FLOOR`, below the text block; every element keeps its original spacing.
- **Image Lab — `cover` makes a picture, not a design board.** The prompt carried the palette as hex codes and the key and BPM as numbers; on a real Recraft run that came back as a swatch chart with the codes and "99.5 BPM" printed on it, in colours that were not the palette's. The brief is now described in words (mood, pace, colour names) and the picture follows the palette; the hex palette stays in the JSON brief.
- **Image Lab — a plain install says what to add instead of crashing.** Pillow and numpy are an extra, so on `pip install navig-generate` every Image Lab verb died on a `ModuleNotFoundError` traceback. Each verb now stops with one line naming the new `navig-generate[lab]` extra.

## 0.5.1 — 2026-12-15
### Added
- **`animate` presets `think`, `cheer`, `point`, and `--preset none`.** `none` paints only your
  `--pose` drawings (the default `talk` poses are no longer pulled in when you only want your own).
- **`animate --quality max`** uses FLUX Kontext max (steadier across poses, twice the price);
  `--dry-run` and the finished run now show the estimated cost (kontext list prices).
### Fixed
- **Image Lab — `remove` reads a mask painted on a transparent layer.** Transparent pixels count as unpainted whatever colour they hide, so white strokes on a layer exported with white under alpha 0 no longer become an all-white mask that pays to regenerate the whole picture. A mask covering the whole frame is refused before the provider is called.
- **`animate` crops to the character, not the canvas.** A model's screen is never quite flat: a
  darker corner keyed to a few half-transparent pixels and the crop kept the whole 1024 px paint,
  so the character filled a third of the GIF. Specks away from the character are now cleared.
- **`animate` cuts out a paint whose screen came back the wrong colour.** A flat, saturated
  backdrop that is not the asked-for screen (Kontext painted crimson for magenta) is keyed by
  its colour, with its darker floor shadow cleared; a paint on no flat colour at all counted as
  a perfect paint and sat in the loop as an opaque square — it is now painted again (billed,
  noted). A white or grey studio backdrop is still left as it is.
- **`animate "<description>"` saves where you ran navig**, not in the active space navig
  switches into (a robot landed in `~/.navig/spaces/company-space`).
- **Image Lab — clean errors, faces kept in frame.** A failed provider call in `remove`,
  a prompted `bg-swap` background or a first `character` attempt is a one-line error, not a
  traceback. `remove` refuses a mask with no white area before paying for an edit;
  `character` refuses an empty scene. `sizes` keeps every detected face inside the crop when
  they fit, else the largest — the mean of two faces at opposite edges cropped both off.
- **Image Lab — WebP and TIFF stamps verify.** Neither format has a comment exiftool can
  write: the write exited 0, the provenance line read back empty, and every WebP `stamp` was
  reported failed. The line is now also written to XMP (`XMP-exif:UserComment`) and checked
  from there. A failed Recraft cut-out in `product-set` is a one-line error, not a traceback.
- **Image Lab — odd inputs.** `sizes` on a tall, narrow strip (3×900) asked numpy for 96 GiB:
  the salience map now bounds the long side and smooths with a summed-area table. `bg-swap`
  refuses when the cut-out separates no subject, before a background is generated — it wrote
  the new background alone, ingested it and exited 0. `restore` says an image under 8 px a
  side is too small instead of blaming a missing model. `look-check` on a folder skips its own
  earlier `.look` copies — a second `--apply` run scored them and wrote copies of copies.
- **Image Lab — `stamp` on a file exiftool refuses.** A read-only, empty, non-image or
  mis-named file reported three tag names plus "Description not stored as given" and left a
  stray `.alt.txt` beside it. It now reports exiftool's own reason and writes no sidecar.

## 0.5.0 — 2026-12-13
### Added
- **`navig generate animate` — animated character GIFs.** One character, several poses, one
  timed loop (GIF or animated WebP). Each pose is a Gemini edit of the *same* reference (no
  drift), painted on flat green, keyed with a soft edge and the green spill pulled out of the
  rim, then aligned to the base frame by mask cross-correlation (no jitter) and cropped to the
  union of the frames. Presets: talk, idle, nod, laugh, wave, surprised, panic, reporter;
  `--pose name='…'` adds or replaces drawings, `--timeline name:ms,…` plays them, `--bg`
  composites onto a colour or image. A description instead of `--ref` generates the character
  first. The raw paints and the timeline are kept in `<name>.frames/`, so `--frames` re-times,
  re-colours or re-sizes a loop at no cost; `--dry-run` shows the billed edit count, and a 402
  says the account is out of credit instead of failing silently.
- **`--provider kontext` — FLUX Kontext on Replicate, now `animate`'s default.** A new image
  provider for `edit` (an instruction edit that keeps the subject) and `generate` (text-to-image,
  one `--ref` allowed). Measured on a photoreal anchor: same face, outfit, desk and framing, ~8 s
  and ~$0.04 a pose. Model swappable with `generate.kontext_model` / `KONTEXT_MODEL`
  (`black-forest-labs/flux-kontext-max` for the stronger one). Gemini stays `--provider gemini_pro`.
- **`animate` repaints a pose that put the key green on the character** (a red mask came back
  green): the share of the outline that keys out is measured, a paint over 1.5% is painted again
  (twice at most, billed and noted) and the cleanest is kept.
- **`animate` works for any character, not only the ones it was tuned on.** Each character gets
  the screen colour it does not wear: green by default, blue (#0000FF) when the character is
  green, teal or cyan (a teal robot on green came out blue-tinted with holes). The choice is made
  from the reference's hues, noted in the run and saved in `animation.json`; the key adapts to
  the shade the model actually paints (Kontext's "blue" is a lighter 32,117,207). A new character
  from a description is drawn on neutral grey first, so no screen colour tints its design, and a
  character that carries its screen colour anyway is not repainted for nothing.
- **`navig generate character` defaults to Kontext with one `--ref`** (Gemini, which blends
  several references, stays the default for two or more).
### Changed
- **`animate`'s frame prompt asks for an edit, not a redraw.** "Redraw … as one frame of an
  animation" made an edit model restyle a photoreal character as a flat cartoon; the prompt now
  keeps the rendering style and the desk/chair the character sits at.
- A failed `animate` reads as one line (one reason when every pose failed the same way, without
  httpx's docs link) and no longer leaves an empty `.frames` folder behind.
### Fixed
- **Requires `navig-media-core>=0.2.1`.** The refs-library re-find (`find_variant`) is not in
  0.2.0, so a fresh install beside 0.2.0 failed at runtime. `__version__` now matches the
  package version (it still said 0.4.1).
- **`animate --pose … --timeline …` no longer bills poses the loop never plays.** The default
  `talk` preset's four drawings were painted (and paid for) under any custom timeline; only the
  poses a timeline names are painted now.
- **Image Lab — review fixes before release.** `remove`'s unchanged-area proof paired 4 colour
  bytes against 1 mask byte and only read a quarter of the image (an object near the top read
  as "changed"); every proof (`remove`, `bg-swap`, `product-set`) now re-reads the saved file.
  Providers received the EXIF-rotated original while masks were built on the upright picture
  (phone photos put the mask on the wrong pixels) — they now get the upright copy. `sizes`
  crops were shifted down-right by the smoothing radius. Palette/greyscale images (8-bit PNG,
  GIF) crashed `fix-text`; transparency is kept by `look-check --apply`. `cover` generated
  without `--allow-cloud` and never sent its derived palette. `character --count` was ignored.
  `stamp --describe` wrote the first file's alt text into every file. A bad hex colour or a
  non-image file is a clean error, not a traceback; `remove`/`bg-swap` exit 1 when their own
  proof fails; generated files record the provider that actually made them.
- **Image Lab — edges and text.** `bg-swap` and `product-set` no longer leave a fringe of the old
  backdrop around the subject: the soft rim is un-mixed from the local background colour
  (measured on a green-screen subject moved onto blue: green fringe 83/93 → 0 beyond the
  subject's own colour), and the kept core stays byte-identical. `stamp` writes non-Latin
  `--note`/`--alt` text and non-ASCII paths exactly on Windows (it used to store `Café Жар` as
  `Cafe ???`) by handing exiftool a UTF-8 argfile. `cover` reads flat key names (`Db`, `B♭`)
  instead of colouring them as C.
- **Image Lab — any script, any edge, any alpha.** `fix-text` judged every non-Latin fix
  unreadable (its comparison kept only `a-z0-9`, so `ОТКРЫТО` became an empty string) and drew
  with Pillow's Latin-only face; it now compares in any script, picks an installed face that
  covers the text, takes the text colour from the box itself (a sign at the top edge used to
  sample one corner pixel) and says when text had to be cut. `sizes --pad` scales a small
  image up to the frame instead of leaving a 1 % stamp in the middle, keeps transparency as
  clear bars, and every size notes when it enlarges the source more than 2×. `remove` and
  `restore` keep a cut-out's transparency (the proof now covers the alpha channel too).
  `character` keeps an already-paid attempt when a later re-roll fails instead of losing it to
  a traceback. `look-check --apply` reports the corrected file's own ΔE.
- **`restore` checks the picture before the model.** A missing file or an image over the size
  limit is refused before the upscale model is downloaded and hash-checked.
- **Image Lab — cut-outs and fallbacks told straight.** `look-check` measures and moves a
  transparent image by its visible pixels only (a cut-out was judged by the black under its
  clear field), and refuses a fully transparent one; `bg-swap` says why Recraft was not used
  when it falls back to the local plain-background cutter.
- **Image Lab — paid work is never lost, verdicts agree.** `product-set` keeps and reports the
  shots it already made when a later backdrop fails at the provider (it used to lose them to an
  error), and its table view now exits 1 like `--json` when a product proof fails. `cover`
  checks consent and the provider name before analysing the track, and keeps the good images
  when one of `-n` cannot be read. `bg-swap` refuses `--bg` together with `--bg-prompt` (the
  prompt was silently ignored). `stamp --describe` sends the vision model an upright copy
  capped at 1568 px as JPEG/PNG (a 20 MB photo or a TIFF was sent raw; a rotated phone photo was
  described sideways). `sizes` prints a table with what each crop centred on.
### Added
- **The Image Lab — ten `navig generate …` commands.** `restore` (local Real-ESRGAN with a
  hash-pinned model and an invented-detail map), `look-check` (palette ΔE, `--apply` transfer),
  `sizes` (platform crops around salience/faces + contact sheet), `fix-text` (OCR → rebuild →
  OCR proof), `stamp` (IPTC DigitalSourceType + description, verified on read-back), `remove`
  (masked edit, everything outside the mask restored and hash-proven), `bg-swap`, `product-set`
  (product pixels re-pasted and verified per shot), `character` (Gemini reference images +
  open_clip similarity with optional re-rolls) and `cover` (the brief is derived from the
  track's key, tempo and spectrum). Plus `ImageGenerator.generate(reference_images=…)` for the
  gemini providers.
- **`navig generate wallpaper …`** — the display half of generation: `generate` (art →
  compose → apply), `set`, `make`, `screens`, `style`, `restore`, `list`, `status`.
  Composes to a monitor's exact pixel geometry (DPI-aware display enumeration, so a 4K
  panel at 150% reports 3840x2160, not 2560x1440) with `cover|blur|contain|stretch`,
  sharpen-on-upscale, grain, vignette, an optional sky falloff and an optional corner mark.
  Applies with `SystemParametersInfoW(SPI_SETDESKWALLPAPER)` — the registry write alone
  does not repaint a live session — pins the fit style, and clears `BackgroundType` so a
  Spotlight/Photos slideshow cannot override the image. Files + active/previous index live
  in `<data dir>/wallpapers/`. Windows-only to *apply*; `make` composes anywhere.
  New extra: `pip install "navig-generate[wallpaper]"` (Pillow + numpy).
  Deliberately a group under `generate`, not a separate plugin: it drives the same
  generation service and differs only in destination (a monitor, not the refs library).
  New capability skill: `skills/wallpaper/` so "change my wallpaper" routes here.
- **A wallpaper that rotates itself** — `navig generate wallpaper schedule --prompt … --every day|week --at HH:MM`
  stores the prompt and cadence in the global config (`generate.wallpaper.*`) and
  registers one navig cron job (`wallpaper-rotate`) that runs the fixed verb
  `navig generate wallpaper tick`, so changing the prompt never re-registers the job.
  `--every off` removes it; `tick` rotates once by hand. The job registers in cron's
  `NAVIG_EXEC:` runnable form when `navig` is not on PATH for the daemon, instead of
  failing silently at fire time. New deck routes for the OS settings card:
  `GET/PUT /api/deck/generate/wallpaper` and `POST …/run`. 13 tests.

### Fixed
- **Text variants carry their output.** Media rows for a text variant now include `text`
  (the generated Markdown, capped at 32 KB), so Studio previews the result instead of
  echoing the enriched prompt.

## 0.4.1 — 2026-10-17
### Security (0.4.0)
- **Deck media routes refuse paths that are not plain local paths.** `ingest`, `palette` and
  an edit's `mask_path` took any path from the request; a UNC path (`\\host\share`) makes
  Windows send the user's NTLM credentials to that host, and the mask is uploaded to the image
  provider. Network paths, URLs and missing paths are now a 400, and a mask must be an
  existing local image file. Drives the user mapped themselves still work.

### Fixed (0.4.0)
- **The deck media routes no longer block the gateway's event loop.** keep, reject, process,
  license, ingest, contact sheet, palette, history, context, the file lookup and reference
  uploads ran SQLite, Pillow and disk work on the loop thread; they now run in a worker thread
  (the store keeps one connection per thread).

### Changed (0.4.0)
- ElevenLabs generation also accepts `XI_API_KEY` (the name navig-audio's TTS reads).
- **The generation service is now this package's own** —
  `navig_generate.media.generation_service`, beside the provider clients it drives
  (ADR-0002). The old paths (`navig_media_core.media.generation_service`,
  `navig.media.generation_service`) are identity aliases. Requires navig-media-core 0.2.0.

### Added
- **`AudioGenerator.delete_voice`** — remove a one-off voice clone from the account (used by
  `navig audio fix-word`).
- **`AudioGenerator.dub_start` / `dub_status` / `dub_download`** — the ElevenLabs Dubbing API
  (same voices, translated, timing kept), used by `navig audio dub`.
- **`/api/deck/media/generate` accepts `preset_ids`, `preset_values`, `preset_overrides`.** A
  bad preset id or setting is a 400 up front, not a failed background job. `kind` is no longer
  forced to `music` when omitted, so a text or audio preset can supply it.
- **`navig generate statement` — the channel's statement overlay, ported**: Druk
  carries the line, Fira Mono the readout, corner brackets frame it. Spec JSON in,
  1080x1920 RGBA PNG out; `*red word*` segments alternate the two word colours;
  `--workspace` resolves the mark (`<ws>/mark.png`), `--mark` overrides it.
  **Byte-parity with the channel's original renderer** — 6 specs (HUD, full
  statement, and the bisection cases) all SHA-256 identical, cross-checked with
  `navig video parity`. Media never enters the repo: fonts are the machine's,
  the mark stays in the workspace.
- **Statement font precheck**: `missing_fonts()` names any of the five faces that will
  not load. Everything but Inter-SemiBold falls back silently today — now the CLI warns
  (parity lost) and reports `"font_warnings"` in `--json`; Inter-SemiBold itself missing
  is fatal (it IS the fallback) and refuses with exit 1 instead of crashing mid-render.
- **ElevenLabs beyond audio generation — the rest of the subscription, wired:**
  - **`navig generate eleven …` command group**: `subscription` (plan/credits/cloning),
    `history` + `fetch` (the generation library, free reads), `voices` (public voice-library
    search, `--mine` for your own), and the audio tools `isolate` (voice isolator),
    `change-voice` (speech-to-speech), `stems` (2- or 6-stem zip) and `transcribe`
    (Scribe, word timings via `--json`). Every command offers `--json` where output is
    machine-readable.
  - **ElevenLabs Flows video provider** (`--provider elevenlabs`): Veo 3.1 / ByteDance
    Seedance via submit → poll → signed URL, seed image inlined (a caller-supplied URL
    seed is fetched through the SDK's SSRF guard). Plan-gated: a creator-tier key gets
    the API's `402 paid_plan_required` message verbatim, never a bare status code.
  - **ElevenLabs Flows image provider** (`--provider elevenlabs`): gpt-image / Gemini /
    Seedream models; `ImageSize` → `aspect_ratio` + `resolution` mapped on the LONG edge
    so a requested size is never silently answered smaller.
  - New `tools/media_library.py`: read-only history / voice-library / asset browsing
    (`MediaLibrary`) — no credits consumed by reading.
- `core` mounts `generate_app`'s **sub-groups** too (`registered_groups`), so
  `navig generate eleven …` appears under navig exactly as `navig-generate eleven …`
  does standalone.
- **Deck routes for the ElevenLabs audio tools**: `POST /api/deck/media/{id}/isolate`
  (voice isolator → a NEW audio variant in the same group) and
  `POST /api/deck/media/{id}/transcribe` (Scribe text out, no variant) — both gated
  on the `generate` module, driven from the OS Generate app's audio cards.

### Fixed
- **`navig generate statement` draws Cyrillic.** Druk Medium has no Cyrillic glyphs, so a Russian
  headline rendered *blank* (measured: `268` = 466k px of ink, `ГОРОДОВ` = 0) while digits and
  punctuation survived. The face is now chosen by **glyph coverage** — Druk, then Bebas Neue Bold
  (the channel's own kinetic face for exactly this), then Inter — and the sub-line / tag fall back to
  Inter the same way. Latin and French still render through Druk, **byte-identical**: six specs
  (HUD, French accents, digits, punctuation, the original bisection cases) SHA-256 match the
  channel's original renderer before and after.
- **`eleven history`'s closing hint named a flag that does not exist** — it advised
  `eleven fetch <id> --json`; the ids come from `eleven history --json`.
- **`eleven voices --mine` ignored `--search` / `--language` / `--limit`** — the
  account's own voices now get the same filters as the shared-library search.
- **`eleven isolate` / `change-voice` / `stems` could write a 0-byte "success"** —
  all three now go through the same empty-output refusal as `eleven fetch`.
- **Flows image batches shared one poll deadline and one seed** — a late batch
  member could time out and discard already-charged images, and `seed=42 n=3`
  billed one deterministic image three times; the deadline is per job and the seed
  offsets per iteration.
- The image driver's docstring named a checker (`_check`) this module does not
  have (`_image_check`).

### Changed
- **The shared half of the media engine moved to the new `navig-media-core` package**: the
  media types + generator registry, the generation service, the refs library, the context
  builder, the `generated_media` store, the provider catalog (`tools/media_providers`) and
  the ffmpeg primitives (audio edit, video edit, frames, fx). This package keeps the
  image/video/audio generator clients, beats, tonality, the pixel pipeline, the deck routes
  and the CLI, and now depends on `navig-media-core`. navig's public paths
  (`navig.media.*`, `navig.store.generated_media`, `navig.tools.media_providers`) are
  unchanged — the same modules, re-homed.

## 0.2.1 — 2026-09-29

### Fixed
- **On its own, variants landed under your home folder.** Looking for the project you stand
  in, `navig-generate` stopped at `~/.navig` — navig's global settings, not a project — so
  anywhere under home counted as one "home" space. It now skips the global layer exactly as
  navig does, and a folder with no project `.navig/` above it is its own space.

## 0.2.0 — 2026-09-29

### Added
- **Runs on its own.** `pip install navig-generate` gives a `navig-generate` command with no
  navig installed: `gen`, `list`, `ingest`, `keep`, `reject`, `edit`, `rembg`, `redesign`,
  `process`, `palette`, `contact-sheet`, `license` — the same commands navig mounts on
  `navig generate`.
- **navig's media engine lives here now.** `video_edit`, `fx`, `audio_edit`, `beats`,
  `tonality`, `frames`, the generation service, the refs library, the pixel pipeline, the
  image/video/audio generators and the variant store moved out of core. navig's old module
  paths are identity aliases, and navig depends on this package.
- `gen` failing for a missing key names the environment variables each provider reads (or
  the provider whose key IS set).

### Fixed
- **The ids `list` and `gen` print did not work.** They show 8 characters and say
  "keep/reject <id>", but every command matched the full 32-character id only. Any unique
  prefix works now; an ambiguous one is refused rather than guessed, and `%`/`_` are literal.

## 0.1.2 — 2026-09-01

### Fixed
- **Declares `navig>=3.24.0`.** 0.1.1 declared no dependency on navig at all. Unlike its
  siblings this package imports core only lazily, so `import navig_generate` succeeded on a
  bare install — and then every deck route raised `ModuleNotFoundError` the moment it ran,
  which is the worse failure of the two: it surfaces as a broken endpoint, not a failed
  install. Only `pip install navig[generate]` ever worked.
- Ships the full Apache-2.0 licence text in the wheel.

This release also carries everything listed under *Unreleased* below.

## 0.1.0 — 2026-07-07

### Changed
- **Renamed from `navig-media` → `navig-generate`.** After the social publishing and
  download halves were extracted into `navig-social` + `navig-download`, the only surface
  left was AI media *generation*, so the overloaded "media" name is retired.
  - Package `navig_media` → `navig_generate`; module id `media` → `generate`.
  - The core `navig media` CLI is renamed `navig generate`; **`navig media` still works as
    a deprecated alias** (one-line notice, then forwards) — no command breaks.
  - Deck route prefix `/api/deck/media/*` is unchanged for now (renamed in Phase 3).

### Notes
- The generation engine remains in core (`navig.media.generation_service`); this plugin is
  only its deck front-end.

### Roadmap
- Phase 3 splits `navig-generate` into `navig-video` + `navig-audio`.

