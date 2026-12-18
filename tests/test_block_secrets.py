import importlib.util
import json
from pathlib import Path

SPEC = importlib.util.spec_from_file_location(
    "block_secrets", Path(__file__).parent.parent / ".claude" / "hooks" / "block_secrets.py"
)
hook = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(hook)

FAKE_KEY = "sk-ant-" + "a1B2c3D4e5F6g7H8i9J0k1L2"  # built at runtime so this file holds no literal key


def fake_git(diff="", names="", untracked="", fail=False):
    def git(args):
        if fail:
            return 1, ""
        if args[:1] == ["rev-parse"]:
            return 0, "true"
        if args[:1] == ["diff"] and "--name-only" in args:
            return 0, names
        if args[:1] == ["diff"]:
            return 0, diff
        if args[:1] == ["ls-files"]:
            return 0, untracked
        if args[:1] == ["merge-base"]:
            return 0, "abc123"
        return 0, ""

    return git


def diff_adding(file, line):
    return f"diff --git a/{file} b/{file}\n--- a/{file}\n+++ b/{file}\n@@ -0,0 +1 @@\n+{line}\n"


def payload(cmd):
    return json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}})


def test_only_commit_push_and_force_add_are_gated():
    assert hook.command_kind("git commit -m x") == "commit"
    assert hook.command_kind("git add -A; git commit -m x") == "commit"
    assert hook.command_kind("git push origin branch") == "push"
    assert hook.command_kind("git add -f .env") == "force-add"
    assert hook.command_kind("git status") is None
    assert hook.command_kind("pytest -q") is None
    assert hook.command_kind('echo "do not git commit"') == "commit"  # errs on the side of checking


def test_unrelated_command_is_allowed_without_touching_git():
    assert hook.main([], payload("ls"), git=fake_git(fail=True)) == 0


def test_garbage_stdin_does_not_block():
    assert hook.main([], "not json", git=fake_git()) == 0


def test_clean_commit_is_allowed():
    git = fake_git(diff=diff_adding("a.py", "x = 1"), names="a.py\n")
    assert hook.main([], payload("git commit -m x"), git=git, read=lambda p: None) == 0


def test_api_key_in_diff_blocks_and_value_is_never_printed(capsys):
    git = fake_git(diff=diff_adding("a.py", f'key = "{FAKE_KEY}"'), names="a.py\n")
    assert hook.main([], payload("git commit -m x"), git=git, read=lambda p: None) == 2
    err = capsys.readouterr().err
    assert "a.py" in err and "anthropic-api-key" in err and FAKE_KEY not in err


def test_forbidden_files_block():
    git = fake_git(names=".env\nsrc/ok.py\ndata/concerts.db\n")
    reasons = hook.evaluate("commit", git, lambda p: None, [])
    assert any(".env" in r for r in reasons) and any("concerts.db" in r for r in reasons)
    assert not any("ok.py" in r for r in reasons)


def test_untracked_file_is_scanned_for_add_and_commit_in_one_command():
    git = fake_git(untracked="new_secret_holder.py\n")
    reasons = hook.evaluate("commit", git, lambda p: f'token = "{FAKE_KEY}"', [])
    assert any("new_secret_holder.py" in r for r in reasons)


def test_exact_value_from_env_file_is_caught(tmp_path):
    env = tmp_path / ".env"
    value = "Zq" + "9xK2mPw7" + "Lr4Tn8Vb"  # built at runtime so no literal credential sits in the repo
    env.write_text(f"JAMBASE_API_KEY={value}\nDEBUG=true\nSHORT_TOKEN=abc\n")
    secrets = hook.load_env_secrets(env)
    assert secrets == [value]  # short values are ignored
    git = fake_git(diff=diff_adding("n.md", f"the key is {value}"), names="n.md\n")
    assert hook.evaluate("commit", git, lambda p: None, secrets)


def test_placeholders_in_examples_are_not_flagged():
    line = 'api_key = "your-api-key-goes-here-1234567890abcdef"'
    assert hook.scan_lines([(".env.example", line)], []) == []


def test_push_checks_the_outgoing_diff():
    git = fake_git(diff=diff_adding("a.py", f'k = "{FAKE_KEY}"'), names="a.py\n")
    assert hook.evaluate("push", git, lambda p: None, [])


def test_fails_closed_when_git_is_unavailable():
    reasons = hook.evaluate("commit", fake_git(fail=True), lambda p: None, [])
    assert reasons and "Blocking to be safe" in reasons[0]


def test_env_variants_and_credential_files_are_forbidden_but_examples_and_code_are_not():
    bad = [".env.production", "cfg/.env.dev", "client_secret.json", "secrets.yaml", "x.pfx", "a.p12"]
    ok = [".env.example", "src/block_secrets.py", "tests/test_block_secrets.py", "PLAN.md"]
    assert hook.forbidden_paths(bad + ok) == bad


def test_push_without_a_merge_base_is_blocked_rather_than_scanning_only_the_last_commit():
    def git(args):
        return (1, "") if args[:1] == ["merge-base"] else (0, "true")

    reasons = hook.evaluate("push", git, lambda p: None, [])
    assert reasons and "merge-base" in reasons[0]


def test_scan_flag_reports_clean_tree(capsys):
    git = fake_git(diff=diff_adding("a.py", "x = 1"), names="a.py\n")
    assert hook.main(["--scan"], "", git=git, read=lambda p: None) == 0
    assert "No secrets found" in capsys.readouterr().out


def test_scan_flag_blocks_when_a_secret_is_present(capsys):
    git = fake_git(diff=diff_adding("a.py", f'k = "{FAKE_KEY}"'), names="a.py\n")
    assert hook.main(["--scan"], "", git=git, read=lambda p: None) == 2


def test_added_line_starting_with_plus_plus_is_still_scanned():
    diff = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -0,0 +1 @@\n++" + f'k = "{FAKE_KEY}"\n'
    assert hook.scan_lines(hook.added_lines(diff), []) == [("a.py", "anthropic-api-key")]


def test_unreadable_untracked_file_blocks_instead_of_being_skipped():
    git = fake_git(untracked="huge.bin\n")
    reasons = hook.evaluate("commit", git, lambda p: None, [])
    assert any("huge.bin" in r and "unreadable" in r for r in reasons)


def test_password_in_database_url_is_caught_and_placeholder_is_not():
    pw = "Rt7" + "mQ2xZ9pL"
    assert hook.scan_lines([("c.py", f"url = 'postgresql://app:{pw}@db.internal/x'")], []) == [
        ("c.py", "password-in-url")
    ]
    assert hook.scan_lines([("c.md", "postgresql://user:your-password@host/db")], []) == []


def test_env_database_url_password_value_is_collected(tmp_path):
    pw = "Rt7" + "mQ2xZ9pL"
    env = tmp_path / ".env"
    env.write_text(f"DATABASE_URL=postgresql://app:{pw}@db/x\n")
    assert hook.load_env_secrets(env) == [pw]


def test_force_add_is_always_blocked():
    assert hook.main([], payload("git add -f .env"), git=fake_git()) == 2
