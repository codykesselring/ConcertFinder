import json
import os
import sys
from datetime import datetime, timedelta

import pytest

from concerts import llm, weekly
from concerts.weekly import AlreadyRunning, lock, main, parse_names, rotate


def fake_stages(calls, fail=(), crash=(), exit_code=()):
    def make(name):
        def stage(dry_run):
            calls.append((name, dry_run))
            if name in crash:
                raise RuntimeError("secret detail that must not be logged in the status file")
            if name in exit_code:
                raise SystemExit(2)
            return 1 if name in fail else 0

        return stage

    return {n: make(n) for n in weekly.ORDER}


def run(tmp_path, argv=(), **kw):
    calls = []
    code = main(list(argv), stages=fake_stages(calls, **kw), log_dir=tmp_path, init=False)
    return code, calls


def status(tmp_path):
    return json.loads((tmp_path / "weekly_status.json").read_text())


def test_runs_every_stage_in_order_and_records_success(tmp_path, capsys):
    code, calls = run(tmp_path)
    assert code == 0 and [c[0] for c in calls] == ["profiles", "sync", "genres", "alerts", "discover"]
    s = status(tmp_path)
    assert s["ok"] is True and all(r["status"] == "ok" for r in s["stages"].values())
    log = (tmp_path / "weekly.log").read_text()
    assert "== sync: ok" in log and "all stages ok" in log  # the run is recorded in the log file
    assert "all stages ok" in capsys.readouterr().out


def test_a_failed_stage_does_not_stop_the_next_ones_but_sets_the_exit_code(tmp_path):
    code, calls = run(tmp_path, fail={"sync"})
    assert code == 1 and [c[0] for c in calls][-2:] == ["alerts", "discover"]
    s = status(tmp_path)
    assert (
        s["ok"] is False
        and s["stages"]["sync"]["status"] == "failed"
        and s["stages"]["sync"]["note"] == "exit code 1"
    )


def test_a_crashing_stage_is_contained_and_its_message_is_not_recorded(tmp_path):
    code, calls = run(tmp_path, crash={"genres"})
    assert code == 1 and len(calls) == 5
    s = status(tmp_path)
    assert s["stages"]["genres"]["note"] == "crashed: RuntimeError"
    assert "secret detail" not in (tmp_path / "weekly_status.json").read_text()


def test_logged_exceptions_reach_the_log_file_as_a_type_only_never_the_message(tmp_path):
    import logging

    fake_key = "k" + "ey-" + "abc123"  # built at runtime so no key-looking literal sits in the repo

    def noisy(dry_run):
        try:
            raise ConnectionError(f"GET https://api.example/events?apikey={fake_key} failed")
        except ConnectionError:
            logging.getLogger("concerts.test").exception("stage blew up")
        return 0

    calls = []
    stages = {**fake_stages(calls), "sync": noisy}
    main([], stages=stages, log_dir=tmp_path, init=False)
    text = (tmp_path / "weekly.log").read_text()
    assert "stage blew up" in text and "[ConnectionError]" in text
    assert fake_key not in text and "Traceback" not in text


def test_logging_configuration_is_restored_after_a_run(tmp_path):
    import logging

    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    run(tmp_path)
    assert root.handlers == handlers and root.level == level


def test_a_stage_calling_sys_exit_cannot_end_the_job(tmp_path):
    code, calls = run(tmp_path, exit_code={"sync"})
    assert code == 1 and len(calls) == 5 and status(tmp_path)["stages"]["sync"]["note"] == "exit 2"


def test_only_and_skip_select_stages_in_pipeline_order(tmp_path):
    _, calls = run(tmp_path, ["--only", "discover,sync"])
    assert [c[0] for c in calls] == ["sync", "discover"]
    _, calls = run(tmp_path, ["--skip", "sync,genres"])
    assert [c[0] for c in calls] == ["profiles", "alerts", "discover"]


def test_unknown_stage_names_are_rejected(tmp_path):
    with pytest.raises(SystemExit, match="unknown stage"):
        parse_names("sync,bogus")
    assert parse_names(None) == [] and parse_names(" sync , genres ") == ["sync", "genres"]


def test_dry_run_runs_only_stages_that_support_it_and_passes_the_flag(tmp_path):
    code, calls = run(tmp_path, ["--dry-run"])
    assert code == 0 and calls == [("sync", True), ("genres", True), ("discover", True)]
    s = status(tmp_path)
    assert s["dry_run"] is True and s["stages"]["profiles"]["status"] == "skipped"


def test_overlapping_runs_are_refused_and_the_lock_is_released_after(tmp_path):
    with lock(tmp_path / "weekly.lock"):
        code, calls = run(tmp_path)
        assert code == 3 and calls == []
    assert not (tmp_path / "weekly.lock").exists()
    assert run(tmp_path)[0] == 0  # free again


def test_lock_is_released_even_when_the_body_raises(tmp_path):
    with pytest.raises(ValueError):
        with lock(tmp_path / "l"):
            raise ValueError
    assert not (tmp_path / "l").exists()


def test_a_stale_lock_from_a_crashed_run_is_replaced(tmp_path):
    p = tmp_path / "weekly.lock"
    p.write_text("123")
    old = (datetime.now() - timedelta(hours=5)).timestamp()
    os.utime(p, (old, old))
    with lock(p):
        assert p.exists()
    assert not p.exists()


def test_a_fresh_lock_is_respected(tmp_path):
    p = tmp_path / "weekly.lock"
    p.write_text("123")
    with pytest.raises(AlreadyRunning):
        with lock(p):
            pass
    assert p.exists()  # someone else's lock is left alone


def test_log_is_rotated_when_large(tmp_path):
    p = tmp_path / "weekly.log"
    p.write_text("x" * 50)
    rotate(p, limit=10)
    assert not p.exists() and (tmp_path / "weekly.log.1").read_text() == "x" * 50
    p.write_text("small")
    rotate(p, limit=10)
    assert p.read_text() == "small"


def test_stdout_is_restored_after_a_run(tmp_path):
    before = sys.stdout
    run(tmp_path)
    assert sys.stdout is before


def test_real_stage_table_matches_the_documented_order():
    assert list(weekly.STAGES) == weekly.ORDER
    assert weekly.DRY_RUN_STAGES <= set(weekly.ORDER)


def test_find_claude_prefers_path_then_the_per_user_install(tmp_path, monkeypatch):
    monkeypatch.setattr(llm.shutil, "which", lambda n: "C:/on/path/claude.exe")
    assert llm.find_claude() == "C:/on/path/claude.exe"
    monkeypatch.setattr(llm.shutil, "which", lambda n: None)
    monkeypatch.setattr(llm.Path, "home", classmethod(lambda cls: tmp_path))
    assert llm.find_claude() is None
    (tmp_path / ".local" / "bin").mkdir(parents=True)
    exe = tmp_path / ".local" / "bin" / "claude.exe"
    exe.write_text("")
    assert llm.find_claude() == str(exe)
