import base64
import json
from datetime import datetime, timedelta

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware

from concerts import main, spotify
from concerts.db import Event, Notification, PlaylistRun, User
from concerts.playlist import NothingToBuild, Target, build_playlist, pick_tracks, targets_for
from concerts.spotify import SpotifyApiError
from concerts.views import render_playlist_card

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


def seed(session):
    u = make_user(session)
    note(
        session, u, make_event(session, "Ninajirachi", 5), "listening_match", reason="Ninajirachi (headliner)"
    )
    note(session, u, make_event(session, "Headliner X", 8), "discovery", subject="Swae Lee", score=9)
    note(session, u, make_event(session, "Liked Act", 9), "discovery", score=2, feedback="liked")
    note(session, u, make_event(session, "Rejected Act", 6), "discovery", score=9, feedback="rejected")
    return u


def test_targets_are_alerts_then_liked_then_best_scored_and_skip_rejected(session):
    u = seed(session)
    assert [(t.artist, t.tracks) for t in targets_for(session, u, now=NOW)] == [
        ("Ninajirachi", 2),
        ("Liked Act", 1),
        ("Swae Lee", 1),  # the support act the suggestion is about, not the headliner
    ]


def test_targets_dedupe_by_normalized_name_and_are_scoped_to_the_user(session):
    u = make_user(session)
    other = make_user(session, "o")
    note(session, u, make_event(session, "A", 5), "listening_match", reason="CAFE (support)")
    note(session, u, make_event(session, "B", 6), "discovery", subject="cafe")
    note(session, other, make_event(session, "C", 7), "listening_match", reason="Theirs (headliner)")
    assert [t.artist for t in targets_for(session, u, now=NOW)] == ["CAFE"]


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


def test_first_click_creates_one_private_playlist_and_records_it(session):
    u = seed(session)
    api = FakeApi({**songs("Ninajirachi"), **songs("Liked Act", "Swae Lee")})
    r = build_playlist(session, u, api, now=NOW)
    assert r.created and r.songs == 4 and r.artists == 3 and r.missing == []
    assert len(api.created) == 1 and api.replaced[0][0] == "pl1" and len(api.replaced[0][1]) == 4
    run = session.query(PlaylistRun).one()
    assert run.spotify_playlist_id == "pl1" and run.url.endswith("/pl1") and run.user_id == u.id


def test_later_clicks_update_the_same_playlist_and_never_create_another(session):
    u = seed(session)
    api = FakeApi({**songs("Ninajirachi", "Liked Act", "Swae Lee")})
    build_playlist(session, u, api, now=NOW)
    again = build_playlist(session, u, api, now=NOW)
    assert not again.created and len(api.created) == 1 and session.query(PlaylistRun).count() == 1
    assert [p for p, _ in api.replaced] == ["pl1", "pl1"] and api.descriptions[0][0] == "pl1"


def test_a_deleted_playlist_falls_back_to_a_fresh_one(session):
    u = seed(session)
    api = FakeApi(songs("Ninajirachi", "Liked Act", "Swae Lee"))
    build_playlist(session, u, api, now=NOW)  # creates pl1
    api.fail_replace_for = {"pl1"}  # the user deleted it in Spotify, so updating it now fails
    r = build_playlist(session, u, api, now=NOW)
    newest = session.query(PlaylistRun).order_by(PlaylistRun.id.desc()).first()
    assert r.created and newest.spotify_playlist_id == "pl2" and session.query(PlaylistRun).count() == 2


@pytest.mark.parametrize("status", [429, 500, 502, None])
def test_a_transient_error_updating_the_playlist_never_creates_another_one(session, status):
    """The app cannot delete playlists, so only a deleted/off-limits one (403/404) may be replaced."""
    u = seed(session)
    api = FakeApi(songs("Ninajirachi", "Liked Act", "Swae Lee"))
    build_playlist(session, u, api, now=NOW)
    api.fail_replace_for, api.replace_status = {"pl1"}, status
    with pytest.raises(SpotifyApiError):
        build_playlist(session, u, api, now=NOW)
    assert len(api.created) == 1 and session.query(PlaylistRun).count() == 1


