#!/usr/bin/env bash
# Minimal usage examples. First: export RELAY_URL and KEY.
set -euo pipefail
: "${RELAY_URL:?set RELAY_URL, e.g. https://your-name.ngrok-free.dev or http://127.0.0.1:8799}"
: "${KEY:?set KEY to a secret from ./bin/genkey}"
H=(-H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -H "ngrok-skip-browser-warning: true")

echo "# health"
curl -s "$RELAY_URL/health"; echo
echo "# text completion"
curl -s "${H[@]}" -X POST "$RELAY_URL/v1/complete" \
  -d '{"system":"Be terse.","prompt":"one fun fact about octopuses"}'; echo
echo "# json output + a cheaper model"
curl -s "${H[@]}" -X POST "$RELAY_URL/v1/complete" \
  -d '{"model":"haiku","output_format":"json","prompt":"return {\"ok\": true} and nothing else"}'; echo
