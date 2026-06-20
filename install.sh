#!/usr/bin/env bash
# Install claude-relay as a systemd USER service (no root). Idempotent.
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"

echo "== claude-relay install =="
command -v python3 >/dev/null || { echo "ERROR: python3 required"; exit 1; }
[ -x "$HOME/.local/bin/claude" ] || command -v claude >/dev/null \
  || echo "WARN: 'claude' not found — log in with Claude Code on this host first."

[ -f config.env ] || { cp config.example.env config.env; echo "created config.env (review it)"; }
if [ ! -f keys.json ]; then ( umask 077; echo "[]" > keys.json ); echo "created empty keys.json"; fi
mkdir -p sandbox
chmod +x bin/genkey bin/revoke 2>/dev/null || true

# linger: user service runs without an active login and survives reboot
loginctl enable-linger "$USER" >/dev/null 2>&1 \
  || echo "NOTE: enable-linger failed — run: sudo loginctl enable-linger $USER"

mkdir -p "$HOME/.config/systemd/user"
cp systemd/claude-relay.service "$HOME/.config/systemd/user/"
export XDG_RUNTIME_DIR="/run/user/$(id -u)"
systemctl --user daemon-reload
systemctl --user enable --now claude-relay
sleep 1
PORT="$(grep -E '^PORT=' config.env | cut -d= -f2)"; PORT="${PORT:-8799}"
curl -fsS "http://127.0.0.1:${PORT}/health" >/dev/null && echo "relay healthy on 127.0.0.1:${PORT}"

cat <<EOF

Next steps:
  1) Mint a per-app key (store the printed secret):   ./bin/genkey <app-name>
  2) Public URL via ngrok (free, permanent dev domain):
       - create a free ngrok account, then:  ngrok config add-authtoken <TOKEN>
       - claim your dev domain in the dashboard, put it in config.env (NGROK_DOMAIN=...)
       - cp systemd/claude-relay-ngrok.service ~/.config/systemd/user/
         systemctl --user daemon-reload && systemctl --user enable --now claude-relay-ngrok
EOF
