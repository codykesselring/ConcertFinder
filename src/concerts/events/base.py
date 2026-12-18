"""Provider-neutral event model and interface, so event sources can be swapped or combined."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Protocol


@dataclass(frozen=True)
class RawEvent:
    source: str  # provider name, e.g. "jambase"
    source_id: str  # provider's own event id
    name: str
    starts_at: datetime  # naive, venue-local as given by the provider
    performers: list[str] = field(default_factory=list)  # headliner(s) first
    venue: str | None = None
    city: str | None = None
    lat: float | None = None
    lon: float | None = None
    url: str | None = None  # ticket link, exactly as returned (do not modify)
    # performer name -> genre tags, when the provider supplies them (JamBase does)
    performer_genres: dict[str, list[str]] = field(default_factory=dict)


class EventProvider(Protocol):
    name: str

    def search(
        self, *, lat: float, lon: float, radius_miles: int, date_from: date, date_to: date
    ) -> Iterator[RawEvent]:
        """Yield upcoming, non-cancelled concerts within the radius and date range."""
        ...
