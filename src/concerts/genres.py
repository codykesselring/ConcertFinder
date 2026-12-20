"""Genre enrichment for artists Spotify gives us no genres for.

Spotify (dev mode) returns no genres, so genres come from, in order:
  1. JamBase performer genres we already stored with synced events (free, no API call);
  2. Wikidata (free, no key, ~40 artists per request; see wikidata.py), the default;
  3. MusicBrainz artist tags, opt-in with --musicbrainz (free, but it throttles anonymous clients).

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
import math
import re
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
FALLBACK_LOOKUPS = 40  # MusicBrainz lookups per run for artists Wikidata could not label
MAX_WAIT = 30.0  # never sleep longer than this for a Retry-After


def retry_after_seconds(value: str | None, default: float = 5.0) -> float:
    """Seconds from a Retry-After header; junk, 'nan' and 'inf' fall back to the default."""
    try:
        seconds = float(value) if value is not None else default
    except ValueError:
        return default
    return seconds if math.isfinite(seconds) else default


# MusicBrainz tags are user-generated: drop places, nationalities and non-genre junk.
STOP_TAGS = {
    "seen live", "favorites", "favourite", "favorite", "american", "british", "english", "australian",
    "canadian", "german", "french", "swedish", "japanese", "korean", "usa", "uk", "australia",
    "canada", "male vocalists", "female vocalists", "poetry", "spoken word", "books", "audiobook",
    "devotional", "beats", "club", "00s", "10s", "20s", "90s", "80s", "70s", "60s",
}  # fmt: skip


class ProviderError(Exception):
    """A genre lookup could not be completed (rate limited, down, network). Never has secrets."""


class MusicBrainzError(ProviderError):
    pass


def canon_genre(genre: str) -> str:
    """One spelling per genre across sources: 'Hip-Hop' and 'hip hop' match; 'rock music' -> 'rock'."""
    g = re.sub(r"\s+", " ", genre.strip().lower().replace("-", " "))
    return re.sub(r"\s+music$", "", g)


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
        name = canon_genre(t["name"])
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
                retry = retry_after_seconds(resp.headers.get("Retry-After"))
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
    retry_misses: bool = False,
) -> EnrichResult:
    """Fill the cache for `artists` ([(name, norm)]). `client=None` means report only (dry run)."""
    now = now or _now()
    res = EnrichResult(wanted=len(artists))
    rows = {
        r.norm: r
        for r in session.scalars(select(ArtistGenre).where(ArtistGenre.norm.in_([n for _, n in artists])))
    }
    source = getattr(client, "source", "musicbrainz")
    todo: list[tuple[str, str]] = []
    for name, norm in artists:
        row = rows.get(norm)
        # A miss only counts for the provider that missed: another provider deserves its own try.
        fresh_miss = (
            not retry_misses
            and row
            and row.status != "matched"
            and row.source == source
            and now - row.fetched_at < RETRY_MISSES_AFTER
        )
        if row and (row.status == "matched" or fresh_miss):
            res.already_cached += 1
        else:
            todo.append((name, norm))
    # A client either looks up a batch at once (`find_many`, e.g. Wikidata) or one name at a time (`find`).
    batch_size = getattr(client, "batch_size", 1)
    find_many = getattr(client, "find_many", None) or (lambda names: {n: client.find(n) for n in names})
    i = 0
    while i < len(todo):
        if client is None or res.looked_up >= max_lookups or res.stopped_early:
            res.deferred += len(todo) - i
            break
        batch = todo[i : i + min(batch_size, max_lookups - res.looked_up)]
        i += len(batch)
        try:
            found = find_many([name for name, _ in batch])
        except ProviderError as e:
            res.stopped_early = str(e)  # stop hammering a service that is saying no
            res.deferred += len(batch)
            continue
        for name, norm in batch:
            hit = found.get(name) or Lookup("no_match", [])
            res.looked_up += 1
            setattr(res, hit.status, getattr(res, hit.status) + 1)
            row = rows.get(norm) or ArtistGenre(norm=norm)
            row.name, row.genres, row.source = name, hit.genres, source
            row.status, row.mbid, row.fetched_at = hit.status, hit.mbid, now
            session.merge(row)
        session.commit()  # keep progress if a later batch fails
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


def _real_client(musicbrainz: bool):
    user_agent = settings.musicbrainz_user_agent.strip() or DEFAULT_USER_AGENT  # one contact UA for both
    if musicbrainz:
        return MusicBrainzClient(user_agent)
    from .wikidata import WikidataClient  # local import: wikidata.py imports this module

    return WikidataClient(user_agent)


def main(
    argv: list[str] | None = None,
    *,
    client=None,
    fallback_client=None,
    itunes_client=None,
    llm_client=None,
    session_factory=None,
) -> int:
    """`client` / `fallback_client` / `llm_client` override the real providers (tests). Default:
    Wikidata, then MusicBrainz for what Wikidata could not label, then a model's best guess for the
    small acts neither knows."""
    ap = argparse.ArgumentParser(description="Fill genre cache for artists Spotify gave no genres for")
    ap.add_argument(
        "--dry-run", action="store_true", help="report what would be looked up; no network or writes"
    )
    ap.add_argument(
        "--musicbrainz",
        action="store_true",
        help="use MusicBrainz instead of Wikidata (slow: it throttles heavily)",
    )
    ap.add_argument(
        "--max", type=int, default=None, help="maximum lookups this run (default 1000; 60 for MB)"
    )
    ap.add_argument(
        "--retry-misses",
        action="store_true",
        help="look up artists again even if this provider recently found nothing",
    )
    ap.add_argument("--no-llm", action="store_true", help="skip the model's guesses for unlabelled artists")
    args = ap.parse_args(argv)
    limit = (60 if args.musicbrainz else 1000) if args.max is None else args.max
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
        live = None if args.dry_run else (client or _real_client(args.musicbrainz))
        res = enrich(
            session,
            [(n, k) for k, n in wanted.items()],
            live,
            max_lookups=limit,
            retry_misses=args.retry_misses,
        )
        fallback = None
        chained = client is None or fallback_client is not None
        if live is not None and chained and not args.musicbrainz and not res.stopped_early:
            # Wikidata only knows notable artists. Whatever it could not label gets a second chance
            # with MusicBrainz (tags from listeners), which also covers smaller acts.
            labelled = genre_map(session, list(wanted))  # one query, not one per artist
            left = [(n, k) for k, n in wanted.items() if k not in labelled]
            # Work through them in rotation: never-tried artists first, then the longest ago. Each
            # provider rewrites a miss's row, so without this the same first few artists would use
            # the whole per-run budget every week and the rest would never be tried.
            tried = {
                r.norm: r.fetched_at
                for r in session.scalars(
                    select(ArtistGenre).where(ArtistGenre.norm.in_([k for _, k in left]))
                )
            }
            left.sort(key=lambda t: tried.get(t[1], datetime.min))  # stable: ties keep strongest-first
            if left:
                fallback = enrich(
                    session,
                    left,
                    fallback_client or _real_client(True),
                    max_lookups=FALLBACK_LOOKUPS,
                    retry_misses=args.retry_misses,
                )
        itunes = None
        if (
            live is not None
            and (client is None or itunes_client is not None)
            and not args.musicbrainz
            and not res.stopped_early
        ):
            # Apple's catalogue (free, no key) knows many small acts the other two do not.
            from .itunes import ItunesClient  # local import: itunes.py imports this module

            labelled = genre_map(session, list(wanted))
            left = [(n, k) for k, n in wanted.items() if k not in labelled]
            if left:
                itunes = enrich(
                    session,
                    left,
                    itunes_client or ItunesClient(),
                    max_lookups=FALLBACK_LOOKUPS,
                    retry_misses=args.retry_misses,
                )
        guessed = None
        if not args.musicbrainz and not res.stopped_early and not args.no_llm:
            from .genre_guess import guess_genres  # local import: it needs the taxonomy and ranker
            from .llm import ClaudeCliClient

            if llm_client is None and client is None and not args.dry_run:
                llm_client = ClaudeCliClient()
            labelled = genre_map(session, list(wanted))
            left = [(n, k) for k, n in wanted.items() if k not in labelled]
            if left:
                guessed = guess_genres(session, left, None if args.dry_run else llm_client)
    print(
        f"{'DRY RUN: ' if args.dry_run else ''}{res.wanted} artists lack genres: "
        f"{res.already_cached} cached, {res.looked_up} looked up "
        f"({res.matched} matched, {res.no_match} no match, {res.ambiguous} ambiguous), "
        f"{res.deferred} deferred"
    )
    if fallback:
        print(
            f"MusicBrainz fallback: {fallback.wanted} still unlabelled, {fallback.looked_up} looked up "
            f"({fallback.matched} matched, {fallback.no_match} no match, {fallback.ambiguous} ambiguous), "
            f"{fallback.deferred} deferred"
        )
        if fallback.stopped_early:  # a backup source being throttled is a warning, not a failed stage
            print(f"MusicBrainz stopped early (the next run continues): {fallback.stopped_early}")
    if itunes:
        print(
            f"iTunes: {itunes.wanted} still unlabelled, {itunes.looked_up} looked up "
            f"({itunes.matched} matched, {itunes.no_match} no match, {itunes.ambiguous} ambiguous), "
            f"{itunes.deferred} deferred"
        )
        if itunes.stopped_early:
            print(f"iTunes stopped early (the next run continues): {itunes.stopped_early}")
    if guessed and guessed.asked:
        if guessed.error:  # a missing CLI or a failed call is a warning: the next run tries again
            print(f"Model genre guesses failed (the next run retries): {guessed.error}")
        elif llm_client is not None and not args.dry_run:
            print(
                f"Model guesses: {guessed.asked} asked, {guessed.labelled} labelled, "
                f"{guessed.unknown} unknown"
            )
        else:
            print(f"{guessed.asked} artists would be sent for model guesses")
    if res.stopped_early:
        print(f"Stopped early: {res.stopped_early}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
