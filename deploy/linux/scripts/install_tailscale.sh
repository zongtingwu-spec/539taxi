#!/usr/bin/env bash
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "Run as root: sudo bash $0"
  exit 1
fi

curl -fsSL https://tailscale.com/install.sh | sh
tailscale up --hostname=539taxi
tailscale ip
tailscale status

echo "After login, disable key expiry for this server in the Tailscale admin console."

