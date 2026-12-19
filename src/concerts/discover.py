"""Run discovery for every user: shortlist (code), rank and explain (LLM), store the picks.

    python -m concerts.discover [--dry-run] [--no-llm] [--force] [--max-picks N]

* `--dry-run`: runs the whole pipeline (including the model call) and prints the picks, but writes
  nothing to the database.
* `--no-llm`: use the deterministic fallback only; no model call.
* Unchanged input (same profile, shortlist and prompt) is not re-ranked within RERUN_AFTER, so a
  weekly job costs nothing on a quiet week. `--force` overrides that.
"""

from __future__ import annotations

import argparse
import logging
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .db import DiscoveryRun, Notification, SessionLocal, User, init_db
from .discovery import Candidate, find_candidates
from .genres import with_genres
from .llm import ClaudeCliClient, LlmClient
from .ranker import RankResult, build_user_message, fingerprint, load_prompt, rank

log = logging.getLogger(__name__)

KIND = "discovery"
RERUN_AFTER = timedelta(days=7)


@dataclass
class UserOutcome:
    user_id: int
    result: RankResult | None
    stored: int = 0
    skipped: str | None = None
    candidates: list[Candidate] = field(default_factory=list)


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _recent_identical_run(session: Session, user: User, input_hash: str, now: datetime) -> bool:
    return (
        session.scalars(
            select(DiscoveryRun.id).where(
                DiscoveryRun.user_id == user.id,
                DiscoveryRun.input_hash == input_hash,
                DiscoveryRun.source == "llm",
                DiscoveryRun.ran_at >= now - RERUN_AFTER,
            )
        ).first()
        is not None
    )


def fill_subjects(session: Session, user: User, candidates: list[Candidate]) -> int:
    """Set `subject` on this user's discovery rows that predate the column. Candidates are
    deterministic, so the artist each suggestion was about can be recomputed without the model."""
    by_event = {c.event_id: c.artist for c in candidates}
    rows = session.scalars(
        select(Notification).where(
            Notification.user_id == user.id,
            Notification.kind == KIND,
            Notification.subject.is_(None),
            Notification.event_id.in_(list(by_event) or [-1]),
        )
    ).all()
    for n in rows:
        n.subject = by_event[n.event_id][:160]
    if rows:
        session.commit()
    return len(rows)


def store_picks(
    session: Session, user: User, result: RankResult, subjects: dict[int, str] | None = None
) -> int:
    """Insert discovery notifications that do not exist yet. Idempotent and race-safe.
    `subjects` maps event_id to the performer each pick is about (it may be a support act)."""
    subjects = subjects or {}
    wanted = {p.event_id: p for p in result.picks}
    for _ in range(2):
        existing = set(
            session.scalars(
                select(Notification.event_id).where(
                    Notification.user_id == user.id,
                    Notification.kind == KIND,
                    Notification.event_id.in_(list(wanted) or [-1]),
                )
            )
        )
        new = [p for eid, p in wanted.items() if eid not in existing]
        for n in session.scalars(  # rows made before `similar` existed get it when the pick has some
            select(Notification).where(
                Notification.user_id == user.id,
                Notification.kind == KIND,
                Notification.event_id.in_(list(existing) or [-1]),
                Notification.similar.is_(None),
            )
        ):
            if wanted[n.event_id].similar:
                n.similar = wanted[n.event_id].similar
        for p in new:
            session.add(
                Notification(
                    user_id=user.id,
                    event_id=p.event_id,
                    kind=KIND,
                    score=round(p.score * 10, 1),
                    reason=p.reason,
                    subject=(subjects.get(p.event_id) or "")[:160] or None,
                    similar=p.similar or None,
                )
            )
        try:
            session.commit()
            return len(new)
        except IntegrityError:
            session.rollback()  # a concurrent run won; look again
    log.warning("store_picks: gave up after repeated integrity errors for user %s", user.id)
    return 0


def run_for_user(
    session: Session,
    user: User,
    client: LlmClient | None,
    *,
    now: datetime | None = None,
    max_picks: int = 10,
    dry_run: bool = False,
    force: bool = False,
) -> UserOutcome:
    now = now or datetime.now()
    if not user.profile_json:
        return UserOutcome(user.id, None, skipped="no profile yet")
    profile = with_genres(session, user.profile_json)
    candidates = find_candidates(session, user, profile, now=now)
    if not candidates:
        return UserOutcome(user.id, None, skipped="no candidates in the window")

    if not dry_run:
        fill_subjects(session, user, candidates)  # cheap, no model: repairs rows made before `subject`
    if client is not None and not force and not dry_run:
        _, prompt_hash = load_prompt()
        input_hash = fingerprint(prompt_hash, build_user_message(profile, candidates, max_picks))
        if _recent_identical_run(session, user, input_hash, _utcnow()):
            return UserOutcome(user.id, None, skipped="input unchanged since the last LLM run")

    result = rank(client, profile, candidates, max_picks=max_picks)
    if dry_run:
        return UserOutcome(user.id, result, candidates=candidates)
    stored = store_picks(session, user, result, {c.event_id: c.artist for c in candidates})
    session.add(
        DiscoveryRun(
            user_id=user.id,
            source=result.source,
            prompt_version=result.prompt_version,
            prompt_hash=result.prompt_hash,
            input_hash=result.input_hash,
            model=result.model,
            candidates=result.candidates,
            picks=len(result.picks),
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            duration_ms=result.duration_ms,
            note=result.note,
        )
    )
    session.commit()
    return UserOutcome(user.id, result, stored=stored, candidates=candidates)


def main(
    argv: list[str] | None = None,
    *,
    client: LlmClient | None = None,
    session_factory: Callable[[], AbstractContextManager[Session]] | None = None,
) -> int:
    ap = argparse.ArgumentParser(description="Rank discovery shows for each user")
    ap.add_argument("--dry-run", action="store_true", help="run everything but write nothing")
    ap.add_argument("--no-llm", action="store_true", help="deterministic fallback only; no model call")
    ap.add_argument("--force", action="store_true", help="re-rank even if the input is unchanged")
    ap.add_argument("--max-picks", type=int, default=10)
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    if session_factory is None:
        init_db()
        session_factory = SessionLocal
    llm = None if args.no_llm else (client or ClaudeCliClient())
    failed = False
    with session_factory() as session:
        for user in session.scalars(select(User)):
            uid = user.id  # read now: after a rollback the instance may be expired
            try:
                out = run_for_user(
                    session, user, llm, max_picks=args.max_picks, dry_run=args.dry_run, force=args.force
                )
            except Exception:  # one user's failure must not stop the others
                log.exception("discovery failed for user %s", uid)
                session.rollback()
                print(f"user {uid}: FAILED (see log)")
                failed = True
                continue
            if out.skipped:
                print(f"user {user.id}: skipped ({out.skipped})")
                continue
            r = out.result
            print(
                f"user {user.id}: {r.source}, {len(r.picks)} picks from {r.candidates} candidates, "
                f"{r.input_tokens} in / {r.output_tokens} out tokens, {r.duration_ms} ms"
                + (" [dry run]" if args.dry_run else f", {out.stored} new")
            )
            if r.note:
                print(f"  note: {r.note}")
            failed = failed or r.source == "fallback" and not args.no_llm
            if args.dry_run:
                names = {c.event_id: c for c in out.candidates}
                for p in r.picks:
                    c = names.get(p.event_id)
                    label = f"{c.artist} ({c.venue}, {c.starts_at:%b %d})" if c else f"event {p.event_id}"
                    print(f"  {p.score:.2f}  {label}: {p.reason}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
