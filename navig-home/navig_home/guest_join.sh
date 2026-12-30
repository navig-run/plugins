#!/usr/bin/env bash
# Attach a second (virtual) Wi-Fi station on a Linux host of yours to your router's
# guest network, without touching the host's default route, and sweep that subnet.
# Run as root; fed to `bash -s -- <mode>` by `navig home wifi guest`.
#   up       attach until the next reboot        serve    what the systemd unit runs
#   install  attach now and at every boot        down     detach and undo everything
#   status   attached? firewalled? persistent?   devices  sweep the subnet
# Environment: VIF; for up/install/serve SSID, PSK_FILE, ADDRESS, SUBNET; for devices
# SUBNET, GATEWAY.
set -u

UNIT=navig-guest-wifi.service
UNIT_FILE=/etc/systemd/system/$UNIT
ENV_FILE=/etc/navig/guest-wifi.env
SCRIPT_FILE=/usr/local/lib/navig/guest-join.sh
# What devices send without being asked: Govee answers, mDNS, Tuya announcements.
REPLY_PORTS=4002,5353,6666,6667,7000

die() { echo "ERROR: $*" >&2; exit 1; }
[ "$(id -u)" -eq 0 ] || die "must run as root"
: "${VIF:?VIF is required}"
TABLE="navig_$VIF"

is_up() { ip link show "$VIF" >/dev/null 2>&1; }
is_associated() { iw dev "$VIF" link 2>/dev/null | grep -q "Connected to"; }
wait_associated() {
  for _ in $(seq 1 "$1"); do is_associated && return 0; sleep 1; done
  is_associated
}

# The guest LAN may answer this host, never open a connection to it or through it. A table
# of our own runs before the host's rules, so Docker's published ports, which bypass ufw,
# are covered too, and restarting Docker or ufw does not remove it.
firewall_up() {
  command -v nft >/dev/null 2>&1 || die "nft is not installed (the guest LAN must be firewalled)"
  nft -f - <<RULES || die "the firewall rules were refused; not attaching"
table inet $TABLE
delete table inet $TABLE
table inet $TABLE {
  chain input {
    type filter hook input priority -10; policy accept;
    iifname != "$VIF" accept
    ct state established,related accept
    ip saddr $SUBNET udp dport { $REPLY_PORTS } accept
    drop
  }
  chain forward {
    type filter hook forward priority -10; policy accept;
    iifname "$VIF" drop
    oifname "$VIF" drop
  }
}
RULES
  # A default-deny host firewall (ufw) would still drop those replies later on.
  if command -v iptables >/dev/null 2>&1; then
    allow_replies -C 2>/dev/null || allow_replies -I \
      || echo "WARNING: the host firewall may still block device replies" >&2
  fi
}
allow_replies() {
  iptables -w 5 "$1" INPUT -i "$VIF" -p udp -m multiport --dports "$REPLY_PORTS" -j ACCEPT
}
firewall_down() {
  nft delete table inet "$TABLE" 2>/dev/null || true
  while allow_replies -D 2>/dev/null; do :; done
}
firewall_ok() { nft list table inet "$TABLE" 2>/dev/null | grep -q "drop"; }

# Everything before joining: checks, firewall, interface, IPv6 off, static address.
prepare() {
  [ -r "$PSK_FILE" ] || die "key file not readable: $PSK_FILE"
  psk="$(head -n 1 "$PSK_FILE" | tr -d '\r\n')"
  [ "${#psk}" -ge 8 ] && [ "${#psk}" -le 63 ] || die "the key file does not hold a WPA passphrase"
  ip route show "$SUBNET" | grep -v "dev $VIF\b" | grep -q . \
    && die "$SUBNET is already routed through another interface"
  firewall_up
  if ! is_up; then
    phy="$(ls /sys/class/ieee80211/ 2>/dev/null | head -n 1)"
    [ -n "$phy" ] || die "no wireless phy present"
    iw phy "$phy" interface add "$VIF" type managed || die "interface create failed"
  fi
  # A router advertisement could otherwise add an IPv6 default route.
  sysctl -qw "net.ipv6.conf.$VIF.disable_ipv6=1" 2>/dev/null || true
  ip link set "$VIF" up || die "cannot bring $VIF up"
  # Static address only: no DHCP client, so no competing default route.
  ip addr replace "$ADDRESS" dev "$VIF" || die "cannot set $ADDRESS"
}
write_conf() {
  escaped="${psk//\\/\\\\}"
  escaped="${escaped//\"/\\\"}"
  (umask 077 && printf 'network={\n  ssid="%s"\n  psk="%s"\n  key_mgmt=WPA-PSK\n  scan_ssid=1\n}\n' \
    "$SSID" "$escaped" > "$1") || die "cannot write the Wi-Fi configuration"
}
stop_supplicant() { pkill -f "wpa_supplicant .*-i $VIF " 2>/dev/null || true; }

