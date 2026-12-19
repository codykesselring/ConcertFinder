import base64
import json
from datetime import datetime, timedelta

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware

from concerts import main, spotify
from concerts.db import Event, Notification, PlaylistEntry, PlaylistRun, User
from concerts.playlist import (
    MAX_ARTISTS,
    PlaylistError,
    add_to_playlist,
    artist_for,
    key_for,
    pick_tracks,
    playlist_keys,
    prune_stale,
    remove_from_playlist,
    sync_playlist,
)
from concerts.spotify import SpotifyApiError
from concerts.views import render_alerts, render_playlist_bar, render_suggestions

NOW = datetime(2027, 1, 5, 12, 0)


def make_user(session, sid="u"):
    u = User(spotify_id=sid)
    session.add(u)
    session.commit()
    return u


def make_event(session, name, days=10):
    e = Event(
        source="t",
        source_id=f"{name}{days}",
        artist_name=name,
        artist_norm=name.lower(),
        venue="V",
        city="Seattle",
        starts_at=NOW + timedelta(days=days),
    )
    session.add(e)
    session.commit()
    return e


def note(session, user, event, kind, reason=None, subject=None, score=5.0, feedback=None):
    n = Notification(
        user_id=user.id,
        event_id=event.id,
        kind=kind,
        reason=reason,
        subject=subject,
        score=score,
        feedback=feedback,
    )
    session.add(n)
    session.commit()
    return n


class FakeApi:
    """Records every call. `catalog` maps artist name -> list of (title, [credited artists])."""

    def __init__(self, catalog, fail_replace_for=()):
        self.catalog, self.fail_replace_for = catalog, set(fail_replace_for)
        self.created, self.replaced, self.descriptions, self.searches = [], [], [], []

    # Scripted failures: artist -> HTTP status for a failing search; plus the cosmetic description call.
    search_errors: dict = {}
    replace_status = 404  # the status a failing replace_items reports
    set_description_fails = False

    def search_tracks(self, artist, limit=10):
        self.searches.append(artist)
        if artist in self.search_errors:
            raise SpotifyApiError(
                f"GET /search: HTTP {self.search_errors[artist]}", status=self.search_errors[artist]
            )
        return [
            {
                "name": title,
                "uri": f"spotify:track:{artist}:{title}",
                "artists": [{"name": a} for a in credited],
            }
            for title, credited in self.catalog.get(artist, [])
        ]

    def create_playlist(self, name, description):
        self.created.append((name, description))
        return {
            "id": f"pl{len(self.created)}",
            "external_urls": {"spotify": f"https://open.spotify.com/playlist/pl{len(self.created)}"},
        }

    def replace_items(self, playlist_id, uris):
        if playlist_id in self.fail_replace_for:
            raise SpotifyApiError(f"PUT: HTTP {self.replace_status}", status=self.replace_status)
        self.replaced.append((playlist_id, list(uris)))

    def set_description(self, playlist_id, description):
        if self.set_description_fails:
            raise SpotifyApiError("PUT: HTTP 500", status=500)
        self.descriptions.append((playlist_id, description))


def songs(*artists, n=3):
    return {a: [(f"Song{i}", [a]) for i in range(n)] for a in artists}


def alert(session, user, name, days=5, reason=None):
    return note(
        session,
        user,
        make_event(session, name, days),
        "listening_match",
        reason=reason or f"{name} (headliner)",
    )


def suggestion(session, user, name, days=8, **kw):
    return note(session, user, make_event(session, name, days), "discovery", **kw)


def chosen(session, u):
    return [
        (e.artist, e.uris)
        for e in session.query(PlaylistEntry).filter_by(user_id=u.id).order_by(PlaylistEntry.id)
    ]


# ---- which artist a show is about ----


def test_a_suggestion_is_about_its_subject_not_the_headliner(session):
    u = make_user(session)
    n = suggestion(session, u, "Headliner X", subject="Swae Lee")
    assert artist_for(n) == "Swae Lee" and key_for(n) == "swae lee"
    assert artist_for(suggestion(session, u, "Plain Act")) == "Plain Act"


