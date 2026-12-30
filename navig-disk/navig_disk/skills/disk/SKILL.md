---
name: disk-ops
description: Read drive health in plain language — disks, volumes, free space, SMART temperature/wear/power-on hours and error counters, with a verdict. Use when the user asks if a drive is dying, why a disk is slow, how much space is left, or what the SMART status is.
activation_keywords: [disk, drive, smart, ssd, hdd, nvme, "disk health", "disk space", "drive failing", "free space"]
metadata:
  version: 1.0.0
  toolsAllowed:
    - bash_exec
---

# Disk Operations

Provided by the **navig-disk** plugin. Read-only: it never formats, partitions or
wipes anything.

- Overview: `navig disk` — disks (model, size, bus, health, temp, wear, verdict) + volumes.
- Disks only: `navig disk list`.
- Full SMART: `navig disk health [--disk N]` — temperature, wear, power-on hours,
  media errors, unsafe shutdowns, ATA reallocated/pending sectors, verdict reasons.
- Space: `navig disk volumes` — size, free, used % (busiest first).
- `--json` on every command for scripts/agents.

How to read the verdict:
- `healthy` — SMART passes and thresholds are fine.
- `watch` — no SMART data (SATA/USB drives need an elevated shell; NVMe reads work without).
- `warning` — high wear, high temperature, reallocated/CRC errors; back up and plan a replacement.
- `critical` — SMART failure, pending/uncorrectable sectors, NVMe critical warning or ≥90% wear.

Rules of engagement:
- Never promise recovery; triage and back up first.
- Say plainly that SMART is a leading indicator, not a guarantee.
- Do not wipe or format a drive unless the user explicitly confirms the exact device.

Files and folders (preview by default, add `--apply` only after the user agrees):
- `navig disk move <src> <dest>`, `navig disk trash <path>`, `navig disk restore [<id>]`.
- `navig disk tree <folder> --exact` - real size when the tree holds hard links.
