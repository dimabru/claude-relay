# Security

claude-relay is built so that **a request can never make Claude act on the host**, and a leaked key
can't run away with your account. This is the threat model and how to report problems.

## Reporting a vulnerability

Please **don't** open a public issue for security problems. Use GitHub's private
**"Report a vulnerability"** (the *Security* tab of this repo), or email **dimabru@gmail.com**.
I'll respond as quickly as I can.

## Threat model

### 1. Host access / RCE via prompts
The endpoint runs Claude only as a **text completion** — every invocation includes:
- `--strict-mcp-config --mcp-config '{"mcpServers":{}}'` — no MCP tools.
- `--disallowed-tools` listing **every** built-in tool (Bash, Read, Write, Edit, Glob, Grep,
  NotebookRead, NotebookEdit, WebFetch, WebSearch, …).
- `--permission-mode default` — in headless mode any tool needing approval is auto-denied (there's
  no interactive approver).
- a throwaway working directory; and **never** `--dangerously-skip-permissions`.

Verified by `tests/test_relay.py::test_run_claude_uses_safe_flags`, and confirmed live with a canary
prompt that asked Claude to read `/etc/hostname` and create a file — nothing executed.

### 2. Account / quota abuse
- A global concurrency semaphore caps simultaneous `claude` processes.
- Per-key requests/minute and requests/day, plus a global daily cap across all keys.
- Per-request input-size cap and a timeout that kills runaways.

Over a limit → `429` with `Retry-After`.

### 3. Unauthorized access
- Per-client bearer keys, stored only as **sha256 hashes** in `keys.json` (gitignored), compared in
  constant time; revocation is immediate (the file is hot-reloaded).
- Binds to **127.0.0.1 only** — public exposure is via a tunnel you control (which can add its own
  edge auth, e.g. ngrok / Cloudflare Access).
- Audit log records label, model, status, duration, and input size — **never prompt content**.

## Operator responsibilities
- Keep `keys.json` / `config.env` readable only by you (created with `umask 077`).
- Expose it via a tunnel, not a public port-forward; don't change the bind off localhost.
- Mint **one key per consumer** so you can revoke a single app without affecting others.
- Respect the terms of the Claude account you point it at (see the README's importance note).

## Supported versions
The latest release on `main`.
