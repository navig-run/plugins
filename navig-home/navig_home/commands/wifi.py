"""`navig home wifi` — join the Livebox guest/IoT network, and run passive Wi-Fi surveys."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import typer
from navig_sdk import console as ch

from navig_home import speech, wifi, wifi_forensics, wifi_safety, wifi_survey
from navig_home.commands._common import esc, fail, json_out as _emit_json
from navig_home.errors import HomeError, NotConfigured, UsageError
from navig_home.providers.base import ProviderError


def _typed_path(given: str) -> Path:
    """A path the operator TYPED, anchored where they typed it (not the space cwd)."""
    try:
        from navig.platform.paths import resolve_user_path
    except ImportError:  # pragma: no cover - standalone without navig core
        path = Path(given).expanduser()
        return path if path.is_absolute() else Path.cwd() / path
    return resolve_user_path(given)

wifi_app = typer.Typer(
    name="wifi",
    help="Wi-Fi: see the Livebox networks, join the IoT SSID, and survey nearby APs "
         "and client devices with the Alfa (locally on Linux or inside the Kali VM).",
    no_args_is_help=True,
    add_completion=False,
)

vm_app = typer.Typer(
    name="vm",
    help="The Wi-Fi survey VM (Kali): configure, start, stop, inspect.",
    no_args_is_help=True,
    add_completion=False,
)
wifi_app.add_typer(vm_app, name="vm")


@wifi_app.command("status")
def status_cmd(json_out_flag: bool = typer.Option(False, "--json")) -> None:
    """Show the Livebox's SSIDs/subnets and the current Windows connection (no keys)."""
    try:
        payload = wifi.status()
    except HomeError as exc:
        fail(exc)
    if json_out_flag:
        _emit_json(payload)
        return
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Network", no_wrap=True)
    table.add_column("SSID", no_wrap=True)
    table.add_column("Bands", no_wrap=True)
    table.add_column("Security", no_wrap=True)
    table.add_column("State", no_wrap=True)
    table.add_column("Subnet", no_wrap=True)
    for network in payload["networks"]:
        table.add_row(
            "guest" if network["kind"] == "guest" else "private",
            esc(network["ssid"]),
            esc(", ".join(network["bands"])),
            esc(network["security"]),
            "[green]● up[/green]" if network["state"] == "up" else "[dim]○ down[/dim]",
            esc(network["subnet"]),
        )
    ch.console.print(table)
    current = payload.get("current") or {}
    if current.get("ssid"):
        ch.dim(f"connected to {current.get('ssid')} on {current.get('name', '?')}")
        if current.get("source") == "profiles":
            ch.dim("(Windows would not report the Wi-Fi interface without Location "
                   "permission or elevation; the current profile names this connection)")
    else:
        ch.dim("Windows is not connected to Wi-Fi (or netsh is unavailable)")
    guest = payload.get("guest_networks") or []
    for network in guest:
        ch.dim(f"the IoT devices live on the guest network {network['ssid']} "
               f"({network['subnet']}) — `navig home wifi join {network['ssid']}`")
    if not guest:
        ch.dim("next: navig home scan --all-subnets")


@wifi_app.command("join")
def join_cmd(
    ssid: str = typer.Argument(..., help="SSID from `navig home wifi status`."),
    metric: int = typer.Option(wifi.METRIC, "--metric",
                               help="Interface metric (higher = less preferred route)."),
    force: bool = typer.Option(False, "--force",
                               help="Join even if the network's LAN duplicates another "
                                    "active interface (dangerous)."),
    allow_no_internet: bool = typer.Option(
        False, "--allow-no-internet",
        help="Keep the join even if internet disappears (off by default)."),
    keep: bool = typer.Option(
        False, "--keep",
        help="Only stay joined when Ethernet keeps the default route and internet works."),
    json_out_flag: bool = typer.Option(False, "--json"),
) -> None:
    """Join a Livebox network, internet-safely (snapshot → guard → verify → rollback)."""
    try:
        payload = wifi.join(ssid, metric=metric, safety=wifi_safety.WifiSafety(),
                            force=force, allow_no_internet=allow_no_internet,
                            keep=keep)
    except HomeError as exc:
        fail(exc)
    if json_out_flag:
        _emit_json(payload)
        return
    ch.success(f"joined {payload['ssid']} ({payload['kind']} network, {payload['subnet']})")
    for warning in payload.get("warnings") or []:
        ch.warning(esc(warning))
    if payload.get("route_moved"):
        ch.warning("the default route is no longer on Ethernet — run "
                   "`navig home wifi leave` if this was not intended")
    if payload.get("internet") is False:
        ch.warning("internet is not reachable from the new network "
                   "(kept because --allow-no-internet was given)")
    elif payload.get("internet") is True:
        ch.dim("internet verified after joining")
    if payload.get("metric"):
        ch.dim(f"interface metric set to {payload['metric']} so {payload['ssid']} "
               "does not steal the default route")
    elif payload.get("note"):
        ch.warning(esc(payload["note"]))
    ch.dim("next: navig home scan --all-subnets  (the IoT devices now answer directly)")
    ch.dim(f"reversible: navig home wifi leave {payload['ssid']}")


