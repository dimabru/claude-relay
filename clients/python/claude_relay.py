"""claude-relay client (stdlib only). Set CLAUDE_RELAY_URL + CLAUDE_RELAY_KEY."""
import json
import os
import urllib.request


def complete(prompt, system=None, model=None, output_format="text", timeout=170):
    base = os.environ["CLAUDE_RELAY_URL"].rstrip("/")
    key = os.environ["CLAUDE_RELAY_KEY"]
    body = json.dumps(
        {"prompt": prompt, "system": system, "model": model, "output_format": output_format}
    ).encode()
    req = urllib.request.Request(
        base + "/v1/complete", data=body, method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
            "ngrok-skip-browser-warning": "true",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.load(r)
    return data.get("result") if output_format == "json" else data.get("text")
