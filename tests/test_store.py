from datetime import datetime

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from concerts.db import Base, Event, EventPerformer
from concerts.events.base import RawEvent
from concerts.events.store import upsert_events


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


def ev(sid="jambase:1", performers=("Headliner", "Opener"), venue="Venue"):
    return RawEvent(
        source="jambase",
        source_id=sid,
        name="Show",
        starts_at=datetime(2026, 5, 1, 20),
        performers=list(performers),
        venue=venue,
        city="Seattle",
        lat=1.0,
        lon=2.0,
        url="https://tix.example",
    )


def test_insert_creates_event_and_performers(session):
    assert upsert_events(session, [ev()]) == (1, 0)
    e = session.scalar(select(Event))
    assert e.artist_name == "Headliner" and e.artist_norm == "headliner"
    assert [(p.name, p.is_headliner) for p in sorted(e.performers, key=lambda p: p.id)] == [
        ("Headliner", True),
        ("Opener", False),
    ]


def test_upsert_is_idempotent_and_updates_in_place(session):
    upsert_events(session, [ev()])
    created, updated = upsert_events(session, [ev(venue="New Venue", performers=("Headliner",))])
    assert (created, updated) == (0, 1)
    assert session.query(Event).count() == 1
    assert session.scalar(select(Event)).venue == "New Venue"
    assert session.query(EventPerformer).count() == 1  # dropped opener is removed, not orphaned


def test_event_without_performers_shows_title_but_never_matches(session):
    upsert_events(session, [ev(performers=())])
    e = session.scalar(select(Event))
    assert e.artist_name == "Show"  # display only
    assert e.artist_norm == ""  # empty match key: cannot match any artist
    assert session.query(EventPerformer).count() == 0


def test_distinct_sources_with_same_id_do_not_collide(session):
    other = RawEvent(**{**ev().__dict__, "source": "seatgeek"})
    assert upsert_events(session, [ev(), other]) == (2, 0)


def test_partial_sync_is_committed_when_source_fails_midway(session):
    def source():
        yield ev("jambase:1")
        yield ev("jambase:2")
        raise RuntimeError("page 3 failed")

    with pytest.raises(RuntimeError):
        upsert_events(session, source())
    session.rollback()  # a caller rolling back must not lose the committed pages
    assert session.query(Event).count() == 2
