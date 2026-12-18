import asyncio
from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware

from concerts import main
from concerts.db import Event, Notification, User
from concerts.feedback import csrf_ok, new_csrf_token, set_feedback, upcoming_suggestions
from concerts.views import render_suggestions

NOW = datetime(2027, 1, 5, 12, 0)


def make_user(session, sid="u"):
    u = User(spotify_id=sid)
    session.add(u)
    session.commit()
    return u


def make_event(session, name="Rap", days=10, url="https://tickets.example/x", venue="Showbox"):
    e = Event(
        source="t",
        source_id=f"{name}{days}",
        artist_name=name,
        artist_norm=name.lower(),
        venue=venue,
        city="Seattle",
        starts_at=NOW + timedelta(days=days),
        url=url,
    )
    session.add(e)
    session.commit()
    return e


def suggest(session, user, event, score=8.0, reason="Fits your taste.", feedback=None, kind="discovery"):
    n = Notification(
        user_id=user.id, event_id=event.id, kind=kind, score=score, reason=reason, feedback=feedback
    )
    session.add(n)
    session.commit()
    return n


def test_suggestions_are_best_first_upcoming_only_and_discovery_only(session):
    u = make_user(session)
    low = suggest(session, u, make_event(session, "Low", 5), score=3.0)
    high = suggest(session, u, make_event(session, "High", 9), score=9.0)
    suggest(session, u, make_event(session, "Past", -3), score=9.9)  # already happened
    suggest(session, u, make_event(session, "Alert", 4), kind="listening_match")  # a different feature
    assert upcoming_suggestions(session, u, now=NOW) == [high, low]


def test_rejected_suggestions_are_hidden_but_liked_ones_stay(session):
    u = make_user(session)
    liked = suggest(session, u, make_event(session, "A", 5), feedback="liked")
    rejected = suggest(session, u, make_event(session, "B", 6), feedback="rejected")
    shown = upcoming_suggestions(session, u, now=NOW)
    assert liked in shown and rejected not in shown
    assert rejected.feedback == "rejected"  # the signal is kept, only hidden


def test_suggestions_are_scoped_to_the_user(session):
    a, b = make_user(session, "a"), make_user(session, "b")
    suggest(session, a, make_event(session, "Mine", 5))
    assert upcoming_suggestions(session, b, now=NOW) == []


def test_set_feedback_records_changes_and_clears(session):
    u = make_user(session)
    n = suggest(session, u, make_event(session))
    assert set_feedback(session, u, n.id, "liked") and n.feedback == "liked"
    assert set_feedback(session, u, n.id, "rejected") and n.feedback == "rejected"
    assert set_feedback(session, u, n.id, "clear") and n.feedback is None


def test_set_feedback_refuses_other_users_rows_other_kinds_and_bad_values(session):
    owner, other = make_user(session, "o"), make_user(session, "x")
    n = suggest(session, owner, make_event(session))
    alert = suggest(session, owner, make_event(session, "Al", 7), kind="listening_match")
    assert set_feedback(session, other, n.id, "liked") is False and n.feedback is None
    assert set_feedback(session, owner, alert.id, "liked") is False
    assert set_feedback(session, owner, n.id, "<script>") is False
    assert set_feedback(session, owner, 99999, "liked") is False


def test_render_escapes_model_and_listing_text_and_blocks_bad_links(session):
    u = make_user(session)
    evil = make_event(session, "<b>Evil</b>", venue="<img src=x onerror=1>", url="javascript:alert(1)")
    n = suggest(session, u, evil, reason='<script>alert("x")</script> sound unverified')
    html = render_suggestions([n], csrf='t"><x>')
    assert "<script>" not in html and "<img" not in html and "<b>Evil" not in html
    assert "javascript:" not in html and "tickets" not in html
    assert "&lt;script&gt;" in html and "sound unverified" in html
    assert 'value="t&quot;&gt;&lt;x&gt;"' in html  # the token is escaped too
    assert f'action="/feedback/{n.id}"' in html and "JamBase" in html


def test_render_marks_current_feedback_and_handles_empty(session):
    u = make_user(session)
    n = suggest(session, u, make_event(session), feedback="liked")
    html = render_suggestions([n], csrf="t")
    assert html.count('aria-pressed="true"') == 1 and "👍</button>" in html
    # the active button undoes itself; the other one still sets its own value
    assert html.count('name="value" value="clear"') == 1 and 'name="value" value="rejected"' in html
    assert "No suggestions yet" in render_suggestions([], csrf="t")


