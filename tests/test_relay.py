"""Unit + integration tests for claude-relay. Claude is mocked, so no subscription
or network is needed — these run in CI."""
import hashlib
import json
import threading
import urllib.error
import urllib.request
from collections import defaultdict

import pytest

import server


@pytest.fixture
def app_key(tmp_path, monkeypatch):
    secret = "relay_unit_test_secret"
    sha = hashlib.sha256(secret.encode()).hexdigest()
    f = tmp_path / "keys.json"
    f.write_text(json.dumps([{"label": "app", "sha256": sha, "daily_limit": 50}]))
    monkeypatch.setattr(server, "KEYS_FILE", str(f))
    server._keys_cache.update({"mtime": 0.0, "by_hash": {}})  # force reload
    return secret


def test_auth_accepts_valid_and_rejects_invalid(app_key):
    assert server.auth({"Authorization": f"Bearer {app_key}"})["label"] == "app"
    assert server.auth({"Authorization": "Bearer nope"}) is None
    assert server.auth({}) is None


def test_rate_check_rpm(monkeypatch):
    monkeypatch.setattr(server, "PER_KEY_RPM", 2)
    server._rpm.clear()
    server._day.update({"date": "", "per": defaultdict(int), "total": 0})
    assert server.rate_check("k", None)[0] is True
    assert server.rate_check("k", None)[0] is True
    ok, retry, reason = server.rate_check("k", None)
    assert ok is False and reason == "rpm" and retry >= 1


def test_run_claude_uses_safe_flags(monkeypatch):
    seen = {}

    class _Res:
        returncode = 0
        stdout = "hello"
        stderr = ""

    def fake_run(args, **kw):
        seen["args"] = args
        return _Res()

    monkeypatch.setattr(server.subprocess, "run", fake_run)
    payload, err = server.run_claude("sys", "hi", "opus", "text")
    args = seen["args"]
    assert err is None and payload == {"text": "hello"}
    assert "--disallowed-tools" in args and "--strict-mcp-config" in args and "--mcp-config" in args
    # The dangerous capabilities, all of which the installed CLI still has.
    # NotebookRead and MultiEdit used to be asserted here and were REMOVED on
    # purpose: the CLI dropped those tools, and naming a tool it does not know
    # is a hard startup error that took the relay down entirely. A deny list may
    # only contain names the CLI actually accepts, so this test asserts the
    # capability set, never a frozen historical list.
    for tool in ("Bash", "Write", "Read", "Edit", "WebFetch", "WebSearch", "Task"):
        assert tool in args, f"{tool} must be denied"
    assert set(server.DENY_TOOLS) == set(args[args.index("--disallowed-tools") + 1 : args.index("--permission-mode")]), \
        "every DENY_TOOLS entry must reach the CLI"
    assert "--dangerously-skip-permissions" not in args
    assert args[-2:] == ["--", "hi"]          # prompt is a positional after end-of-options
    assert "--system-prompt=sys" in args      # system value bound with '='


def test_prompt_with_leading_dashes_is_text_not_a_flag(monkeypatch):
    """A prompt that looks like a CLI flag must reach Claude as text, never be parsed."""
    seen = {}

    class _Res:
        returncode = 0
        stdout = "x"
        stderr = ""

    def fake_run(args, **kw):
        seen["args"] = args
        return _Res()

    monkeypatch.setattr(server.subprocess, "run", fake_run)
    server.run_claude("", "--dangerously-skip-permissions", "opus", "text")
    args = seen["args"]
    i = args.index("--")
    assert args[i + 1:] == ["--dangerously-skip-permissions"]   # only the prompt follows '--'
    assert "--dangerously-skip-permissions" not in args[:i]     # never seen as a flag


@pytest.fixture
def live(app_key, monkeypatch):
    monkeypatch.setattr(server, "run_claude", lambda s, p, m, f: ({"text": "ok"}, None))
    srv = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield port, app_key
    srv.shutdown()


def _post(port, body, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/v1/complete",
        data=json.dumps(body).encode(), method="POST", headers=headers,
    )
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, None


def test_http_auth_and_validation(live):
    port, key = live
    assert _post(port, {"prompt": "hi"})[0] == 401          # no key
    status, data = _post(port, {"prompt": "hi"}, key)
    assert status == 200 and data["text"] == "ok"
    assert _post(port, {}, key)[0] == 400                   # missing prompt
    assert _post(port, {"prompt": "hi", "model": "gpt-4"}, key)[0] == 400  # model not allowed


def test_health_no_auth(live):
    port, _ = live
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/health") as r:
        body = json.load(r)
    assert body["ok"] is True and body["version"] == server.VERSION


def test_fetch_url_guard_blocks_non_public_targets():
    for bad in [
        "http://127.0.0.1/x", "http://localhost/x", "http://10.0.0.5/x",
        "http://192.168.1.1/x", "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/x", "file:///etc/passwd", "ftp://example.com/x", "not a url",
    ]:
        assert server.check_fetch_url(bad) is not None, bad


def test_fetch_redirect_guard_blocks_private_hop():
    h = server._GuardedRedirects()
    req = urllib.request.Request("https://example.com/")
    ok = h.redirect_request(req, None, 302, "Found", {}, "https://example.org/next")
    assert ok is not None and ok.full_url == "https://example.org/next"
    with pytest.raises(urllib.error.URLError):
        h.redirect_request(req, None, 302, "Found", {}, "http://127.0.0.1:8799/health")


def test_fetch_rate_bucket_is_separate_from_llm_bucket(monkeypatch):
    monkeypatch.setattr(server, "PER_KEY_RPM", 1)
    server._rpm.clear()
    server._day.update({"date": "", "per": defaultdict(int), "total": 0})
    assert server.rate_check("k2", None)[0] is True
    assert server.rate_check("k2", None)[0] is False  # LLM bucket exhausted
    # fetch bucket unaffected by the LLM bucket's rpm
    ok, _, _ = server.rate_check("k2", None, rpm=5, key_daily=10,
                                 global_daily=10, bucket="fetch\x00")
    assert ok is True


def test_strip_html_keeps_ld_json_drops_scripts():
    html = ('<script>var x=1;</script>'
            '<script type="application/ld+json">{"@type":"Product"}</script>'
            '<style>.a{}</style><p>hello   world</p>')
    out = server.strip_html(html)
    assert '"@type":"Product"' in out
    assert "var x=1" not in out and ".a{}" not in out
    assert "hello world" in out
