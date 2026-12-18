import json
import subprocess
from types import SimpleNamespace

import pytest

from concerts.llm import ClaudeCliClient, LlmError, parse_cli_output

GOOD = {
    "is_error": False,
    "structured_output": {"picks": []},
    "duration_ms": 915,
    "usage": {
        "input_tokens": 2,
        "cache_creation_input_tokens": 1187,
        "cache_read_input_tokens": 10,
        "output_tokens": 73,
    },
    "modelUsage": {"claude-sonnet-5-5": {}},
}


def test_parse_reads_data_usage_model_and_duration():
    r = parse_cli_output(json.dumps(GOOD))
    assert r.data == {"picks": []} and r.model == "claude-sonnet-5-5"
    assert r.input_tokens == 2 + 1187 + 10 and r.output_tokens == 73 and r.duration_ms == 915


@pytest.mark.parametrize(
    "stdout",
    [
        "not json",
        "[]",
        json.dumps({**GOOD, "is_error": True, "subtype": "error_max_turns"}),
        json.dumps({"is_error": False}),
    ],
)
def test_parse_rejects_unusable_output(stdout):
    with pytest.raises(LlmError):
        parse_cli_output(stdout)


class Runner:
    def __init__(self, result=None, exc=None):
        self.result, self.exc, self.calls = result, exc, []

    def __call__(self, cmd, **kw):
        self.calls.append((cmd, kw))
        if self.exc:
            raise self.exc
        return self.result


def ok_proc(stdout=None, code=0, stderr=""):
    return SimpleNamespace(
        returncode=code, stdout=stdout if stdout is not None else json.dumps(GOOD), stderr=stderr
    )


def test_the_cli_is_locked_down_and_the_prompt_goes_via_stdin():
    runner = Runner(ok_proc())
    ClaudeCliClient("claude", model="sonnet", runner=runner).complete_json(
        "SYSTEM", "USER DATA", {"type": "object"}, timeout=42
    )
    cmd, kw = runner.calls[0]
    assert cmd[0] == "claude" and "-p" in cmd
    assert cmd[cmd.index("--tools") + 1] == ""  # no tools at all
    assert "--no-session-persistence" in cmd and "--strict-mcp-config" in cmd
    assert cmd[cmd.index("--system-prompt") + 1] == "SYSTEM"
    assert cmd[cmd.index("--json-schema") + 1] == '{"type": "object"}'
    assert cmd[cmd.index("--model") + 1] == "sonnet"
    assert "USER DATA" not in cmd and kw["input"] == "USER DATA"  # private data never on the command line
    assert kw["timeout"] == 42 and kw["cwd"]  # neutral temp dir, not the project


def test_no_model_flag_unless_configured():
    runner = Runner(ok_proc())
    ClaudeCliClient("claude", runner=runner).complete_json("s", "u", {})
    assert "--model" not in runner.calls[0][0]


def test_errors_are_clean_and_never_contain_the_prompt():
    secret_prompt = "MY PRIVATE LISTENING DATA"
    with pytest.raises(LlmError, match="timed out") as e:
        ClaudeCliClient("claude", runner=Runner(exc=subprocess.TimeoutExpired("claude", 1))).complete_json(
            "s", secret_prompt, {}, timeout=1
        )
    assert secret_prompt not in str(e.value)
    with pytest.raises(LlmError, match="code 1"):
        ClaudeCliClient("claude", runner=Runner(ok_proc(code=1, stderr="boom"))).complete_json(
            "s", secret_prompt, {}
        )
    with pytest.raises(LlmError, match="could not run claude: FileNotFoundError"):
        ClaudeCliClient("claude", runner=Runner(exc=FileNotFoundError("x"))).complete_json("s", "u", {})


def test_missing_binary_is_reported(monkeypatch):
    monkeypatch.setattr("concerts.llm.shutil.which", lambda name: None)
    with pytest.raises(LlmError, match="not found"):
        ClaudeCliClient().complete_json("s", "u", {})