@wifi_app.command("leave")
def leave_cmd(
    ssid: str = typer.Argument("", help="SSID to leave (default: the last joined one)."),
    force: bool = typer.Option(False, "--force",
                               help="Also delete a non-NAVIG profile with this exact name."),
    json_out_flag: bool = typer.Option(False, "--json"),
) -> None:
    """Disconnect, delete NAVIG profiles, restore the metric, verify internet."""
    _leave_action(ssid, force, json_out_flag)


@wifi_app.command("restore")
def restore_cmd(
    ssid: str = typer.Argument("", help="SSID to leave (alias of `wifi leave`)."),
    force: bool = typer.Option(False, "--force"),
    json_out_flag: bool = typer.Option(False, "--json"),
) -> None:
    """Alias of `wifi leave`: put the host's routing back the way it was."""
    _leave_action(ssid, force, json_out_flag)


def _leave_action(ssid: str, force: bool, json_out_flag: bool) -> None:
    try:
        payload = wifi.leave(ssid=ssid, safety=wifi_safety.WifiSafety(), force=force)
    except HomeError as exc:
        fail(exc)
    if json_out_flag:
        _emit_json(payload)
        return
    deleted = payload.get("profiles_deleted") or []
    if deleted:
        ch.success(f"left {payload.get('ssid') or 'the NAVIG network'} — "
                   f"removed {', '.join(deleted)}")
    else:
        ch.info("nothing to disconnect")
    if payload.get("restored_metric") is not None:
        value = payload["restored_metric"]
        ch.dim(f"Wi-Fi metric restored to {value}")
    for warning in payload.get("warnings") or []:
        ch.warning(esc(warning))
    if payload.get("internet") is True:
        ch.dim("internet verified")
    elif payload.get("internet") is False:
        ch.warning("internet is still not reachable — run `navig home wifi doctor`")
    ch.dim("next: navig home wifi doctor")


# ── network doctor ──────────────────────────────────────────────────────


@wifi_app.command("doctor")
def doctor_cmd(
    fix: bool = typer.Option(False, "--fix",
                             help="Apply only reversible, NAVIG-scoped repairs."),
    json_out_flag: bool = typer.Option(False, "--json"),
) -> None:
    """Diagnose the host's routing/internet; --fix only touches NAVIG's own changes."""
    try:
        payload = wifi_safety.doctor(fix=fix)
    except HomeError as exc:
        fail(exc)
    if json_out_flag:
        _emit_json(payload)
        if not payload.get("healthy"):
            raise typer.Exit(1)
        return
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Check", no_wrap=True)
    table.add_column("Status", no_wrap=True)
    table.add_column("Detail")
    table.add_column("Next step", no_wrap=True)
    styles = {"ok": "[green]● ok[/green]", "info": "[dim]○ info[/dim]",
              "warn": "[yellow]▲ warn[/yellow]", "risk": "[red]✗ risk[/red]"}
    for finding in payload["findings"]:
        table.add_row(esc(finding["id"]), styles.get(finding["severity"], ""),
                      esc(finding["detail"]), esc(finding.get("next") or "—"))
    ch.console.print(table)
    route = payload.get("default_route") or {}
    ch.dim(f"internet {'reachable' if payload.get('internet') else 'NOT reachable'} · "
           f"default route {route.get('interface') or '—'} "
           f"(metric {route.get('metric', '—')}) · "
           f"{payload.get('adapter_count', 0)} adapter(s)")
    for applied in payload.get("fixes_applied") or []:
        ch.dim(f"fixed: {esc(applied.get('action'))}")
    if payload.get("healthy"):
        ch.success("network looks healthy")
        ch.dim("next: navig home wifi status")
    else:
        ch.warning("real network risk remains — see the rows marked risk")
        ch.dim("never disable adapters or remove the default route; fix the Ethernet "
               "link first, then `navig home wifi doctor`")
        raise typer.Exit(1)


# ── passive survey: adapters / survey / monitor ─────────────────────────


@wifi_app.command("adapters")
def adapters_cmd(json_out_flag: bool = typer.Option(False, "--json")) -> None:
    """List wireless interfaces and say honestly whether monitor mode is possible."""
    try:
        rows = wifi_survey.adapters()
    except HomeError as exc:
        fail(exc)
    if json_out_flag:
        _emit_json({"ok": True, "count": len(rows), "adapters": rows})
        return
    if not rows:
        ch.warning("no wireless interface was found")
        ch.dim("the Alfa (MediaTek MT7610U, 0e8d:7610) needs its driver on Windows; "
               "monitor mode only works inside the Kali VM")
        return
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Name", no_wrap=True)
    table.add_column("Description")
    table.add_column("Wireless", no_wrap=True)
    table.add_column("VID:PID", no_wrap=True)
    table.add_column("Driver", no_wrap=True)
    table.add_column("Monitor")
    for row in rows:
        table.add_row(
            esc(row.get("name", "")),
            esc(row.get("description", "")) or "[dim]—[/dim]",
            "[green]yes[/green]" if row.get("wireless") else "[dim]no[/dim]",
            esc(row.get("vid_pid", "")) or "[dim]—[/dim]",
            esc(row.get("driver", "")) or "[dim]—[/dim]",
            _monitor_cell(row),
        )
    ch.console.print(table)
    if any(row.get("alfa") for row in rows):
        ch.dim("Alfa AWUS036ACHM detected (MediaTek MT7610U) — Windows cannot enable "
               "monitor mode; pass it to the Kali VM and survey with `--backend vm`")
    ch.dim("next: navig home wifi survey --backend auto --seconds 30")