def test_csrf_helpers():
    t = new_csrf_token()
    assert len(t) >= 32 and t != new_csrf_token()
    assert csrf_ok(t, t)
    assert (
        not csrf_ok(t, "other") and not csrf_ok(None, None) and not csrf_ok("", "") and not csrf_ok(t, None)
    )


class Req:
    def __init__(self, session, body):
        self.session, self._body = session, body

    async def body(self):
        return self._body


def post(session, req, nid):
    return asyncio.run(main.feedback(nid, req, session))


def test_route_records_feedback_with_a_valid_token(session):
    u = make_user(session)
    n = suggest(session, u, make_event(session))
    r = post(session, Req({"user_id": u.id, "csrf": "tok"}, b"csrf=tok&value=liked"), n.id)
    assert r.status_code == 303 and r.headers["location"] == "/dashboard" and n.feedback == "liked"


@pytest.mark.parametrize(
    "sess, body, code",
    [
        ({}, b"csrf=tok&value=liked", 401),  # not signed in
        ({"user_id": 1, "csrf": "tok"}, b"value=liked", 403),  # no token
        ({"user_id": 1, "csrf": "tok"}, b"csrf=wrong&value=liked", 403),  # wrong token
        ({"user_id": 1}, b"csrf=tok&value=liked", 403),  # no token issued to this session
        ({"user_id": 1, "csrf": "tok"}, b"csrf=tok&value=bogus", 404),  # bad value
        ({"user_id": 1, "csrf": "tok"}, b"\xff\xfe=&csrf=tok", 404),  # garbage body
    ],
)
def test_route_rejects_bad_requests(session, sess, body, code):
    u = make_user(session)
    n = suggest(session, u, make_event(session))
    sess = {**sess, "user_id": u.id} if "user_id" in sess else sess
    with pytest.raises(HTTPException) as e:
        post(session, Req(sess, body), n.id)
    assert e.value.status_code == code and n.feedback is None


def test_route_cannot_touch_another_users_suggestion(session):
    owner, attacker = make_user(session, "o"), make_user(session, "a")
    n = suggest(session, owner, make_event(session))
    with pytest.raises(HTTPException) as e:
        post(session, Req({"user_id": attacker.id, "csrf": "tok"}, b"csrf=tok&value=rejected"), n.id)
    assert e.value.status_code == 404 and n.feedback is None


def http_client(session, user_id=None, csrf="tok"):
    """The real feedback route behind real session middleware, so form parsing, the signed cookie and
    the 303 redirect are all exercised. A tiny helper route plants the session."""
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="test-secret")
    app.add_api_route("/feedback/{notification_id}", main.feedback, methods=["POST"])

    @app.get("/_login")
    def login(request: Request):
        if user_id:
            request.session["user_id"], request.session["csrf"] = user_id, csrf
        return "ok"

    app.dependency_overrides[main.db] = lambda: session
    client = TestClient(app, follow_redirects=False)
    client.get("/_login")
    return client


def test_real_http_post_records_feedback_and_redirects(session):
    u = make_user(session)
    n = suggest(session, u, make_event(session))
    c = http_client(session, u.id)
    r = c.post(f"/feedback/{n.id}", data={"csrf": "tok", "value": "liked"})
    assert r.status_code == 303 and r.headers["location"] == "/dashboard"
    session.refresh(n)
    assert n.feedback == "liked"
    r = c.post(f"/feedback/{n.id}", data={"csrf": "tok", "value": "clear"})
    session.refresh(n)
    assert r.status_code == 303 and n.feedback is None  # undo works end to end


def test_real_http_post_rejects_signed_out_and_forged_requests(session):
    u = make_user(session)
    n = suggest(session, u, make_event(session))
    assert (
        http_client(session).post(f"/feedback/{n.id}", data={"csrf": "tok", "value": "liked"}).status_code
        == 401
    )
    c = http_client(session, u.id)
    assert c.post(f"/feedback/{n.id}", data={"csrf": "forged", "value": "liked"}).status_code == 403
    assert c.post(f"/feedback/{n.id}", data={"value": "liked"}).status_code == 403
    assert c.post("/feedback/notanumber", data={"csrf": "tok", "value": "liked"}).status_code == 422
    session.refresh(n)
    assert n.feedback is None


def test_suggestions_section_degrades_to_a_notice(session, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("db hiccup")

    monkeypatch.setattr(main, "upcoming_suggestions", boom)
    html = main.suggestions_section(session, object(), "t")
    assert "Could not load suggestions" in html and "db hiccup" not in html


def test_csrf_token_is_stable_per_session():
    class R:
        session: dict = {}

    r = R()
    r.session = {}
    first = main.csrf_token(r)
    assert main.csrf_token(r) == first and r.session["csrf"] == first
