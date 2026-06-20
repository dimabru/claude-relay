#!/usr/bin/env python3
"""
claude-relay — a secured HTTP wrapper around headless Claude Code.

Lets any saas app use Claude as an LLM over the network, running on the host's
Claude Code subscription (no Anthropic API billing), without ever being able to
abuse the account or the host:

  - tools are hard-disabled, so a prompt can never make Claude run bash / touch
    files on this machine (pure text in -> text out);
  - per-client bearer keys (sha256-hashed at rest, hot-reloaded, revocable);
  - per-key + global rate limits and a concurrency cap protect the subscription.

  POST /v1/complete   Bearer <key>   {prompt, system?, model?, output_format?}
  GET  /v1/models     Bearer <key>
  GET  /health        (no auth)

Binds 127.0.0.1 only; a tunnel (ngrok) provides the public URL. Stdlib only.
"""
import hashlib
import hmac
import json
import os
import subprocess
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ---------------------------------------------------------------- config (env)
HOME = os.path.expanduser("~")
RELAY_DIR = os.environ.get("RELAY_DIR", os.path.join(HOME, "claude-relay"))


def _int(name, default):
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


VERSION = "1.0.1"
PORT = _int("PORT", 8799)
CLAUDE_BIN = os.environ.get("CLAUDE_BIN", os.path.join(HOME, ".local/bin/claude"))
KEYS_FILE = os.environ.get("KEYS_FILE", os.path.join(RELAY_DIR, "keys.json"))
LOG_FILE = os.environ.get("LOG_FILE", os.path.join(RELAY_DIR, "relay.log"))
SANDBOX_DIR = os.environ.get("SANDBOX_DIR", os.path.join(RELAY_DIR, "sandbox"))
DEFAULT_MODEL = os.environ.get("DEFAULT_MODEL", "opus")
ALLOWED_MODELS = set(
    m.strip() for m in os.environ.get("ALLOWED_MODELS", "opus,sonnet,haiku").split(",") if m.strip()
)
MAX_INPUT_BYTES = _int("MAX_INPUT_BYTES", 200_000)
REQ_TIMEOUT = _int("REQ_TIMEOUT", 180)
REQ_TIMEOUT_CAP = _int("REQ_TIMEOUT_CAP", 300)
GLOBAL_CONCURRENCY = _int("GLOBAL_CONCURRENCY", 3)
PER_KEY_RPM = _int("PER_KEY_RPM", 30)
PER_KEY_DAILY = _int("PER_KEY_DAILY", 1000)
GLOBAL_DAILY = _int("GLOBAL_DAILY", 3000)

# Built-in Claude Code tools we deny so the endpoint can never act on the host.
# (Anything Claude might use to run code, read/write files, or hit the network.)
DENY_TOOLS = [
    "Bash", "BashOutput", "KillShell", "Edit", "MultiEdit", "Write",
    "Read", "NotebookEdit", "NotebookRead", "Glob", "Grep",
    "WebFetch", "WebSearch", "Task", "Agent", "TodoWrite", "ExitPlanMode",
]

_sema = threading.BoundedSemaphore(GLOBAL_CONCURRENCY)

# ------------------------------------------------------------------- key store
_keys_lock = threading.Lock()
_keys_cache = {"mtime": 0.0, "by_hash": {}}


def load_keys():
    """Return {sha256_hex: {label, daily_limit?}}, hot-reloading on file change."""
    try:
        st = os.stat(KEYS_FILE)
    except FileNotFoundError:
        return {}
    with _keys_lock:
        if st.st_mtime != _keys_cache["mtime"]:
            try:
                rows = json.load(open(KEYS_FILE))
                _keys_cache["by_hash"] = {
                    r["sha256"]: {"label": r.get("label", "?"), "daily_limit": r.get("daily_limit")}
                    for r in rows if r.get("sha256")
                }
                _keys_cache["mtime"] = st.st_mtime
            except (ValueError, KeyError, OSError):
                pass  # keep the last good cache on a malformed write
        return _keys_cache["by_hash"]


def auth(headers):
    """Return the matching key record (with 'label') or None — constant-time."""
    h = headers.get("Authorization", "")
    if not h.startswith("Bearer "):
        return None
    presented = hashlib.sha256(h[7:].encode()).hexdigest()
    match = None
    for sha, rec in load_keys().items():  # compare against all -> no early-exit leak
        if hmac.compare_digest(presented, sha):
            match = {"label": rec["label"], "daily_limit": rec.get("daily_limit")}
    return match


# ---------------------------------------------------------------- rate limiting
_rl_lock = threading.Lock()
_rpm = defaultdict(deque)          # label -> deque[timestamps] within the last 60s
_day = {"date": "", "per": defaultdict(int), "total": 0}


def _roll_day():
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if _day["date"] != today:
        _day["date"] = today
        _day["per"] = defaultdict(int)
        _day["total"] = 0