def _monitor_cell(row: dict[str, object]) -> str:
    value = str(row.get("monitor") or "")
    return f"[green]{esc(value)}[/green]" if value.startswith("supported") else esc(value)


@wifi_app.command("survey")
def survey_cmd(
    seconds: int = typer.Option(wifi_survey.DEFAULT_SECONDS, "--seconds",
                                help="Passive capture length (5–600 s)."),
    band: str = typer.Option(wifi_survey.DEFAULT_BAND, "--band",
                             help="airodump band letters: a=5 GHz, b/g=2.4 GHz."),
    backend: str = typer.Option("auto", "--backend",
                                help="auto|local|vm (local Linux, or the Kali VM)."),
    identifiers: bool = typer.Option(
        False, "--identifiers/--no-identifiers",
        help="Show full station MACs (default: per-run redacted tokens)."),
    probes: bool = typer.Option(
        False, "--probes/--no-probes",
        help="Show probed SSIDs (default: hidden, count only)."),
    json_out_flag: bool = typer.Option(False, "--json"),
) -> None:
    """Passively survey nearby APs (receive-only; no deauth, injection or handshake)."""
    if str(band).strip().lower() == "6":
        fail(NotConfigured("6 GHz cannot be captured on this adapter",
                           wifi_forensics.BAND6_UNSUPPORTED))
    try:
        payload = wifi_survey.survey(seconds=seconds, band=band, backend=backend,
                                     identifiers=identifiers, probes=probes)
        wifi_forensics.record_survey(payload)
    except HomeError as exc:
        fail(exc)
    if json_out_flag:
        _emit_json(payload)
        return
    ch.dim(wifi_survey.privacy_notice(identifiers=identifiers, probes=probes))
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("SSID", no_wrap=True)
    table.add_column("BSSID", no_wrap=True)
    table.add_column("Ch", no_wrap=True)
    table.add_column("Band", no_wrap=True)
    table.add_column("RSSI", no_wrap=True)
    table.add_column("Security", no_wrap=True)
    table.add_column("Beacons", no_wrap=True)
    table.add_column("Vendor")
    for ap in payload["aps"]:
        table.add_row(
            esc(ap["ssid"]),
            esc(ap["bssid"]),
            esc(ap["channel"]),
            esc(ap["band"]),
            f"{int(ap['rssi'])} dBm",
            esc(ap["security"]),
            esc(ap["beacons"]),
            esc(ap["vendor"]) or "[dim]—[/dim]",
        )
    ch.console.print(table)
    _survey_summary(payload)
    if not payload["aps"]:
        ch.warning("no access point was captured in that window")
        ch.dim("check that the interface is in monitor mode and the band includes the "
               "channels in use: navig home wifi adapters")


@wifi_app.command("monitor")
def monitor_cmd(
    seconds: int = typer.Option(wifi_survey.DEFAULT_SECONDS, "--seconds",
                                help="Passive capture length (5–600 s)."),
    band: str = typer.Option(wifi_survey.DEFAULT_BAND, "--band",
                             help="airodump band letters: a=5 GHz, b/g=2.4 GHz."),
    backend: str = typer.Option("auto", "--backend",
                                help="auto|local|vm (local Linux, or the Kali VM)."),
    announce: bool = typer.Option(False, "--announce/--no-announce",
                                  help="Speak how many client devices were seen."),
    identifiers: bool = typer.Option(
        False, "--identifiers/--no-identifiers",
        help="Show full station MACs (default: per-run redacted tokens)."),
    probes: bool = typer.Option(
        False, "--probes/--no-probes",
        help="Show probed SSIDs (default: hidden, count only)."),
    json_out_flag: bool = typer.Option(False, "--json"),
) -> None:
    """List client devices heard in probe requests (visibility, not association)."""
    if str(band).strip().lower() == "6":
        fail(NotConfigured("6 GHz cannot be captured on this adapter",
                           wifi_forensics.BAND6_UNSUPPORTED))
    try:
        payload = wifi_survey.monitor(seconds=seconds, band=band, backend=backend,
                                      identifiers=identifiers, probes=probes)
    except HomeError as exc:
        fail(exc)
    if json_out_flag:
        _emit_json(payload)
        return
    ch.dim(wifi_survey.privacy_notice(identifiers=identifiers, probes=probes))
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Station", no_wrap=True)
    table.add_column("Vendor", no_wrap=True)
    table.add_column("RSSI", no_wrap=True)
    table.add_column("Associated BSSID", no_wrap=True)
    table.add_column("Probed SSIDs")
    for station in payload["stations"]:
        if station.get("probes_visible"):
            probes_cell = esc(", ".join(station["probed_ssids"])) or "[dim]—[/dim]"
        elif station.get("probed_count"):
            probes_cell = f"[dim]{station['probed_count']} probed (hidden)[/dim]"
        else:
            probes_cell = "[dim]—[/dim]"
        table.add_row(
            esc(station["mac"]),
            esc(station["vendor"]) or "[dim]—[/dim]",
            f"{int(station['rssi'])} dBm",
            esc(station["associated_bssid"]) or "[dim](not associated)[/dim]",
            probes_cell,
        )
    ch.console.print(table)
    summary = payload["summary"]
    ch.dim(f"{summary['stations']} client(s) heard · "
           f"{summary['associated_stations']} with an associated BSSID · "
           f"{summary['access_points']} AP(s) in range · backend {payload['backend']}")
    ch.dim("a client in a probe request is visible, not associated and not controllable")
    if announce:
        line = (f"Wi-Fi monitor: {summary['stations']} client device(s) heard, "
                f"{summary['associated_stations']} associated.")
        try:
            # No inventory device is required: speech falls back to HA TTS/Telegram.
            speech.speak(line, devices=[])
            ch.dim("announced")
        except HomeError as exc:
            ch.dim(f"could not announce: {esc(exc)}")


