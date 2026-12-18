"""Genre enrichment for artists Spotify gives us no genres for.

Spotify (dev mode) returns no genres, so genres come from, in order:
  1. JamBase performer genres we already stored with synced events (free, no API call);
  2. MusicBrainz artist tags (free, no key, strictly rate limited: ~1 request/second).

Results are cached in the shared `artist_genres` table. Lookups only happen in the batch CLI
(`python -m concerts.genres`), never on a page load. The dashboard just reads the cache.

Matching is conservative: a MusicBrainz hit is used only if its name equals the artist's
normalized name and it is not ambiguous with another equally-scored artist. Wrong genres would
quietly poison recommendations later, so "no genres" beats "wrong genres".

Licence note: MusicBrainz tags are CC BY-NC-SA. Fine for this personal, non-commercial use;
revisit before any commercial deployment.
"""

from __future__ import annotations

import argparse
import copy
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import settings
from .db import ArtistGenre, EventPerformer, SessionLocal, User, init_db
from .profile import apply_genre_map, normalize_name

log = logging.getLogger(__name__)

MB_URL = "https://musicbrainz.org/ws/2/artist"
DEFAULT_USER_AGENT = "ConcertFinder/0.1 (personal, non-commercial)"
MIN_SCORE = 90
AMBIGUITY_MARGIN = 5  # another exact-name hit within this many score points => ambiguous
MAX_GENRES = 5
RETRY_MISSES_AFTER = timedelta(days=30)
MAX_WAIT = 30.0  # never sleep longer than this for a Retry-After

# MusicBrainz tags are user-generated: drop places, nationalities and non-genre junk.
STOP_TAGS = {
    "seen live", "favorites", "favourite", "favorite", "american", "british", "english", "australian",
    "canadian", "german", "french", "swedish", "japanese", "korean", "usa", "uk", "australia",
    "canada", "male vocalists", "female vocalists", "poetry", "spoken word", "books", "audiobook",
    "devotional", "beats", "club", "00s", "10s", "20s", "90s", "80s", "70s", "60s",
}  # fmt: skip


class MusicBrainzError(Exception):
    """A lookup could not be completed (rate limited, down, or network failure). Never has secrets."""


@dataclass
class Lookup:
    status: str  # 'matched' | 'no_match' | 'ambiguous'
    genres: list[str]
    mbid: str | None = None


def clean_tags(tags: list[dict], limit: int = MAX_GENRES) -> list[str]:
    """Top tags by vote count, minus junk. Zero-vote tags are ignored."""
    ranked = sorted(
        (t for t in tags if t.get("count", 0) >= 1 and t.get("name")),
        key=lambda t: -t["count"],
    )
    out: list[str] = []
    for t in ranked:
        name = t["name"].strip().lower()
        if name and name not in STOP_TAGS and name not in out:
            out.append(name)
        if len(out) == limit:
            break
    return out


def pick_match(name: str, candidates: list[dict]) -> Lookup:
    """Choose the MusicBrainz artist for `name`, or say we can't do so safely."""
    norm = normalize_name(name)

    def known_as(c: dict) -> set[str]:
        # Artists get renamed (Kanye West is now "Ye"); aliases keep the link.
        aliases = (a.get("name", "") for a in c.get("aliases") or [])
        return {normalize_name(n) for n in (c.get("name", ""), *aliases)}

    exact = [c for c in candidates if c.get("score", 0) >= MIN_SCORE and norm in known_as(c)]
    if not exact:
        return Lookup("no_match", [])
    exact.sort(key=lambda c: -c["score"])
    if len(exact) > 1 and exact[0]["score"] - exact[1]["score"] <= AMBIGUITY_MARGIN:
        return Lookup("ambiguous", [])
    best = exact[0]
    genres = clean_tags(best.get("tags") or [])
    return Lookup("matched" if genres else "no_match", genres, best.get("id"))


class MusicBrainzClient:
    def __init__(
        self,
        user_agent: str,
        *,
        min_interval: float = 2.0,  # documented limit is 1/s; stay well under it (shared IPs get throttled)
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        max_attempts: int = 3,
    ):
        self._client = client or httpx.Client(timeout=20.0)
        self._headers = {"User-Agent": user_agent, "Accept": "application/json"}
        self._min_interval = min_interval
        self._sleep = sleep
        self._max_attempts = max_attempts
        self._last = 0.0

    def _pace(self) -> None:
        wait = self._min_interval - (time.monotonic() - self._last)
        if wait > 0:
            self._sleep(wait)
        self._last = time.monotonic()

    def find(self, name: str) -> Lookup:
        phrase = name.replace("\\", " ").replace('"', " ")  # inside a Lucene phrase only \ and " are special
        query = {"query": f'artist:"{phrase}"', "fmt": "json", "limit": "5"}
        for attempt in range(1, self._max_attempts + 1):
            self._pace()
            try:
                resp = self._client.get(MB_URL, params=query, headers=self._headers)
            except httpx.HTTPError as e:
                if attempt == self._max_attempts:
                    raise MusicBrainzError(f"MusicBrainz request failed: {type(e).__name__}") from None
                self._sleep(2.0 * attempt)
                continue
            if resp.status_code in (429, 503):  # their rate-limit / overload responses
                if attempt == self._max_attempts:
                    raise MusicBrainzError(f"MusicBrainz is throttling us (HTTP {resp.status_code})")
                try:
                    retry = float(resp.headers.get("Retry-After", "5"))
                except ValueError:
                    retry = 5.0
                self._sleep(min(max(retry, 1.0) * attempt, MAX_WAIT))
                continue
            if (
                resp.status_code == 400
            ):  # a name MusicBrainz cannot parse is this artist's problem, not the run's
                return Lookup("no_match", [])
            if resp.status_code != 200:
                raise MusicBrainzError(f"MusicBrainz returned HTTP {resp.status_code}")
            try:
                return pick_match(name, resp.json().get("artists", []))
            except ValueError:
                raise MusicBrainzError("MusicBrainz returned invalid JSON") from None
        raise MusicBrainzError("MusicBrainz lookup failed")  # unreachable; keeps type checkers happy


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def seed_from_events(session: Session) -> int:
    """Copy JamBase performer genres into the cache (never overwrites an existing row)."""
    have = set(session.scalars(select(ArtistGenre.norm)))
    added: dict[str, ArtistGenre] = {}
    for p in session.scalars(select(EventPerformer).where(EventPerformer.norm != "")):
        if p.norm in have or p.norm in added or not p.genres:
            continue
        added[p.norm] = ArtistGenre(
            norm=p.norm, name=p.name, genres=list(p.genres)[:MAX_GENRES], source="jambase", fetched_at=_now()
        )
    session.add_all(added.values())
    session.commit()
    return len(added)


