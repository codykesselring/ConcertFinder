"""Fetch upcoming events from the event provider and store them.

Run:  python -m concerts.sync [--dry-run]
A real run costs about one provider call per 100 events (JamBase trial: 1,000 calls total).
`--dry-run` still fetches (and so still spends calls) but writes nothing to the database.
"""

from __future__ import annotations

import argparse
import logging
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import date, timedelta

from sqlalchemy.orm import Session

from .config import settings
from .db import SessionLocal, init_db
from .events.base import EventProvider, RawEvent
from .events.jambase import JamBaseError, JamBaseProvider
from .events.store import upsert_events

log = logging.getLogger(__name__)

# Refuse to start a sync when the provider reports fewer calls than this remaining.
MIN_REMAINING_CALLS = 25


@dataclass
class SyncResult:
    fetched: int
    created: int
    updated: int
    dry_run: bool
    sample: list[RawEvent] = field(default_factory=list)


def sync_events(
    session: Session,
    provider: EventProvider,
    *,
    lat: float,
    lon: float,
    radius_miles: int,
    days: int,
    dry_run: bool = False,
    today: date | None = None,
) -> SyncResult:
    start = today or date.today()
    events = provider.search(
        lat=lat,
        lon=lon,
        radius_miles=radius_miles,
        date_from=start,
        date_to=start + timedelta(days=days),
    )
    if dry_run:
        fetched = list(events)
        return SyncResult(len(fetched), 0, 0, True, fetched[:5])
    created, updated = upsert_events(session, events)
    return SyncResult(created + updated, created, updated, False)


def main(
    argv: list[str] | None = None,
    *,
    provider: JamBaseProvider | None = None,
    session_factory: Callable[[], AbstractContextManager[Session]] | None = None,
) -> int:
    """CLI entry point. `provider` and `session_factory` exist so tests need no network or real DB."""
    ap = argparse.ArgumentParser(description="Sync upcoming concerts into the database")
    ap.add_argument("--dry-run", action="store_true", help="fetch and report, but do not write")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per request is just noise

    try:
        provider = provider or JamBaseProvider(settings.jambase_api_key, settings.jambase_user_agent)
        quota = provider.quota()
        remaining = quota.get("remainingCalls")
        print(f"JamBase plan={quota.get('plan')} remaining calls={remaining}")
        if remaining is not None and remaining < MIN_REMAINING_CALLS:
            print(f"Refusing to sync: fewer than {MIN_REMAINING_CALLS} calls remaining.")
            return 2
        if session_factory is None:
            init_db()
            session_factory = SessionLocal
        with session_factory() as session:
            result = sync_events(
                session,
                provider,
                lat=settings.default_lat,
                lon=settings.default_lon,
                radius_miles=settings.default_radius_miles,
                days=settings.lookahead_days,
                dry_run=args.dry_run,
            )
    except JamBaseError as e:
        print(f"Sync failed: {e}")
        return 1

    mode = "DRY RUN (nothing written)" if result.dry_run else "written"
    print(f"{mode}: {result.fetched} events fetched, {result.created} new, {result.updated} updated")
    for ev in result.sample:
        print(f"  {ev.starts_at.date()}  {', '.join(ev.performers[:3]) or ev.name}  @ {ev.venue}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
