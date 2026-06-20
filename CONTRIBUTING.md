# Contributing

Thanks for considering a contribution! claude-relay is intentionally small — stdlib Python, no
dependencies — and the goal is to keep it easy to read and audit.

## Ground rules
- **No runtime dependencies.** The server is stdlib-only on purpose; please keep it that way.
- **Security first.** Anything that touches auth, the tool deny-list, rate limiting, or the bind
  address gets extra scrutiny — explain the reasoning in your PR, and add/adjust a test.
- Keep it boring and readable. Match the existing style.

## Dev setup
```bash
git clone https://github.com/dimabru/claude-relay && cd claude-relay
pip install pytest
pytest -q            # tests mock Claude, so no subscription needed
python -m py_compile server.py bin/genkey bin/revoke
./run.sh             # run locally in the foreground
```

## Pull requests
1. Open an issue first for anything non-trivial so we can agree on direction.
2. One focused change per PR. Include tests for new behavior.
3. CI (compile + pytest + shellcheck) must pass.
4. Update the README / SECURITY.md / CHANGELOG.md if behavior changes.

## Ideas that are very welcome
- More client SDKs (`clients/<lang>/`).
- A reviewed Docker option.
- Hardening improvements (with a test demonstrating them).

By contributing you agree your work is licensed under the project's [MIT License](LICENSE).
