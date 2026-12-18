import itertools
from datetime import timedelta

import httpx
import pytest

from concerts import profile as prof
from concerts import spotify
from concerts.profile import (
    FOLLOW_BONUS,
    compute_profile,
    normalize_name,
    refresh_profile,
    top_artists_by_weight,
)


class FakeSession:
    def __init__(self):
        self.commits = 0

    def commit(self):
        self.commits += 1


_ids = itertools.count(1)


class FakeUser:
    def __init__(self, profile=None, age=None):
        # Unique per instance. id(self) is a memory address that gets reused after garbage
        # collection, which made tests collide through the module-level throttle dict.
        self.id = next(_ids)
        self.refresh_token_enc = "x"
        self.profile_json = profile
        self.profile_updated_at = prof._utcnow() - age if age is not None else None


@pytest.fixture
def spotify_calls(monkeypatch):
    calls = {"n": 0, "fail": False}
    prof._retry_after.clear()  # module-level state must not leak between tests

    def top(token, term, limit):
        calls["n"] += 1
        if calls["fail"]:
            raise httpx.HTTPError("429")
        return [{"id": "a", "name": "A"}]

    monkeypatch.setattr(prof, "access_token_for", lambda u: "tok")
    monkeypatch.setattr(spotify, "top_artists", top)
    monkeypatch.setattr(spotify, "followed_artists", lambda t: [])
    return calls


def A(i, name, genres=()):
    return {"id": i, "name": name, "genres": list(genres)}


def test_normalize_name_keeps_with_in_band_names():
    assert normalize_name("Dance with the Dead") == "dance with the dead"
    assert normalize_name("Man with a Mission") == "man with a mission"


def test_normalize_name():
    assert normalize_name("Artist feat. Someone") == "artist"
    assert normalize_name("Florence + The Machine") == "florence the machine"
    assert normalize_name("Simon & Garfunkel") == "simon and garfunkel"
    assert normalize_name("  AC/DC ") == "acdc"


def test_recent_listening_outweighs_long_term():
    top = {
        "short_term": [A("a", "A", ["rock"]), A("b", "B", ["jazz"])],
        "long_term": [A("b", "B", ["jazz"]), A("a", "A", ["rock"])],
    }
    p = compute_profile(top, [])
    # A: 3*1 + 1*0.5 = 3.5 ; B: 3*0.5 + 1*1 = 2.5
    assert p["artists"]["a"]["weight"] > p["artists"]["b"]["weight"]
    assert [a["name"] for a in top_artists_by_weight(p, 2)] == ["A", "B"]


def test_follow_bonus_applied_once_and_creates_artist():
    followed = [A("z", "Z", ["folk"]), A("z", "Z", ["folk"])]
    p = compute_profile({}, followed)
    assert p["artists"]["z"]["weight"] == FOLLOW_BONUS
    assert p["artists"]["z"]["followed"] is True


def test_genre_weights_sum_artist_weights():
    top = {"medium_term": [A("a", "A", ["indie", "rock"]), A("b", "B", ["indie"])]}
    p = compute_profile(top, [])
    wa, wb = p["artists"]["a"]["weight"], p["artists"]["b"]["weight"]
    assert p["genres"]["indie"] == round(wa + wb, 4)
    assert p["genres"]["rock"] == round(wa, 4)
    assert list(p["genres"])[0] == "indie"  # sorted by weight desc


def test_missing_genres_are_tolerated():
    p = compute_profile({"short_term": [{"id": "a", "name": "A"}]}, [])
    assert p["has_genres"] is False
    assert p["artists"]["a"]["genres"] == []


def test_empty_inputs():
    p = compute_profile({}, [])
    assert p == {"artists": {}, "genres": {}, "has_genres": False}


def test_followed_artists_pages_with_after_cursor(monkeypatch):
    pages = [
        {"artists": {"items": [{"id": "1"}, {"id": "2"}], "cursors": {"after": "2"}}},
        {"artists": {"items": [{"id": "3"}], "cursors": {"after": None}}},
    ]
    seen = []

    def fake_get(token, path, **params):
        seen.append(params.get("after"))
        return pages[len(seen) - 1]

    monkeypatch.setattr(spotify, "get", fake_get)
    assert [a["id"] for a in spotify.followed_artists("t")] == ["1", "2", "3"]
    assert seen == [None, "2"]


def test_refresh_builds_and_caches_when_empty(spotify_calls):
    s, u = FakeSession(), FakeUser()
    p = refresh_profile(s, u)
    assert "a" in p["artists"] and s.commits == 1 and u.profile_updated_at is not None
    assert spotify_calls["n"] == 3  # one per time range


def test_fresh_cache_skips_spotify(spotify_calls):
    u = FakeUser(profile={"artists": {}}, age=timedelta(days=1))
    assert refresh_profile(FakeSession(), u) is u.profile_json
    assert spotify_calls["n"] == 0


def test_stale_cache_rebuilds(spotify_calls):
    u = FakeUser(profile={"artists": {}}, age=timedelta(days=8))
    refresh_profile(FakeSession(), u)
    assert spotify_calls["n"] == 3


def test_force_is_rate_limited_but_works_after_interval(spotify_calls):
    u = FakeUser(profile={"artists": {}}, age=timedelta(minutes=1))
    refresh_profile(FakeSession(), u, force=True)
    assert spotify_calls["n"] == 0  # too soon
    u.profile_updated_at = prof._utcnow() - timedelta(minutes=10)
    refresh_profile(FakeSession(), u, force=True)
    assert spotify_calls["n"] == 3


def test_spotify_error_falls_back_to_stale_profile(spotify_calls):
    spotify_calls["fail"] = True
    stale = {"artists": {"old": {}}}
    u = FakeUser(profile=stale, age=timedelta(days=8))
    assert refresh_profile(FakeSession(), u) is stale


def test_spotify_error_without_cache_raises(spotify_calls):
    spotify_calls["fail"] = True
    with pytest.raises(httpx.HTTPError):
        refresh_profile(FakeSession(), FakeUser())


def test_failed_refresh_is_throttled(spotify_calls):
    spotify_calls["fail"] = True
    u = FakeUser(profile={"artists": {}}, age=timedelta(days=8))
    refresh_profile(FakeSession(), u)
    first = spotify_calls["n"]
    assert first >= 1
    refresh_profile(FakeSession(), u)  # immediately again: must not hit Spotify
    assert spotify_calls["n"] == first
    prof._retry_after[u.id] = prof._utcnow() - timedelta(seconds=1)  # window elapsed
    refresh_profile(FakeSession(), u)
    assert spotify_calls["n"] > first
