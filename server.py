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
  POST /v1/fetch      Bearer <key>   {url, max_bytes?, strip?}
  GET  /v1/models     Bearer <key>
  GET  /health        (no auth)

/v1/fetch proxies an outbound page fetch through this host's (residential) IP —
for client apps hosted on datacenter IPs that retail/search sites bot-wall. It is
SSRF-guarded (private/loopback targets rejected on every redirect hop), size-capped,
and rate-limited in a separate, more generous bucket than the LLM endpoint.

Binds 127.0.0.1 only; a tunnel (ngrok) provides the public URL. Stdlib only.
"""
import gzip
import hashlib
import hmac
import ipaddress
import json
import os
import re
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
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


VERSION = "1.1.0"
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
# /v1/fetch has its own (larger) budget: one deal-check needs ~10 page fetches,
# and a fetch costs nothing subscription-wise — only bandwidth.
FETCH_CONCURRENCY = _int("FETCH_CONCURRENCY", 8)
FETCH_PER_KEY_RPM = _int("FETCH_PER_KEY_RPM", 120)
FETCH_PER_KEY_DAILY = _int("FETCH_PER_KEY_DAILY", 3000)
FETCH_GLOBAL_DAILY = _int("FETCH_GLOBAL_DAILY", 10000)
FETCH_TIMEOUT = _int("FETCH_TIMEOUT", 20)
FETCH_READ_CAP = _int("FETCH_READ_CAP", 3_000_000)      # raw bytes read off the wire
FETCH_DEFAULT_BYTES = _int("FETCH_DEFAULT_BYTES", 500_000)  # returned after strip
FETCH_MAX_BYTES = _int("FETCH_MAX_BYTES", 2_000_000)
FETCH_UA = os.environ.get(
    "FETCH_UA",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
)

# Built-in Claude Code tools we deny so the endpoint can never act on the host.
# (Anything Claude might use to run code, read/write files, or hit the network.)
#
# EVERY NAME HERE MUST EXIST IN THE INSTALLED CLI. A deny rule naming a tool the
# CLI doesn't know is a hard startup error ("matches no known tool"), so a tool
# the CLI later removes takes the whole relay down with rc=1 on every request —
# which is exactly what MultiEdit and NotebookRead did once the CLI dropped them.
# Re-check this list after a CLI upgrade.
DENY_TOOLS = [
    "Bash", "BashOutput", "KillShell", "Edit", "Write",
    "Read", "NotebookEdit", "Glob", "Grep",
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


def rate_check(label, daily_limit, rpm=None, key_daily=None, global_daily=None,
               bucket=""):
    """Return (ok, retry_after_seconds, reason). `bucket` namespaces the counters
    so /v1/fetch spends its own budget, never the LLM one."""
    now = time.time()
    rpm = rpm if rpm is not None else PER_KEY_RPM
    key_daily_default = key_daily if key_daily is not None else PER_KEY_DAILY
    global_daily = global_daily if global_daily is not None else GLOBAL_DAILY
    k = bucket + label
    total_k = bucket + "\x00total"
    with _rl_lock:
        _roll_day()
        dq = _rpm[k]
        while dq and dq[0] <= now - 60:
            dq.popleft()
        if len(dq) >= rpm:
            return False, max(1, int(60 - (now - dq[0]))), "rpm"
        if _day["per"][total_k] >= global_daily:
            return False, 3600, "global_daily"
        cap = daily_limit if daily_limit is not None else key_daily_default
        if _day["per"][k] >= cap:
            return False, 3600, "key_daily"
        dq.append(now)
        _day["per"][k] += 1
        _day["per"][total_k] += 1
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
        # Read BOTH streams. Claude Code prints its most important failures to
        # STDOUT, not stderr — "Failed to authenticate. API Error: 401 OAuth
        # access token has expired" among them. Reading stderr alone produced
        # the error body `{"error": "claude rc=1: "}`: a failure with no reason,
        # for six days, while the fix was one line of the message we discarded.
        detail = (res.stderr.strip() or res.stdout.strip() or "no output on either stream")
        return None, f"claude rc={res.returncode}: {detail[:300]}"
    out = res.stdout
    if output_format == "json":
        try:
            j = json.loads(out)
            return {"result": j.get("result", j), "usage": j.get("usage"), "raw": j}, None
        except ValueError:
            return {"result": out}, None
    return {"text": out}, None


# ---------------------------------------------------------------- proxy fetch
_fetch_sema = threading.BoundedSemaphore(FETCH_CONCURRENCY)


def _host_is_private(host):
    """True if `host` (name or literal) resolves to any non-public address."""
    host = host.strip("[]")
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return True  # unresolvable -> refuse
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            return True
        if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                or ip.is_multicast or ip.is_unspecified):
            return True
    return False


def check_fetch_url(url):
    """Return an error string, or None if the URL is safe to fetch."""
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return "bad url"
    if parsed.scheme not in ("http", "https"):
        return "only http/https"
    if not parsed.hostname:
        return "bad url"
    if _host_is_private(parsed.hostname):
        return "target not allowed"
    return None


class _GuardedRedirects(urllib.request.HTTPRedirectHandler):
    """Re-validate every redirect hop so a public URL can't bounce us internal."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        err = check_fetch_url(newurl)
        if err:
            raise urllib.error.URLError(f"redirect blocked: {err}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_opener = urllib.request.build_opener(_GuardedRedirects())

# Drop page bulk that carries no signal for scraping clients; keep JSON-LD.
_STRIP_RES = [
    re.compile(r"<script(?![^>]*application/ld\+json)[^>]*>[\s\S]*?</script>", re.I),
    re.compile(r"<style[^>]*>[\s\S]*?</style>", re.I),
    re.compile(r"<svg[^>]*>[\s\S]*?</svg>", re.I),
    re.compile(r"<!--[\s\S]*?-->"),
]


def strip_html(html):
    for rx in _STRIP_RES:
        html = rx.sub(" ", html)
    return re.sub(r"[ \t\r\f\v]+", " ", html)


def proxy_fetch(url, max_bytes, strip):
    """Fetch `url` from this host. Returns (payload, http_error_code_or_None)."""
    req = urllib.request.Request(url, headers={
        "User-Agent": FETCH_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "he-IL,he;q=0.9,en-US;q=0.8,en;q=0.7",
        "Accept-Encoding": "gzip",
    })
    try:
        with _opener.open(req, timeout=FETCH_TIMEOUT) as res:
            raw = res.read(FETCH_READ_CAP)
            status, final_url = res.status, res.url
    except urllib.error.HTTPError as e:
        raw = e.read(FETCH_READ_CAP) if e.fp else b""
        status, final_url = e.code, e.url or url
    except (urllib.error.URLError, socket.timeout, ConnectionError, OSError) as e:
        return {"ok": False, "error": str(getattr(e, "reason", e))[:200]}, None
    if raw[:2] == b"\x1f\x8b":
        try:
            raw = gzip.decompress(raw)
        except OSError:
            pass
    html = raw.decode("utf-8", errors="replace")
    if strip:
        html = strip_html(html)
    truncated = len(html) > max_bytes
    return {
        "ok": 200 <= status < 300,
        "status": status,
        "final_url": final_url,
        "truncated": truncated,
        "html": html[:max_bytes],
    }, None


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
        if self.path.startswith("/health"):
            base = {"ok": True, "service": "claude-relay", "version": VERSION}
            # Plain /health is a liveness check: it says the process is up, and
            # NOTHING about whether Claude actually answers. That distinction is
            # not academic — this endpoint stayed green through a six-day outage
            # in which every single completion failed on an expired OAuth token,
            # because it never invokes claude.
            #
            # /health?deep=1 does invoke it, with the smallest possible prompt,
            # so a watchdog can tell "the port is open" from "the service works".
            # Opt-in, because each call spends a real invocation.
            if "deep=1" not in (urllib.parse.urlparse(self.path).query or ""):
                return self._send(200, base)
            payload, err = run_claude(None, "Reply with exactly: OK", DEFAULT_MODEL, "text")
            if err:
                return self._send(503, {**base, "ok": False, "deep": False, "error": err})
            text = (payload or {}).get("text", "") if isinstance(payload, dict) else str(payload or "")
            return self._send(200, {**base, "deep": True, "reply": text.strip()[:40]})
        if self.path == "/v1/models":
            if not auth(self.headers):
                return self._send(401, {"error": "unauthorized"})
            return self._send(200, {"default": DEFAULT_MODEL, "allowed": sorted(ALLOWED_MODELS)})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if self.path == "/v1/fetch":
            return self._do_fetch()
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

    def _do_fetch(self):
        key = auth(self.headers)
        if not key:
            return self._send(401, {"error": "unauthorized"})
        label = key["label"]

        try:
            n = int(self.headers.get("Content-Length", 0))
        except ValueError:
            n = 0
        if n > 10_000:
            return self._send(413, {"error": "request too large"})
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return self._send(400, {"error": "bad json"})

        url = str(body.get("url", "")).strip()
        err = check_fetch_url(url)
        if err:
            audit(label, "fetch", "400:" + err.replace(" ", "_"), 0, n, "html")
            return self._send(400, {"error": err})
        try:
            max_bytes = min(int(body.get("max_bytes", FETCH_DEFAULT_BYTES)), FETCH_MAX_BYTES)
        except (TypeError, ValueError):
            max_bytes = FETCH_DEFAULT_BYTES
        strip = bool(body.get("strip", True))

        # daily_limit in keys.json only governs the LLM budget; fetch uses its own caps.
        ok, retry, reason = rate_check(
            label, None, rpm=FETCH_PER_KEY_RPM, key_daily=FETCH_PER_KEY_DAILY,
            global_daily=FETCH_GLOBAL_DAILY, bucket="fetch\x00")
        if not ok:
            audit(label, "fetch", "429:" + reason, 0, n, "html")
            return self._send(429, {"error": "rate limited", "reason": reason},
                              {"Retry-After": str(retry)})

        if not _fetch_sema.acquire(blocking=False):
            audit(label, "fetch", "429:busy", 0, n, "html")
            return self._send(429, {"error": "server busy, retry shortly"}, {"Retry-After": "2"})
        t0 = time.time()
        try:
            payload, _ = proxy_fetch(url, max_bytes, strip)
        except Exception as e:  # noqa: BLE001
            audit(label, "fetch", "502", int((time.time() - t0) * 1000), n, "html")
            return self._send(502, {"error": str(e)[:200]})
        finally:
            _fetch_sema.release()

        dur = int((time.time() - t0) * 1000)
        host = urllib.parse.urlsplit(url).hostname or "?"
        audit(label, f"fetch:{host}", str(payload.get("status", "err")), dur, n, "html")
        self._send(200, {"duration_ms": dur, **payload})


def main():
    os.makedirs(SANDBOX_DIR, exist_ok=True)
    print(f"claude-relay on 127.0.0.1:{PORT} (models={sorted(ALLOWED_MODELS)}, "
          f"concurrency={GLOBAL_CONCURRENCY})", flush=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
