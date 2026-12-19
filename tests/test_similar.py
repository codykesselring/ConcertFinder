"""Each suggestion names artists the listener already plays that it resembles, and none are invented."""

from datetime import datetime, timedelta

from concerts.db import Event, Notification, User
from concerts.discover import store_picks
from concerts.discovery import Candidate
from concerts.llm import LlmResult
from concerts.profile import compute_profile
from concerts.ranker import (
    RankedPick,
    RankResult,
    clean_similar,
    fallback_picks,
    load_prompt,
    rank,
    shown_artists,
    similar_by_genre,
    validate_picks,
)
from concerts.views import render_suggestions

WHEN = datetime(2027, 1, 5, 20, 0)
PROFILE = compute_profile(
    {
        "short_term": [
            {"id": "1", "name": "Travis Scott", "genres": ["hip hop", "trap"]},
            {"id": "2", "name": "Yeat", "genres": ["rage", "trap"]},
            {"id": "3", "name": "Sade", "genres": ["soul", "jazz"]},
        ]
    },
    [],
)


def cand(eid, artist="Rap Act", buckets=("hip-hop-rap",)):
    return Candidate(
        eid, artist, [artist], "Showbox", "Seattle", WHEN, list(buckets), 1.0, False, list(buckets)
    )


def data(similar, eid=1):
    return {"picks": [{"event_id": eid, "score": 0.9, "reason": "Fits.", "similar_to": similar}]}


def test_the_model_can_only_name_artists_it_was_shown():
    allowed = shown_artists(PROFILE)
    assert {"travis scott", "yeat", "sade"} <= set(allowed)
    got = validate_picks(data(["Yeat", "Drake", "travis scott", "Yeat"]), [cand(1)], 5, allowed)
    assert got[0].similar == [
        "Yeat",
        "Travis Scott",
    ]  # invented 'Drake' dropped, duplicate dropped, canonical case


def test_at_most_three_and_hostile_values_are_neutralised():
    names = ["Yeat", "Travis Scott", "Sade", "Yeat", "x" * 500, "<script>alert(1)</script>", "\x00"]
    assert clean_similar(names, shown_artists(PROFILE)) == ["Yeat", "Travis Scott", "Sade"]
    assert clean_similar(["Yeat"], None) == []  # nothing is trusted without the list it must come from
    assert validate_picks(data([]), [cand(1)], 5, shown_artists(PROFILE))[0].similar == []


def test_a_reply_without_similar_to_still_validates_for_older_golden_data():
    ok = {"picks": [{"event_id": 1, "score": 0.5, "reason": "Fits."}]}
    assert validate_picks(ok, [cand(1)], 5, shown_artists(PROFILE))[0].similar == []


def test_fallback_names_the_listeners_artists_that_share_the_genre():
    c = cand(1, "Some Rapper")
    assert similar_by_genre(PROFILE, c) == ["Travis Scott", "Yeat"]  # most played first, not Sade (jazz/soul)
    assert similar_by_genre(PROFILE, cand(2, "Jazz Act", ("jazz",))) == ["Sade"]
    assert similar_by_genre(PROFILE, cand(3, "Travis Scott")) == ["Yeat"]  # never itself
    picks = fallback_picks([c], 3, PROFILE)
    assert picks[0].similar == ["Travis Scott", "Yeat"] and fallback_picks([c], 3)[0].similar == []


def test_rank_returns_validated_similar_artists_end_to_end():
    class Fake:
        def complete_json(self, system, prompt, schema, *, timeout=180.0):
            assert "similar_to" in schema["properties"]["picks"]["items"]["properties"]
            return LlmResult(
                data=data(["Yeat", "Imaginary Band"]),
                model="m",
                input_tokens=1,
                output_tokens=1,
                duration_ms=1,
            )

    res = rank(Fake(), PROFILE, [cand(1)])
    assert res.source == "llm" and res.picks[0].similar == ["Yeat"]


def test_prompt_v3_asks_for_exact_names_from_the_shown_lists():
    text, _ = load_prompt()
    assert "`similar_to`" in text and "EXACTLY" in text and "`top_artists`" in text


def make_event(session, name="Rap Act"):
    e = Event(
        source="t",
        source_id=name,
        artist_name=name,
        artist_norm=name.lower(),
        venue="V",
        city="Seattle",
        starts_at=WHEN + timedelta(days=5),
    )
    session.add(e)
    session.commit()
    return e


def result_for(eid, similar):
    return RankResult([RankedPick(eid, 0.9, "Fits.", similar)], "llm", "discovery_v3", "h" * 16, "i" * 16, 1)


def test_similar_artists_are_stored_and_old_rows_are_backfilled(session):
    u = User(spotify_id="u")
    session.add(u)
    session.commit()
    e = make_event(session)
    session.add(Notification(user_id=u.id, event_id=e.id, kind="discovery", reason="old row"))  # made before
    session.commit()
    store_picks(session, u, result_for(e.id, ["Yeat", "Sade"]))
    n = session.query(Notification).one()
    assert n.similar == ["Yeat", "Sade"] and n.reason == "old row"  # similar added; the reason is untouched
    store_picks(session, u, result_for(e.id, ["Other"]))
    assert session.query(Notification).one().similar == ["Yeat", "Sade"]  # never overwritten once set


def test_suggestions_show_similar_artists_escaped(session):
    u = User(spotify_id="u")
    session.add(u)
    session.commit()
    e = make_event(session)
    n = Notification(
        user_id=u.id, event_id=e.id, kind="discovery", reason="Fits.", similar=["Yeat", "<b>x</b>"]
    )
    session.add(n)
    session.commit()
    html = render_suggestions([n], "tok")
    assert "Sounds like artists you play: Yeat, &lt;b&gt;x&lt;/b&gt;" in html and "<b>x</b>" not in html
    n.similar = None
    assert "Sounds like" not in render_suggestions([n], "tok")
    n.similar = "not a list"  # corrupt data must not crash the page
    assert "Sounds like" not in render_suggestions([n], "tok")


def test_playlist_preview_carries_and_shows_the_similar_artists(session):
    from concerts.playlist import targets_for
    from concerts.views import render_playlist_card

    u = User(spotify_id="u")
    session.add(u)
    session.commit()
    e = make_event(session, "Swae Lee")
    session.add(
        Notification(user_id=u.id, event_id=e.id, kind="discovery", reason="Fits.", similar=["Yeat"], score=5)
    )
    session.commit()
    targets = targets_for(session, u, now=WHEN)
    assert targets[0].similar == ["Yeat"]
    assert "Sounds like artists you play: Yeat" in render_playlist_card(None, False, "t", targets=targets)


def test_a_long_similar_list_trims_that_pick_instead_of_rejecting_the_reply():
    names = ["Yeat", "Travis Scott", "Sade"] + [f"Nobody {i}" for i in range(20)]
    got = validate_picks(data(names), [cand(1)], 5, shown_artists(PROFILE))
    assert got[0].similar == ["Yeat", "Travis Scott", "Sade"]