def _survey_summary(payload: dict) -> None:
    summary = payload["summary"]
    bands = " · ".join(f"{band} {count}" for band, count in summary["by_band"].items())
    ch.dim(f"{summary['access_points']} AP(s) · {summary['stations']} client(s) · "
           f"{summary['open']} open · {summary['hidden']} hidden"
           + (f" · {bands}" if bands else "")
           + f" · backend {payload['backend']}")
    ch.dim("station identifiers are redacted in JSON too: --identifiers to show; "
           "AP SSIDs/BSSIDs are beacons and stay visible")
    if summary["stations"]:
        ch.dim("next: navig home wifi monitor  (client devices, not just APs)")


# ── the survey VM ────────────────────────────────────────────────────────


@vm_app.command("config")
def vm_config_cmd(
    vmx: str = typer.Option("", "--vmx", help="Path to the Kali .vmx file."),
    user: str = typer.Option("", "--user", help="Guest username (default kali)."),
    iface: str = typer.Option("", "--iface", help="Guest wireless interface (default wlan0)."),
    json_out_flag: bool = typer.Option(False, "--json"),
) -> None:
    """Store the Wi-Fi survey VM path/user (the password stays in NAVIG_VM_PASSWORD)."""
    current = wifi_survey.read_vm_config()
    chosen_vmx = vmx.strip() or (current.vmx if current else "")
    if not chosen_vmx:
        fail(UsageError(
            "the Wi-Fi VM needs its .vmx path",
            "navig home wifi vm config --vmx C:\\VMs\\kali\\kali.vmx --user kali"))
    config = wifi_survey.VmConfig(
        vmx=chosen_vmx,
        user=user.strip() or (current.user if current else "kali"),
        iface=iface.strip() or (current.iface if current else "wlan0"),
    )
    try:
        target = wifi_survey.write_vm_config(config)
    except HomeError as exc:
        fail(exc)
    payload = {"ok": True, "config": config.as_dict(), "path": str(target),
               "password_env": wifi_survey.VM_PASSWORD_ENV}
    if json_out_flag:
        _emit_json(payload)
        return
    ch.success(f"Wi-Fi VM configured: {esc(config.vmx)}")
    ch.dim(f"  guest {esc(config.user)} · interface {esc(config.iface)} · "
           f"saved at {esc(target)}")
    ch.dim(f"set {wifi_survey.VM_PASSWORD_ENV} in the environment for guest operations "
           "(never stored in this file)")
    ch.dim("next: navig home wifi vm status")


@vm_app.command("status")
def vm_status_cmd(json_out_flag: bool = typer.Option(False, "--json")) -> None:
    """Show whether the survey VM is configured and running."""
    try:
        payload = wifi_survey.vm_status()
    except HomeError as exc:
        fail(exc)
    if json_out_flag:
        _emit_json(payload)
        return
    from rich.table import Table

    table = Table(box=None, show_header=False, padding=(0, 2))
    table.add_column("Field", style="dim", no_wrap=True)
    table.add_column("Value")
    table.add_row("VM", esc(payload["vmx"]))
    table.add_row("exists", "yes" if payload["vmx_exists"] else "[red]no[/red]")
    table.add_row("running", "[green]● yes[/green]" if payload["running"]
                  else "[dim]○ no[/dim]")
    table.add_row("guest", esc(payload["user"]))
    table.add_row("interface", esc(payload["iface"]))
    table.add_row("password", "[green]set[/green]" if payload["password_set"]
                  else "[yellow]not set[/yellow]")
    ch.console.print(table)
    if not payload["running"]:
        ch.dim("next: navig home wifi vm start")
    elif not payload["password_set"]:
        ch.dim(f"next: set {wifi_survey.VM_PASSWORD_ENV} to run a survey")
    else:
        ch.dim("next: navig home wifi survey --backend vm --seconds 30")


@vm_app.command("start")
def vm_start_cmd(json_out_flag: bool = typer.Option(False, "--json")) -> None:
    """Start the configured survey VM (headless)."""
    try:
        payload = wifi_survey.vm_start()
    except HomeError as exc:
        fail(exc)
    if json_out_flag:
        _emit_json(payload)
        return
    ch.success("Wi-Fi VM started" if payload["started"] else "Wi-Fi VM is already running")
    ch.dim("next: navig home wifi survey --backend vm --seconds 30")


