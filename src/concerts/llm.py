"""A narrow, testable wrapper around headless Claude Code (`claude -p`).

Why the CLI: the owner runs on a Claude subscription with no API key, and the CLI uses that login.
How it is locked down for unattended batch use:
  * `--tools ""`: the model gets NO tools (no file, shell or web access), so prompt injection in
    the data can at worst bend the JSON it returns, and plain code validates that JSON;
  * `--json-schema`: the CLI enforces the output shape and returns it as `structured_output`;
  * run from an empty temp directory with `--strict-mcp-config` and `--no-session-persistence`, so
    no project files, hooks, MCP servers or saved sessions are involved;
  * a hard timeout, and errors that never contain prompt text (it holds the user's listening data).
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol


class LlmError(Exception):
    """The model call failed or returned something unusable. Never includes prompt content."""


@dataclass
class LlmResult:
    data: dict
    model: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    duration_ms: int = 0
    raw_usage: dict = field(default_factory=dict)


class LlmClient(Protocol):
    def complete_json(
        self, system: str, prompt: str, schema: dict, *, timeout: float = 180.0
    ) -> LlmResult: ...


def find_claude() -> str | None:
    """The `claude` executable: PATH first, then the standard per-user install folder. A scheduled
    task may not inherit the interactive shell's PATH, so the fallback matters for unattended runs."""
    found = shutil.which("claude")
    if found:
        return found
    for name in ("claude.exe", "claude"):
        candidate = Path.home() / ".local" / "bin" / name
        if candidate.is_file():
            return str(candidate)
    return None


class ClaudeCliClient:
    def __init__(self, binary: str | None = None, model: str | None = None, runner=subprocess.run):
        self._binary = binary or find_claude()
        self._model = model
        self._run = runner

    def complete_json(self, system: str, prompt: str, schema: dict, *, timeout: float = 180.0) -> LlmResult:
        if not self._binary:
            raise LlmError("The `claude` CLI was not found on PATH")
        cmd = [
            self._binary,
            "-p",
            "--output-format",
            "json",
            "--json-schema",
            json.dumps(schema),
            "--tools",
            "",
            "--no-session-persistence",
            "--strict-mcp-config",
            "--system-prompt",
            system,
        ]
        if self._model:
            cmd += ["--model", self._model]
        try:
            with tempfile.TemporaryDirectory(prefix="concerts-llm-") as empty_dir:
                proc = self._run(  # noqa: S603 (argument list, no shell; the binary is resolved above)
                    cmd,
                    input=prompt,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=timeout,
                    cwd=empty_dir,
                )
        except subprocess.TimeoutExpired:
            raise LlmError(f"claude timed out after {timeout:.0f}s") from None
        except OSError as e:
            raise LlmError(f"could not run claude: {type(e).__name__}") from None
        if proc.returncode != 0:
            raise LlmError(f"claude exited with code {proc.returncode}: {(proc.stderr or '').strip()[:200]}")
        return parse_cli_output(proc.stdout)


def parse_cli_output(stdout: str) -> LlmResult:
    """Turn `claude -p --output-format json` stdout into an LlmResult, or raise LlmError."""
    try:
        out = json.loads(stdout)
    except ValueError:
        raise LlmError("claude returned output that is not JSON") from None
    if not isinstance(out, dict) or out.get("is_error"):
        raise LlmError(
            f"claude reported an error ({out.get('subtype') if isinstance(out, dict) else 'bad shape'})"
        )
    data = out.get("structured_output")
    if not isinstance(data, dict):
        raise LlmError("claude returned no structured output")
    usage = out.get("usage") or {}
    models = list(out.get("modelUsage") or {})
    return LlmResult(
        data=data,
        model=models[0] if models else None,
        input_tokens=int(usage.get("input_tokens", 0))
        + int(usage.get("cache_creation_input_tokens", 0))
        + int(usage.get("cache_read_input_tokens", 0)),
        output_tokens=int(usage.get("output_tokens", 0)),
        duration_ms=int(out.get("duration_ms", 0)),
        raw_usage=usage,
    )
