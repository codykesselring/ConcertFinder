import base64
import secrets
from urllib.parse import urlencode

import httpx

from .config import settings

AUTH_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"  # noqa: S105 (a public endpoint URL, not a secret)
API = "https://api.spotify.com/v1"
SCOPES = "user-top-read user-follow-read user-read-recently-played playlist-modify-private"


def login_url(state: str) -> str:
    return (
        AUTH_URL
        + "?"
        + urlencode(
            {
                "client_id": settings.spotify_client_id,
                "response_type": "code",
                "redirect_uri": settings.spotify_redirect_uri,
                "scope": SCOPES,
                "state": state,
            }
        )
    )


def new_state() -> str:
    return secrets.token_urlsafe(24)


def _basic() -> dict:
    raw = f"{settings.spotify_client_id}:{settings.spotify_client_secret}".encode()
    return {"Authorization": "Basic " + base64.b64encode(raw).decode()}


def exchange_code(code: str) -> dict:
    r = httpx.post(
        TOKEN_URL,
        headers=_basic(),
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": settings.spotify_redirect_uri,
        },
    )
    r.raise_for_status()
    return r.json()


def refresh_access_token(refresh_token: str) -> dict:
    r = httpx.post(
        TOKEN_URL, headers=_basic(), data={"grant_type": "refresh_token", "refresh_token": refresh_token}
    )
    r.raise_for_status()
    return r.json()


def get(access_token: str, path: str, **params) -> dict:
    r = httpx.get(API + path, params=params, headers={"Authorization": f"Bearer {access_token}"})
    r.raise_for_status()
    return r.json()


class SpotifyApiError(Exception):
    """A Spotify call failed. The message has the status and Spotify's reason, never a token.
    `status` is the HTTP status, or None for a network failure, so callers can tell "gone" (404)
    from "slow down" (429) from "try later" (5xx)."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def send(access_token: str, method: str, path: str, *, json: dict | None = None, **params) -> dict:
    """A write (or any non-GET) call. Raises SpotifyApiError with a short, safe message."""
    try:
        r = httpx.request(
            method,
            API + path,
            params=params or None,
            json=json,
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=20,
        )
    except httpx.HTTPError as e:
        raise SpotifyApiError(f"{method} {path}: {type(e).__name__}") from None
    if r.status_code >= 400:
        try:
            reason = (r.json().get("error") or {}).get("message", "")
        except ValueError:
            reason = ""
        raise SpotifyApiError(
            f"{method} {path}: HTTP {r.status_code} {reason}".strip()[:200], status=r.status_code
        )
    try:
        return r.json() if r.content else {}
    except ValueError:
        return {}


# Dev-mode facts, checked against the live API on 2026-12-18: artist top-tracks is 403, search is
# limited to 10 results per call, playlists are created with POST /me/playlists and filled with
# POST/PUT /playlists/{id}/items, and an app cannot unfollow (delete) a playlist.
class HttpPlaylistApi:
    """The Spotify calls the playlist builder needs, behind one small interface (easy to fake)."""

    def __init__(self, access_token: str):
        self._token = access_token

    def search_tracks(self, artist: str, limit: int = 10) -> list[dict]:
        q = 'artist:"' + " ".join(artist.replace('"', " ").split()) + '"'
        # `send` (not `get`) so a failure is a SpotifyApiError with a status, like every other call here.
        r = send(self._token, "GET", "/search", q=q, type="track", limit=min(limit, 10))
        return r.get("tracks", {}).get("items", [])

    def create_playlist(self, name: str, description: str) -> dict:
        return send(
            self._token,
            "POST",
            "/me/playlists",
            json={"name": name, "public": False, "description": description},
        )

    def replace_items(self, playlist_id: str, uris: list[str]) -> None:
        send(self._token, "PUT", f"/playlists/{playlist_id}/items", json={"uris": uris[:100]})

    def set_description(self, playlist_id: str, description: str) -> None:
        send(self._token, "PUT", f"/playlists/{playlist_id}", json={"description": description})


def top_artists(access_token: str, time_range: str = "medium_term", limit: int = 50) -> list[dict]:
    return get(access_token, "/me/top/artists", time_range=time_range, limit=limit)["items"]


def followed_artists(access_token: str, max_artists: int = 200) -> list[dict]:
    """Artists the user follows, paged with the `after` cursor."""
    out: list[dict] = []
    after: str | None = None
    while len(out) < max_artists:
        params = {"type": "artist", "limit": 50}
        if after:
            params["after"] = after
        page = get(access_token, "/me/following", **params)["artists"]
        out.extend(page["items"])
        after = (page.get("cursors") or {}).get("after")
        if not after or not page["items"]:
            break
    return out[:max_artists]