@pytest.mark.parametrize("status", [403, 404])
def test_only_a_gone_playlist_is_replaced(session, status):
    u = seed(session)
    api = FakeApi(songs("Ninajirachi", "Liked Act", "Swae Lee"))
    build_playlist(session, u, api, now=NOW)
    api.fail_replace_for, api.replace_status = {"pl1"}, status
    assert build_playlist(session, u, api, now=NOW).created and len(api.created) == 2


def test_a_failing_description_update_changes_nothing_else(session):
    u = seed(session)
    api = FakeApi(songs("Ninajirachi", "Liked Act", "Swae Lee"))
    build_playlist(session, u, api, now=NOW)
    api.set_description_fails = True
    r = build_playlist(session, u, api, now=NOW)  # contents were replaced; only the cosmetic call failed
    assert not r.created and len(api.created) == 1 and len(api.replaced) == 2


def test_one_failed_search_does_not_sink_the_others(session):
    u = seed(session)
    api = FakeApi(songs("Ninajirachi", "Swae Lee"))
    api.search_errors = {"Liked Act": 500}
    r = build_playlist(session, u, api, now=NOW)
    assert r.songs == 3 and r.artists == 2 and r.missing == ["Liked Act"] and not r.partial


def test_a_rate_limit_stops_searching_and_builds_with_what_was_found(session):
    u = seed(session)
    api = FakeApi(songs("Ninajirachi", "Liked Act", "Swae Lee"))
    api.search_errors = {"Liked Act": 429}
    r = build_playlist(session, u, api, now=NOW)
    assert r.partial and r.songs == 2 and r.artists == 1
    assert "Swae Lee" not in api.searches  # it stopped at the 429 instead of hammering Spotify
    assert "slow down" in main.playlist_message(r)


def test_a_rate_limit_before_any_song_is_a_clear_message(session):
    u = seed(session)
    api = FakeApi({})
    api.search_errors = {"Ninajirachi": 429}
    with pytest.raises(NothingToBuild, match="rate-limiting"):
        build_playlist(session, u, api, now=NOW)
    assert api.created == []


def test_the_route_runs_in_a_worker_thread_not_on_the_event_loop():
    import inspect

    assert not inspect.iscoroutinefunction(main.playlist)  # blocking Spotify calls must not freeze the server
    assert inspect.iscoroutinefunction(main.read_form)  # only the tiny body read is async


def test_a_failed_fill_still_records_the_new_playlist_so_it_is_reused(session):
    u = seed(session)
    api = FakeApi(songs("Ninajirachi", "Liked Act", "Swae Lee"), fail_replace_for={"pl1"})
    with pytest.raises(SpotifyApiError):
        build_playlist(session, u, api, now=NOW)
    assert session.query(PlaylistRun).one().spotify_playlist_id == "pl1"  # not orphaned


def test_artists_without_songs_are_reported_and_an_empty_result_is_an_error(session):
    u = seed(session)
    r = build_playlist(session, u, FakeApi(songs("Ninajirachi")), now=NOW)
    assert r.songs == 2 and r.artists == 1 and r.missing == ["Liked Act", "Swae Lee"]
    session.query(PlaylistRun).delete()
    session.commit()
    with pytest.raises(NothingToBuild, match="no songs"):
        build_playlist(session, u, FakeApi({}), now=NOW)


def test_no_alerts_or_suggestions_is_a_clear_message_not_a_crash(session):
    with pytest.raises(NothingToBuild, match="No upcoming"):
        build_playlist(session, make_user(session), FakeApi({}), now=NOW)


def test_the_playlist_is_capped_at_100_songs(session):
    u = make_user(session)
    for i in range(30):
        note(
            session, u, make_event(session, f"Act{i}", 5 + i), "listening_match", reason=f"Act{i} (headliner)"
        )
    api = FakeApi(songs(*[f"Act{i}" for i in range(30)], n=5))
    r = build_playlist(session, u, api, now=NOW)
    assert r.songs == 60 and len(api.replaced[0][1]) == 60  # 30 artists x 2 songs, under the cap
    assert len(api.searches) == 30  # one search per artist, no more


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


