"""The listener's concert playlist: ONE playlist that holds the artist they chose most recently.

Every show has a "+ Playlist" button. Pressing it looks up several songs by that artist and puts
them in the user's ONE private Spotify playlist, replacing whatever artist was there before; pressing
it again on the same artist empties it. The chosen artist is stored (`PlaylistEntry`), and the
Spotify playlist is always rewritten from the stored entries, so the two cannot drift apart and
every press is safe to repeat.

Constraints learned from the live API (see spotify.py): an artist's top tracks are not available to
this app, so songs come from a search for that exact artist; and an app cannot delete a playlist, so
there is ONE playlist per user, created once and updated in place. A new one is made only when
Spotify says the old one is gone, because every extra playlist is permanent clutter.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .alerts import _start_of_today
from .db import Event, Notification, PlaylistEntry, PlaylistRun, User
from .profile import normalize_name
from .spotify import SpotifyApiError

log = logging.getLogger(__name__)

TRACKS = 10  # songs per artist: the most Spotify's search returns for one request
MAX_URIS = 100  # one Spotify request
PLAYLIST_NAME = "Seattle shows (Concert Finder)"
GONE_STATUSES = {403, 404}  # the playlist was deleted, or is no longer writable by this app
ALERT_KIND = "listening_match"
SUGGESTION_KIND = "discovery"


class PlaylistApi(Protocol):
    def search_tracks(self, artist: str, limit: int = 10) -> list[dict]: ...
    def create_playlist(self, name: str, description: str) -> dict: ...
    def replace_items(self, playlist_id: str, uris: list[str]) -> None: ...
    def set_description(self, playlist_id: str, description: str) -> None: ...


class PlaylistError(Exception):
    """Something the listener should be told about. The message is safe to show as it is."""


_ROLE = re.compile(r"\s*\((headliner|support)\)\s*$", re.I)


def artist_for(n: Notification) -> str:
    """The artist a show card is about: the performer named on the notification, else the headliner."""
    if n.kind == ALERT_KIND:
        return (_ROLE.sub("", n.reason or "") or n.event.artist_name).strip()
    return (n.subject or n.event.artist_name).strip()


def key_for(n: Notification) -> str:
    return normalize_name(artist_for(n))


def entries_for(session: Session, user: User) -> list[PlaylistEntry]:
    return list(
        session.scalars(
            select(PlaylistEntry).where(PlaylistEntry.user_id == user.id).order_by(PlaylistEntry.id)
        )
    )


def playlist_keys(session: Session, user: User) -> set[str]:
    return {e.key for e in entries_for(session, user)}


def prune_stale(session: Session, user: User, *, now: datetime | None = None) -> int:
    """Drop entries whose artist has no upcoming show left (the show passed, or the suggestion was
    rejected). Without this they could never be removed, since only a visible show has a button, and
    they would count against the size limit forever. Runs just before a change that syncs Spotify
    anyway, so the page itself never needs a network call."""
    now = now or datetime.now()
    live: set[str] = set()
    rows = session.scalars(
        select(Notification)
        .join(Event, Event.id == Notification.event_id)
        .where(
            Notification.user_id == user.id,
            Notification.kind.in_([ALERT_KIND, SUGGESTION_KIND]),
            Event.starts_at >= _start_of_today(now),
            (Notification.feedback.is_(None)) | (Notification.feedback != "rejected"),
        )
    )
    for n in rows:
        live.add(key_for(n))
    stale = [e for e in entries_for(session, user) if e.key not in live]
    for e in stale:
        session.delete(e)
    if stale:
        session.commit()
    return len(stale)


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


def latest_playlist(session: Session, user: User) -> PlaylistRun | None:
    return session.scalars(
        select(PlaylistRun).where(PlaylistRun.user_id == user.id).order_by(PlaylistRun.id.desc())
    ).first()


def _all_uris(entries: list[PlaylistEntry]) -> list[str]:
    uris: list[str] = []
    for e in entries:
        uris.extend(u for u in e.uris if u not in uris)
    return uris[:MAX_URIS]


def sync_playlist(session: Session, user: User, api: PlaylistApi, *, now: datetime | None = None) -> None:
    """Make the Spotify playlist hold exactly the chosen artists' songs. Safe to call repeatedly."""
    now = now or datetime.now()
    uris = _all_uris(entries_for(session, user))
    last = latest_playlist(session, user)
    if last is None and not uris:
        return  # nothing chosen and nothing made: do not create an empty playlist
    description = f"Songs by artists playing near Seattle. Updated {now:%b %d, %Y}."
    if last:
        try:
            api.replace_items(last.spotify_playlist_id, uris)
        except SpotifyApiError as e:
            # Make a new playlist ONLY when Spotify says the old one is gone or off-limits. Anything
            # else (429, 5xx, network) is transient: re-raise so the listener retries. A new playlist
            # can never be deleted by this app, so every needless one would be permanent clutter.
            if e.status not in GONE_STATUSES:
                raise
            log.warning("playlist for user %s is gone (HTTP %s); creating a new one", user.id, e.status)
            last = None
        else:
            try:  # cosmetic: a failure here must not trigger anything
                api.set_description(last.spotify_playlist_id, description)
            except SpotifyApiError as e:
                log.warning("could not update the playlist description: %s", e)
    if last is None:
        if not uris:
            return  # the old playlist is gone and nothing is chosen: do not make an empty one
        made = api.create_playlist(PLAYLIST_NAME, description)
        url = (made.get("external_urls") or {}).get("spotify")
        # Record it BEFORE filling it: if filling fails, the next press reuses this playlist instead
        # of creating another one that the app can never delete.
        session.add(PlaylistRun(user_id=user.id, spotify_playlist_id=made["id"], url=url))
        session.commit()
        api.replace_items(made["id"], uris)


