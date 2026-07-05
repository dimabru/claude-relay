# Changelog

All notable changes to this project are documented here. Format based on
[Keep a Changelog](https://keepachangelog.com/); this project uses [SemVer](https://semver.org/).

## [1.1.0] — 2026-07-05
### Added
- **`POST /v1/fetch` — proxy an outbound page fetch through the relay host's IP.** For client
  apps hosted on datacenter IPs (Vercel etc.) that retail/search sites bot-wall: the relay host's
  residential IP fetches the page and returns the HTML. `{url, max_bytes?, strip?}` →
  `{ok, status, final_url, truncated, html}`. Same bearer keys as `/v1/complete`, but a separate
  (larger) rate bucket (`FETCH_PER_KEY_RPM`/`FETCH_PER_KEY_DAILY`/`FETCH_GLOBAL_DAILY`) and its
  own concurrency cap, so page fetches never spend the LLM budget. SSRF-guarded: http/https only,
  targets resolving to private/loopback/link-local/reserved addresses are rejected, and every
  redirect hop is re-validated. Response HTML is size-capped; `strip` (default on) drops
  scripts/styles/svg/comments while preserving JSON-LD. Tests included.

## [1.0.1] — 2026-06-20
### Security
- **Fix argument-injection via the `prompt` / `system` fields.** The prompt was passed as a
  positional CLI argument, so a value like `--continue` (hijack the prior conversation — breaks
  single-turn isolation) or `--dangerously-skip-permissions` (re-enable all tools) could be parsed
  by Claude Code as a *flag*. Prompts now go after a `--` end-of-options separator and the system
  prompt is bound with `--system-prompt=<value>`, so caller input can never be read as a flag.
  Added regression tests.

## [1.0.0] — 2026-06-20
First public release.

### Added
- `POST /v1/complete` (system + user prompt, optional model, `text`/`json` output), `GET /v1/models`,
  `GET /health`.
- Security: all tools + MCP disabled per call (no host access), per-client sha256-hashed revocable
  keys with hot-reload, global concurrency cap, per-key + global rate/daily limits, input-size cap,
  audit log (no prompt content), localhost-only bind.
- `bin/genkey` / `bin/revoke`, `install.sh` (systemd `--user`, path-independent), `run.sh`
  (foreground), ngrok dev-domain ingress unit.
- TypeScript + Python clients.
- Tests (mock Claude — no subscription needed) and CI.