def test_an_alert_is_about_the_artist_the_listener_plays_with_the_role_stripped(session):
    u = make_user(session)
    assert artist_for(alert(session, u, "Ninajirachi")) == "Ninajirachi"
    assert artist_for(alert(session, u, "Headliner Y", reason="CAFE (support)")) == "CAFE"
    assert (
        artist_for(alert(session, u, "Fallback Act", reason="")) == "Fallback Act"
    )  # no reason: the headliner


def test_pick_tracks_requires_the_exact_artist_and_distinct_titles():
    api = FakeApi(
        {
            "Drake": [
                ("Cover", ["Some Cover Band"]),  # a different act
                ("Real", ["Drake", "Guest"]),  # a feature counts
                ("Real", ["Drake"]),  # same title again
                ("Other", ["Drake"]),
                ("Third", ["Drake"]),
            ]
        }
    )
    assert pick_tracks(api, "Drake", 2) == ["spotify:track:Drake:Real", "spotify:track:Drake:Other"]
    assert pick_tracks(api, "Nobody", 2) == []


# ---- adding and removing ----


def test_the_first_add_creates_one_private_playlist_and_records_it(session):
    u = make_user(session)
    n = suggestion(session, u, "Swae Lee")
    api = FakeApi(songs("Swae Lee"))
    msg = add_to_playlist(session, u, api, n, now=NOW)
    assert msg == "Added Swae Lee to your playlist (1 song)."
    assert len(api.created) == 1 and api.replaced == [("pl1", ["spotify:track:Swae Lee:Song0"])]
    run = session.query(PlaylistRun).one()
    assert run.spotify_playlist_id == "pl1" and run.url.endswith("/pl1") and run.user_id == u.id
    assert playlist_keys(session, u) == {"swae lee"}


def test_artists_the_listener_already_plays_get_two_songs_and_new_ones_get_one(session):
    u = make_user(session)
    api = FakeApi({**songs("Ninajirachi"), **songs("Swae Lee")})
    add_to_playlist(session, u, api, alert(session, u, "Ninajirachi"), now=NOW)
    add_to_playlist(session, u, api, suggestion(session, u, "Swae Lee"), now=NOW)
    assert [len(uris) for _, uris in chosen(session, u)] == [2, 1]


def test_later_adds_update_the_same_playlist_and_never_create_another(session):
    u = make_user(session)
    api = FakeApi(songs("A", "B"))
    add_to_playlist(session, u, api, suggestion(session, u, "A"), now=NOW)
    add_to_playlist(session, u, api, suggestion(session, u, "B"), now=NOW)
    assert len(api.created) == 1 and session.query(PlaylistRun).count() == 1
    assert api.replaced[-1] == (
        "pl1",
        ["spotify:track:A:Song0", "spotify:track:B:Song0"],
    )  # whole list, in order
    assert api.descriptions[0][0] == "pl1"


def test_adding_the_same_artist_again_does_nothing(session):
    u = make_user(session)
    api = FakeApi(songs("A"))
    first, second = suggestion(session, u, "A", days=5), suggestion(session, u, "A", days=9)  # two shows
    add_to_playlist(session, u, api, first, now=NOW)
    assert add_to_playlist(session, u, api, second, now=NOW) == "A is already in your playlist."
    assert len(api.searches) == 1 and len(api.replaced) == 1 and session.query(PlaylistEntry).count() == 1


def test_removing_takes_the_songs_out_and_keeps_the_playlist(session):
    u = make_user(session)
    api = FakeApi(songs("A", "B"))
    a, b = suggestion(session, u, "A"), suggestion(session, u, "B")
    add_to_playlist(session, u, api, a, now=NOW)
    add_to_playlist(session, u, api, b, now=NOW)
    assert remove_from_playlist(session, u, api, a, now=NOW) == "Removed A from your playlist."
    assert api.replaced[-1] == ("pl1", ["spotify:track:B:Song0"]) and len(api.created) == 1
    assert remove_from_playlist(session, u, api, a, now=NOW) == "A is not in your playlist."
    remove_from_playlist(session, u, api, b, now=NOW)
    assert api.replaced[-1] == ("pl1", [])  # an empty playlist stays; the app cannot delete it
    assert playlist_keys(session, u) == set()


