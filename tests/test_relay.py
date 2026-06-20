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
    for tool in ("Bash", "Write", "Read", "WebFetch", "NotebookRead"):
        assert tool in args, f"{tool} must be denied"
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
