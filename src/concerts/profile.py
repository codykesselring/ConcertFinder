"""Taste profiler: turns a user's Spotify listening data into a weighted artist/genre profile.

`compute_profile` is a pure function (easy to test). `refresh_profile` does the I/O and
caches the result on the user row. No LLM is used here.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy.orm import Session

from . import spotify
from .db import User
from .security import decrypt

# Recent listening counts more than long-term history.
TERM_WEIGHTS = {"short_term": 3.0, "medium_term": 2.0, "long_term": 1.0}
FOLLOW_BONUS = 0.5
CACHE_TTL = timedelta(days=7)
MIN_FORCE_INTERVAL = timedelta(minutes=5)  # limits how often "Refresh now" can hit Spotify


# user id -> earliest time we may call Spotify again after a failure (per process, in memory).
_retry_after: dict[int, datetime] = {}


def _utcnow() -> datetime:
    """Naive UTC, matching the naive DateTime columns."""
    return datetime.now(UTC).replace(tzinfo=None)


def normalize_name(name: str) -> str:
    """Lowercase and strip punctuation and 'feat.' tails, for matching across APIs.

    Only feat/ft/featuring is treated as a credit separator. 'with' is NOT, because it
    appears in real band names ("Dance with the Dead", "Man with a Mission").
    """
    n = name.lower()
    n = re.split(r"\s+(?:feat\.?|ft\.?|featuring)\s+", n)[0]
    n = n.replace("&", " and ")
    n = re.sub(r"[^a-z0-9\s]", "", n)
    return re.sub(r"\s+", " ", n).strip()


def compute_profile(top_by_range: dict[str, list[dict]], followed: list[dict]) -> dict:
    """Build {'artists': {spotify_id: {...}}, 'genres': {genre: weight}} from raw Spotify items."""
    artists: dict[str, dict] = {}

    def entry(a: dict) -> dict:
        return artists.setdefault(
            a["id"],
            {
                "name": a["name"],
                "norm": normalize_name(a["name"]),
                "genres": list(a.get("genres") or []),  # Spotify may omit genres; tolerate that
                "weight": 0.0,
                "followed": False,
            },
        )

    for term, items in top_by_range.items():
        tw = TERM_WEIGHTS.get(term, 1.0)
        n = len(items)
        for rank, a in enumerate(items):
            entry(a)["weight"] += tw * (n - rank) / n  # rank 0 -> full term weight

    for a in followed:
        e = entry(a)
        if not e["followed"]:
            e["weight"] += FOLLOW_BONUS
            e["followed"] = True

    for e in artists.values():
        e["weight"] = round(e["weight"], 4)
    genres = aggregate_genres(artists)
    return {"artists": artists, "genres": genres, "has_genres": bool(genres)}


def aggregate_genres(artists: dict[str, dict]) -> dict[str, float]:
    """Genre -> summed weight of the artists that carry it, heaviest first."""
    genres: dict[str, float] = {}
    for e in artists.values():
        for g in e["genres"]:
            genres[g] = genres.get(g, 0.0) + e["weight"]
    return {g: round(w, 4) for g, w in sorted(genres.items(), key=lambda kv: -kv[1])}


def apply_genre_map(profile: dict, genre_map: dict[str, list[str]]) -> dict:
    """Fill genres for artists that have none, from {normalized name: genres}. Mutates `profile`.

    Artists that already have genres (from Spotify) are left alone.
    """
    for e in profile["artists"].values():
        if not e["genres"] and e.get("norm") in genre_map:
            e["genres"] = list(genre_map[e["norm"]])
    profile["genres"] = aggregate_genres(profile["artists"])
    profile["has_genres"] = bool(profile["genres"])
    return profile


def access_token_for(user: User) -> str:
    if not user.refresh_token_enc:
        raise RuntimeError("User has no stored Spotify token; they must log in again")
    return spotify.refresh_access_token(decrypt(user.refresh_token_enc))["access_token"]


def refresh_profile(session: Session, user: User, force: bool = False) -> dict:
    """Return the user's profile, rebuilding it if missing, stale, or forced.

    If Spotify errors and a cached profile exists, the stale profile is returned instead of
    failing. `force` is rate-limited to once per MIN_FORCE_INTERVAL.
    """
    cached = user.profile_json
    now = _utcnow()
    age = now - user.profile_updated_at if user.profile_updated_at else None
    if cached and age is not None:
        if age < MIN_FORCE_INTERVAL or (age < CACHE_TTL and not force):
            return cached
        # Spotify failed recently: don't retry on every page load.
        if _retry_after.get(user.id, now) > now:
            return cached
    try:
        token = access_token_for(user)
        top = {t: spotify.top_artists(token, t, 50) for t in TERM_WEIGHTS}
        followed = spotify.followed_artists(token)
    except httpx.HTTPError:
        if cached:
            _retry_after[user.id] = now + MIN_FORCE_INTERVAL
            return cached  # e.g. a 429; keep serving the last good profile
        raise
    _retry_after.pop(user.id, None)
    user.profile_json = compute_profile(top, followed)
    user.profile_updated_at = _utcnow()
    session.commit()
    return user.profile_json


def top_artists_by_weight(profile: dict, n: int = 10) -> list[dict]:
    return sorted(profile["artists"].values(), key=lambda a: -a["weight"])[:n]