def test_a_removal_before_anything_was_made_creates_no_playlist(session):
    u = make_user(session)
    api = FakeApi({})
    assert remove_from_playlist(session, u, api, suggestion(session, u, "A"), now=NOW).endswith(
        "not in your playlist."
    )
    sync_playlist(session, u, api, now=NOW)  # nothing chosen and nothing made
    assert api.created == [] and api.replaced == []


def test_an_artist_spotify_has_no_songs_for_is_not_added(session):
    u = make_user(session)
    api = FakeApi({})
    with pytest.raises(PlaylistError, match="had no songs for Obscure Act"):
        add_to_playlist(session, u, api, suggestion(session, u, "Obscure Act"), now=NOW)
    assert api.created == [] and session.query(PlaylistEntry).count() == 0


def test_the_playlist_has_a_size_limit(session):
    u = make_user(session)
    names = [f"Act{i}" for i in range(MAX_ARTISTS + 1)]
    api = FakeApi(songs(*names))
    for name in names[:MAX_ARTISTS]:
        add_to_playlist(session, u, api, suggestion(session, u, name), now=NOW)
    with pytest.raises(PlaylistError, match="is full"):
        add_to_playlist(session, u, api, suggestion(session, u, names[-1]), now=NOW)
    assert len(api.replaced[-1][1]) <= 100 and session.query(PlaylistEntry).count() == MAX_ARTISTS


# ---- failures: the page must never claim something Spotify did not do ----


def test_a_deleted_playlist_falls_back_to_a_fresh_one(session):
    u = make_user(session)
    api = FakeApi(songs("A", "B"))
    add_to_playlist(session, u, api, suggestion(session, u, "A"), now=NOW)  # creates pl1
    api.fail_replace_for = {"pl1"}  # the user deleted it in Spotify
    add_to_playlist(session, u, api, suggestion(session, u, "B"), now=NOW)
    newest = session.query(PlaylistRun).order_by(PlaylistRun.id.desc()).first()
    assert newest.spotify_playlist_id == "pl2" and session.query(PlaylistRun).count() == 2
    assert api.replaced[-1] == ("pl2", ["spotify:track:A:Song0", "spotify:track:B:Song0"])  # nothing was lost


@pytest.mark.parametrize("status", [429, 500, 502, None])
def test_a_transient_error_never_creates_another_playlist_and_undoes_the_add(session, status):
    """The app cannot delete playlists, so only a deleted/off-limits one (403/404) may be replaced."""
    u = make_user(session)
    api = FakeApi(songs("A", "B"))
    add_to_playlist(session, u, api, suggestion(session, u, "A"), now=NOW)
    api.fail_replace_for, api.replace_status = {"pl1"}, status
    with pytest.raises(SpotifyApiError):
        add_to_playlist(session, u, api, suggestion(session, u, "B"), now=NOW)
    assert len(api.created) == 1 and session.query(PlaylistRun).count() == 1
    assert playlist_keys(session, u) == {"a"}  # B is not claimed to be in the playlist


@pytest.mark.parametrize("status", [403, 404])
def test_only_a_gone_playlist_is_replaced(session, status):
    u = make_user(session)
    api = FakeApi(songs("A", "B"))
    add_to_playlist(session, u, api, suggestion(session, u, "A"), now=NOW)
    api.fail_replace_for, api.replace_status = {"pl1"}, status
    add_to_playlist(session, u, api, suggestion(session, u, "B"), now=NOW)
    assert len(api.created) == 2


def test_a_failed_removal_keeps_the_artist_listed_because_spotify_still_has_it(session):
    u = make_user(session)
    api = FakeApi(songs("A"))
    a = suggestion(session, u, "A")
    add_to_playlist(session, u, api, a, now=NOW)
    api.fail_replace_for, api.replace_status = {"pl1"}, 500
    with pytest.raises(SpotifyApiError):
        remove_from_playlist(session, u, api, a, now=NOW)
    assert playlist_keys(session, u) == {"a"}


