---
name: generate-wallpaper
description: Put an image on the user's Windows desktop — generate one, compose it to the display's exact pixel size, and set it as the wallpaper. Use when the user wants a wallpaper, a desktop background, a new background image, or wants to change what is on their desktop.
activation_keywords: [wallpaper, "desktop background", "new background", "change my wallpaper", "set as wallpaper"]
# Trigger vocabulary, not copy: entries are word-start stems, matched after folding.
# A word that is ALSO English must be written as a phrase or it changes English routing.
activation_keywords_ru: [обои, "обои на рабочий стол", "фон рабочего стола", "смени обои", "поставь на рабочий стол"]
activation_keywords_fr: [fond ecran, "fond d'ecran", "papier peint", "change mon fond", "mettre en fond"]
metadata:
  version: 1.0.0
  toolsAllowed:
    - bash_exec
---

# Wallpapers — `navig generate wallpaper`

Generation produces variants into the refs library (`gen`, `keep`, `edit`). This group is
the **display** half: it takes an image and puts it on a monitor, at that monitor's exact
pixel size. Same engine, different destination.

- `navig generate wallpaper` — what is on the desktop, the displays, whether Pillow/numpy
  are installed. Start here when you do not know the display size.
- `navig generate wallpaper screens` — the exact pixel size of each display.
  **Compose for the display; never hand Windows a 3:2 render** — it crops blindly and
  usually cuts the subject.
- `navig generate wallpaper generate "<prompt>" --monitor primary --n 2 --pick 1` —
  generate → compose → apply, in one step.
- `navig generate wallpaper set <image>` — use art the user already has.
- `navig generate wallpaper make <image> -o out.png --width 3440 --height 1440` — compose
  only, so the result can be shown before it replaces anything.
- `navig generate wallpaper style fill|fit|span|center|stretch|tile` — change only the fit.
- `navig generate wallpaper restore` — put the previous wallpaper back (it toggles).

Standalone: `navig-generate wallpaper …`.

## Rules that keep this from going wrong

1. **Ask the tool for the size, do not assume it.** A 4K panel at 150% scaling reports
   2560x1440 to a non-DPI-aware program; this CLI is DPI-aware and reports the real
   panel (e.g. 3840x2160). Composing for the scaled size gives a soft wallpaper.
2. **`--mode cover` crops**; `blur` keeps the whole image over a blurred bed; `contain`
   letterboxes on the image's own edge colour. Character art whose subject fills the
   frame survives `blur`/`contain`, not `cover`.
3. **Never invent a brand mark.** `--mark` takes the path to the user's real asset; a
   redrawn logo is a brand violation. `--mark-height/--mark-corner/--mark-opacity/
   --mark-tint` place it; nothing is stamped unless asked.
4. **`--sky 0.42`** pulls a too-bright sky toward near-black navy — the usual fix when a
   generated night scene comes back looking like daylight.
5. Check the exit code: 2 = usage problem (unknown flag, missing file, not Windows),
   1 = the operation ran and failed. Never report success from stdout alone.
6. `--json` on any of these returns the composed path and the applied wallpaper as data.

## From a chat

`set`/`generate` change the desktop of the machine running navig. If the request came
from another device, run `make --json` and send the file — do not claim that machine's
desktop changed.
