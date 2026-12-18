"""JamBase provider tests. Sample payloads follow the published spec but are NOT live captures."""

from datetime import date

import httpx
import pytest

from concerts.events.jambase import JamBaseError, JamBaseProvider, JamBaseQuotaError, parse_event

EVENT = {
    "identifier": "jambase:123",
    "name": "Big Show",
    "startDate": "2026-05-01T20:00:00",
    "eventStatus": "scheduled",
    "url": "https://www.jambase.com/show/big-show",
    "location": {
        "name": "The Crocodile",
        "geo": {"latitude": 47.61, "longitude": -122.35},
        "address": {"addressLocality": "Seattle"},
    },
    "performer": [
        {"name": "Opener", "x-isHeadliner": False, "x-performanceRank": 2},
        {"name": "Headliner", "x-isHeadliner": True, "x-performanceRank": 1},
    ],
    "offers": [
        {"url": "https://tix.example/secondary", "category": "ticketingLinkSecondary"},
        {"url": "https://tix.example/primary", "category": "ticketingLinkPrimary"},
    ],
}


def provider(handler, **kw):
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return JamBaseProvider("test-key", "UA/1.0", client=client, sleep=lambda s: None, **kw)


def search(p):
    return list(
        p.search(lat=47.6, lon=-122.3, radius_miles=50, date_from=date(2026, 5, 1), date_to=date(2026, 6, 1))
    )


def test_parse_event_fields_and_headliner_first():
    ev = parse_event(EVENT)
    assert ev.source == "jambase" and ev.source_id == "jambase:123"
    assert ev.performers == ["Headliner", "Opener"]
    assert (ev.venue, ev.city, ev.lat, ev.lon) == ("The Crocodile", "Seattle", 47.61, -122.35)
    assert ev.url == "https://tix.example/primary"  # primary ticket link, unmodified
    assert ev.starts_at.year == 2026 and ev.starts_at.tzinfo is None


def test_parse_event_collects_performer_genres():
    event = {
        **EVENT,
        "performer": [
            {"name": "Headliner", "x-isHeadliner": True, "genre": ["punk", "rock"]},
            {"name": "Opener", "x-isHeadliner": False},
        ],
    }
    assert parse_event(event).performer_genres == {"Headliner": ["punk", "rock"]}


def test_parse_event_falls_back_to_event_url_and_tolerates_missing_parts():
    ev = parse_event({"identifier": "jambase:1", "startDate": "2026-05-01", "name": "X"})
    assert ev.url is None and ev.performers == [] and ev.venue is None


def test_parse_event_skips_cancelled_and_unusable():
    assert parse_event({**EVENT, "eventStatus": "cancelled"}) is None
    assert parse_event({"name": "no id or date"}) is None
    assert parse_event({"identifier": "jambase:1", "startDate": "garbage"}) is None


def test_search_sends_auth_headers_and_params():
    seen = {}

    def handler(req: httpx.Request):
        seen["h"], seen["q"] = req.headers, dict(req.url.params)
        return httpx.Response(200, json={"events": [], "pagination": {"totalPages": 1}})

    search(provider(handler))
    assert seen["h"]["authorization"] == "Bearer test-key" and seen["h"]["user-agent"] == "UA/1.0"
    assert seen["q"]["geoLatitude"] == "47.6" and seen["q"]["geoRadiusAmount"] == "50"
    assert seen["q"]["eventDateFrom"] == "2026-05-01" and seen["q"]["perPage"] == "100"


def test_search_paginates_until_total_pages():
    pages = []

    def handler(req):
        n = int(req.url.params["page"])
        pages.append(n)
        return httpx.Response(
            200,
            json={
                "events": [{**EVENT, "identifier": f"jambase:{n}"}],
                "pagination": {"page": n, "totalPages": 3},
            },
        )

    assert [e.source_id for e in search(provider(handler))] == ["jambase:1", "jambase:2", "jambase:3"]
    assert pages == [1, 2, 3]


