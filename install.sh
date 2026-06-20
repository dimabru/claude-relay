#!/usr/bin/env bash
# Install claude-relay as a systemd USER service (no root). Works from any clone path.
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"

echo "== claude-relay install =="
command -v python3 >/dev/null || { echo "ERROR: python3 required"; exit 1; }
command -v claude >/dev/null || [ -x "$HOME/.local/bin/claude" ] \
  || echo "WARN: 'claude' not found — log in with Claude Code on this host first (https://claude.com/claude-code)."

[ -f config.env ] || { cp config.example.env config.env; echo "created config.env (review it)"; }
if [ ! -f keys.json ]; then ( umask 077; echo "[]" > keys.json ); echo "created empty keys.json"; fi
mkdir -p sandbox
chmod +x bin/genkey bin/revoke run.sh 2>/dev/null || true

# linger: the user service runs without an active login and survives reboot
loginctl enable-linger "$USER" >/dev/null 2>&1 \
  || echo "NOTE: enable-linger failed — run: sudo loginctl enable-linger $USER"

# generate a unit pinned to THIS directory, so it works wherever you cloned it
UNIT_DIR="$HOME/.config/systemd/user"; mkdir -p "$UNIT_DIR"
cat > "$UNIT_DIR/claude-relay.service" <<EOF
[Unit]
Description=claude-relay (secured headless Claude HTTP API)
After=network-online.target

[Service]
WorkingDirectory=$DIR
EnvironmentFile=$DIR/config.env
ExecStart=/usr/bin/python3 $DIR/server.py
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
EOF

export XDG_RUNTIME_DIR="/run/user/$(id -u)"
systemctl --user daemon-reload
systemctl --user enable --now claude-relay
sleep 1
PORT="$(grep -E '^PORT=' config.env | cut -d= -f2)"; PORT="${PORT:-8799}"
curl -fsS "http://127.0.0.1:${PORT}/health" >/dev/null && echo "✓ relay healthy on 127.0.0.1:${PORT}"

cat <<EOF

Next:
  1) Mint a key (store the secret it prints):   ./bin/genkey my-app
  2) Give it a public URL — see the README "Expose it" section (free permanent ngrok
     dev domain, or Tailscale Funnel). The service stays bound to localhost; the tunnel
     is the only way in.
  3) Call it:
       curl -H "Authorization: Bearer <key>" -H "Content-Type: application/json" \\
            -d '{"prompt":"hello"}' http://127.0.0.1:${PORT}/v1/complete
EOF
