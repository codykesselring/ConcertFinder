"""Persist provider events into the shared `events` / `event_performers` tables."""

from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import Event, EventPerformer
from ..profile import normalize_name
from .base import RawEvent


def upsert_events(session: Session, events: Iterable[RawEvent]) -> tuple[int, int]:
    """Insert new events and update existing ones (matched on source + source_id).

    Returns (created, updated). Performers are replaced wholesale on update, since lineups change.
    If the event source fails mid-stream (e.g. a page fails after earlier pages succeeded), the
    events already received are committed before the error is re-raised, so a partial sync is kept.
    """
    created = updated = 0
    it = iter(events)
    while True:
        try:
            ev = next(it)
        except StopIteration:
            break
        except Exception:
            try:
                session.commit()  # keep what we have
            except Exception:
                session.rollback()  # a failing commit must not hide the provider's error
            raise
        row = session.scalar(select(Event).where(Event.source == ev.source, Event.source_id == ev.source_id))
        headliner = ev.performers[0] if ev.performers else None
        if row is None:
            row = Event(source=ev.source, source_id=ev.source_id)
            session.add(row)
            created += 1
        else:
            updated += 1
        # Without a known performer the event title is only a display name. Leave the match key
        # empty so a title like "Summer Jam" can never be matched against a user's artists.
        row.artist_name = headliner or ev.name
        row.artist_norm = normalize_name(headliner) if headliner else ""
        row.venue, row.city, row.lat, row.lon = ev.venue, ev.city, ev.lat, ev.lon
        row.starts_at, row.url = ev.starts_at, ev.url
        row.performers = [
            EventPerformer(
                name=p,
                norm=normalize_name(p),
                is_headliner=(i == 0),
                genres=ev.performer_genres.get(p) or None,
            )
            for i, p in enumerate(ev.performers)
        ]
    session.commit()
    return created, updated