@vm_app.command("stop")
def vm_stop_cmd(json_out_flag: bool = typer.Option(False, "--json")) -> None:
    """Stop the configured survey VM (soft shutdown)."""
    try:
        payload = wifi_survey.vm_stop()
    except HomeError as exc:
        fail(exc)
    if json_out_flag:
        _emit_json(payload)
        return
    if payload["stopped"]:
        ch.success("Wi-Fi VM stopped")
    else:
        ch.info("the Wi-Fi VM was not running")


# ── passive forensic layer ──────────────────────────────────────────────

known_app = typer.Typer(name="known", help="Known devices (salted hashes only).",
                        no_args_is_help=True, add_completion=False)
wifi_app.add_typer(known_app, name="known")
heatmap_app = typer.Typer(name="heatmap", help="Labeled RSSI heatmap samples.",
                          no_args_is_help=False, add_completion=False)
wifi_app.add_typer(heatmap_app, name="heatmap")


def _capture_or_survey(seconds: int, band: str, backend: str) -> tuple[dict, list]:
    payload = wifi_survey.survey(seconds=seconds, band=band, backend=backend)
    return payload, list(payload.get("aps") or [])


@wifi_app.command("capture")
def capture_cmd(
    seconds: int = typer.Option(30, "--seconds", help="Capture length (5–600 s)."),
    band: str = typer.Option("abg", "--band", help="a=5 GHz, b/g=2.4 GHz."),
    backend: str = typer.Option("auto", "--backend", help="auto|local|vm."),
    out: str = typer.Option("", "--out", help="Directory (default: ~/.navig/home/captures/<ts>)."),
    json_out_flag: bool = typer.Option(False, "--json"),
) -> None:
    """Capture pcap + csv + netxml in one passive run (receive-only)."""
    try:
        result = wifi_forensics.capture_bundle(seconds=seconds, band=band,
                                               backend=backend, out_dir=out or None)
    except HomeError as exc:
        fail(exc)
    try:
        csv_text = wifi_forensics.read_capture_csv(result)
        aps = wifi_survey.parse_access_points(csv_text, band=band)
        wifi_forensics.record_survey({
            "captured_at": result["captured_at"], "backend": result["backend"],
            "band": band, "seconds": seconds, "aps": aps,
            "summary": wifi_survey.summarize(aps, []),
        })
    except HomeError:
        pass
    if json_out_flag:
        _emit_json(result)
        return
    ch.success(f"captured {seconds}s on {result['backend']} → {result['dir']}")
    for extension, path in (result.get("files") or {}).items():
        ch.dim(f"  {extension}: {path}")
    ch.dim(wifi_forensics.PASSIVE_NOTE)


@wifi_app.command("fingerprint")
def fingerprint_cmd(
    pcap: str = typer.Option("", "--pcap", help="Existing pcap (default: capture now)."),
    seconds: int = typer.Option(30, "--seconds", help="Capture length if no --pcap."),
    backend: str = typer.Option("auto", "--backend", help="auto|local|vm."),
    identifiers: bool = typer.Option(False, "--identifiers/--no-identifiers",
                                     help="Show raw device MACs."),
    json_out_flag: bool = typer.Option(False, "--json"),
) -> None:
    """Classify nearby devices from probe/beacon IEs with tshark (evidence + confidence)."""
    try:
        if pcap:
            source = pcap
        else:
            capture = wifi_forensics.capture_bundle(seconds=seconds, backend=backend)
            source = str(wifi_forensics.read_capture_pcap(capture))
        frames = wifi_forensics.parse_tshark_json(
            wifi_forensics.run_tshark_json(source, backend=backend))
        devices = wifi_forensics.fingerprint_frames(frames, identifiers=identifiers)
    except HomeError as exc:
        fail(exc)
    payload = {"ok": True, "devices": devices, "count": len(devices),
               "identifiers": "full" if identifiers else "hashed",
               "passive": True, "note": wifi_forensics.PASSIVE_NOTE}
    if json_out_flag:
        _emit_json(payload)
        return
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Identifier", no_wrap=True)
    table.add_column("Kind", no_wrap=True)
    table.add_column("Confidence", no_wrap=True)
    table.add_column("Vendor")
    table.add_column("Evidence")
    for row in devices:
        table.add_row(esc(row["identifier"]), esc(row["kind"]),
                      f"{row['confidence']:.2f}", esc(row["vendor"]) or "[dim]—[/dim]",
                      esc("; ".join(row["evidence"]))[:70])
    ch.console.print(table)
    ch.dim(f"{len(devices)} device(s) — {wifi_forensics.PASSIVE_NOTE}")
    ch.dim("classifications are evidence-based guesses; use --identifiers to show raw MACs")


