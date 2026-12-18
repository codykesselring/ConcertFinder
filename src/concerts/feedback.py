"""Discovery suggestions shown on the dashboard, and the user's thumbs up/down on them.

Feedback is stored on the Notification row (`liked` / `rejected`). Rejected suggestions are hidden;
the signal is kept so a later prompt version can learn from it. Every query is scoped to one user.
"""

from __future__ import annotations

import secrets
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from .alerts import _start_of_today
from .db import Event, Notification, User

KIND = "discovery"
VALID_FEEDBACK = {"liked", "rejected", "clear"}


def upcoming_suggestions(
    session: Session, user: User, *, now: datetime | None = None, limit: int = 10
) -> list[Notification]:
    """This user's still-upcoming, not-rejected suggestions, best fit first."""
    now = now or datetime.now()
    return list(
        session.scalars(
            select(Notification)
            .options(selectinload(Notification.event))
            .join(Event, Event.id == Notification.event_id)
            .where(
                Notification.user_id == user.id,
                Notification.kind == KIND,
                Event.starts_at >= _start_of_today(now),
                (Notification.feedback.is_(None)) | (Notification.feedback != "rejected"),
            )
            .order_by(Notification.score.desc(), Event.starts_at)
            .limit(limit)
        )
    )


def set_feedback(session: Session, user: User, notification_id: int, value: str) -> bool:
    """Record feedback on one of THIS user's discovery suggestions. False if it is not theirs."""
    if value not in VALID_FEEDBACK:
        return False
    n = session.scalars(
        select(Notification).where(
            Notification.id == notification_id,
            Notification.user_id == user.id,  # never touch another user's rows
            Notification.kind == KIND,
        )
    ).first()
    if n is None:
        return False
    n.feedback = None if value == "clear" else value
    session.commit()
    return True


def new_csrf_token() -> str:
    return secrets.token_urlsafe(32)


def csrf_ok(expected: str | None, given: str | None) -> bool:
    return bool(expected) and bool(given) and secrets.compare_digest(expected, given)