def test_a_failing_description_update_changes_nothing_else(session):
    u = make_user(session)
    api = FakeApi(songs("A", "B"))
    add_to_playlist(session, u, api, suggestion(session, u, "A"), now=NOW)
    api.set_description_fails = True
    add_to_playlist(
        session, u, api, suggestion(session, u, "B"), now=NOW
    )  # the songs went in; only cosmetics failed
    assert len(api.created) == 1 and len(api.replaced) == 2


def test_a_failed_search_adds_nothing_and_creates_nothing(session):
    u = make_user(session)
    api = FakeApi({})
    api.search_errors = {"A": 429}
    with pytest.raises(SpotifyApiError):
        add_to_playlist(session, u, api, suggestion(session, u, "A"), now=NOW)
    assert api.created == [] and session.query(PlaylistEntry).count() == 0


def test_a_failed_fill_still_records_the_new_playlist_so_it_is_reused(session):
    u = make_user(session)
    api = FakeApi(songs("A", "B"), fail_replace_for={"pl1"})
    with pytest.raises(SpotifyApiError):
        add_to_playlist(session, u, api, suggestion(session, u, "A"), now=NOW)
    assert session.query(PlaylistRun).one().spotify_playlist_id == "pl1"  # not orphaned
    api.fail_replace_for = set()
    add_to_playlist(session, u, api, suggestion(session, u, "B"), now=NOW)
    assert len(api.created) == 1  # the retry reused pl1


def test_each_user_has_their_own_playlist_and_entries(session):
    u, other = make_user(session), make_user(session, "o")
    api = FakeApi(songs("A"))
    add_to_playlist(session, u, api, suggestion(session, u, "A"), now=NOW)
    assert playlist_keys(session, other) == set() and chosen(session, other) == []
    add_to_playlist(session, other, api, suggestion(session, other, "A", days=9), now=NOW)
    assert len(api.created) == 2 and len(session.query(PlaylistEntry).all()) == 2


# ---- Spotify HTTP layer (no network: httpx.request is replaced) ----


class Resp:
    def __init__(self, status, payload=None, content=b"x"):
        self.status_code, self._p, self.content = status, payload, content

    def json(self):
        if self._p is None:
            raise ValueError
        return self._p

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("error", request=None, response=None)


def test_send_raises_a_safe_error_with_the_reason(monkeypatch):
    monkeypatch.setattr(httpx, "request", lambda *a, **k: Resp(403, {"error": {"message": "Forbidden"}}))
    with pytest.raises(SpotifyApiError, match="HTTP 403 Forbidden") as e:
        spotify.send("SECRET-TOKEN", "POST", "/me/playlists", json={})
    assert "SECRET-TOKEN" not in str(e.value)


def test_send_wraps_network_errors_without_leaking_details(monkeypatch):
    def boom(*a, **k):
        raise httpx.ConnectError("https://x/?token=abc")

    monkeypatch.setattr(httpx, "request", boom)
    with pytest.raises(SpotifyApiError) as e:
        spotify.send("t", "PUT", "/x")
    assert str(e.value) == "PUT /x: ConnectError"


def test_http_api_sends_private_playlists_and_caps_search_and_items(monkeypatch):
    seen = []

    def fake_request(method, url, **kw):
        seen.append((method, url, kw))
        return Resp(201, {"id": "p"})

    monkeypatch.setattr(httpx, "request", fake_request)
    api = spotify.HttpPlaylistApi("tok")  # every call, search included, goes through spotify.send
    api.create_playlist("n", "d")
    api.replace_items("p", [f"u{i}" for i in range(150)])
    api.search_tracks('Bad "Name"', limit=50)
    assert seen[0][2]["json"]["public"] is False and seen[0][1].endswith("/me/playlists")
    assert len(seen[1][2]["json"]["uris"]) == 100 and seen[1][1].endswith("/playlists/p/items")
    assert seen[2][2]["params"]["limit"] == 10  # Spotify's dev-mode cap
    assert seen[2][2]["params"]["q"] == 'artist:"Bad Name"'  # a quote in a name cannot break the query


# ---- the web route, through the real app machinery ----


def flash_of(client) -> tuple[int, str]:
    """The one-time message (and the show it belongs to) the route left in the signed session cookie."""
    cookie = client.cookies.get("session")
    data = json.loads(base64.b64decode(cookie.split(".")[0]))
    return data.get("flash_id"), data.get("flash", "")


