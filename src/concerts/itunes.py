"""Genres from the iTunes Search API: free, no key, no account.

Apple labels each artist with one broad genre ("Hip-Hop/Rap", "House", "Dance"), which is coarse but
covers many small acts that Wikidata and MusicBrainz lack. Matching is strict: only entries whose
name equals the artist's name (ignoring case and punctuation) count, and if namesakes disagree about
the genre we refuse to guess.
"""

from __future__ import annotations

import time
from collections.abc import Callable

import httpx

from .genres import Lookup, ProviderError, canon_genre
from .profile import normalize_name
from .taxonomy import buckets_for

ITUNES_URL = "https://itunes.apple.com/search"


class ItunesError(ProviderError):
    pass


def pick_genre(name: str, results: list[dict]) -> Lookup:
    """The genre for `name` from search results, or no_match / ambiguous."""
    want = normalize_name(name)
    exact = [r for r in results if normalize_name(str(r.get("artistName", ""))) == want]
    genres = {canon_genre(str(r["primaryGenreName"])) for r in exact if r.get("primaryGenreName")}
    if len(genres) > 1:
        return Lookup("ambiguous", [])
    usable = [g for g in genres if buckets_for(g)]  # "Anime" and the like say nothing we can place
    return Lookup("matched", usable) if usable else Lookup("no_match", [])


class ItunesClient:
    source = "itunes"

    def __init__(
        self,
        *,
        min_interval: float = 1.5,  # Apple documents about 20 requests a minute
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self._client = client or httpx.Client(timeout=20.0)
        self._min_interval = min_interval
        self._sleep = sleep
        self._last = 0.0

    def find(self, name: str) -> Lookup:
        wait = self._min_interval - (time.monotonic() - self._last)
        if wait > 0:
            self._sleep(wait)
        self._last = time.monotonic()
        try:
            resp = self._client.get(ITUNES_URL, params={"term": name, "entity": "musicArtist", "limit": "5"})
        except httpx.HTTPError as e:
            raise ItunesError(f"iTunes request failed: {type(e).__name__}") from None
        if resp.status_code in (403, 429, 503):  # rate limited or blocked: stop, do not hammer
            raise ItunesError(f"iTunes is throttling us (HTTP {resp.status_code})")
        if resp.status_code != 200:
            raise ItunesError(f"iTunes returned HTTP {resp.status_code}")
        try:
            return pick_genre(name, resp.json().get("results", []))
        except (ValueError, AttributeError):
            raise ItunesError("iTunes returned invalid JSON") from None
