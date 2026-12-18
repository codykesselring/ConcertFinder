"""The weekly job: refresh everything in order, then rank discovery picks.

    python -m concerts.weekly [--dry-run] [--only a,b] [--skip a,b]

Stages, in order: profiles, sync, genres, alerts, discover.
* One stage failing never stops the next: a failed sync still lets discovery work on the events
  already stored. The exit code is non-zero if ANY stage failed, so a scheduler can flag it.
* A lock file stops two runs overlapping (a stale lock from a crashed run expires).
* Output goes to the console and to logs/weekly.log (rotated at 1 MB); logs/weekly_status.json holds
  the result of the last run. Neither contains secrets: stages never print tokens or keys.
* `--dry-run` runs only the stages that support it (sync, genres, discover) without writing.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import select

from . import discover, genres, sync
from .alerts import refresh_alerts
from .db import SessionLocal, User, init_db
from .genres import with_genres
from .profile import refresh_profile

log = logging.getLogger(__name__)

LOG_DIR = Path("logs")
STALE_LOCK = timedelta(hours=3)
MAX_LOG_BYTES = 1_000_000
ORDER = ["profiles", "sync", "genres", "alerts", "discover"]
DRY_RUN_STAGES = {"sync", "genres", "discover"}


class AlreadyRunning(Exception):
    pass


def stage_profiles(dry_run: bool) -> int:
    """Refresh each user's Spotify listening profile (the dashboard only does this when visited)."""
    failed = 0
    with SessionLocal() as session:
        for user in session.scalars(select(User)):
            uid = user.id
            try:
                refresh_profile(session, user)
            except Exception:  # one user's expired login must not block the others
                log.exception("profile refresh failed for user %s", uid)
                session.rollback()
                failed += 1
    return 1 if failed else 0


def stage_sync(dry_run: bool) -> int:
    return sync.main(["--dry-run"] if dry_run else [])


def stage_genres(dry_run: bool) -> int:
    return genres.main(["--dry-run"] if dry_run else [])


def stage_alerts(dry_run: bool) -> int:
    failed = 0
    with SessionLocal() as session:
        for user in session.scalars(select(User)):
            uid = user.id
            if not user.profile_json:
                continue
            try:
                n = refresh_alerts(session, user, with_genres(session, user.profile_json))
                print(f"user {uid}: {n} new alerts")
            except Exception:
                log.exception("alert refresh failed for user %s", uid)
                session.rollback()
                failed += 1
    return 1 if failed else 0


def stage_discover(dry_run: bool) -> int:
    return discover.main(["--dry-run"] if dry_run else [])


STAGES: dict[str, Callable[[bool], int]] = {
    "profiles": stage_profiles,
    "sync": stage_sync,
    "genres": stage_genres,
    "alerts": stage_alerts,
    "discover": stage_discover,
}


class SafeFormatter(logging.Formatter):
    """Logs an exception's type only. Full tracebacks and messages from HTTP libraries can include
    the request URL, and some providers carry API keys in it."""

    def formatException(self, ei) -> str:
        return f"[{ei[0].__name__}]" if ei and ei[0] else "[exception]"


class Tee:
    """Write to the real stdout and to the log file, so one run leaves a readable record."""

    def __init__(self, *streams):
        self.streams = streams

    def write(self, s: str) -> int:
        for st in self.streams:
            st.write(s)
        return len(s)

    def flush(self) -> None:
        for st in self.streams:
            st.flush()