def client_for(session, api, user_id=None, csrf="tok"):
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="s")
    app.add_api_route("/playlist/{notification_id}", main.playlist_toggle, methods=["POST"])
    app.add_api_route("/dashboard", main.dashboard, methods=["GET"], response_class=HTMLResponse)

    @app.get("/_login")
    def login(request: Request):
        if user_id:
            request.session["user_id"], request.session["csrf"] = user_id, csrf
        return "ok"

    app.dependency_overrides[main.db] = lambda: session
    app.dependency_overrides[main.playlist_api_factory] = lambda: lambda token: api
    main.access_token_for = lambda user: "tok"  # restored after each test by the fixture below
    c = TestClient(app, follow_redirects=False)
    c.get("/_login")
    return c


@pytest.fixture(autouse=True)
def restore_token(monkeypatch):
    monkeypatch.setattr(main, "access_token_for", main.access_token_for)


def press(c, n, action="add", csrf="tok"):
    return c.post(f"/playlist/{n.id}", data={"csrf": csrf, "action": action})


def test_the_route_runs_in_a_worker_thread_not_on_the_event_loop():
    import inspect

    assert not inspect.iscoroutinefunction(
        main.playlist_toggle
    )  # blocking Spotify calls must not freeze the server
    assert inspect.iscoroutinefunction(main.read_form)  # only the tiny body read is async


def test_pressing_the_button_adds_the_artist_and_returns_to_that_show(session):
    u = make_user(session)
    n = suggestion(session, u, "Swae Lee")
    api = FakeApi(songs("Swae Lee"))
    r = press(client_for(session, api, u.id), n)
    assert r.status_code == 303 and r.headers["location"] == f"/dashboard#show-{n.id}"
    assert playlist_keys(session, u) == {"swae lee"} and len(api.created) == 1


def test_the_message_is_kept_for_the_show_that_was_pressed(session):
    u = make_user(session)
    n = suggestion(session, u, "Swae Lee")
    c = client_for(session, FakeApi(songs("Swae Lee")), u.id)
    press(c, n)
    assert flash_of(c) == (n.id, "Added Swae Lee to your playlist (1 song).")


def test_pressing_it_again_removes_the_artist(session):
    u = make_user(session)
    n = suggestion(session, u, "Swae Lee")
    c = client_for(session, FakeApi(songs("Swae Lee")), u.id)
    press(c, n)
    press(c, n, "remove")
    assert playlist_keys(session, u) == set() and flash_of(c)[1] == "Removed Swae Lee from your playlist."


def test_the_route_requires_login_a_valid_token_and_a_known_action(session):
    u = make_user(session)
    n = suggestion(session, u, "Swae Lee")
    api = FakeApi(songs("Swae Lee"))
    assert press(client_for(session, api), n).status_code == 401
    c = client_for(session, api, u.id)
    assert press(c, n, csrf="wrong").status_code == 403
    assert c.post(f"/playlist/{n.id}", data={"action": "add"}).status_code == 403
    assert press(c, n, "explode").status_code == 400
    assert api.created == [] and session.query(PlaylistEntry).count() == 0


def test_a_user_cannot_use_someone_elses_show_or_a_show_that_does_not_exist(session):
    u, other = make_user(session), make_user(session, "o")
    theirs = suggestion(session, other, "Their Act")
    api = FakeApi(songs("Their Act"))
    c = client_for(session, api, u.id)
    assert press(c, theirs).status_code == 404 and press(c, type("N", (), {"id": 9999})()).status_code == 404
    assert api.searches == [] and session.query(PlaylistEntry).count() == 0


def test_a_rejected_suggestion_cannot_be_added(session):
    u = make_user(session)
    n = suggestion(session, u, "Nope", feedback="rejected")
    api = FakeApi(songs("Nope"))
    c = client_for(session, api, u.id)
    press(c, n)
    assert (
        "not for you" in flash_of(c)[1] and api.searches == [] and session.query(PlaylistEntry).count() == 0
    )


