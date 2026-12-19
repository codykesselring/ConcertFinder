import logging
import secrets
from urllib.parse import parse_qs

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from starlette.middleware.sessions import SessionMiddleware

from . import spotify
from .alerts import refresh_alerts, upcoming_alerts
from .config import settings
from .db import Notification, SessionLocal, User, init_db
from .feedback import csrf_ok, new_csrf_token, set_feedback, upcoming_suggestions
from .genres import with_genres
from .playlist import (
    ALERT_KIND,
    SUGGESTION_KIND,
    PlaylistError,
    add_to_playlist,
    entries_for,
    latest_playlist,
    remove_from_playlist,
)
from .profile import access_token_for, refresh_profile, top_artists_by_weight
from .security import encrypt
from .spotify import HttpPlaylistApi, SpotifyApiError
from .taxonomy import taste_summary
from .views import (
    render_alerts,
    render_dashboard,
    render_error,
    render_home,
    render_playlist_bar,
    render_suggestions,
)

log = logging.getLogger(__name__)


def is_dev() -> bool:
    """Local development = a SQLite database. Anything else is treated as a real deployment."""
    return settings.database_url.startswith("sqlite")


def session_secret() -> str:
    """The configured cookie-signing key.

    In local dev only, a missing key falls back to a random per-process one (logins reset on
    restart). In a real deployment a missing key is a startup error: a random key differs per
    worker and would break the OAuth state check at random.
    """
    if settings.session_secret:
        return settings.session_secret
    if not is_dev():
        raise RuntimeError("SESSION_SECRET must be set when not running against SQLite (local dev)")
    log.warning("SESSION_SECRET is not set; using a random key. Sessions will not survive a restart.")
    return secrets.token_urlsafe(48)


def session_options() -> dict:
    """Session middleware settings. Cookies are HTTPS-only everywhere except local dev,
    which runs over plain http://127.0.0.1."""
    return {"secret_key": session_secret(), "https_only": not is_dev()}


app = FastAPI(title="Local Concert Discovery")
app.add_middleware(SessionMiddleware, **session_options())


@app.on_event("startup")
def _startup() -> None:
    init_db()


def db():
    with SessionLocal() as s:
        yield s


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    if request.session.get("user_id"):
        return RedirectResponse("/dashboard")
    return render_home()


@app.get("/auth/login")
def login(request: Request):
    state = spotify.new_state()
    request.session["oauth_state"] = state
    return RedirectResponse(spotify.login_url(state))


@app.get("/auth/callback")
def callback(request: Request, code: str = "", state: str = "", session=Depends(db)):
    if not code or state != request.session.pop("oauth_state", None):
        raise HTTPException(400, "Invalid OAuth state")
    tok = spotify.exchange_code(code)
    me = spotify.get(tok["access_token"], "/me")
    user = session.query(User).filter_by(spotify_id=me["id"]).one_or_none()
    if user is None:
        user = User(spotify_id=me["id"])
        session.add(user)
    user.display_name = me.get("display_name")
    user.refresh_token_enc = encrypt(tok["refresh_token"])
    session.commit()
    request.session["user_id"] = user.id
    return RedirectResponse("/dashboard")


def shows_section(
    session,
    user: User,
    profile: dict,
    *,
    credit: bool = True,
    csrf: str = "",
    in_playlist: set[str] | None = None,
    flash: tuple[int, str] | None = None,
) -> str:
    """HTML for the user's show alerts. DB-only (events were synced earlier); a failure here must
    never take down the rest of the dashboard, so it degrades to a notice."""
    try:
        refresh_alerts(session, user, profile)
        return render_alerts(
            upcoming_alerts(session, user), credit=credit, csrf=csrf, in_playlist=in_playlist, flash=flash
        )
    except Exception:
        log.exception("alert matching failed")
        session.rollback()
        return '<p class="empty">Could not load show alerts right now.</p>'


def csrf_token(request: Request) -> str:
    token = request.session.get("csrf")
    if not token:
        token = request.session["csrf"] = new_csrf_token()
    return token


def suggestions_section(
    session,
    user: User,
    csrf: str,
    *,
    credit: bool = True,
    in_playlist: set[str] | None = None,
    flash: tuple[int, str] | None = None,
) -> str:
    """Discovery picks written by the weekly run. DB-only; degrades to a notice like the alerts."""
    try:
        return render_suggestions(
            upcoming_suggestions(session, user), csrf, credit=credit, in_playlist=in_playlist, flash=flash
        )
    except Exception:
        log.exception("loading suggestions failed")
        session.rollback()
        return '<p class="empty">Could not load suggestions right now.</p>'


