#!/usr/bin/env bash
# Deploy the openhome integration into a Home Assistant config directory.
#
# Usage:
#   scripts/deploy_to_ha.sh <HA_CONFIG_DIR> [target-ha-host]
#
# Without a host it copies locally; with a host it rsynces over ssh
# (adjust the user as needed, e.g. homeassistant@<HA_HOST_IP>).
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TARGET="${1:?Usage: deploy_to_ha.sh <HA_CONFIG_DIR> [user@host]}"
HOST="${2:-}"

SRC="$REPO_DIR/custom_components/openhome/"

# Make sure the bundled inventory is inside the package (HA only deploys
# custom_components/openhome/**). build_inventory.py writes it to
# <repo>/devices/inventory.yaml — copy it into the package as well.
if [[ -f "$REPO_DIR/devices/inventory.yaml" ]]; then
  mkdir -p "$SRC/devices"
  cp "$REPO_DIR/devices/inventory.yaml" "$SRC/devices/inventory.yaml"
  echo "==> inventory.yaml synced into custom_components/openhome/devices/"
else
  echo "NOTE: devices/inventory.yaml missing - optional; the integration" >&2
  echo "      discovers devices by scanning the subnet at setup instead." >&2
fi

# Quick sanity: byte-compile everything before deploying
python3 -m compileall -q "$SRC" || { echo "compileall failed" >&2; exit 1; }

if [[ -z "$HOST" ]]; then
  mkdir -p "$TARGET/custom_components"
  rsync -a --delete "$SRC" "$TARGET/custom_components/openhome/"
  echo "==> deployed to $TARGET/custom_components/openhome/"
else
  ssh "$HOST" "mkdir -p '$TARGET/custom_components'"
  rsync -a --delete -e ssh "$SRC" "$HOST:$TARGET/custom_components/openhome/"
  echo "==> deployed to $HOST:$TARGET/custom_components/openhome/"
fi

echo "==> Done. Restart Home Assistant, then add 'OpenHome (Local)' via the UI."