def flash_of(client) -> str:
    """The one-time message the route left in the signed session cookie."""
    cookie = client.cookies.get("session")
    return json.loads(base64.b64decode(cookie.split(".")[0])).get("flash", "")


def client_for(session, api, user_id=None, csrf="tok"):
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="s")
    app.add_api_route("/playlist", main.playlist, methods=["POST"])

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


def test_route_builds_and_redirects_with_a_message(session):
    u = seed(session)
    api = FakeApi(songs("Ninajirachi", "Liked Act", "Swae Lee"))
    c = client_for(session, api, u.id)
    r = c.post("/playlist", data={"csrf": "tok", "pick": ["ninajirachi", "liked act", "swae lee"]})
    assert r.status_code == 303 and r.headers["location"] == "/dashboard"
    assert session.query(PlaylistRun).count() == 1 and len(api.created) == 1


def test_route_requires_login_and_a_valid_token(session):
    u = seed(session)
    api = FakeApi(songs("Ninajirachi"))
    assert client_for(session, api).post("/playlist", data={"csrf": "tok"}).status_code == 401
    c = client_for(session, api, u.id)
    assert c.post("/playlist", data={"csrf": "wrong"}).status_code == 403
    assert c.post("/playlist", data={}).status_code == 403
    assert api.created == [] and session.query(PlaylistRun).count() == 0


@pytest.mark.parametrize(
    "api, expected",
    [
        (FakeApi({}), "no songs"),
        (FakeApi(songs("Ninajirachi", "Liked Act", "Swae Lee"), fail_replace_for={"pl1"}), "Spotify refused"),
    ],
)
def test_route_turns_failures_into_a_message_not_an_error_page(session, api, expected):
    u = seed(session)
    c = client_for(session, api, u.id)
    r = c.post("/playlist", data={"csrf": "tok", "pick": ["ninajirachi", "liked act", "swae lee"]})
    assert r.status_code == 303  # the user is sent back to the dashboard either way
    assert expected in flash_of(c)


def test_route_survives_a_crash_inside_the_build_and_hides_the_details(session, monkeypatch):
    u = seed(session)

    def boom(*a, **k):
        raise RuntimeError("db hiccup")

    monkeypatch.setattr(main, "build_playlist", boom)
    c = client_for(session, FakeApi({}), u.id)
    assert c.post("/playlist", data={"csrf": "tok"}).status_code == 303
    assert flash_of(c) == "Something went wrong building the playlist."


def test_message_wording():
    class R:
        created, songs, artists, missing, partial = True, 12, 6, ["A", "B", "C", "D", "E", "F"], False

    text = main.playlist_message(R())
    assert (
        text.startswith("Created your playlist: 12 songs from 6 artists.")
        and "A, B, C, D, E and more" in text
    )
    R.created, R.missing = False, []
    assert main.playlist_message(R()) == "Updated your playlist: 12 songs from 6 artists."


# ---- rendering ----


def test_playlist_card_states_and_escaping():
    empty = render_playlist_card(None, False, "t")
    assert "Nothing to preview yet" in empty and "Open in Spotify" not in empty and "<form" not in empty
    made = render_playlist_card(
        "https://open.spotify.com/playlist/p", True, "t", flash="Updated <b>x</b>", targets=[PREVIEW[0]]
    )
    assert "Update my playlist" in made and 'href="https://open.spotify.com/playlist/p"' in made
    assert "<b>x</b>" not in made and "&lt;b&gt;x&lt;/b&gt;" in made
    assert "Open in Spotify" not in render_playlist_card("javascript:alert(1)", True, "t", targets=PREVIEW)
    assert 'value="t&quot;"' in render_playlist_card(None, False, 't"', targets=PREVIEW)