def test_search_respects_max_pages_cap():
    def handler(req):
        return httpx.Response(200, json={"events": [], "pagination": {"totalPages": 99}})

    p = provider(handler, max_pages=2)
    calls = []
    orig = p._get
    p._get = lambda *a, **k: (calls.append(1), orig(*a, **k))[1]
    search(p)
    assert len(calls) == 2


def test_retries_429_then_succeeds_and_honors_retry_after():
    n = {"c": 0}
    waits = []

    def handler(req):
        n["c"] += 1
        if n["c"] < 3:
            return httpx.Response(
                429,
                headers={"Retry-After": "7"},
                json={"type": "https://api.data.jambase.com/errors/rate-limit-exceeded"},
            )
        return httpx.Response(200, json={"events": [EVENT], "pagination": {"totalPages": 1}})

    p = provider(handler)
    p._sleep = waits.append
    assert len(search(p)) == 1 and waits == [7.0, 7.0]


def test_quota_exhausted_is_not_retried():
    n = {"c": 0}

    def handler(req):
        n["c"] += 1
        return httpx.Response(429, json={"type": "https://api.data.jambase.com/errors/quota-exceeded"})

    with pytest.raises(JamBaseQuotaError):
        search(provider(handler))
    assert n["c"] == 1


def test_client_errors_are_not_retried_and_never_leak_the_key():
    n = {"c": 0}

    def handler(req):
        n["c"] += 1
        return httpx.Response(401, json={"type": "https://api.data.jambase.com/errors/unauthorized"})

    with pytest.raises(JamBaseError) as e:
        search(provider(handler))
    assert n["c"] == 1 and "test-key" not in str(e.value)


def test_gives_up_after_repeated_server_errors():
    n = {"c": 0}

    def handler(req):
        n["c"] += 1
        return httpx.Response(503)

    with pytest.raises(JamBaseError):
        search(provider(handler))
    assert n["c"] == 5


def test_missing_key_is_rejected():
    with pytest.raises(JamBaseError):
        JamBaseProvider("", "UA")


def test_transport_errors_are_retried_then_succeed():
    n = {"c": 0}

    def handler(req):
        n["c"] += 1
        if n["c"] < 3:
            raise httpx.ConnectTimeout("slow", request=req)
        return httpx.Response(200, json={"events": [EVENT], "pagination": {"totalPages": 1}})

    assert len(search(provider(handler))) == 1 and n["c"] == 3


def test_persistent_timeout_raises_jambase_error():
    def handler(req):
        raise httpx.ReadTimeout("slow", request=req)

    with pytest.raises(JamBaseError) as e:
        search(provider(handler))
    assert "ReadTimeout" in str(e.value) and "test-key" not in str(e.value)


def test_invalid_json_on_200_raises_jambase_error():
    with pytest.raises(JamBaseError):
        search(provider(lambda req: httpx.Response(200, content=b"<html>oops</html>")))


def test_retry_after_is_capped():
    waits = []
    n = {"c": 0}

    def handler(req):
        n["c"] += 1
        if n["c"] == 1:
            return httpx.Response(
                429,
                headers={"Retry-After": "86400"},
                json={"type": "https://api.data.jambase.com/errors/rate-limit-exceeded"},
            )
        return httpx.Response(200, json={"events": [], "pagination": {"totalPages": 1}})

    p = provider(handler)
    p._sleep = waits.append
    search(p)
    assert waits == [60.0]


def test_truncation_by_max_pages_is_logged(caplog):
    def handler(req):
        return httpx.Response(200, json={"events": [], "pagination": {"totalPages": 9}})

    with caplog.at_level("WARNING", logger="concerts.events.jambase"):
        search(provider(handler, max_pages=2))
    assert "truncated" in caplog.text


def test_no_truncation_warning_when_all_pages_fetched(caplog):
    def handler(req):
        return httpx.Response(200, json={"events": [], "pagination": {"totalPages": 2}})

    with caplog.at_level("WARNING", logger="concerts.events.jambase"):
        search(provider(handler, max_pages=2))
    assert "truncated" not in caplog.text