detach() {
  if [ -e "$UNIT_FILE" ]; then
    systemctl disable --now "$UNIT" >/dev/null 2>&1 || true
    rm -f "$UNIT_FILE" "$ENV_FILE" "$SCRIPT_FILE"
    systemctl daemon-reload || true
  fi
  stop_supplicant
  if is_up; then
    ip addr flush dev "$VIF" 2>/dev/null || true
    iw dev "$VIF" del || die "cannot remove $VIF (a stuck interface needs a driver reload)"
  fi
  # Last: the interface is never up without its firewall.
  firewall_down
}

case "${1:-}" in
  up)
    prepare
    if ! is_associated; then
      conf="$(mktemp /dev/shm/navig-guest-XXXXXX.conf)" || die "no temp file"
      trap 'rm -f "$conf"' EXIT
      write_conf "$conf"
      wpa_supplicant -B -i "$VIF" -c "$conf" -D nl80211 >/dev/null 2>&1 \
        || die "wpa_supplicant did not start"
      wait_associated 25 || die "did not associate (wrong key, or radio busy)"
    fi
    echo "attached"
    ;;
  serve)
    prepare
    stop_supplicant
    conf="${RUNTIME_DIRECTORY:?started by systemd only}/wpa.conf"
    write_conf "$conf"
    # In the foreground: it re-joins by itself, and systemd restarts it if it dies.
    exec wpa_supplicant -i "$VIF" -c "$conf" -D nl80211
    ;;
  install)
    command -v systemctl >/dev/null 2>&1 || die "this host does not use systemd"
    install -d -m 755 /etc/navig || die "cannot create /etc/navig"
    (umask 077 && printf 'VIF="%s"\nSSID="%s"\nPSK_FILE="%s"\nADDRESS="%s"\nSUBNET="%s"\n' \
      "$VIF" "$SSID" "$PSK_FILE" "$ADDRESS" "$SUBNET" > "$ENV_FILE") || die "cannot write $ENV_FILE"
    cat > "$UNIT_FILE" <<UNIT_TEXT || die "cannot write $UNIT_FILE"
[Unit]
Description=NAVIG: stay joined to the guest Wi-Fi as $VIF (firewalled, no default route)
After=network.target ufw.service docker.service
StartLimitIntervalSec=0

[Service]
Type=simple
EnvironmentFile=$ENV_FILE
RuntimeDirectory=navig-guest
RuntimeDirectoryMode=0700
ExecStart=/bin/bash $SCRIPT_FILE serve
Restart=always
RestartSec=20

[Install]
WantedBy=multi-user.target
UNIT_TEXT
    stop_supplicant
    if systemctl daemon-reload && systemctl enable "$UNIT" >/dev/null 2>&1 \
        && systemctl restart "$UNIT" && wait_associated 40; then
      echo "attached"
    else
      journalctl -u "$UNIT" -n 5 --no-pager -o cat >&2 2>/dev/null || true
      detach
      die "did not associate, so nothing was left installed (wrong key, or radio busy)"
    fi
    ;;
  down)
    detach
    echo "detached"
    ;;
  status)
    if is_up && is_associated; then
      echo "attached"
      ip -4 -br addr show "$VIF"
      iw dev "$VIF" link | sed -n '1,3p'
    else
      echo "detached"
    fi
    if is_up; then
      if firewall_ok; then echo "firewall: on"; else echo "firewall: MISSING"; fi
    fi
    if systemctl is-enabled --quiet "$UNIT" 2>/dev/null; then echo "at boot: yes"; else echo "at boot: no"; fi
    ;;
  devices)
    is_up && is_associated || die "$VIF is not attached"
    command -v nmap >/dev/null 2>&1 || die "nmap is not installed"
    found="$(nmap -sn -n -e "$VIF" "$SUBNET" | awk '/Nmap scan report/{print $NF}')"
    for ip in $found; do
      mac="$(ip neigh show dev "$VIF" "$ip" | awk '{for(i=1;i<NF;i++) if($i=="lladdr") print $(i+1)}')"
      name="$(dig +short +time=1 +tries=1 "@$GATEWAY" -x "$ip" 2>/dev/null | head -n 1)"
      case "$name" in ';'*) name="" ;; esac
      printf 'HOST\t%s\t%s\t%s\n' "$ip" "$mac" "${name%.}"
    done
    ;;
  *) die "unknown mode: ${1:-} (up|install|down|status|devices)" ;;
esac