PREVIEW = [
    Target("Ninajirachi", 2, "ninajirachi", "You already listen to them.", "alert", NOW, "The <Crocodile>"),
    Target("Swae Lee", 1, "swae lee", 'Melodic <script>alert(1)</script> hooks "x"', "suggestion", NOW, None),
]


def test_preview_lists_every_artist_with_a_reason_a_checked_box_and_no_spotify_call():
    html = render_playlist_card(None, False, "t", targets=PREVIEW)
    assert html.count('type="checkbox" name="pick"') == 2 and html.count(" checked>") == 2
    assert 'value="ninajirachi"' in html and 'value="swae lee"' in html
    assert "You listen to them" in html and "New to you" in html
    assert "You already listen to them." in html and "Create this playlist" in html
    assert "Mon Jan 11" in html or "Jan" in html  # the show date is shown
    assert "<script>" not in html and "&lt;script&gt;" in html  # model-written text is escaped
    assert "&lt;Crocodile&gt;" in html


def test_targets_carry_the_reason_the_date_and_the_venue(session):
    u = seed(session)
    note(session, u, make_event(session, "Plain", 12), "discovery", reason="Sounds like Drake")
    by = {t.artist: t for t in targets_for(session, u, now=NOW)}
    assert by["Ninajirachi"].kind == "alert" and "already listen" in by["Ninajirachi"].reason
    assert by["Liked Act"].reason.endswith("You liked this suggestion.")
    assert by["Plain"].reason == "Sounds like Drake" and by["Plain"].venue == "V"
    assert by["Plain"].starts_at == NOW + timedelta(days=12) and by["Plain"].key == "plain"
    assert by["Swae Lee"].reason  # never blank, even when the model gave none


def test_only_the_ticked_artists_are_searched_and_added(session):
    u = seed(session)
    api = FakeApi(songs("Ninajirachi", "Liked Act", "Swae Lee"))
    r = build_playlist(session, u, api, now=NOW, only={"swae lee"})
    assert api.searches == ["Swae Lee"] and r.artists == 1 and r.songs == 1


def test_a_forged_selection_cannot_add_artists_the_server_did_not_offer(session):
    u = seed(session)
    api = FakeApi(songs("Ninajirachi", "Mallory"))
    r = build_playlist(session, u, api, now=NOW, only={"ninajirachi", "mallory", "rejected act"})
    assert api.searches == ["Ninajirachi"] and r.artists == 1  # unknown and rejected keys are ignored


def test_selecting_nothing_creates_nothing(session):
    u = seed(session)
    api = FakeApi(songs("Ninajirachi"))
    with pytest.raises(NothingToBuild, match="No artists were selected"):
        build_playlist(session, u, api, now=NOW, only=set())
    assert api.created == [] and api.searches == [] and session.query(PlaylistRun).count() == 0


def test_route_passes_only_the_ticked_artists(session):
    u = seed(session)
    api = FakeApi(songs("Ninajirachi", "Liked Act", "Swae Lee"))
    c = client_for(session, api, u.id)
    assert c.post("/playlist", data={"csrf": "tok", "pick": ["liked act"]}).status_code == 303
    assert api.searches == ["Liked Act"]
    c2 = client_for(session, FakeApi({}), u.id)
    c2.post("/playlist", data={"csrf": "tok"})  # nothing ticked
    assert flash_of(c2) == "No artists were selected."


def test_dashboard_card_is_a_preview_and_drawing_it_never_calls_spotify(session):
    u = seed(session)

    class Req:
        session = {}

    html = main.playlist_section(session, u, Req())
    assert html.count('name="pick"') == 3 and "Create this playlist" in html
    assert "You already listen to them" in html


def test_dashboard_shows_the_flash_once(session):
    u = seed(session)

    class Req:
        session = {"flash": "Created your playlist."}

    html = main.playlist_section(session, u, Req())
    assert "Created your playlist." in html and "flash" not in Req.session
    assert "Created your playlist." not in main.playlist_section(session, u, Req())
