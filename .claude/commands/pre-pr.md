---
description: Run every check CI runs, plus a secret scan, before opening a PR
---

Prepare this branch for a pull request. Do these in order and stop at the first failure:

1. `git status` — confirm you are NOT on `main` and list what changed. Flag any file that looks like
   a secret, database, or log (`.env`, `*.db`, `*.log`, `*secret*`, `*.pem`, `*.key`).
2. `.\.venv\Scripts\ruff.exe format` then `.\.venv\Scripts\ruff.exe check` — fix what is fixable.
3. `.\.venv\Scripts\python.exe -m pytest -q` — all tests must pass. Say how many passed.
4. `python .claude/hooks/block_secrets.py --scan` — must print "No secrets found."
5. Review the diff against the rubric in CLAUDE.md (per-user isolation, no deprecated Spotify
   endpoints, OAuth state check, no duplicate notifications, no side effects in tests or dry-runs).
6. If the change touches PLAN.md/STATUS.md topics, check those docs were updated and stay public-safe
   (the repo is public: no personal details, keys, or local paths).

Report a short pass/fail checklist. Do not commit or push; the user decides that.