def add_to_playlist(
    session: Session, user: User, api: PlaylistApi, n: Notification, *, now: datetime | None = None
) -> str:
    """Make this show's artist THE playlist: their songs replace whoever was there. Returns the message
    to show the listener."""
    artist, key = artist_for(n), key_for(n)
    if not key:
        raise PlaylistError("This show has no artist name to add.")
    prune_stale(session, user, now=now)
    existing = entries_for(session, user)
    if any(e.key == key for e in existing):
        return f"{artist} is already in your playlist."
    uris = pick_tracks(api, artist, TRACKS)
    if not uris:
        raise PlaylistError(f"Spotify had no songs for {artist}.")
    replaced = [(e.key, e.artist, list(e.uris)) for e in existing]
    for e in existing:
        session.delete(e)
    entry = PlaylistEntry(user_id=user.id, key=key, artist=artist[:160], uris=uris)
    session.add(entry)
    try:
        session.commit()
    except IntegrityError:  # a double click: the other request already added this artist
        session.rollback()
        return f"{artist} is already in your playlist."
    try:
        sync_playlist(session, user, api, now=now)
    except Exception:
        # Keep the page truthful: it must not say the new artist is in the playlist if Spotify never
        # got the songs, and it must still show the artist whose songs Spotify still has.
        session.delete(entry)
        session.add_all(PlaylistEntry(user_id=user.id, key=k, artist=a, uris=u) for k, a, u in replaced)
        session.commit()
        raise
    count = len(uris)
    songs = f"{count} song{'s' if count != 1 else ''}"
    if replaced:
        return f"Your playlist now has {songs} by {artist} (replaced {replaced[0][1]})."
    return f"Your playlist now has {songs} by {artist}."


def remove_from_playlist(
    session: Session, user: User, api: PlaylistApi, n: Notification, *, now: datetime | None = None
) -> str:
    key, artist = key_for(n), artist_for(n)
    prune_stale(session, user, now=now)
    entry = session.scalars(
        select(PlaylistEntry).where(PlaylistEntry.user_id == user.id, PlaylistEntry.key == key)
    ).first()
    if entry is None:
        return f"{artist} is not in your playlist."
    saved = (entry.key, entry.artist, list(entry.uris))
    session.delete(entry)
    session.commit()
    try:
        sync_playlist(session, user, api, now=now)
    except Exception:
        session.add(PlaylistEntry(user_id=user.id, key=saved[0], artist=saved[1], uris=saved[2]))
        session.commit()  # Spotify still has the songs, so the page must keep saying so
        raise
    return f"Removed {artist} from your playlist."