@known_app.command("add")
def known_add_cmd(
    mac: str = typer.Argument(..., help="Device MAC (stored only as a salted hash)."),
    label: str = typer.Option("", "--label", "-l"),
    json_out_flag: bool = typer.Option(False, "--json"),
) -> None:
    """Add a device by MAC; the file stores only its salted hash."""
    try:
        result = wifi_forensics.add_known(mac, label)
    except HomeError as exc:
        fail(exc)
    if json_out_flag:
        _emit_json({"ok": True, **result})
        return
    ch.success(f"known device {wifi_forensics.hash_prefix(result['hash'])}"
               + (f" ({result['label']})" if result["label"] else ""))
    ch.dim("stored only as a salted hash in ~/.navig/home/wifi-known.yaml")


@known_app.command("list")
def known_list_cmd(json_out_flag: bool = typer.Option(False, "--json")) -> None:
    """List known devices (hashes and labels only)."""
    try:
        devices = wifi_forensics.list_known()
    except HomeError as exc:
        fail(exc)
    if json_out_flag:
        _emit_json({"ok": True, "devices": devices, "count": len(devices)})
        return
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Hash", no_wrap=True)
    table.add_column("Label")
    table.add_column("Added")
    for device in devices:
        table.add_row(esc(wifi_forensics.hash_prefix(device["hash"])),
                      esc(device["label"]) or "[dim]—[/dim]", esc(device["added_at"]))
    ch.console.print(table)
    ch.dim(f"{len(devices)} known device(s); raw MACs are never stored")


@known_app.command("remove")
def known_remove_cmd(
    identifier: str = typer.Argument(..., help="Hash (or label)."),
    json_out_flag: bool = typer.Option(False, "--json"),
) -> None:
    """Remove a known device by hash or label."""
    try:
        result = wifi_forensics.remove_known(identifier)
    except HomeError as exc:
        fail(exc)
    if json_out_flag:
        _emit_json({"ok": True, **result})
        return
    if result["count"]:
        ch.success(f"removed {result['count']} known device(s)")
    else:
        ch.info("no known device matched")


@wifi_app.command("presence")
def presence_cmd(
    seconds: int = typer.Option(20, "--seconds", help="Capture length per poll."),
    backend: str = typer.Option("auto", "--backend", help="auto|local|vm."),
    watch: bool = typer.Option(False, "--watch/--once",
                               help="Poll until Ctrl+C (bounded interval)."),
    interval: int = typer.Option(30, "--interval", help="Seconds between watch polls."),
    identifiers: bool = typer.Option(False, "--identifiers/--no-identifiers"),
    announce: bool = typer.Option(False, "--announce/--no-announce"),
    json_out_flag: bool = typer.Option(False, "--json"),
) -> None:
    """Compare observed stations with known hashes: arrivals/departures."""
    known = wifi_forensics.list_known()
    known_hashes = {device["hash"] for device in known}
    previous: set[str] = set()
    arrivals: list[dict] = []
    departures: list[dict] = []
    polls = 0
    try:
        while True:
            payload = wifi_survey.survey(seconds=seconds, backend=backend)
            observed: dict[str, dict] = {}
            salt = wifi_forensics.ensure_salt()
            for station in payload.get("stations") or []:
                mac = str(station.get("mac") or "")
                if not wifi_forensics.re.fullmatch(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}",
                                                   mac.upper()):
                    continue
                hashed = wifi_forensics.device_hash(mac, salt=salt)
                if hashed in known_hashes:
                    observed[hashed] = {"hash": hashed, "rssi": station.get("rssi"),
                                        "vendor": station.get("vendor", "")}
            current = set(observed)
            arrivals = [observed[hashed] for hashed in sorted(current - previous)]
            departures = [{"hash": hashed} for hashed in sorted(previous - current)]
            previous = current
            polls += 1
            if json_out_flag:
                _emit_json({"ok": True, "poll": polls, "arrivals": arrivals,
                            "departures": departures,
                            "present": sorted(previous),
                            "identifiers": "full" if identifiers else "hashed"})
            else:
                ch.console.print(f"poll {polls}: {len(current)} known device(s) present"
                                 + (f" · {len(arrivals)} arrival(s)" if arrivals else "")
                                 + (f" · {len(departures)} departure(s)" if departures else ""))
                for row in arrivals:
                    ch.dim(f"  arrived: {esc(wifi_forensics.hash_prefix(row['hash']))}"
                           f" ({row.get('vendor') or 'unknown vendor'})")
                for row in departures:
                    ch.dim(f"  left: {esc(wifi_forensics.hash_prefix(row['hash']))}")
            if announce and (arrivals or departures):
                line = (f"Wi-Fi presence: {len(arrivals)} arrived, "
                        f"{len(departures)} left.")
                try:
                    speech.speak(line, devices=[])
                except HomeError:
                    pass
            if not watch:
                break
            time.sleep(max(5, int(interval)))
    except KeyboardInterrupt:  # pragma: no cover - operator interruption
        if not json_out_flag:
            ch.dim("stopped")


