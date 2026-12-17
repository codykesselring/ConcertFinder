from html import escape

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.middleware.sessions import SessionMiddleware

from . import spotify
from .config import settings
from .db import SessionLocal, User, init_db
from .security import decrypt, encrypt

app = FastAPI(title="Local Concert Discovery")
app.add_middleware(SessionMiddleware, secret_key=settings.session_secret, https_only=False)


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


@app.get("/dashboard", response_class=HTMLResponse)
def dashboard(request: Request, session=Depends(db)):
    uid = request.session.get("user_id")
    user = session.get(User, uid) if uid else None
    if not user:
        return RedirectResponse("/")
    try:
        access = spotify.refresh_access_token(decrypt(user.refresh_token_enc))["access_token"]
        artists = spotify.top_artists(access, limit=10)
    except Exception as e:  # surface the failure instead of a blank page
        return HTMLResponse(f"<h1>Hi {escape(user.display_name or '')}</h1>"
                            f"<p>Spotify call failed: {escape(str(e))}</p>", status_code=502)
    items = "".join(
        f"<li>{escape(a['name'])} <small>({escape(', '.join(a.get('genres', [])[:3]))})</small></li>"
        for a in artists)
    return (f"<h1>Hi {escape(user.display_name or '')}</h1>"
            f"<h2>Your top artists</h2><ol>{items}</ol>"
            "<p>Alerts and suggestions will appear here.</p>")
