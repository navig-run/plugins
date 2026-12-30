---
name: display
description: Control this computer's physical monitor brightness — dim, brighten, set a percentage, or restore. Use when the user says the screens are too bright or too dark, wants to dim the displays, or asks what the brightness is.
activation_keywords: [dim, dimmer, darker, brightness, brighten, brighter, backlight, screens, monitors, "dim the screens", "dim the displays", "too bright", "too dark", "screen brightness"]
# Trigger vocabulary, not copy: the operator may ask in French or Russian, and an
# English-only list would never load this skill for those messages.
activation_keywords_fr: [luminosite, ecran, ecrans, tamiser, baisser, "trop lumineux"]
activation_keywords_ru: [яркост, экран, затемн, потускн, "слишком ярк"]
metadata:
  version: 1.0.0
  toolsAllowed:
    - bash_exec
---

# Display brightness

This capability is provided by the **navig-display** plugin. It changes the monitor's
**physical backlight** over DDC/CI — so it persists across reboots, works on the lock
screen, and costs no GPU compositing (a software overlay cannot do any of that).

Run the CLI rather than inventing a command:

- `navig display` / `navig display list` — every monitor and its current level.
- `navig display dim` — 20 points darker; `navig display dim 15` — straight to 15 %.
- `navig display bright` — 20 points brighter; `navig display bright 70` — to 70 %.
- `navig display set 30` — exact level for all monitors.
- `navig display restore` — put back the level saved before the first change.

Every command takes `-m/--monitor <selector>` (repeatable) and `--json`:

- a position number (`1`), a display path (`display3`), a model/vendor word
  (`dell`, `benq`), a serial fragment, `left` / `right` / `top` / `bottom`, or
  `primary`. **No selector means all monitors.**
- `--json` returns `{action, headline, monitors:[{index,label,percent,error,…}]}`.

## Reading the result

Exit code 0 means the write was applied and read back. Non-zero prints why — a panel
that answers no DDC/CI, an unknown selector, or (on an unsupported OS) the platform
reason. A monitor through a KVM/dock sometimes drops DDC/CI: report the panel and let
the operator check its OSD, do not retry in a loop.

## In chat

On a NAVIG core that ships the `telegram:message` seam, the same phrases are handled
**without a model turn** and the reply carries preset buttons plus **Restore**. On an
older core the plugin registers no such hook — run the CLI above through `bash_exec`
and answer with what happened. Do not dim the screens for a group-chat member's
request; that surface is the operator's alone.

Restore only knows levels this plugin changed: if none were saved it says so instead of
guessing. Never set 0 % "to test" — that is a black screen on the operator's desk.
