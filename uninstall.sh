#!/usr/bin/env bash
# Remove the claude-relay user services. Leaves config.env / keys.json / logs in place.
set -euo pipefail
export XDG_RUNTIME_DIR="/run/user/$(id -u)"
for s in claude-relay-ngrok claude-relay; do
  systemctl --user disable --now "$s" 2>/dev/null || true
  rm -f "$HOME/.config/systemd/user/$s.service"
done
systemctl --user daemon-reload 2>/dev/null || true
echo "claude-relay services removed. (config.env, keys.json, logs untouched.)"
