"""Build the user's concert playlist: songs by the artists playing near them.

Order of priority: artists they listen to who are playing soon (alerts, up to 2 songs each), then
suggestions they liked, then the remaining suggestions they have not rejected (1 song each).

Nothing is created until the listener has seen a preview (`targets_for`, built from the database with
no Spotify calls, each artist with a reason) and confirmed the artists they want.

Constraints learned from the live API (see spotify.py): an artist's top tracks are not available to
this app, so songs come from a search for that exact artist; and an app cannot delete a playlist, so
there is ONE playlist per user that is updated in place, never a new one per click.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from .alerts import upcoming_alerts
from .db import Notification, PlaylistRun, User
from .feedback import upcoming_suggestions
from .profile import normalize_name
from .spotify import SpotifyApiError

log = logging.getLogger(__name__)

MAX_ARTISTS = 30
ALERT_TRACKS = 2
MAX_URIS = 100
PLAYLIST_NAME = "Seattle shows (Concert Finder)"
GONE_STATUSES = {403, 404}  # the playlist was deleted, or is no longer writable by this app


class PlaylistApi(Protocol):
    def search_tracks(self, artist: str, limit: int = 10) -> list[dict]: ...
    def create_playlist(self, name: str, description: str) -> dict: ...
    def replace_items(self, playlist_id: str, uris: list[str]) -> None: ...
    def set_description(self, playlist_id: str, description: str) -> None: ...


@dataclass
class Target:
    artist: str
    tracks: int  # how many songs to take
    key: str = ""  # normalized name; the id a preview checkbox posts back
    reason: str = ""  # why the listener might want this artist (shown in the preview)
    kind: str = "suggestion"  # "alert" (they already listen) or "suggestion"
    starts_at: datetime | None = None
    venue: str | None = None
    similar: list[str] = field(default_factory=list)  # artists the listener plays that this resembles


@dataclass
class PlaylistResult:
    url: str | None
    songs: int
    artists: int
    missing: list[str] = field(default_factory=list)
    created: bool = False
    partial: bool = False  # Spotify rate-limited us part-way, so later artists were not searched


class NothingToBuild(Exception):
    """No alerts or suggestions yet, so there is nothing to put in a playlist."""


_ROLE = re.compile(r"\s*\((headliner|support)\)\s*$", re.I)


def targets_for(session: Session, user: User, *, now: datetime | None = None) -> list[Target]:
    """Artists to include, best first, one entry per artist (by normalized name)."""
    now = now or datetime.now()
    ordered: list[Target] = []
    seen: set[str] = set()

    def add(
        name: str | None, tracks: int, n: Notification, kind: str, reason: str, similar: list | None = None
    ) -> None:
        name = (name or "").strip()
        key = normalize_name(name)
        if name and key and key not in seen and len(ordered) < MAX_ARTISTS:
            seen.add(key)
            ordered.append(
                Target(name, tracks, key, reason, kind, n.event.starts_at, n.event.venue, list(similar or []))
            )

    for n in upcoming_alerts(session, user, now=now):
        name = _ROLE.sub("", n.reason or "") or n.event.artist_name
        add(name, ALERT_TRACKS, n, "alert", "You already listen to them, and they are playing near you.")
    suggestions = upcoming_suggestions(session, user, now=now, limit=MAX_ARTISTS)
    for n in sorted(suggestions, key=lambda n: n.feedback != "liked"):  # liked first, stable otherwise
        why = (n.reason or "").strip() or "Playing near you, and close to what you listen to."
        if n.feedback == "liked":
            why += " You liked this suggestion."
        add(n.subject or n.event.artist_name, 1, n, "suggestion", why, n.similar)
    return ordered


def pick_tracks(api: PlaylistApi, artist: str, count: int) -> list[str]:
    """Up to `count` distinct songs credited to exactly this artist (never a lookalike or a cover)."""
    want = normalize_name(artist)
    uris: list[str] = []
    seen_names: set[str] = set()
    for t in api.search_tracks(artist):
        credited = {normalize_name(a.get("name", "")) for a in t.get("artists", [])}
        title = normalize_name(t.get("name", ""))
        if want in credited and t.get("uri") and title not in seen_names:
            seen_names.add(title)
            uris.append(t["uri"])
            if len(uris) == count:
                break
    return uris


def build_playlist(
    session: Session,
    user: User,
    api: PlaylistApi,
    *,
    now: datetime | None = None,
    only: set[str] | None = None,
) -> PlaylistResult:
    """Create the user's playlist, or replace the contents of the one made earlier.

    `only` is the set of artist keys the listener ticked in the preview. It can only NARROW the list:
    keys that are not in the server's own targets are ignored, so a forged form adds nothing."""
    now = now or datetime.now()
    targets = targets_for(session, user, now=now)
    if not targets:
        raise NothingToBuild("No upcoming alerts or suggestions yet")
    if only is not None:
        targets = [t for t in targets if t.key in only]
        if not targets:
            raise NothingToBuild("No artists were selected")

    uris: list[str] = []
    missing: list[str] = []
    used = 0
    rate_limited = False
    for t in targets:
        try:
            found = [u for u in pick_tracks(api, t.artist, t.tracks) if u not in uris]
        except SpotifyApiError as e:
            if e.status == 429:  # Spotify says slow down: stop searching, keep what we have
                rate_limited = True
                break
            log.warning("song search failed for one artist (user %s): %s", user.id, e)
            missing.append(t.artist)  # one failed search must not sink the other 29
            continue
        if found:
            uris.extend(found)
            used += 1
        else:
            missing.append(t.artist)
        if len(uris) >= MAX_URIS:
            break
    uris = uris[:MAX_URIS]
    if not uris:
        if rate_limited:
            raise NothingToBuild("Spotify is rate-limiting requests right now; try again in a minute")
        raise NothingToBuild("Spotify had no songs for any of these artists")

    description = f"Songs by artists playing near Seattle. Updated {now:%b %d, %Y}."
    last = session.scalars(
        select(PlaylistRun).where(PlaylistRun.user_id == user.id).order_by(PlaylistRun.id.desc())
    ).first()
    created, url = False, last.url if last else None
    if last:
        try:
            api.replace_items(last.spotify_playlist_id, uris)
        except SpotifyApiError as e:
            # Make a new playlist ONLY when Spotify says the old one is gone or off-limits. Anything
            # else (429, 5xx, network) is transient: re-raise so the user retries. A new playlist can
            # never be deleted by this app, so every needless one would be permanent clutter.
            if e.status not in GONE_STATUSES:
                raise
            log.warning(
                "existing playlist for user %s is gone (HTTP %s); creating a new one", user.id, e.status
            )
            last = None
        else:
            try:  # cosmetic: a failure here must not trigger anything
                api.set_description(last.spotify_playlist_id, description)
            except SpotifyApiError as e:
                log.warning("could not update the playlist description: %s", e)
    if not last:
        made = api.create_playlist(PLAYLIST_NAME, description)
        url = (made.get("external_urls") or {}).get("spotify")
        # Record it BEFORE filling it: if filling fails, the next click reuses this playlist instead
        # of creating another one that the app can never delete.
        session.add(PlaylistRun(user_id=user.id, spotify_playlist_id=made["id"], url=url))
        session.commit()
        api.replace_items(made["id"], uris)
        created = True
    return PlaylistResult(
        url=url, songs=len(uris), artists=used, missing=missing, created=created, partial=rate_limited
    )


def latest_playlist(session: Session, user: User) -> PlaylistRun | None:
    return session.scalars(
        select(PlaylistRun).where(PlaylistRun.user_id == user.id).order_by(PlaylistRun.id.desc())
    ).first()
