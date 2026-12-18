"""Alerts: tell a user when an artist they listen to is playing nearby.

Matching is by normalized name, exact only. Fuzzy matching is deliberately not used yet: a wrong
"your artist is playing" alert is worse than a missed one. All queries are scoped to one user.
"""

from __future__ import annotations

import logging
from datetime import datetime, time, timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from .db import Event, EventPerformer, Notification, User

log = logging.getLogger(__name__)

KIND = "listening_match"
_CHUNK = 500  # stay under SQLite's bound-variable limit


def _start_of_today(now: datetime) -> datetime:
    return datetime.combine(now.date(), time.min)


def lookahead_window(user: User, now: datetime) -> tuple[datetime, datetime]:
    """[start of today, midnight after the last lookahead day): that last day is fully included."""
    start = _start_of_today(now)
    return start, start + timedelta(days=user.lookahead_days + 1)


def find_matches(
    session: Session, user: User, profile: dict, *, now: datetime | None = None
) -> dict[int, tuple[float, str]]:
    """Upcoming events with a performer the user listens to.

    Returns {event_id: (weight, reason)}, keeping the strongest match per event.
    """
    now = now or datetime.now()
    by_norm: dict[str, dict] = {}
    for artist in profile.get("artists", {}).values():
        norm = artist.get("norm")
        if norm and (norm not in by_norm or artist["weight"] > by_norm[norm]["weight"]):
            by_norm[norm] = artist

    start, end = lookahead_window(user, now)
    norms = list(by_norm)
    matches: dict[int, tuple[float, str]] = {}
    for i in range(0, len(norms), _CHUNK):
        rows = session.execute(
            select(EventPerformer, Event.id)
            .join(Event, Event.id == EventPerformer.event_id)
            .where(EventPerformer.norm.in_(norms[i : i + _CHUNK]))
            .where(Event.starts_at >= start, Event.starts_at < end)
        ).all()
        for performer, event_id in rows:
            artist = by_norm[performer.norm]
            role = "headliner" if performer.is_headliner else "support"
            if event_id not in matches or artist["weight"] > matches[event_id][0]:
                matches[event_id] = (artist["weight"], f"{artist['name']} ({role})")
    return matches


def refresh_alerts(session: Session, user: User, profile: dict, *, now: datetime | None = None) -> int:
    """Create inbox notifications for new matches. Idempotent. Returns how many were created.

    Two concurrent calls for the same user can both decide an alert is new; the unique
    (user, event, kind) constraint then rejects the loser's insert. That is not an error: roll
    back and look again, and the rows the winner created now count as existing.
    """
    matches = find_matches(session, user, profile, now=now)
    if not matches:
        return 0
    for _attempt in range(2):
        existing = set(
            session.scalars(
                select(Notification.event_id).where(
                    Notification.user_id == user.id,
                    Notification.kind == KIND,
                    Notification.event_id.in_(list(matches)),
                )
            )
        )
        new = [eid for eid in matches if eid not in existing]
        for eid in new:
            weight, reason = matches[eid]
            session.add(Notification(user_id=user.id, event_id=eid, kind=KIND, score=weight, reason=reason))
        try:
            session.commit()
            return len(new)
        except IntegrityError:
            session.rollback()
    log.warning("refresh_alerts: gave up after repeated integrity errors for user %s", user.id)
    return 0


def upcoming_alerts(session: Session, user: User, *, now: datetime | None = None) -> list[Notification]:
    """This user's still-upcoming alerts, soonest first."""
    now = now or datetime.now()
    return list(
        session.scalars(
            select(Notification)
            .options(selectinload(Notification.event))  # avoid one query per alert when rendering
            .join(Event, Event.id == Notification.event_id)
            .where(
                Notification.user_id == user.id,
                Notification.kind == KIND,
                Event.starts_at >= _start_of_today(now),
            )
            .order_by(Event.starts_at)
        )
    )