@app.post("/feedback/{notification_id}")
async def feedback(notification_id: int, request: Request, session=Depends(db)):
    uid = request.session.get("user_id")
    user = session.get(User, uid) if uid else None
    if not user:
        raise HTTPException(401, "Not signed in")
    form = parse_qs((await request.body()).decode("utf-8", "replace"), max_num_fields=10)
    if not csrf_ok(request.session.get("csrf"), (form.get("csrf") or [None])[0]):
        raise HTTPException(403, "Bad form token")
    if not set_feedback(session, user, notification_id, (form.get("value") or [""])[0]):
        raise HTTPException(404, "No such suggestion")
    return RedirectResponse("/dashboard", status_code=303)


def playlist_state(session, user: User) -> tuple[set[str], str]:
    """(keys of the artists in the listener's playlist, the header link). DB only, never blocks the page."""
    try:
        entries = entries_for(session, user)
        last = latest_playlist(session, user)
        return {e.key for e in entries}, render_playlist_bar(
            last.url if last else None, entries[-1].artist if entries else ""
        )
    except Exception:
        log.exception("loading playlist state failed")
        session.rollback()
        return set(), ""


def playlist_api_factory():
    """Dependency returning the callable that builds a Spotify client from an access token.
    Tests override it with a fake, so no test ever talks to Spotify."""
    return HttpPlaylistApi


async def read_form(request: Request) -> dict[str, list[str]]:
    """Parse a small urlencoded form body (no extra dependency). Only this tiny step is async."""
    return parse_qs((await request.body()).decode("utf-8", "replace"), max_num_fields=60)


@app.post("/playlist/{notification_id}")
def playlist_toggle(
    notification_id: int,
    request: Request,
    form: dict = Depends(read_form),
    session=Depends(db),
    api_factory=Depends(playlist_api_factory),
):
    """Add this show's artist to the listener's playlist, or take them out. A plain `def`: FastAPI runs
    it in a worker thread, so the blocking Spotify calls do not freeze the server for everyone else."""
    uid = request.session.get("user_id")
    user = session.get(User, uid) if uid else None
    if not user:
        raise HTTPException(401, "Not signed in")
    if not csrf_ok(request.session.get("csrf"), (form.get("csrf") or [None])[0]):
        raise HTTPException(403, "Bad form token")
    n = session.scalars(
        select(Notification).where(
            Notification.id == notification_id,
            Notification.user_id == user.id,  # only the listener's own shows
            Notification.kind.in_([ALERT_KIND, SUGGESTION_KIND]),
        )
    ).first()
    if n is None:
        raise HTTPException(404, "No such show")
    action = (form.get("action") or [""])[0]
    if action not in ("add", "remove"):
        raise HTTPException(400, "Unknown action")
    request.session["flash_id"] = n.id  # the message is shown on the show that was pressed
    try:
        api = api_factory(access_token_for(user))
        if action == "add" and n.feedback == "rejected":
            raise PlaylistError("You marked this suggestion as not for you.")
        change = add_to_playlist if action == "add" else remove_from_playlist
        request.session["flash"] = change(session, user, api, n)
    except PlaylistError as e:
        request.session["flash"] = str(e)
    except SpotifyApiError as e:
        log.warning("playlist change failed for user %s: %s", user.id, e)
        session.rollback()
        request.session["flash"] = (
            "Spotify asked us to slow down. Try again in a minute."
            if e.status == 429
            else "Spotify refused the request, so the playlist was not changed. Try again later."
        )
    except Exception:
        log.exception("playlist change crashed for user %s", user.id)
        session.rollback()
        request.session["flash"] = "Something went wrong updating the playlist."
    return RedirectResponse(f"/dashboard#show-{n.id}", status_code=303)


@app.get("/dashboard", response_class=HTMLResponse)
def dashboard(request: Request, session=Depends(db)):
    uid = request.session.get("user_id")
    user = session.get(User, uid) if uid else None
    if not user:
        return RedirectResponse("/")
    try:
        profile = refresh_profile(session, user, force=request.query_params.get("refresh") == "1")
    except Exception as e:  # surface the failure instead of a blank page
        return HTMLResponse(render_error("Spotify call failed", str(e)), status_code=502)
    try:  # cached genres only, never a network call; a cache problem must not blank the dashboard
        profile = with_genres(session, profile)
    except Exception:
        log.exception("genre cache read failed")
        session.rollback()
    csrf = csrf_token(request)
    in_playlist, bar = playlist_state(session, user)
    text, shown_on = request.session.pop("flash", None), request.session.pop("flash_id", None)
    flash = (shown_on, text) if text and shown_on else None  # one-time, shown on the show that was pressed
    return render_dashboard(
        name=user.display_name or "",
        alerts_html=shows_section(
            session, user, profile, credit=False, csrf=csrf, in_playlist=in_playlist, flash=flash
        ),
        suggestions_html=suggestions_section(
            session, user, csrf, credit=False, in_playlist=in_playlist, flash=flash
        ),
        artists=top_artists_by_weight(profile, 12),
        genres=list(profile["genres"].items())[:10],
        genre_note=not profile["has_genres"],
        artist_count=len(profile["artists"]),
        playlist_bar=bar,
        taste=taste_summary(profile),
    )
