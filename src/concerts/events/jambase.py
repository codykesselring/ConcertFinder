"""JamBase Data API v3 provider.

Field names below follow JamBase's published OpenAPI spec but were NOT verified against a live
response (no API key yet). `parse_event` is deliberately tolerant; verify with a real call.
Docs: https://data.jambase.com/api/docs/getting-started
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterator
from datetime import date, datetime

import httpx

from .base import RawEvent

log = logging.getLogger(__name__)

BASE_URL = "https://api.data.jambase.com/v3"
# The spec's enum says "concerts" but its description says "concert"; confirm on first live call.
EVENT_TYPE = "concerts"
PER_PAGE = 100
MAX_ATTEMPTS = 5
MAX_WAIT = 60.0  # seconds; upper bound on any single backoff sleep
# 429/403 problem types that must never be retried.
NO_RETRY_SLUGS = {"quota-exceeded", "quota-hard-cap"}


class JamBaseError(Exception):
    """API error. Never includes the API key."""


class JamBaseQuotaError(JamBaseError):
    """Quota exhausted; retrying will not help."""


def _problem_slug(resp: httpx.Response) -> str:
    try:
        return str(resp.json().get("type", "")).rstrip("/").rsplit("/", 1)[-1]
    except ValueError:
        return ""


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def parse_event(d: dict) -> RawEvent | None:
    """Convert one JamBase event object to a RawEvent. Returns None if unusable or cancelled."""
    if d.get("eventStatus") == "cancelled":
        return None
    starts = _parse_dt(d.get("startDate"))
    ident = d.get("identifier")
    if not starts or not ident:
        return None

    performers = sorted(
        (p for p in (d.get("performer") or []) if p.get("name")),
        key=lambda p: (not p.get("x-isHeadliner", False), p.get("x-performanceRank") or 999),
    )
    loc = d.get("location") or {}
    geo = loc.get("geo") or {}
    addr = loc.get("address") or {}

    offers = d.get("offers") or []
    primary = next((o for o in offers if o.get("category") == "ticketingLinkPrimary" and o.get("url")), None)
    ticket = (primary or next((o for o in offers if o.get("url")), {})).get("url")

    return RawEvent(
        source="jambase",
        source_id=str(ident),
        name=d.get("name") or "",
        starts_at=starts,
        performers=[p["name"] for p in performers],
        performer_genres={p["name"]: list(p["genre"]) for p in performers if p.get("genre")},
        venue=loc.get("name"),
        city=addr.get("addressLocality"),
        lat=geo.get("latitude"),
        lon=geo.get("longitude"),
        url=ticket or d.get("url"),
    )


class JamBaseProvider:
    name = "jambase"

    def __init__(
        self,
        api_key: str,
        user_agent: str,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        max_pages: int = 30,
    ):
        if not api_key:
            raise JamBaseError("JAMBASE_API_KEY is not set")
        self._headers = {
            "Authorization": f"Bearer {api_key}",
            "User-Agent": user_agent,
            "Accept": "application/json",
        }
        self._client = client or httpx.Client(timeout=30)
        self._sleep = sleep
        self.max_pages = max_pages  # hard cap on calls per search; protects the small trial quota

    def _get(self, path: str, params: dict | None = None) -> dict:
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                resp = self._client.get(BASE_URL + path, params=params, headers=self._headers)
            except httpx.TransportError as e:  # timeouts, connection resets: retry like a 5xx
                if attempt == MAX_ATTEMPTS:
                    raise JamBaseError(f"JamBase request failed: {type(e).__name__}") from None
                self._sleep(min(MAX_WAIT, 2.0**attempt))
                continue
            if resp.status_code < 400:
                try:
                    return resp.json()
                except ValueError:
                    raise JamBaseError("JamBase returned invalid JSON") from None
            slug = _problem_slug(resp)
            if slug in NO_RETRY_SLUGS:
                raise JamBaseQuotaError(f"JamBase quota exhausted ({resp.status_code} {slug})")
            retryable = resp.status_code == 429 or resp.status_code >= 500
            if not retryable or attempt == MAX_ATTEMPTS:
                raise JamBaseError(f"JamBase request failed: {resp.status_code} {slug or resp.reason_phrase}")
            retry_after = resp.headers.get("Retry-After")
            wait = float(retry_after) if retry_after and retry_after.isdigit() else 2.0**attempt
            self._sleep(min(MAX_WAIT, wait))  # never sleep unboundedly on a server-supplied value
        raise JamBaseError("unreachable")

    def quota(self) -> dict:
        """Usage info. The quota endpoint does not count against the quota."""
        return self._get("/quota")

    def search(
        self, *, lat: float, lon: float, radius_miles: int, date_from: date, date_to: date
    ) -> Iterator[RawEvent]:
        params = {
            "geoLatitude": lat,
            "geoLongitude": lon,
            "geoRadiusAmount": radius_miles,
            "geoRadiusUnits": "mi",
            "eventType": EVENT_TYPE,
            "eventDateFrom": date_from.isoformat(),
            "eventDateTo": date_to.isoformat(),
            "perPage": PER_PAGE,
            "page": 1,
        }
        while params["page"] <= self.max_pages:
            data = self._get("/events", params)
            for raw in data.get("events") or []:
                ev = parse_event(raw)
                if ev:
                    yield ev
            total_pages = (data.get("pagination") or {}).get("totalPages") or 1
            if params["page"] >= total_pages:
                return
            params["page"] += 1
        # Only reached when max_pages stopped us before the last page.
        log.warning("JamBase search truncated at %d pages; results are partial", self.max_pages)