@pytest.mark.parametrize(
    "setup, expected",
    [
        (lambda api: None, "had no songs"),
        (lambda api: setattr(api, "search_errors", {"Swae Lee": 429}), "slow down"),
        (lambda api: setattr(api, "search_errors", {"Swae Lee": 500}), "Spotify refused"),
    ],
)
def test_failures_become_a_message_on_the_show_not_an_error_page(session, setup, expected):
    u = make_user(session)
    n = suggestion(session, u, "Swae Lee")
    api = FakeApi({})
    setup(api)
    c = client_for(session, api, u.id)
    assert press(c, n).status_code == 303  # always back to the dashboard
    assert flash_of(c) == (n.id, flash_of(c)[1]) and expected in flash_of(c)[1]
    assert session.query(PlaylistEntry).count() == 0  # nothing is claimed to be in the playlist


def test_a_crash_inside_the_change_is_hidden_behind_a_generic_message(session, monkeypatch):
    u = make_user(session)
    n = suggestion(session, u, "Swae Lee")

    def boom(*a, **k):
        raise RuntimeError("db hiccup")

    monkeypatch.setattr(main, "add_to_playlist", boom)
    c = client_for(session, FakeApi({}), u.id)
    assert press(c, n).status_code == 303
    assert flash_of(c) == (n.id, "Something went wrong updating the playlist.")


# ---- rendering ----


def test_every_show_has_a_playlist_button_that_reflects_the_state(session):
    u = make_user(session)
    n = suggestion(session, u, "Swae Lee")
    off = render_suggestions([n], "tok")
    assert f'action="/playlist/{n.id}"' in off and "+ Playlist" in off and 'value="add"' in off
    on = render_suggestions([n], "tok", in_playlist={"swae lee"})
    assert "✓ In playlist" in on and 'value="remove"' in on and 'aria-pressed="true"' in on
    a = alert(session, u, "Ninajirachi")
    html = render_alerts([a], csrf="tok")
    assert f'action="/playlist/{a.id}"' in html and f'id="show-{a.id}"' in html
    assert "/playlist/" not in render_alerts([a])  # no token, no button (old callers are unaffected)


def test_the_message_appears_only_on_the_show_that_was_pressed_and_is_escaped(session):
    u = make_user(session)
    a, b = suggestion(session, u, "A"), suggestion(session, u, "B")
    html = render_suggestions([a, b], "tok", flash=(a.id, "Added <b>A</b>"))
    assert html.count('role="status"') == 1 and "&lt;b&gt;A&lt;/b&gt;" in html and "<b>A</b>" not in html


def test_the_csrf_token_is_escaped_in_the_button(session):
    u = make_user(session)
    assert 'value="t&quot;"' in render_suggestions([suggestion(session, u, "A")], 't"')


def test_the_header_links_to_the_playlist_only_when_there_is_one():
    assert render_playlist_bar(None, 3) == "" and render_playlist_bar("https://open.spotify.com/p/x", 0) == ""
    bar = render_playlist_bar("https://open.spotify.com/p/x", 2)
    assert 'href="https://open.spotify.com/p/x"' in bar and "2 artists" in bar
    assert "1 artist)" in render_playlist_bar("https://open.spotify.com/p/x", 1)
    assert render_playlist_bar("javascript:alert(1)", 2) == ""  # only http(s) links are ever emitted


def test_the_dashboard_state_reads_the_database_only(session):
    u = make_user(session)
    api = FakeApi(songs("A"))
    add_to_playlist(session, u, api, suggestion(session, u, "A"), now=NOW)
    searches = len(api.searches)
    keys, bar = main.playlist_state(session, u)
    assert keys == {"a"} and "1 artist" in bar and len(api.searches) == searches


