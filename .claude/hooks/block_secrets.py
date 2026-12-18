#!/usr/bin/env python3
"""PreToolUse hook: block `git commit` / `git push` when secrets would leave the machine.

Claude Code runs this before every Bash/PowerShell command and passes the tool call as JSON on
stdin. Exit code 2 blocks the command and shows stderr to the agent; exit 0 lets it through.
It reads only what it needs, never prints a secret value (only the file and the rule that
matched), and fails closed for commits/pushes: if it cannot inspect the repository, it blocks.
A payload it cannot parse, or any other command, is allowed so unrelated tools are never broken.
Known limit: this guards git commit/push; it cannot stop other ways of exfiltrating a file.

Because the hook runs *before* the command, `git add -A; git commit` in one command has not
staged anything yet. So a commit scans the whole working tree against HEAD (staged, unstaged and
untracked-but-not-ignored files), not just the index.

Manual use:  python .claude/hooks/block_secrets.py --scan
"""

from __future__ import annotations

import fnmatch
import json
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

GitFn = Callable[[list[str]], tuple[int, str]]

# Files that must never be committed, matched on the path and on the file name.
FORBIDDEN_NAME_GLOBS = [
    ".env",
    ".env.*",  # .env.production, .env.dev ... (.env.example is allowed, see below)
    "*.db",
    "*.sqlite",
    "*.pem",
    "*.key",
    "*.pfx",
    "*.p12",
    # credential-looking data files; *.py/*.md are deliberately excluded (block_secrets.py is code)
    *[
        f"*{word}*.{ext}"
        for word in ("secret", "credential")
        for ext in ("txt", "json", "yaml", "yml", "toml", "ini")
    ],
    "*.local.md",
]
ALLOWED_NAMES = {".env.example", ".env.sample", ".env.template"}
FORBIDDEN_DIR_PREFIXES = [".venv/"]

URL_WITH_PASSWORD = re.compile(r"[a-z][a-z0-9+.\-]*://[^/\s:@]+:([^/\s:@]{4,})@", re.IGNORECASE)

# Well-known credential shapes. (rule name, pattern)
PATTERNS = [
    ("anthropic-api-key", re.compile(r"sk-ant-[A-Za-z0-9_\-]{20,}")),
    ("aws-access-key-id", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github-token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b")),
    ("password-in-url", URL_WITH_PASSWORD),  # e.g. a DATABASE_URL with credentials
    ("private-key-block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |)PRIVATE KEY-----")),
    (
        "long-quoted-secret-assignment",
        re.compile(
            r"""(?i)\b(?:api[_-]?key|secret|token|passw(?:or)?d)\b\s*[:=]\s*['"]([A-Za-z0-9_\-/+=.]{32,})['"]"""
        ),
    ),
]
PLACEHOLDER_HINTS = ("example", "changeme", "change-me", "placeholder", "your", "xxxx", "<", "test-key")
UNSCANNABLE = "\x00unscannable\x00"  # sentinel line for files we could not read

SECRET_NAME = re.compile(r"(?:KEY|SECRET|TOKEN|PASSWORD)$", re.IGNORECASE)
MIN_ENV_SECRET_LEN = 12  # shorter values (true, 8000, ...) would match innocent text

COMMIT_RE = re.compile(r"\bgit\b[^|;&\n]*?\bcommit\b")
PUSH_RE = re.compile(r"\bgit\b[^|;&\n]*?\bpush\b")
FORCE_ADD_RE = re.compile(r"\bgit\b[^|;&\n]*?\badd\b[^|;&\n]*?(?:\s-[a-zA-Z]*f\b|\s--force\b)")


def command_kind(command: str) -> str | None:
    """'commit', 'push', or None when the command is not a gate. Force-add is always a gate."""
    if FORCE_ADD_RE.search(command):
        return "force-add"
    if COMMIT_RE.search(command):
        return "commit"
    if PUSH_RE.search(command):
        return "push"
    return None


def forbidden_paths(paths: list[str]) -> list[str]:
    bad = []
    for p in paths:
        norm = p.replace("\\", "/")
        name = norm.rsplit("/", 1)[-1]
        if name in ALLOWED_NAMES:
            continue
        if any(norm.startswith(d) or f"/{d}" in norm for d in FORBIDDEN_DIR_PREFIXES) or any(
            fnmatch.fnmatch(name, g) for g in FORBIDDEN_NAME_GLOBS
        ):
            bad.append(p)
    return bad


def load_env_secrets(env_path: Path) -> list[str]:
    """Values of secret-looking variables in the local .env, so an exact leak is always caught."""
    try:
        text = env_path.read_text(encoding="utf-8-sig")
    except OSError:
        return []
    values = []
    for line in text.splitlines():
        if "=" not in line or line.lstrip().startswith("#"):
            continue
        name, _, value = line.partition("=")
        value = value.strip().strip("'\"")
        if SECRET_NAME.search(name.strip()) and len(value) >= MIN_ENV_SECRET_LEN:
            values.append(value)
        m = URL_WITH_PASSWORD.search(value)  # DATABASE_URL etc.: the password part is the secret
        if m and len(m.group(1)) >= 6:
            values.append(m.group(1))
    return values


def added_lines(diff: str) -> list[tuple[str, str]]:
    """(file, line) for every line a unified diff adds."""
    out, current, in_header = [], "?", False
    for line in diff.splitlines():
        if line.startswith("diff --git"):
            in_header = True  # ---/+++ lines until the first hunk are headers, not content
        elif in_header and line.startswith("+++ "):
            current = line[4:].removeprefix("b/")
        elif line.startswith("@@"):
            in_header = False
        elif not in_header and line.startswith("+"):
            out.append((current, line[1:]))
    return out