@wifi_app.command("channels")
def channels_cmd(
    pcap: str = typer.Option("", "--pcap", help="Analyse this pcap (default: survey now)."),
    seconds: int = typer.Option(30, "--seconds", help="Survey length without --pcap."),
    backend: str = typer.Option("auto", "--backend", help="auto|local|vm."),
    json_out_flag: bool = typer.Option(False, "--json"),
) -> None:
    """Per-channel AP density/overlap and a 1/6/11 recommendation (not airtime)."""
    try:
        if pcap:
            frames = wifi_forensics.parse_tshark_json(
                wifi_forensics.run_tshark_json(pcap, backend=backend))
            aps = wifi_forensics.frames_to_aps(frames)
        else:
            _payload, aps = _capture_or_survey(seconds, "abg", backend)
        report = wifi_forensics.analyze_channels(aps)
    except HomeError as exc:
        fail(exc)
    if json_out_flag:
        _emit_json({"ok": True, **report})
        return
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Ch", no_wrap=True)
    table.add_column("Band", no_wrap=True)
    table.add_column("APs", no_wrap=True)
    table.add_column("Strongest", no_wrap=True)
    table.add_column("Beacons", no_wrap=True)
    table.add_column("Co-channel", no_wrap=True)
    table.add_column("Adjacent", no_wrap=True)
    for row in report["channels"]:
        table.add_row(esc(row["channel"]), esc(row["band"]), esc(row["aps"]),
                      f"{row['strongest_rssi']} dBm", esc(row["beacons"]),
                      esc(row["co_channel"]), esc(row["adjacent"]))
    ch.console.print(table)
    rec = report["recommendation"]
    if rec.get("channel"):
        ch.success(f"recommended channel {rec['channel']}: {rec['reason']}")
    else:
        ch.warning(rec.get("reason", "no recommendation"))
    ch.dim(report["note"])


@wifi_app.command("rogue")
def rogue_cmd(
    seconds: int = typer.Option(30, "--seconds"),
    backend: str = typer.Option("auto", "--backend"),
    pcap: str = typer.Option("", "--pcap"),
    json_out_flag: bool = typer.Option(False, "--json"),
) -> None:
    """Flag multiple BSSIDs, security changes and unknown BSSIDs (evil-twin hints)."""
    try:
        if pcap:
            aps = wifi_forensics.frames_to_aps(
                wifi_forensics.parse_tshark_json(
                    wifi_forensics.run_tshark_json(pcap, backend=backend)))
        else:
            _payload, aps = _capture_or_survey(seconds, "abg", backend)
        report = wifi_forensics.analyze_rogue(
            aps, wifi_forensics.load_known_aps())
    except HomeError as exc:
        fail(exc)
    if json_out_flag:
        _emit_json({"ok": True, **report})
        if report["risk"]:
            raise typer.Exit(1)
        return
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Severity", no_wrap=True)
    table.add_column("SSID")
    table.add_column("Issue", no_wrap=True)
    table.add_column("Evidence")
    for finding in report["findings"]:
        colour = {"risk": "red", "warn": "yellow", "info": "dim"}.get(
            finding["severity"], "")
        table.add_row(f"[{colour}]{finding['severity']}[/{colour}]",
                      esc(finding["ssid"]), esc(finding["issue"]),
                      esc(finding["evidence"]))
    ch.console.print(table)
    ch.dim(report["note"])
    if report["risk"]:
        ch.warning("possible evil twin(s) — evidence only; no countermeasures taken")
        raise typer.Exit(1)
    ch.dim("no risk-severity rogue indicators")


@heatmap_app.callback(invoke_without_command=True)
def heatmap_root_cmd(
    ctx: typer.Context,
    ssid: str = typer.Option("", "--ssid", help="Only this SSID."),
    csv_path: str = typer.Option("", "--csv", help="Export rows to this CSV file."),
    json_out_flag: bool = typer.Option(False, "--json"),
) -> None:
    """Aggregate labeled samples (min/avg/max RSSI + ASCII bar)."""
    if ctx.invoked_subcommand is not None:
        return
    try:
        summary = wifi_forensics.heatmap_summary(ssid=ssid)
        if csv_path and summary["rows"]:
            wifi_forensics.heatmap_csv(summary["rows"], _typed_path(csv_path))
    except HomeError as exc:
        fail(exc)
    if json_out_flag:
        _emit_json({"ok": True, **summary})
        return
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Place", no_wrap=True)
    table.add_column("SSID")
    table.add_column("APs", no_wrap=True)
    table.add_column("Min", no_wrap=True)
    table.add_column("Avg", no_wrap=True)
    table.add_column("Max", no_wrap=True)
    table.add_column("Signal")
    for row in summary["rows"]:
        table.add_row(esc(row["place"]), esc(row["ssid"]), esc(row["aps"]),
                      f"{row['min_rssi']} dBm", f"{row['avg_rssi']} dBm",
                      f"{row['max_rssi']} dBm", esc(row["bar"]))
    ch.console.print(table)
    ch.dim(f"{summary['samples']} sample(s); sample more places with "
           "`navig home wifi heatmap sample --label <place>`")
    if csv_path:
        ch.dim(f"CSV written to {csv_path}")


@heatmap_app.command("sample")
def heatmap_sample_cmd(
    label: str = typer.Option("", "--label", "-l", help="Place name, e.g. kitchen."),
    seconds: int = typer.Option(20, "--seconds"),
    backend: str = typer.Option("auto", "--backend"),
    json_out_flag: bool = typer.Option(False, "--json"),
) -> None:
    """Take a labeled survey and store its RSSI samples."""
    try:
        payload = wifi_survey.survey(seconds=seconds, backend=backend)
        added = wifi_forensics.add_heatmap_sample(label, payload)
    except HomeError as exc:
        fail(exc)
    result = {"ok": True, "label": label, "samples": added}
    if json_out_flag:
        _emit_json(result)
        return
    ch.success(f"stored {added} heatmap sample(s) for {label!r}")


