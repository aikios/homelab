#!/usr/bin/env bash
# Harden a host: key-only SSH, a default-deny firewall, daily security updates, private
# .env files. Safe to re-run. SSH and firewall changes undo themselves after 5 minutes
# unless confirmed, so a mistake can't lock you out:
#
#   deploy/harden.sh --lan-all                                  # everything open to the LAN
#   deploy/harden.sh --lan 22/tcp --lan 8098/tcp --peer <ip>:2049/tcp
#   deploy/harden.sh --confirm                                  # after a NEW ssh login works
#
# The tailnet is always allowed (tailscaled's own rules run before ufw's).
# Docker's published IPv4 ports bypass ufw: bind them to 127.0.0.1 to close them.
set -euo pipefail

SSHD=/etc/ssh/sshd_config.d/00-homelab.conf
UNDO=homelab-harden-undo
say() { printf '==> %s\n' "$*"; }

if [[ ${1:-} == --confirm ]]; then
  sudo systemctl stop "$UNDO.timer"
  say "confirmed: the settings stay"
  exit
fi

lan_all=false lan=() peers=()
while (($#)); do
  case $1 in
    --lan-all) lan_all=true; shift ;;
    --lan) lan+=("$2"); shift 2 ;;
    --peer) peers+=("$2"); shift 2 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done
$lan_all || ((${#lan[@]})) || { echo "need --lan-all or --lan <port/proto>" >&2; exit 2; }
[[ -s ~/.ssh/authorized_keys ]] || { echo "no authorized_keys: key-only SSH would lock you out" >&2; exit 1; }

dev=$(ip -4 route show default | awk '{print $5; exit}')
# This LAN's IPv4 subnet and current IPv6 prefix(es). If the ISP changes the prefix,
# LAN clients fall back to IPv4 until this is re-run.
mapfile -t nets < <(
  ip -4 route show dev "$dev" proto kernel scope link | awk '{print $1}'
  ip -6 route show dev "$dev" | awk '$1 ~ /^[23].*\/64$/ {print $1}' | sort -u
  echo fe80::/10
)
say "LAN on $dev: ${nets[*]}"

sudo systemctl stop "$UNDO.timer" 2>/dev/null || true
sudo systemd-run --quiet --collect --unit="$UNDO" --on-active=5min \
  /bin/sh -c "ufw disable; rm -f $SSHD; systemctl reload ssh"

say "ssh: keys only"
sudo tee "$SSHD" >/dev/null <<EOF
# Written by homelab deploy/harden.sh
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
X11Forwarding no
AllowUsers $USER
EOF
sudo sshd -t
sudo systemctl reload ssh

say "firewall"
sudo ufw default deny incoming >/dev/null
sudo ufw default allow outgoing >/dev/null
sudo ufw allow in on tailscale0 >/dev/null
sudo ufw allow 41641/udp comment 'tailscale direct connections' >/dev/null
sudo ufw allow from 172.16.0.0/12 comment 'docker containers to host' >/dev/null
for net in "${nets[@]}"; do
  if $lan_all; then sudo ufw allow from "$net" comment LAN >/dev/null; fi
  for p in "${lan[@]}"; do
    sudo ufw allow from "$net" to any port "${p%/*}" proto "${p#*/}" comment LAN >/dev/null
  done
done
for peer in "${peers[@]}"; do
  p=${peer##*:}
  sudo ufw allow from "${peer%:*}" to any port "${p%/*}" proto "${p#*/}" comment peer >/dev/null
done
sudo ufw --force enable

say "daily security updates"
sudo tee /etc/apt/apt.conf.d/20auto-upgrades >/dev/null <<'EOF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Download-Upgradeable-Packages "1";
APT::Periodic::AutocleanInterval "7";
APT::Periodic::Unattended-Upgrade "1";
EOF

say "private .env files"
find "$(dirname "$0")/../services" "$(dirname "$0")/../stacks" "$HOME/services" \
  -maxdepth 2 -name .env -exec chmod 600 {} + 2>/dev/null || true

say "now open a NEW ssh session, then run: $0 --confirm (undone in 5 minutes otherwise)"