@contextmanager
def lock(path: Path, now: Callable[[], datetime] = datetime.now):
    """Exclusive run lock. A lock older than STALE_LOCK is assumed to be from a crashed run."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        age = now() - datetime.fromtimestamp(path.stat().st_mtime)
        if age < STALE_LOCK:
            raise AlreadyRunning(f"another weekly run holds {path} (started {age} ago)")
        path.unlink(missing_ok=True)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)  # atomic: only one process wins
    except FileExistsError:
        raise AlreadyRunning(f"another weekly run holds {path}") from None
    try:
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        yield
    finally:
        path.unlink(missing_ok=True)


def rotate(path: Path, limit: int = MAX_LOG_BYTES) -> None:
    if path.exists() and path.stat().st_size > limit:
        backup = path.with_name(path.name + ".1")
        backup.unlink(missing_ok=True)
        path.rename(backup)


def parse_names(value: str | None) -> list[str]:
    names = [n.strip() for n in (value or "").split(",") if n.strip()]
    unknown = [n for n in names if n not in ORDER]
    if unknown:
        raise SystemExit(f"unknown stage(s): {', '.join(unknown)}; choose from {', '.join(ORDER)}")
    return names


def run_stages(names: list[str], stages: dict[str, Callable[[bool], int]], dry_run: bool) -> dict[str, dict]:
    results: dict[str, dict] = {}
    for name in names:
        if dry_run and name not in DRY_RUN_STAGES:
            results[name] = {"status": "skipped", "note": "no dry-run mode"}
            continue
        print(f"== {name}")
        started = time.monotonic()
        try:
            code = stages[name](dry_run)
            status = "ok" if code == 0 else "failed"
            note = None if code == 0 else f"exit code {code}"
        except SystemExit as e:  # a stage's argparse/exit must not end the whole job
            status, note = ("ok", None) if e.code in (0, None) else ("failed", f"exit {e.code}")
        except Exception as e:
            log.exception("stage %s crashed", name)
            status, note = "failed", f"crashed: {type(e).__name__}"  # never the message: may hold data
        results[name] = {"status": status, "seconds": round(time.monotonic() - started, 1), "note": note}
        print(f"== {name}: {status}" + (f" ({note})" if note else ""))
    return results


def main(
    argv: list[str] | None = None,
    *,
    stages: dict[str, Callable[[bool], int]] | None = None,
    log_dir: Path | None = None,
    init: bool = True,
) -> int:
    ap = argparse.ArgumentParser(description="Run the weekly refresh and discovery job")
    ap.add_argument("--dry-run", action="store_true", help="run only stages that can run without writing")
    ap.add_argument("--only", help="comma-separated stages to run")
    ap.add_argument("--skip", help="comma-separated stages to skip")
    args = ap.parse_args(argv)
    only, skip = parse_names(args.only), set(parse_names(args.skip))
    names = [n for n in ORDER if (not only or n in only) and n not in skip]

    log_dir = log_dir or LOG_DIR
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "weekly.log"
    rotate(log_path)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        with lock(log_dir / "weekly.lock"):
            with open(log_path, "a", encoding="utf-8") as fh:
                real = sys.stdout
                sys.stdout = Tee(real, fh)
                # All logging (not just print) goes to the same file, through a formatter that
                # drops tracebacks: they can hold request URLs, and JamBase puts its key in the URL.
                root = logging.getLogger()
                saved_handlers, saved_level = root.handlers[:], root.level
                handler = logging.StreamHandler(sys.stdout)
                handler.setFormatter(SafeFormatter("%(levelname)s %(message)s"))
                root.handlers, root.level = [handler], logging.INFO
                try:
                    print(f"--- weekly run {datetime.now():%Y-%m-%d %H:%M} ({', '.join(names)})")
                    if init:
                        init_db()
                    started = datetime.now()
                    results = run_stages(names, stages or STAGES, args.dry_run)
                    failed = [n for n, r in results.items() if r["status"] == "failed"]
                    (log_dir / "weekly_status.json").write_text(
                        json.dumps(
                            {
                                "started": started.isoformat(timespec="seconds"),
                                "finished": datetime.now().isoformat(timespec="seconds"),
                                "dry_run": args.dry_run,
                                "ok": not failed,
                                "stages": results,
                            },
                            indent=2,
                        ),
                        encoding="utf-8",
                    )
                    print("--- " + ("all stages ok" if not failed else f"FAILED: {', '.join(failed)}"))
                finally:
                    root.handlers, root.level = saved_handlers, saved_level
                    sys.stdout = real
    except AlreadyRunning as e:
        print(f"Not running: {e}")
        return 3
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