@wifi_app.command("analytics")
def analytics_cmd(
    seconds: int = typer.Option(30, "--seconds"),
    backend: str = typer.Option("auto", "--backend"),
    json_out_flag: bool = typer.Option(False, "--json"),
) -> None:
    """Privacy-safe aggregate: vendors, bands, security, probes, dwell buckets."""
    try:
        payload = wifi_survey.survey(seconds=seconds, backend=backend)
        report = wifi_forensics.analytics(payload)
    except HomeError as exc:
        fail(exc)
    if json_out_flag:
        _emit_json({"ok": True, **report})
        return
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Metric", no_wrap=True)
    table.add_column("Value")
    table.add_row("access points", str(report["access_points"]))
    table.add_row("stations", str(report["stations"]))
    table.add_row("associated", f"{report['associated']} associated / "
                                f"{report['unassociated']} unassociated")
    table.add_row("probe requests", str(report["probe_requests"]))
    table.add_row("bands", ", ".join(f"{key} {value}"
                                     for key, value in report["bands"].items()))
    table.add_row("security", ", ".join(f"{key} {value}"
                                        for key, value in report["security"].items()))
    table.add_row("dwell", ", ".join(f"{key} {value}"
                                     for key, value in report["dwell"].items()))
    ch.console.print(table)
    ch.dim(report["note"])


@wifi_app.command("wids")
def wids_cmd(
    pcap: str = typer.Option("", "--pcap", help="Existing pcap (default: capture now)."),
    seconds: int = typer.Option(30, "--seconds"),
    backend: str = typer.Option("auto", "--backend"),
    json_out_flag: bool = typer.Option(False, "--json"),
) -> None:
    """Passive WIDS: deauth/disassoc rates, beacon/BSSID anomalies (receive-only)."""
    try:
        if pcap:
            source = pcap
            capture_seconds = 0.0
        else:
            capture = wifi_forensics.capture_bundle(seconds=seconds, backend=backend)
            source = str(wifi_forensics.read_capture_pcap(capture))
            capture_seconds = float(seconds)
        frames = wifi_forensics.parse_tshark_json(
            wifi_forensics.run_tshark_json(source, backend=backend))
        report = wifi_forensics.analyze_wids(frames, capture_seconds=capture_seconds)
    except HomeError as exc:
        fail(exc)
    if json_out_flag:
        _emit_json({"ok": True, **report})
        if any(finding["severity"] == "risk" for finding in report["findings"]):
            raise typer.Exit(1)
        return
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Check", no_wrap=True)
    table.add_column("Status", no_wrap=True)
    table.add_column("Detail")
    for finding in report["findings"]:
        colour = "red" if finding["severity"] == "risk" else "yellow"
        table.add_row(esc(finding["id"]),
                      f"[{colour}]{finding['severity']}[/{colour}]",
                      esc(finding["detail"]))
    ch.console.print(table)
    ch.dim(f"deauth {report['counts']['deauth']} · disassoc "
           f"{report['counts']['disassoc']} · {report['note']}")
    if any(finding["severity"] == "risk" for finding in report["findings"]):
        raise typer.Exit(1)


@wifi_app.command("history")
def history_cmd(
    ssid: str = typer.Option("", "--ssid", help="Only this SSID."),
    limit: int = typer.Option(20, "--limit"),
    prune: int = typer.Option(0, "--prune", help="Delete surveys older than N days."),
    json_out_flag: bool = typer.Option(False, "--json"),
) -> None:
    """RSSI/beacon history from past surveys (SQLite, no raw MACs)."""
    store = wifi_forensics.HistoryStore()
    try:
        pruned = store.prune(days=prune) if prune else 0
        rows = store.trends(ssid=ssid, limit=limit)
    except (HomeError, sqlite3.Error) as exc:  # type: ignore[name-defined]
        store.close()
        fail(ProviderError(f"could not read history: {exc}",
                           "the history DB is under ~/.navig/home/history.sqlite3"))
    store.close()
    if json_out_flag:
        _emit_json({"ok": True, "rows": rows, "count": len(rows),
                    "pruned": pruned})
        return
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("When", no_wrap=True)
    table.add_column("SSID")
    table.add_column("BSSID", no_wrap=True)
    table.add_column("Ch", no_wrap=True)
    table.add_column("RSSI", no_wrap=True)
    table.add_column("Beacons", no_wrap=True)
    for row in rows:
        table.add_row(esc(row["captured_at"]), esc(row["ssid"]),
                      esc(row["bssid"]), esc(row["channel"]),
                      f"{row['rssi']} dBm", esc(row["beacons"]))
    ch.console.print(table)
    if pruned:
        ch.dim(f"pruned {pruned} survey(s)")
    ch.dim(f"{len(rows)} observation(s); stored in ~/.navig/home/history.sqlite3")
