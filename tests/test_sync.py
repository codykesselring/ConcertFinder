from contextlib import nullcontext
from datetime import date, datetime

from sqlalchemy import select

from concerts.db import Event, EventPerformer
from concerts.events.base import RawEvent
from concerts.events.jambase import JamBaseError
from concerts.sync import MIN_REMAINING_CALLS, main, sync_events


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


class CliProvider(FakeProvider):
    def __init__(self, events=(), remaining=500, error=None):
        super().__init__(list(events))
        self.remaining, self.error = remaining, error

    def quota(self):
        return {"plan": "trial", "remainingCalls": self.remaining}

    def search(self, **kw):
        if self.error:
            raise self.error
        yield from super().search(**kw)


def factory(session):
    return lambda: nullcontext(session)


def test_cli_syncs_and_reports(session, capsys):
    code = main([], provider=CliProvider([ev("1"), ev("2")]), session_factory=factory(session))
    out = capsys.readouterr().out
    assert code == 0 and "2 events fetched, 2 new" in out and "remaining calls=500" in out
    assert session.query(Event).count() == 2


def test_cli_dry_run_writes_nothing(session, capsys):
    code = main(["--dry-run"], provider=CliProvider([ev("1")]), session_factory=factory(session))
    assert code == 0 and "DRY RUN" in capsys.readouterr().out
    assert session.query(Event).count() == 0


def test_cli_refuses_when_quota_is_nearly_exhausted(session, capsys):
    p = CliProvider([ev("1")], remaining=MIN_REMAINING_CALLS - 1)
    assert main([], provider=p, session_factory=factory(session)) == 2
    assert "Refusing to sync" in capsys.readouterr().out
    assert p.calls == [] and session.query(Event).count() == 0  # spent no event calls


def test_cli_reports_provider_failure_without_a_traceback(session, capsys):
    p = CliProvider(error=JamBaseError("JamBase request failed: ReadTimeout"))
    assert main([], provider=p, session_factory=factory(session)) == 1
    assert "Sync failed: JamBase request failed: ReadTimeout" in capsys.readouterr().out


def test_performer_genres_are_stored(session):
    sync_events(session, FakeProvider([ev("1", ("A", "B"), {"A": ["punk"]})]), **KW)
    rows = {p.name: p.genres for p in session.scalars(select(EventPerformer))}
    assert rows == {"A": ["punk"], "B": None}
