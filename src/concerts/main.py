import logging
import secrets
from html import escape
from urllib.parse import parse_qs

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.middleware.sessions import SessionMiddleware

from . import spotify
from .alerts import refresh_alerts, upcoming_alerts
from .config import settings
from .db import SessionLocal, User, init_db
from .feedback import csrf_ok, new_csrf_token, set_feedback, upcoming_suggestions
from .genres import with_genres
from .profile import refresh_profile, top_artists_by_weight
from .security import encrypt
from .views import render_alerts, render_suggestions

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
    return '<h1>Local Concert Discovery</h1><a href="/auth/login">Connect Spotify</a>'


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


def shows_section(session, user: User, profile: dict) -> str:
    """HTML for the user's show alerts. DB-only (events were synced earlier); a failure here must
    never take down the rest of the dashboard, so it degrades to a notice."""
    try:
        refresh_alerts(session, user, profile)
        return render_alerts(upcoming_alerts(session, user))
    except Exception:
        log.exception("alert matching failed")
        session.rollback()
        return "<p><em>Could not load show alerts right now.</em></p>"


def csrf_token(request: Request) -> str:
    token = request.session.get("csrf")
    if not token:
        token = request.session["csrf"] = new_csrf_token()
    return token


def suggestions_section(session, user: User, csrf: str) -> str:
    """Discovery picks written by the weekly run. DB-only; degrades to a notice like the alerts."""
    try:
        return render_suggestions(upcoming_suggestions(session, user), csrf)
    except Exception:
        log.exception("loading suggestions failed")
        session.rollback()
        return "<p><em>Could not load suggestions right now.</em></p>"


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


@app.get("/dashboard", response_class=HTMLResponse)
def dashboard(request: Request, session=Depends(db)):
    uid = request.session.get("user_id")
    user = session.get(User, uid) if uid else None
    if not user:
        return RedirectResponse("/")
    try:
        profile = refresh_profile(session, user, force=request.query_params.get("refresh") == "1")
    except Exception as e:  # surface the failure instead of a blank page
        return HTMLResponse(
            f"<h1>Hi {escape(user.display_name or '')}</h1><p>Spotify call failed: {escape(str(e))}</p>",
            status_code=502,
        )
    try:  # cached genres only, never a network call; a cache problem must not blank the dashboard
        profile = with_genres(session, profile)
    except Exception:
        log.exception("genre cache read failed")
        session.rollback()
    artists = "".join(
        f"<li>{escape(a['name'])}{' (following)' if a['followed'] else ''} "
        f"<small>{escape(', '.join(a['genres'][:3]))}</small></li>"
        for a in top_artists_by_weight(profile, 10)
    )
    genres = "".join(
        f"<li>{escape(g)} <small>{w:.1f}</small></li>" for g, w in list(profile["genres"].items())[:10]
    )
    genre_note = (
        ""
        if profile["has_genres"]
        else (
            "<p><em>Spotify returned no genre data, "
            "so genre-based matching will rely on other sources.</em></p>"
        )
    )
    return (
        f"<h1>Hi {escape(user.display_name or '')}</h1>"
        f"<h2>Shows near you from artists you listen to</h2>{shows_section(session, user, profile)}"
        f"<h2>Your top artists</h2><ol>{artists}</ol>"
        f"<h2>Your top genres</h2><ol>{genres}</ol>{genre_note}"
        f"<p><small>{len(profile['artists'])} artists in profile. "
        f'<a href="/dashboard?refresh=1">Refresh now</a></small></p>'
        f"<h2>Suggested shows from artists you may not know</h2>"
        f"{suggestions_section(session, user, csrf_token(request))}"
    )