def test_end_to_end_press_then_dashboard_shows_state_message_and_link_once(session, monkeypatch):
    from concerts.profile import compute_profile

    u = make_user(session)
    ev = Event(
        source="t",
        source_id="live",
        artist_name="Swae Lee",
        artist_norm="swae lee",
        venue="V",
        city="Seattle",
        starts_at=datetime.now() + timedelta(days=10),
    )
    session.add(ev)
    session.commit()
    n = note(session, u, ev, "discovery", reason="Melodic trap hooks.", subject="Swae Lee", score=9)
    profile = compute_profile({"short_term": [{"id": "1", "name": "Yeat", "genres": ["rap"]}]}, [])
    monkeypatch.setattr(main, "refresh_profile", lambda *a, **k: profile)
    c = client_for(session, FakeApi(songs("Swae Lee")), u.id)

    before = c.get("/dashboard").text
    assert "+ Playlist" in before and "✓ In playlist" not in before and "Your playlist (" not in before

    press(c, n)
    after = c.get("/dashboard").text
    assert "✓ In playlist" in after and "Added Swae Lee to your playlist (1 song)." in after
    assert "Your playlist (1 artist)" in after and 'href="https://open.spotify.com/playlist/pl1"' in after
    again = c.get("/dashboard").text
    assert "Added Swae Lee" not in again and "✓ In playlist" in again  # the message is shown once

    press(c, n, "remove")
    assert "+ Playlist" in c.get("/dashboard").text


# ---- review fixes ----


def test_an_artist_whose_show_has_passed_is_dropped_so_it_cannot_get_stuck(session):
    u = make_user(session)
    api = FakeApi(songs("Past Act", "New Act"))
    past = suggestion(session, u, "Past Act", days=3)
    add_to_playlist(session, u, api, past, now=NOW)
    later = NOW + timedelta(days=30)  # the Past Act show (day 3) is over; New Act's (day 40) is not
    add_to_playlist(session, u, api, suggestion(session, u, "New Act", days=40), now=later)
    assert playlist_keys(session, u) == {"new act"}
    assert api.replaced[-1] == ("pl1", ["spotify:track:New Act:Song0"])  # and Spotify no longer has it


def test_stale_artists_do_not_count_against_the_size_limit(session):
    u = make_user(session)
    names = [f"Old{i}" for i in range(MAX_ARTISTS)]
    api = FakeApi(songs(*names, "Fresh"))
    for name in names:
        add_to_playlist(session, u, api, suggestion(session, u, name, days=2), now=NOW)
    later = NOW + timedelta(days=10)
    add_to_playlist(session, u, api, suggestion(session, u, "Fresh", days=20), now=later)  # no "is full"
    assert playlist_keys(session, u) == {"fresh"}


def test_a_rejected_suggestion_is_pruned_but_a_live_one_is_kept(session):
    u = make_user(session)
    api = FakeApi(songs("A", "B"))
    a, b = suggestion(session, u, "A"), suggestion(session, u, "B")
    add_to_playlist(session, u, api, a, now=NOW)
    add_to_playlist(session, u, api, b, now=NOW)
    a.feedback = "rejected"
    session.commit()
    assert prune_stale(session, u, now=NOW) == 1 and playlist_keys(session, u) == {"b"}
    assert prune_stale(session, u, now=NOW) == 0  # idempotent


def test_removing_the_last_artist_never_makes_an_empty_replacement_playlist(session):
    u = make_user(session)
    api = FakeApi(songs("A"))
    a = suggestion(session, u, "A")
    add_to_playlist(session, u, api, a, now=NOW)
    api.fail_replace_for, api.replace_status = {"pl1"}, 404  # the playlist was deleted in Spotify
    remove_from_playlist(session, u, api, a, now=NOW)
    assert len(api.created) == 1 and playlist_keys(session, u) == set()


def test_a_double_click_is_treated_as_already_added(session, monkeypatch):
    import concerts.playlist as pl

    u = make_user(session)
    api = FakeApi(songs("A"))
    n = suggestion(session, u, "A")
    add_to_playlist(session, u, api, n, now=NOW)
    real = pl.entries_for
    calls = {"n": 0}

    def stale_view(session, user):  # the second request read the list before the first one committed
        calls["n"] += 1
        return [] if calls["n"] == 1 else real(session, user)

    monkeypatch.setattr(pl, "entries_for", stale_view)
    monkeypatch.setattr(pl, "prune_stale", lambda *a, **k: 0)
    assert add_to_playlist(session, u, api, n, now=NOW) == "A is already in your playlist."
    assert session.query(PlaylistEntry).count() == 1 and len(api.created) == 1
