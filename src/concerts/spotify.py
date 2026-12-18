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
