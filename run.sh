#!/usr/bin/env bash
# Run claude-relay in the foreground (no systemd) — quick testing / non-systemd hosts.
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"; cd "$DIR"
[ -f config.env ] && { set -a; . ./config.env; set +a; }
[ -f keys.json ] || { umask 077; echo "[]" > keys.json; }
mkdir -p sandbox
exec python3 server.py