@dataclass
class EnrichResult:
    wanted: int = 0  # artists with no Spotify genres
    already_cached: int = 0
    looked_up: int = 0
    matched: int = 0
    no_match: int = 0
    ambiguous: int = 0
    deferred: int = 0  # needed a lookup but over the per-run budget or stopped early
    stopped_early: str | None = None


def enrich(
    session: Session,
    artists: list[tuple[str, str]],
    client: MusicBrainzClient | None,
    *,
    max_lookups: int = 60,
    now: datetime | None = None,
) -> EnrichResult:
    """Fill the cache for `artists` ([(name, norm)]). `client=None` means report only (dry run)."""
    now = now or _now()
    res = EnrichResult(wanted=len(artists))
    rows = {
        r.norm: r
        for r in session.scalars(select(ArtistGenre).where(ArtistGenre.norm.in_([n for _, n in artists])))
    }
    todo: list[tuple[str, str]] = []
    for name, norm in artists:
        row = rows.get(norm)
        fresh_miss = row and row.status != "matched" and now - row.fetched_at < RETRY_MISSES_AFTER
        if row and (row.status == "matched" or fresh_miss):
            res.already_cached += 1
        else:
            todo.append((name, norm))
    for name, norm in todo:
        if client is None or res.looked_up >= max_lookups or res.stopped_early:
            res.deferred += 1
            continue
        try:
            found = client.find(name)
        except MusicBrainzError as e:
            res.stopped_early = str(e)  # stop hammering a service that is saying no
            res.deferred += 1
            continue
        res.looked_up += 1
        setattr(res, found.status, getattr(res, found.status) + 1)
        row = rows.get(norm) or ArtistGenre(norm=norm)
        row.name, row.genres, row.source = name, found.genres, "musicbrainz"
        row.status, row.mbid, row.fetched_at = found.status, found.mbid, now
        session.merge(row)
        session.commit()  # keep progress if a later lookup fails
    return res


def genre_map(session: Session, norms: list[str]) -> dict[str, list[str]]:
    """{norm: genres} for artists with usable cached genres."""
    if not norms:
        return {}
    rows = session.scalars(
        select(ArtistGenre).where(ArtistGenre.norm.in_(norms), ArtistGenre.status == "matched")
    )
    return {r.norm: list(r.genres) for r in rows}


def with_genres(session: Session, profile: dict) -> dict:
    """A copy of `profile` with genres filled in from the cache. Does not mutate the original."""
    norms = [a["norm"] for a in profile.get("artists", {}).values() if not a.get("genres") and a.get("norm")]
    return apply_genre_map(copy.deepcopy(profile), genre_map(session, norms))


def artists_needing_genres(profile: dict) -> list[tuple[str, str]]:
    """(name, norm) for the profile's artists that have no genres, strongest listening first."""
    items = [a for a in profile.get("artists", {}).values() if not a.get("genres") and a.get("norm")]
    items.sort(key=lambda a: -a["weight"])
    seen: set[str] = set()
    out = []
    for a in items:
        if a["norm"] not in seen:
            seen.add(a["norm"])
            out.append((a["name"], a["norm"]))
    return out


def main(
    argv: list[str] | None = None,
    *,
    client: MusicBrainzClient | None = None,
    session_factory=None,
) -> int:
    ap = argparse.ArgumentParser(description="Fill genre cache for artists Spotify gave no genres for")
    ap.add_argument(
        "--dry-run", action="store_true", help="report what would be looked up; no network or writes"
    )
    ap.add_argument("--max", type=int, default=60, help="maximum MusicBrainz lookups this run")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    if session_factory is None:
        init_db()
        session_factory = SessionLocal
    with session_factory() as session:
        wanted: dict[str, str] = {}
        for user in session.scalars(select(User)):
            if user.profile_json:
                wanted.update({norm: name for name, norm in artists_needing_genres(user.profile_json)})
        if not args.dry_run:
            print(f"Seeded {seed_from_events(session)} artists from JamBase event genres")
        live = (
            None
            if args.dry_run
            else (client or MusicBrainzClient(settings.musicbrainz_user_agent.strip() or DEFAULT_USER_AGENT))
        )
        res = enrich(session, [(n, k) for k, n in wanted.items()], live, max_lookups=args.max)
    print(
        f"{'DRY RUN: ' if args.dry_run else ''}{res.wanted} artists lack genres: "
        f"{res.already_cached} cached, {res.looked_up} looked up "
        f"({res.matched} matched, {res.no_match} no match, {res.ambiguous} ambiguous), "
        f"{res.deferred} deferred"
    )
    if res.stopped_early:
        print(f"Stopped early: {res.stopped_early}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
