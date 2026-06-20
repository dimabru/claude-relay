# claude-relay

A small, secured HTTP API that runs **Claude Code headless** on a machine where you're
logged in to your Claude subscription — so any of your apps can use Claude as an LLM over
the network, **with no Anthropic API billing**, and **without being able to abuse your
account or the host**.

Stdlib Python, no dependencies. Installs as a `systemd --user` service (no root).

## Why it's safe

Three independent layers:

1. **The host can't be made to do anything.** Every call runs `claude -p` with **all tools
   denied** (`--disallowed-tools Bash Edit Write Read …`), **MCP disabled**
   (`--strict-mcp-config --mcp-config '{}'`), default permission mode, and a throwaway
   working directory. It is **never** run with `--dangerously-skip-permissions`. A caller's
   prompt can only get *text back* — it can't run bash, read your files, or hit the network.
2. **Your account can't be drained.** A global concurrency cap, per-key requests/minute and
   per-key daily limits, and a global daily cap. Over the limit → `429 Retry-After`.
3. **Only your apps get in.** Per-client bearer keys, stored **sha256-hashed** in
   `keys.json`, each labeled and individually revocable. The service binds **127.0.0.1
   only**; the internet reaches it through a tunnel (ngrok). Every request is audit-logged
   (label, model, status, duration — **never prompt content**).

No secrets live in this repo: `config.env`, `keys.json`, and your ngrok authtoken are all
gitignored; your Claude login lives on the host (`~/.claude`), never here.

## Install (any Linux host with `claude` logged in)

```sh
git clone <this-repo> ~/claude-relay && cd ~/claude-relay
./install.sh                      # creates config.env + keys.json, starts the user service
./bin/genkey my-app               # mint a key — copy the printed secret
```

Then expose it with a **permanent, free URL — no domain needed** (ngrok dev domain):

```sh
# one-time: free ngrok account
ngrok config add-authtoken <YOUR_TOKEN>
# claim your dev domain in the ngrok dashboard, e.g. abc123.ngrok-free.dev
# put it in config.env:  NGROK_DOMAIN=abc123.ngrok-free.dev
cp systemd/claude-relay-ngrok.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now claude-relay-ngrok
```

ngrok free tier: 20k requests/month, 1 GB/month, 3 endpoints — plenty for low-volume use.
(Alternative, if you already run Tailscale: `tailscale funnel <PORT>` gives a permanent
`https://<host>.<tailnet>.ts.net` URL with no extra account.)

## API

`POST /v1/complete` — `Authorization: Bearer <key>`

| field | required | notes |
|---|---|---|
| `prompt` | yes | the user prompt |
| `system` | no | system prompt |
| `model` | no | `opus` (default, best), `sonnet`, or `haiku` |
| `output_format` | no | `text` (default) → `{text}`; `json` → `{result, usage}` |

`GET /v1/models` (auth) lists the allowlist. `GET /health` (no auth) for liveness.
Errors: `401` unauthorized, `400` bad request, `413` too large, `429` rate limited
(+`Retry-After`), `502/504` upstream error/timeout.

```sh
curl -s https://abc123.ngrok-free.dev/v1/complete \
  -H "Authorization: Bearer relay_…" -H "Content-Type: application/json" \
  -d '{"system":"You are terse.","prompt":"Name 3 primary colors as a JSON array."}'
```

## Use it from an app

TypeScript (`clients/ts/claudeRelay.ts`) and Python (`clients/python/claude_relay.py`)
clients read `CLAUDE_RELAY_URL` + `CLAUDE_RELAY_KEY` from env. **Server-side only** — never
ship the key to a browser.

```ts
import { complete } from "@/lib/claudeRelay";
const colors = await complete({ system: "Output only JSON.", prompt: "3 primary colors", outputFormat: "json" });
```

## Manage keys

```sh
./bin/genkey <label> [daily_limit]   # mint (prints secret once)
./bin/revoke <label>                 # revoke — takes effect immediately (hot-reloaded)
```

## Config (`config.env`)

`PORT`, `DEFAULT_MODEL`, `ALLOWED_MODELS`, `MAX_INPUT_BYTES`, `REQ_TIMEOUT`,
`GLOBAL_CONCURRENCY`, `PER_KEY_RPM`, `PER_KEY_DAILY`, `GLOBAL_DAILY`, `NGROK_DOMAIN`.

## Note on usage limits

Calls run on **your** Claude subscription and share its usage limits with everything else
that account does. Keep the rate/daily caps conservative so a busy app can't eat your
interactive headroom.
