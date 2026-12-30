"""The guest network, reached from a Linux host of yours: over ssh, or ``local`` when
NAVIG already runs on that host.

Only the guest subnet that host is attached to is ever swept. The Wi-Fi key stays in a
file on that host: it is neither read here nor passed on a command line.
"""

from __future__ import annotations

import ipaddress
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from navig_home.discovery import vendor_for
from navig_home.errors import HomeError, UsageError
from navig_home.providers.base import config_value

SCRIPT = Path(__file__).with_name("guest_join.sh")
DEFAULT_VIF = "guest0"
LOCAL = "local"  # --host local: this machine is the host
#: Where the systemd unit finds the script (the same path is in guest_join.sh).
INSTALLED_SCRIPT = "/usr/local/lib/navig/guest-join.sh"
_HOST_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.@-]*$")
# Only interfaces this command creates may be removed by it.
_VIF_RE = re.compile(r"^(guest|navig)[a-z0-9]{0,8}$")


class GuestError(HomeError):
    """The remote host refused or failed the step."""


@dataclass(frozen=True)
class Target:
    host: str
    vif: str = DEFAULT_VIF
    ssid: str = ""
    psk_file: str = ""
    address: str = ""

    @property
    def is_local(self) -> bool:
        return self.host == LOCAL

    @property
    def subnet(self) -> str:
        return str(ipaddress.ip_interface(self.address).network)

    @property
    def gateway(self) -> str:
        return str(next(ipaddress.ip_interface(self.address).network.hosts()))


def target(mode: str, *, host: str = "", ssid: str = "", psk_file: str = "",
           address: str = "", vif: str = "") -> Target:
    """Options first, then ``home.guest.*`` from the config; validate what ``mode`` needs."""

    def pick(value: str, key: str) -> str:
        return (value or config_value(f"home.guest.{key}")).strip()

    result = Target(host=pick(host, "host"), vif=pick(vif, "vif") or DEFAULT_VIF,
                    ssid=pick(ssid, "ssid"), psk_file=pick(psk_file, "psk_file"),
                    address=pick(address, "address"))

    def need(ok: bool, what: str, key: str) -> None:
        if not ok:
            raise UsageError(what, f"pass the option or set home.guest.{key}")

    need(bool(_HOST_RE.match(result.host)), "which ssh host? (--host, or `local` for this machine)", "host")
    need(bool(_VIF_RE.match(result.vif)), "--vif must start with `guest` or `navig`", "vif")
    if mode in ("up", "install"):
        need(0 < len(result.ssid.encode()) <= 32 and not set(result.ssid) & set('"\\\r\n'),
             "which guest SSID? (--ssid, no quotes or backslashes)", "ssid")
        need(result.psk_file.startswith("/") and not set(result.psk_file) & set('"\\\r\n'),
             "where is the key file on that host? (--psk-file, absolute path)", "psk_file")
    if mode in ("up", "install", "devices"):
        try:
            interface = ipaddress.ip_interface(result.address)
            ok = (interface.version == 4 and interface.ip.is_private
                  and 24 <= interface.network.prefixlen <= 30)
        except ValueError:
            ok = False
        need(ok, "which address on the guest LAN? (--address, private, e.g. a.b.c.d/24)",
             "address")
    return result


def remote_command(mode: str, where: Target) -> str:
    env = {"VIF": where.vif}
    if mode in ("up", "install"):
        env.update(SSID=where.ssid, PSK_FILE=where.psk_file, ADDRESS=where.address,
                   SUBNET=where.subnet)
    elif mode == "devices":
        env.update(SUBNET=where.subnet, GATEWAY=where.gateway)
    pairs = " ".join(f"{key}={shlex.quote(value)}" for key, value in env.items())
    if mode == "install":  # the unit needs the script on disk; stdin carries it there
        path = INSTALLED_SCRIPT
        save = (f"install -d -m 755 {path.rsplit('/', 1)[0]} && cat > {path} "
                f"&& exec bash {path} install")
        return f"sudo -n env {pairs} bash -c {shlex.quote(save)}"
    return f"sudo -n env {pairs} bash -s -- {mode}"


def run(mode: str, where: Target, *, runner: Callable[..., Any] = subprocess.run) -> str:
    """Feed the script to the host (over ssh, or to this machine) and return its stdout."""
    # Universal newlines on read: a CRLF checkout must still reach bash as LF.
    script = SCRIPT.read_text(encoding="utf-8").encode("utf-8")
    command = remote_command(mode, where)
    if where.is_local:
        if not sys.platform.startswith("linux"):
            raise UsageError("--host local needs Linux", "name the ssh host that has the Wi-Fi card")
        argv = ["bash", "-c", command]
    else:
        argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", where.host, command]
    try:
        result = runner(argv, input=script, capture_output=True, timeout=420)
    except (OSError, subprocess.TimeoutExpired) as exc:
        if where.is_local:
            raise GuestError(f"could not run the script: {exc}") from exc
        raise GuestError(f"ssh to {where.host} failed: {exc}",
                         "check that `ssh <host>` works without a prompt") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or b"").decode("utf-8", "replace").strip()
        raise GuestError(detail[-400:] or f"exit {result.returncode}",
                         "the host needs passwordless sudo, iw, nft, wpa_supplicant and nmap")
    return result.stdout.decode("utf-8", "replace")


def parse_devices(output: str) -> list[dict[str, str]]:
    rows = []
    for line in output.splitlines():
        parts = line.split("\t")
        if len(parts) != 4 or parts[0] != "HOST":
            continue
        ip, mac, name = parts[1], parts[2].upper(), parts[3]
        rows.append({"ip": ip, "mac": mac, "name": name,
                     "vendor": vendor_for(mac) if mac else ""})
    return sorted(rows, key=lambda row: ipaddress.ip_address(row["ip"]))
