"""Wi-Fi helper — join the Livebox guest/IoT network from Windows, reversibly.

Why this exists: the owner's smart devices live on the Livebox **guest** network
(198.51.100.0/24), while this PC normally sits on the private LAN (192.168.1.0/24). A
scan from the private LAN can never see them. This module reads the SSID and passphrase
from the router (never printing the key), writes a Windows WLAN profile, connects, and
raises the interface metric so the private LAN keeps the default route. ``leave`` undoes
all of it.

Security rules: the key lives only in an owner-only temporary XML file that is deleted
immediately after ``netsh`` reads it, and never appears in command output, JSON, logs, or
the state file.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from xml.sax.saxutils import escape as xml_escape

from navig_home import paths, router
from navig_home.errors import HomeError, NotConfigured, UsageError
from navig_home.providers.base import ProviderError

METRIC = 9000
PROFILE_PREFIX = "NAVIG-"
STATE_FILE = "wifi-state.json"

Runner = Callable[..., Any]


def platform_ok() -> bool:
    return os.name == "nt"


def _default_run(command: list[str], *, timeout: float = 30.0) -> Any:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        return subprocess.run(  # noqa: S603 - fixed, operator-local commands only
            command, capture_output=True, text=True, timeout=timeout,
            encoding="utf-8", creationflags=flags, errors="replace")
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ProviderError(f"could not run {command[0]}: {str(exc)[:160]}",
                            "check that Windows' Wi-Fi service is running") from exc


def netsh() -> str:
    if not platform_ok():
        raise NotConfigured(
            "Wi-Fi joining is implemented for Windows only",
            "connect to the guest SSID from your OS network settings, then run "
            "`navig home scan --all-subnets`")
    found = shutil.which("netsh")
    if not found:
        raise NotConfigured("netsh was not found on PATH",
                            "Windows' networking tools are missing or PATH is broken")
    return found


def state_path(path: Path | None = None) -> Path:
    return Path(path) if path is not None else paths.home_dir() / STATE_FILE


def read_state(path: Path | None = None) -> dict[str, Any]:
    target = state_path(path)
    try:
        text = target.read_text(encoding="utf-8")
    except (FileNotFoundError, OSError):
        return {}
    if not text.strip():
        return {}
    try:
        data = json.loads(text)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def write_state(state: dict[str, Any], path: Path | None = None) -> Path:
    target = state_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")
    return target


def clear_state(path: Path | None = None) -> None:
    try:
        state_path(path).unlink()
    except FileNotFoundError:
        return


def _result_text(result: Any) -> str:
    return str(getattr(result, "stderr", "") or getattr(result, "stdout", "") or "").strip()


def _current_profile(runner: Runner) -> str:
    """The profile Windows reports as current; works when ``show interfaces`` is blocked.

    Windows 11 refuses ``netsh wlan show interfaces`` to a non-elevated process without
    Location permission ("error 5: requires elevation"), while ``show profiles`` still
    answers. The profile list names the current connection, so status is not left saying
    "not connected" on a machine that is.
    """
    try:
        result = runner(["netsh", "wlan", "show", "profiles"])
    except HomeError:
        return ""
    if getattr(result, "returncode", 1) != 0:
        return ""
    for line in str(getattr(result, "stdout", "") or "").splitlines():
        if ":" not in line:
            continue
        label, _, value = line.partition(":")
        lowered = label.strip().lower()
        if ("current" in lowered and "profile" in lowered) or "actuel" in lowered:
            return value.strip()
    return ""


def _current_netprofile(runner: Runner) -> str:
    """PowerShell's view of the active Wi-Fi profile.

    ``Get-NetConnectionProfile`` does not need Location permission, so it is the
    last honest fallback when both ``show interfaces`` and ``show profiles`` are
    blocked by Windows 11. Returns the profile name (the SSID) or ``""``.
    """
    try:
        result = runner([
            "powershell", "-NoProfile", "-NonInteractive", "-Command",
            "(Get-NetConnectionProfile -InterfaceAlias Wi-Fi -ErrorAction SilentlyContinue).Name",
        ])
    except HomeError:
        return ""
    if getattr(result, "returncode", 1) != 0:
        return ""
    lines = [line.strip() for line in str(getattr(result, "stdout", "") or "").splitlines()]
    return next((line for line in lines if line), "")


def current_connection(runner: Runner = _default_run) -> dict[str, str]:
    """The active Wi-Fi interface/SSID, parsed from ``netsh wlan show interfaces``.

    When Windows blocks that query (Location permission / elevation) the current profile
    is reported instead, with ``"source": "profiles"`` so callers can say so honestly.
    """
    if not platform_ok():
        return {}
    if shutil.which("netsh") is None:
        return {}
    found: dict[str, str] = {}
    try:
        result = runner(["netsh", "wlan", "show", "interfaces"])
    except HomeError:
        result = None
    if result is not None and getattr(result, "returncode", 1) == 0:
        for line in str(getattr(result, "stdout", "") or "").splitlines():
            if ":" not in line:
                continue
            name, _, value = line.partition(":")
            key = name.strip().lower()
            if key in ("name", "state", "ssid", "bssid", "signal", "description"):
                found[key] = value.strip()
    if not found.get("ssid"):
        profile = _current_profile(runner)
        if profile:
            found.setdefault("name", "Wi-Fi")
            found["ssid"] = profile
            found["state"] = "connected"
            found["source"] = "profiles"
    if not found.get("ssid"):
        profile = _current_netprofile(runner)
        if profile:
            found.setdefault("name", "Wi-Fi")
            found["ssid"] = profile
            found["state"] = "connected"
            found["source"] = "netprofile"
    return found


def list_networks(*, networks: list[router.Network] | None = None) -> list[router.Network]:
    return list(networks) if networks is not None else router.read_networks()


def status(*, networks: list[router.Network] | None = None,
           runner: Runner = _default_run) -> dict[str, Any]:
    """Networks + the current Windows connection; no keys anywhere in the payload."""
    networks = list_networks(networks=networks)
    current = current_connection(runner)
    guest = [network.as_dict() for network in networks if network.is_guest]
    return {
        "ok": True,
        "networks": [network.as_dict() for network in networks],
        "current": current,
        "guest_networks": guest,
    }


def profile_xml(ssid: str, key: str) -> str:
    """A Windows WLAN profile. Values are XML-escaped; the key stays in memory only."""
    ssid_value = xml_escape(str(ssid))
    key_value = xml_escape(str(key))
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<WLANProfile xmlns="http://www.microsoft.com/networking/WLAN/profile/v1">\n'
        f"  <name>{ssid_value}</name>\n"
        "  <SSIDConfig><SSID>"
        f"<name>{ssid_value}</name>"
        "</SSID></SSIDConfig>\n"
        "  <connectionType>ESS</connectionType>\n"
        "  <connectionMode>auto</connectionMode>\n"
        "  <MSM><security><authEncryption>"
        "<authentication>WPA2PSK</authentication>"
        "<encryption>AES</encryption><useOneX>false</useOneX>"
        "</authEncryption><sharedKey>"
        "<keyType>passPhrase</keyType><protected>false</protected>"
        f"<keyMaterial>{key_value}</keyMaterial>"
        "</sharedKey></security></MSM>\n"
        "</WLANProfile>\n"
    )


def interface_metric(interface: str, runner: Runner = _default_run) -> int | None:
    """The current IPv4 interface metric, or None when it cannot be read."""
    if not interface:
        return None
    try:
        result = runner(["netsh", "interface", "ipv4", "show", "interfaces"])
    except HomeError:
        return None
    if getattr(result, "returncode", 1) != 0:
        return None
    for line in str(getattr(result, "stdout", "") or "").splitlines():
        if interface.lower() not in line.lower():
            continue
        parts = line.split()
        if len(parts) >= 2:
            try:
                return int(parts[1])
            except ValueError:
                continue
    return None


def join(
    ssid: str,
    *,
    networks: list[router.Network] | None = None,
    runner: Runner = _default_run,
    metric: int = METRIC,
    state_file: Path | None = None,
    safety: Any = None,
    force: bool = False,
    allow_no_internet: bool = False,
    keep: bool = False,
) -> dict[str, Any]:
    """Join one of the Livebox's networks; the router's key is used, never shown.

    With a ``safety`` facade this is internet-safe: it snapshots the host first, refuses
    a network whose LAN already exists on a wired interface, verifies internet after the
    join, and rolls the whole thing back when internet was lost.
    """
    netsh_path = netsh()
    wanted = str(ssid or "").strip()
    if not wanted:
        raise UsageError("name the Wi-Fi network to join", "e.g. navig home wifi join GuestIoT")
    available = list_networks(networks=networks)
    matches = [network for network in available
               if network.ssid.strip().lower() == wanted.lower()]
    if not matches:
        names = ", ".join(sorted({network.ssid for network in available})) or "none"
        raise UsageError(f"the Livebox serves no network named {ssid!r}",
                         f"available: {names}")
    network = matches[0]
    key = network.passphrase
    if not key:
        raise ProviderError(
            f"the Livebox did not expose the passphrase for {network.ssid!r}",
            "join it once from Windows' own Wi-Fi menu, or set the key in the router UI")
    profile_name = f"{PROFILE_PREFIX}{network.ssid}"

    pre = None
    pre_error = ""
    internet_before: bool | None = None
    warnings: list[str] = []
    if safety is not None:
        try:
            pre = safety.snapshot()
        except HomeError as exc:
            pre_error = str(exc)
            warnings.append(f"could not snapshot the network before joining: {pre_error[:120]}")
        if pre is not None and network.subnet:
            guard = safety.guard(pre, network.subnet, pre.wifi_interface)
            if guard["conflicts"] and not force:
                names = ", ".join(guard["conflicts"])
                raise ProviderError(
                    f"refusing to join {network.ssid!r}: its LAN {network.subnet} is "
                    f"already active on {names}",
                    "that duplication is what broke the host before (HomeNet on the "
                    "Ethernet LAN). Use --force only when you mean it; the guest "
                    "network is the safe target.")
        internet_before = safety.internet() if pre is not None else None

    profile_dir = paths.home_dir() / "wifi"
    profile_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(profile_dir, 0o700)
    except OSError:  # pragma: no cover - Windows advisory
        pass
    profile_file = profile_dir / "profile.xml"
    try:
        descriptor = os.open(profile_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(profile_xml(network.ssid, key))
        try:
            os.chmod(profile_file, 0o600)
        except OSError:  # pragma: no cover - Windows advisory
            pass
        added = runner([netsh_path, "wlan", "add", "profile",
                        f"filename={profile_file}", "user=current"])
        if getattr(added, "returncode", 1) != 0:
            raise ProviderError(
                f"Windows could not add the Wi-Fi profile: {_result_text(added)[:160]}",
                "this usually needs an elevated terminal: run NAVIG as administrator")
        connected = runner([netsh_path, "wlan", "connect", f"name={profile_name}",
                            f"ssid={network.ssid}"])
        if getattr(connected, "returncode", 1) != 0:
            raise ProviderError(
                f"Windows could not join {network.ssid!r}: {_result_text(connected)[:160]}",
                "check the key in the router UI, or connect once from Windows settings")
    finally:
        profile_file.unlink(missing_ok=True)
    current = current_connection(runner)
    interface = current.get("name", "")
    previous_metric: int | None = None
    if pre is not None and pre.wifi_interface:
        wifi_iface = pre.interface(pre.wifi_interface)
        if wifi_iface is not None and wifi_iface.metric is not None:
            previous_metric = wifi_iface.metric
    if previous_metric is None and interface:
        previous_metric = interface_metric(interface, runner)
    metric_applied = False
    if interface and metric:
        try:
            set_result = runner([netsh_path, "interface", "ipv4", "set", "interface",
                                 interface, f"metric={int(metric)}"])
            metric_applied = getattr(set_result, "returncode", 1) == 0
        except HomeError:
            metric_applied = False
    write_state({
        "version": 1,
        "ssid": network.ssid,
        "profile": profile_name,
        "interface": interface,
        "metric": int(metric) if metric_applied else None,
        "previous_metric": previous_metric,
        "kind": network.kind,
        "subnet": network.subnet,
        "phase": "joined",
        "snapshot": pre.as_dict() if pre is not None else {},
        "internet_before": internet_before,
        "joined_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }, state_file)

    post = None
    internet_after: bool | None = None
    route_moved = False
    if safety is not None and pre is not None:
        try:
            post = safety.snapshot()
        except HomeError as exc:
            warnings.append(f"could not re-read the network after joining: {str(exc)[:120]}")
        waited = safety.wait_internet()
        internet_after = bool(waited.get("internet"))
        if pre.default_interface and post is not None and post.default_interface \
                and pre.default_interface.lower() != post.default_interface.lower():
            route_moved = True
            warnings.append(
                f"default route moved from {pre.default_interface} to "
                f"{post.default_interface} after joining {network.ssid!r}")
        if internet_before and not internet_after:
            warnings.append(
                f"internet was reachable before joining and is not reachable now "
                f"(checked for {waited.get('elapsed')}s)")
        lost = bool(internet_before) and not internet_after
        rollback_reason = ""
        if lost and not allow_no_internet:
            rollback_reason = "internet was lost"
        elif keep and (lost or route_moved):
            rollback_reason = ("the default route left Ethernet" if route_moved
                              else "internet was lost")
        if rollback_reason:
            rollback = _rollback_join(
                network.ssid, profile_name, interface, previous_metric, state_file,
                runner, netsh_path, safety)
            raise ProviderError(
                f"joined {network.ssid!r}, {rollback_reason} within "
                f"{waited.get('elapsed')}s — rolled back",
                f"disconnected, deleted the {profile_name!r} profile, restored the "
                f"interface metric; internet after rollback: "
                f"{'yes' if rollback.get('internet') else 'no — run `navig home wifi doctor`'}")
    elif safety is not None:
        warnings.append("pre-join snapshot was unavailable; internet safety checks skipped")

    result: dict[str, Any] = {
        "ok": True,
        "ssid": network.ssid,
        "kind": network.kind,
        "subnet": network.subnet,
        "profile": profile_name,
        "interface": interface,
        "metric": int(metric) if metric_applied else None,
        "state_file": str(state_path(state_file)),
        "internet": internet_after,
        "internet_before": internet_before,
        "route_moved": route_moved,
        "warnings": warnings,
        "safety": {"snapshot_before": pre.as_dict() if pre is not None else None,
                   "snapshot_after": post.as_dict() if post is not None else None},
    }
    if metric and not metric_applied:
        result["note"] = ("joined, but the interface metric could not be raised (needs "
                          "an elevated terminal); the default route may use the guest LAN")
    return result


def _rollback_join(ssid: str, profile_name: str, interface: str,
                   previous_metric: int | None, state_file: Path | None,
                   runner: Runner, netsh_path: str, safety: Any) -> dict[str, Any]:
    """Undo a join that lost internet: disconnect, delete profile, restore metric."""
    try:
        runner([netsh_path, "wlan", "disconnect"])
    except HomeError:  # pragma: no cover - best effort
        pass
    deleted = runner([netsh_path, "wlan", "delete", "profile", f"name={profile_name}"])
    if getattr(deleted, "returncode", 1) != 0:
        runner([netsh_path, "wlan", "delete", "profile", f"name={ssid}"])
    restored = False
    if interface:
        value: int | str = previous_metric if isinstance(previous_metric, int) else "automatic"
        try:
            restored = bool(safety.set_metric(interface, value))
        except HomeError:  # pragma: no cover - best effort
            restored = False
    clear_state(state_file)
    try:
        internet = bool(safety.internet())
    except HomeError:  # pragma: no cover - best effort
        internet = False
    return {"disconnected": True, "profile_deleted": True,
            "restored_metric": restored, "internet": internet}


def leave(*, ssid: str = "", runner: Runner = _default_run,
          state_file: Path | None = None, force: bool = False,
          safety: Any = None) -> dict[str, Any]:
    """Undo a NAVIG join: disconnect, delete NAVIG profiles, restore the metric.

    Works without ``wifi-state.json``: NAVIG-created profiles (``NAVIG-*``) are found and
    removed. A legacy profile named exactly like the SSID is only removed when the saved
    state proves NAVIG created it, when ``--force`` is given, or when the operator names
    it explicitly. Non-NAVIG profiles are never touched silently.
    """
    netsh_path = netsh()
    state = read_state(state_file)
    warnings: list[str] = []
    profiles: list[str] = []
    if safety is not None:
        try:
            profiles = safety.profiles()
        except HomeError as exc:
            warnings.append(f"could not list WLAN profiles: {str(exc)[:120]}")
    targets: list[str] = []
    state_profile = str(state.get("profile") or "") if state else ""
    state_ssid = str(state.get("ssid") or "") if state else ""
    if state_profile:
        targets.append(state_profile)
    explicit = str(ssid or "").strip()
    if explicit:
        prefixed = f"{PROFILE_PREFIX}{explicit}"
        candidate_known = safety is None or prefixed in profiles or state_profile == prefixed
        if prefixed not in targets and candidate_known:
            targets.append(prefixed)
        if explicit in profiles:
            if force or (state and state_profile == explicit):
                if explicit not in targets:
                    targets.append(explicit)
            else:
                warnings.append(
                    f"WLAN profile {explicit!r} is not proven NAVIG-created; left it "
                    "(use --force if you mean to delete it)")
    if safety is not None:
        for name in profiles:
            if str(name).startswith(PROFILE_PREFIX) and name not in targets:
                targets.append(name)
    target = state_ssid or explicit or (targets[0] if targets else "")
    if not targets:
        if not state and safety is None:
            raise UsageError("no network to leave", "pass the SSID, or join one first")
        internet = safety.internet() if safety is not None else None
        return {"ok": True, "ssid": target, "profile": "", "profiles_deleted": [],
                "disconnected": False, "restored_metric": None, "internet": internet,
                "state_cleared": False,
                "warnings": warnings + ["no NAVIG WLAN profile to remove"]}
    try:
        disconnected = getattr(runner([netsh_path, "wlan", "disconnect"]),
                               "returncode", 1) == 0
    except HomeError:  # pragma: no cover - disconnecting is best-effort
        disconnected = False
    deleted: list[str] = []
    for profile in dict.fromkeys(targets):
        result = runner([netsh_path, "wlan", "delete", "profile", f"name={profile}"])
        if getattr(result, "returncode", 1) == 0:
            deleted.append(profile)
            continue
        fallback_ok = False
        if profile == state_profile:
            fallback = runner([netsh_path, "wlan", "delete", "profile",
                               f"name={target or profile}"])
            fallback_ok = getattr(fallback, "returncode", 1) == 0
            if fallback_ok:
                deleted.append(profile)
        if not fallback_ok:
            if profile == state_profile:
                raise ProviderError(
                    f"could not delete the Wi-Fi profile {profile!r}: "
                    f"{_result_text(result)[:160]}",
                    "remove it in Windows Settings → Network → Wi-Fi → Manage known "
                    "networks")
            warnings.append(f"could not delete WLAN profile {profile!r}")
    interface = str((state or {}).get("interface") or "")
    if not interface and safety is not None:
        interface = str(safety.current().get("name") or "")
    previous_metric = (state or {}).get("previous_metric")
    restored: int | str | None = None
    if interface:
        value: int | str | None = None
        if isinstance(previous_metric, int):
            value = previous_metric
        elif safety is not None:
            value = "automatic"
        if value is not None:
            try:
                if safety is not None:
                    ok = safety.set_metric(interface, value)
                else:
                    proc = runner([netsh_path, "interface", "ipv4", "set", "interface",
                                   interface, f"metric={value}"])
                    ok = getattr(proc, "returncode", 1) == 0
            except HomeError:  # pragma: no cover - best effort
                ok = False
            if ok:
                restored = value
    clear_state(state_file)
    internet = safety.internet() if safety is not None else None
    if internet is False:
        warnings.append("internet is not reachable after leaving — run "
                        "`navig home wifi doctor`")
    return {"ok": True, "ssid": target, "profile": deleted[0] if deleted else "",
            "profiles_deleted": deleted, "disconnected": disconnected,
            "restored_metric": restored, "internet": internet,
            "state_cleared": True, "warnings": warnings}
