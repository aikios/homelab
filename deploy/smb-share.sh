#!/usr/bin/env bash
# Share this user's home folder over SMB, on the tailnet only. Safe to re-run.
# Set the share's password (separate from the login one) with: sudo smbpasswd -a "$USER"
set -euo pipefail
command -v smbd >/dev/null || sudo apt-get install -y samba
tmp=$(mktemp); trap 'rm -f "$tmp"' EXIT
sed -e "s|%%HOST%%|$(hostname)|" -e "s|%%HOME%%|$HOME|" -e "s|%%DEPLOY_USER%%|$USER|" \
  "$(dirname "$0")/smb-share.conf" >"$tmp"
testparm -s "$tmp" >/dev/null
sudo install -m 644 "$tmp" /etc/samba/smb.conf
sudo systemctl disable --now nmbd samba-ad-dc winbind 2>/dev/null || true
sudo systemctl enable --quiet smbd
sudo systemctl restart smbd
