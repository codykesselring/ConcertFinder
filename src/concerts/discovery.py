"""Discovery, stage 1 (no LLM): shortlist upcoming shows by artists the user does NOT listen to.

This is plain, deterministic, testable code. It turns ~1,000 events into a short list of candidates
for the later LLM stage to rank and explain. The LLM adds judgement and knowledge of artists the
genre tags describe poorly; code does the part that must be cheap, repeatable and explainable.

Scoring: the user's genres are folded into JamBase's coarse buckets (see taxonomy.py). A
performer's score is the average bucket weight over the buckets they belong to, so a pure hip-hop
act scores 1.0 for a hip-hop listener and a hip-hop/jazz act a little less. An event scores as its
best performer. One candidate per artist (the soonest show). A few deterministic "explore" slots
(score 0, rotated weekly) keep the list from becoming an echo chamber and give the LLM stage
something outside the user's usual genres to judge.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from .alerts import lookahead_window
from .db import Event, User
from .taxonomy import bucket_weights, buckets_for

DEFAULT_TOP = 40
DEFAULT_EXPLORE = 8


@dataclass
class Candidate:
    event_id: int
    artist: str  # headliner (or best-scoring performer's event name)
    performers: list[str]
    venue: str | None
    city: str | None
    starts_at: datetime
    genres: list[str]  # coarse buckets of the scored performer
    score: float
    explore: bool = False
    matched_buckets: list[str] = field(default_factory=list)


def user_bucket_weights(profile: dict) -> dict[str, float]:
    return bucket_weights(profile.get("genres", {}))


def performer_score(genres: list[str] | None, weights: dict[str, float]) -> tuple[float, list[str]]:
    """Average user-weight over the performer's buckets, plus the buckets that contributed."""
    buckets: set[str] = set()
    for g in genres or []:
        buckets |= buckets_for(g)
    if not buckets:
        return 0.0, []
    hits = sorted(b for b in buckets if weights.get(b, 0) > 0)
    return round(sum(weights.get(b, 0.0) for b in buckets) / len(buckets), 4), hits


def _explore_key(event_id: int, now: datetime) -> str:
    """Stable per event within an ISO week, different across weeks."""
    year, week, _ = now.isocalendar()
    return hashlib.sha256(f"{year}-{week}-{event_id}".encode()).hexdigest()


def find_candidates(
    session: Session,
    user: User,
    profile: dict,
    *,
    now: datetime | None = None,
    top: int = DEFAULT_TOP,
    explore: int = DEFAULT_EXPLORE,
) -> list[Candidate]:
    now = now or datetime.now()
    weights = user_bucket_weights(profile)
    listened = {a["norm"] for a in profile.get("artists", {}).values() if a.get("norm")}
    start, end = lookahead_window(user, now)

    events = session.scalars(
        select(Event)
        .options(selectinload(Event.performers))
        .where(Event.starts_at >= start, Event.starts_at < end)
        .order_by(Event.starts_at, Event.id)
    )
    best_per_artist: dict[str, Candidate] = {}
    for ev in events:
        performers = [p for p in ev.performers if p.norm]
        if not performers or any(p.norm in listened for p in performers):
            continue  # nothing to judge, or the user already gets a listening alert for it
        scored = [(performer_score(p.genres, weights), p) for p in performers]
        (score, hits), lead = max(scored, key=lambda t: (t[0][0], t[1].is_headliner))
        cand = Candidate(
            event_id=ev.id,
            artist=lead.name,
            performers=[p.name for p in performers],
            venue=ev.venue,
            city=ev.city,
            starts_at=ev.starts_at,
            genres=sorted({b for g in lead.genres or [] for b in buckets_for(g)}),
            score=score,
            matched_buckets=hits,
        )
        key = lead.norm
        if key not in best_per_artist or cand.score > best_per_artist[key].score:
            best_per_artist[key] = cand  # events are in date order, so ties keep the soonest show

    ranked = sorted(best_per_artist.values(), key=lambda c: (-c.score, c.starts_at, c.event_id))
    chosen = [c for c in ranked if c.score > 0][:top]
    rest = [c for c in ranked if c.score == 0]  # disjoint from `chosen`, which only holds score > 0
    rest.sort(key=lambda c: _explore_key(c.event_id, now))
    for c in rest[:explore]:
        c.explore = True
        chosen.append(c)
    return chosen
