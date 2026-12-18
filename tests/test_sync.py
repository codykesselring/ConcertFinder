from datetime import date, datetime

from sqlalchemy import select

from concerts.db import Event, EventPerformer
from concerts.events.base import RawEvent
from concerts.sync import sync_events


class FakeProvider:
    name = "fake"

    def __init__(self, events):
        self.events = events
        self.calls = []

    def search(self, **kw):
        self.calls.append(kw)
        yield from self.events


def ev(sid, performers=("A",), genres=None):
    return RawEvent(
        source="fake",
        source_id=sid,
        name="Show",
        starts_at=datetime(2026, 12, 20, 20),
        performers=list(performers),
        performer_genres=genres or {},
    )


KW = {"lat": 47.6, "lon": -122.3, "radius_miles": 50, "days": 180, "today": date(2026, 12, 18)}


def test_sync_writes_events_and_reports_counts(session):
    p = FakeProvider([ev("1"), ev("2")])
    r = sync_events(session, p, **KW)
    assert (r.fetched, r.created, r.updated, r.dry_run) == (2, 2, 0, False)
    assert session.query(Event).count() == 2
    r2 = sync_events(session, FakeProvider([ev("1")]), **KW)
    assert (r2.created, r2.updated) == (0, 1)


def test_sync_passes_location_radius_and_date_window(session):
    p = FakeProvider([])
    sync_events(session, p, **KW)
    call = p.calls[0]
    assert (call["lat"], call["lon"], call["radius_miles"]) == (47.6, -122.3, 50)
    assert call["date_from"] == date(2026, 12, 18) and call["date_to"] == date(2027, 6, 16)


def test_dry_run_fetches_but_writes_nothing(session):
    p = FakeProvider([ev(str(i)) for i in range(8)])
    r = sync_events(session, p, dry_run=True, **KW)
    assert r.fetched == 8 and r.dry_run and len(r.sample) == 5
    assert session.query(Event).count() == 0


def test_performer_genres_are_stored(session):
    sync_events(session, FakeProvider([ev("1", ("A", "B"), {"A": ["punk"]})]), **KW)
    rows = {p.name: p.genres for p in session.scalars(select(EventPerformer))}
    assert rows == {"A": ["punk"], "B": None}