def rate_check(label, daily_limit):
    """Return (ok, retry_after_seconds, reason)."""
    now = time.time()
    with _rl_lock:
        _roll_day()
        dq = _rpm[label]
        while dq and dq[0] <= now - 60:
            dq.popleft()
        if len(dq) >= PER_KEY_RPM:
            return False, max(1, int(60 - (now - dq[0]))), "rpm"
        if _day["total"] >= GLOBAL_DAILY:
            return False, 3600, "global_daily"
        cap = daily_limit if daily_limit is not None else PER_KEY_DAILY
        if _day["per"][label] >= cap:
            return False, 3600, "key_daily"
        dq.append(now)
        _day["per"][label] += 1
        _day["total"] += 1
        return True, 0, ""


# --------------------------------------------------------------------- claude
def run_claude(system, prompt, model, output_format):
    """Run headless Claude with all tools denied. Returns (payload, err)."""
    args = [
        CLAUDE_BIN, "-p",
        "--model", model,
        "--output-format", output_format,
        "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
        "--disallowed-tools", *DENY_TOOLS,
        "--permission-mode", "default",
        "--setting-sources", "user",
    ]
    if system:
        # '=' form binds the value, so a system prompt starting with '-' stays safe.
        args.append(f"--system-prompt={system}")
    # End-of-options separator: a prompt starting with '-' (e.g. "--continue" or
    # "--dangerously-skip-permissions") is treated as TEXT, never parsed as a flag.
    args += ["--", prompt]
    res = subprocess.run(
        args, capture_output=True, text=True,
        timeout=min(REQ_TIMEOUT, REQ_TIMEOUT_CAP), cwd=SANDBOX_DIR,
    )
    if res.returncode != 0:
        return None, f"claude rc={res.returncode}: {res.stderr.strip()[:300]}"
    out = res.stdout
    if output_format == "json":
        try:
            j = json.loads(out)
            return {"result": j.get("result", j), "usage": j.get("usage"), "raw": j}, None
        except ValueError:
            return {"result": out}, None
    return {"text": out}, None


# ---------------------------------------------------------------------- server
def audit(label, model, status, dur_ms, size, fmt):
    line = (f'{datetime.now(timezone.utc).isoformat()} label={label} model={model} '
            f'fmt={fmt} status={status} dur_ms={dur_ms} in_bytes={size}\n')
    try:
        with open(LOG_FILE, "a") as f:
            f.write(line)
    except OSError:
        pass


class Handler(BaseHTTPRequestHandler):
    server_version = "claude-relay"

    def log_message(self, *a):
        pass

    def _send(self, code, obj, extra_headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        if self.path == "/health":
            return self._send(200, {"ok": True, "service": "claude-relay", "version": VERSION})
        if self.path == "/v1/models":
            if not auth(self.headers):
                return self._send(401, {"error": "unauthorized"})
            return self._send(200, {"default": DEFAULT_MODEL, "allowed": sorted(ALLOWED_MODELS)})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if self.path != "/v1/complete":
            return self._send(404, {"error": "not found"})
        key = auth(self.headers)
        if not key:
            return self._send(401, {"error": "unauthorized"})
        label = key["label"]

        try:
            n = int(self.headers.get("Content-Length", 0))
        except ValueError:
            n = 0
        if n > MAX_INPUT_BYTES:
            return self._send(413, {"error": "request too large"})
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return self._send(400, {"error": "bad json"})

        prompt = str(body.get("prompt", "")).strip()
        system = str(body.get("system", "")).strip()
        if not prompt:
            return self._send(400, {"error": "prompt required"})
        if len(prompt.encode()) + len(system.encode()) > MAX_INPUT_BYTES:
            return self._send(413, {"error": "prompt+system too large"})
        model = body.get("model") or DEFAULT_MODEL
        if model not in ALLOWED_MODELS:
            return self._send(400, {"error": f"model not allowed; pick {sorted(ALLOWED_MODELS)}"})
        fmt = body.get("output_format", "text")
        if fmt not in ("text", "json"):
            return self._send(400, {"error": "output_format must be text or json"})

        ok, retry, reason = rate_check(label, key["daily_limit"])
        if not ok:
            audit(label, model, "429:" + reason, 0, n, fmt)
            return self._send(429, {"error": "rate limited", "reason": reason},
                              {"Retry-After": str(retry)})

        if not _sema.acquire(blocking=False):
            audit(label, model, "429:busy", 0, n, fmt)
            return self._send(429, {"error": "server busy, retry shortly"}, {"Retry-After": "5"})
        t0 = time.time()
        try:
            payload, err = run_claude(system, prompt, model, fmt)
        except subprocess.TimeoutExpired:
            audit(label, model, "504", int((time.time() - t0) * 1000), n, fmt)
            return self._send(504, {"error": "claude timeout"})
        except Exception as e:  # noqa: BLE001
            audit(label, model, "502", int((time.time() - t0) * 1000), n, fmt)
            return self._send(502, {"error": str(e)[:200]})
        finally:
            _sema.release()

        dur = int((time.time() - t0) * 1000)
        if err:
            audit(label, model, "502", dur, n, fmt)
            return self._send(502, {"error": err})
        audit(label, model, "200", dur, n, fmt)
        self._send(200, {"ok": True, "model": model, "duration_ms": dur, **payload})


def main():
    os.makedirs(SANDBOX_DIR, exist_ok=True)
    print(f"claude-relay on 127.0.0.1:{PORT} (models={sorted(ALLOWED_MODELS)}, "
          f"concurrency={GLOBAL_CONCURRENCY})", flush=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