def scan_lines(lines: list[tuple[str, str]], env_secrets: list[str]) -> list[tuple[str, str]]:
    """Return (file, rule) findings. Never includes the matched text."""
    findings: set[tuple[str, str]] = set()
    for file, text in lines:
        if text == UNSCANNABLE:
            findings.add((file, "file-too-large-or-unreadable-to-scan"))
            continue
        for secret in env_secrets:
            if secret in text:
                findings.add((file, "value-from-local-env-file"))
        for rule, pattern in PATTERNS:
            m = pattern.search(text)
            if not m:
                continue
            if rule in ("long-quoted-secret-assignment", "password-in-url"):
                value = m.group(1).lower()
                if any(h in value for h in PLACEHOLDER_HINTS) or len(set(value)) < 6:
                    continue
            findings.add((file, rule))
    return sorted(findings)


def run_git(args: list[str]) -> tuple[int, str]:
    try:
        p = subprocess.run(["git", *args], capture_output=True, text=True, encoding="utf-8", errors="replace")  # noqa: S603, S607
    except OSError:
        return 127, ""
    return p.returncode, p.stdout


def _lines_of_text(file: str, text: str) -> list[tuple[str, str]]:
    return [(file, ln) for ln in text.splitlines()]


def collect(
    kind: str, git: GitFn, read: Callable[[str], str | None]
) -> tuple[list[str], list[tuple[str, str]], str | None]:
    """Gather (paths that would be committed/pushed, added lines, error)."""
    code, _ = git(["rev-parse", "--is-inside-work-tree"])
    if code != 0:
        return [], [], "not inside a git work tree (or git is unavailable)"

    paths: list[str] = []
    lines: list[tuple[str, str]] = []

    if kind == "push":
        code, base = git(["merge-base", "origin/main", "HEAD"])
        if code != 0 or not base.strip():
            # Scanning only the latest commit would miss secrets in earlier commits of the push.
            return [], [], "could not find the merge-base with origin/main (try `git fetch origin`)"
        code, diff = git(["diff", "-U0", "--no-color", base.strip(), "HEAD"])
        _, names = git(["diff", "--name-only", "--diff-filter=d", base.strip(), "HEAD"])
        if code != 0:
            return [], [], "could not compute the outgoing diff"
        return [n for n in names.splitlines() if n], added_lines(diff), None

    has_head = git(["rev-parse", "--verify", "HEAD"])[0] == 0
    base = "HEAD" if has_head else "--cached"
    code, diff = git(
        ["diff", "-U0", "--no-color", base] if has_head else ["diff", "-U0", "--no-color", "--cached"]
    )
    if code != 0:
        return [], [], "could not compute the working-tree diff"
    name_args = ["diff", "--name-only", "--diff-filter=d"]  # deleting a bad file is the fix, not a leak
    _, names = git(name_args + [base] if has_head else name_args + ["--cached"])
    paths += [n for n in names.splitlines() if n]
    lines += added_lines(diff)

    # `git add -A && git commit` in one command: nothing is staged yet, so also look at untracked files.
    _, untracked = git(["ls-files", "--others", "--exclude-standard"])
    for path in (u for u in untracked.splitlines() if u):
        paths.append(path)
        text = read(path)
        if text is None:  # too large or unreadable: never silently skip
            lines.append((path, UNSCANNABLE))
        else:
            lines += _lines_of_text(path, text)
    return paths, lines, None


def evaluate(kind: str, git: GitFn, read: Callable[[str], str | None], env_secrets: list[str]) -> list[str]:
    """Human-readable reasons to block, or [] to allow."""
    if kind == "force-add":
        return ["`git add -f` forces ignored files (possibly .env or credentials) into the repo."]
    paths, lines, error = collect(kind, git, read)
    if error:
        return [f"Cannot verify the {kind} is free of secrets: {error}. Blocking to be safe."]
    reasons = [f"Forbidden file would be included: {p}" for p in forbidden_paths(paths)]
    reasons += [f"Possible secret in {file} (rule: {rule})" for file, rule in scan_lines(lines, env_secrets)]
    return reasons


def _read_text(path: str) -> str | None:
    try:
        p = Path(path)
        if p.stat().st_size > 1_000_000:
            return None
        return p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def main(
    argv: list[str], stdin_text: str, git: GitFn = run_git, read: Callable[[str], str | None] = _read_text
) -> int:
    if "--scan" in argv:
        kind = "commit"
    else:
        try:
            payload = json.loads(stdin_text or "{}")
            command = (payload.get("tool_input") or {}).get("command") or ""
        except (ValueError, AttributeError):
            return 0  # not a payload we understand: do not interfere with unrelated tools
        kind = command_kind(command)
        if kind is None:
            return 0

    code, top = git(["rev-parse", "--show-toplevel"])
    root = Path(top.strip()) if code == 0 and top.strip() else Path(".")
    reasons = evaluate(kind, git, read, load_env_secrets(root / ".env"))
    if not reasons:
        if "--scan" in argv:
            print("No secrets found.")
        return 0
    print("BLOCKED: secret check failed for git " + kind + ".", file=sys.stderr)
    for r in reasons:
        print(f"  - {r}", file=sys.stderr)
    print(
        "Remove the secret (or unstage the file), then retry. Secret values are never printed here.",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:], sys.stdin.read() if not sys.stdin.isatty() else ""))
