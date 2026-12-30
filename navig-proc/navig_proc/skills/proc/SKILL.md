---
name: proc-ops
description: Inspect and explain the machine — processes, ports, startup/autoruns, snapshots and diffs, and live process/network/file/registry events. Use when the user asks what is running, why the PC is slow, what is listening on a port, what starts at boot, what changed since yesterday, or asks to watch file or registry activity.
activation_keywords: [process, processes, ports, listening, startup, autoruns, "what is running", "why is my pc slow", capture, procmon, sysmon]
metadata:
  version: 1.0.0
  toolsAllowed:
    - bash_exec
---

# Proc Operations

Provided by the **navig-proc** plugin — a clean-room operator's machine monitor
(no Sysinternals code or binaries; local-only).

- `navig proc top` — process table with CPU/RAM/threads/user; `--tree`, `--sort`, `--json`.
- `navig proc ports` — live TCP/UDP sockets with owning process; `--listen`, `--pid`.
- `navig proc startup` — Run/RunOnce keys, Startup folders, services, scheduled tasks;
  `--unsigned` to surface gaps.
- `navig proc explain <pid|name>` — path, command line, cwd, user, parent chain,
  Authenticode verdict, open connections.
- `navig proc snapshot` / `navig proc diff <a> <b>` — baseline, then "what changed".
- `navig proc audit` — unsigned processes, exes running from Temp/Downloads/Public,
  listening sockets, startup entries with missing/unsigned targets.
- `navig proc watch` — live process + connection events.
- `navig proc capture --path <dir> --registry` — **the Procmon replacement**: live
  process, network, file (ReadDirectoryChangesW) and Run-key events.

Rules of engagement:
- Read-only. Nothing here kills processes, disables startup entries or edits the registry.
- `audit` is a review list, not a verdict: unsigned ≠ malicious.
- `capture --path` reports real kernel file notifications; without `--path` it is
  process + network only. Kernel stack traces are out of scope (need ETW/driver).
- Some PIDs/owners are hidden unless navig runs elevated; `status` says whether it is.
- Always show the user the table before suggesting a destructive next step.
