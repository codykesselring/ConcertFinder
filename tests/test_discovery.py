from datetime import datetime, timedelta

from concerts.db import Event, EventPerformer, User
from concerts.discovery import find_candidates, performer_score, user_bucket_weights
from concerts.taxonomy import bucket_weights, buckets_for

NOW = datetime(2026, 12, 18, 12, 0)

HIPHOP_FAN = {
    "genres": {"hip hop": 10.0, "trap": 6.0, "southern hip hop": 5.0, "jazz rap": 2.0, "pop": 1.0},
    "artists": {"1": {"name": "Travis Scott", "norm": "travis scott", "weight": 5.0}},
}


def test_fine_genres_fold_into_coarse_buckets():
    assert buckets_for("southern hip hop") == {"hip-hop-rap"}
    assert buckets_for("pop rap") == {"hip-hop-rap", "pop"}
    assert buckets_for("jazz rap") == {"hip-hop-rap", "jazz"}
    assert buckets_for("hardcore hip hop") == {"hip-hop-rap"}  # not punk, despite 'hardcore'
    assert buckets_for("alternative rock") == {"rock", "indie"}
    assert buckets_for("contemporary r&b") == {"rhythm-and-blues-soul"}
    assert buckets_for("electro house") == {"edm"}
    assert buckets_for("quantum polka") == set()


def test_ambiguous_words_are_anchored():
    assert buckets_for("dance pop") == {"pop"}  # not edm just because of 'dance'
    assert buckets_for("dance rock") == {"rock"}
    assert "edm" in buckets_for("dance") and "edm" in buckets_for("dance electronic")
    assert buckets_for("roots reggae") == {"reggae"}  # not americana
    assert buckets_for("roots rock") == {"rock", "americana"}


def test_jambase_slugs_map_to_their_own_bucket():
    assert buckets_for("hip-hop-rap") == {"hip-hop-rap"}
    assert buckets_for("rhythm-and-blues-soul") == {"rhythm-and-blues-soul"}
    assert "indie" in buckets_for("indie-rock") and "rock" in buckets_for("indie-rock")
    assert buckets_for("edm") == {"edm"} and buckets_for("jazz") == {"jazz"}
    assert "blues" not in buckets_for("rhythm and blues")


def test_bucket_weights_normalise_to_the_heaviest_bucket():
    w = user_bucket_weights(HIPHOP_FAN)
    assert w["hip-hop-rap"] == 1.0 and 0 < w["pop"] < w["jazz"] < 1.0


def test_performer_score_is_the_average_over_the_performers_buckets():
    w = {"hip-hop-rap": 1.0, "jazz": 0.2}
    assert performer_score(["hip-hop-rap"], w) == (1.0, ["hip-hop-rap"])
    score, hits = performer_score(["hip-hop-rap", "jazz"], w)
    assert score == 0.6 and hits == ["hip-hop-rap", "jazz"]
    assert performer_score(["metal"], w) == (0.0, [])
    assert performer_score(None, w) == (0.0, [])


def make_user(session, days=180):
    u = User(spotify_id="u", lookahead_days=days)
    session.add(u)
    session.commit()
    return u


def make_event(session, sid, performers, days=10, venue="Showbox"):
    """performers: [(name, norm, genres)] with the first as headliner."""
    ev = Event(
        source="t",
        source_id=sid,
        artist_name=performers[0][0],
        artist_norm=performers[0][1],
        venue=venue,
        city="Seattle",
        starts_at=NOW + timedelta(days=days),
    )
    session.add(ev)
    session.flush()
    for i, (name, norm, genres) in enumerate(performers):
        session.add(EventPerformer(event_id=ev.id, name=name, norm=norm, is_headliner=i == 0, genres=genres))
    session.commit()
    return ev


def test_candidates_rank_by_genre_fit_and_exclude_artists_the_user_already_listens_to(session):
    user = make_user(session)
    rapper = make_event(session, "1", [("Rap Act", "rap act", ["hip-hop-rap"])])
    metal = make_event(session, "2", [("Metal Act", "metal act", ["metal"])], days=5)
    known = make_event(session, "3", [("Travis Scott", "travis scott", ["hip-hop-rap"])])
    got = find_candidates(session, user, HIPHOP_FAN, now=NOW, explore=0)
    assert [c.event_id for c in got] == [rapper.id]  # metal scores 0 and no explore slots
    assert known.id not in {c.event_id for c in got} and metal.id not in {c.event_id for c in got}
    assert got[0].matched_buckets == ["hip-hop-rap"] and got[0].score == 1.0


def test_a_known_support_act_removes_the_whole_show_from_discovery(session):
    user = make_user(session)
    make_event(
        session,
        "1",
        [("Stranger", "stranger", ["hip-hop-rap"]), ("Travis Scott", "travis scott", ["hip-hop-rap"])],
    )
    assert find_candidates(session, user, HIPHOP_FAN, now=NOW) == []  # that is an alert, not a discovery


def test_one_candidate_per_artist_keeping_the_soonest_show(session):
    user = make_user(session)
    late = make_event(session, "late", [("Rap Act", "rap act", ["hip-hop-rap"])], days=30)
    early = make_event(session, "early", [("Rap Act", "rap act", ["hip-hop-rap"])], days=12)
    got = find_candidates(session, user, HIPHOP_FAN, now=NOW, explore=0)
    assert [c.event_id for c in got] == [early.id] and late.id not in {c.event_id for c in got}


def test_window_is_the_users_lookahead_and_excludes_past_shows(session):
    user = make_user(session, days=30)
    inside = make_event(
        session,
        "in",
        [("A", "a", ["hip-hop-rap"])],
        days=30,
    )  # noon on the last day
    outside = make_event(
        session,
        "out",
        [("B", "b", ["hip-hop-rap"])],
        days=31,
    )
    past = make_event(session, "past", [("C", "c", ["hip-hop-rap"])], days=-2)
    ids = {c.event_id for c in find_candidates(session, user, HIPHOP_FAN, now=NOW)}
    assert inside.id in ids and outside.id not in ids and past.id not in ids


def test_top_limit_and_stable_ordering_with_ties_broken_by_date(session):
    user = make_user(session)
    for i in range(6):
        make_event(session, str(i), [(f"Rap {i}", f"rap {i}", ["hip-hop-rap"])], days=10 + i)
    got = find_candidates(session, user, HIPHOP_FAN, now=NOW, top=3, explore=0)
    assert [c.artist for c in got] == ["Rap 0", "Rap 1", "Rap 2"]


def test_explore_slots_are_zero_score_flagged_deterministic_and_rotate_weekly(session):
    user = make_user(session)
    for i in range(12):
        make_event(session, f"m{i}", [(f"Metal {i}", f"metal {i}", ["metal"])])
    make_event(session, "r", [("Rap", "rap", ["hip-hop-rap"])])
    a = find_candidates(session, user, HIPHOP_FAN, now=NOW, explore=4)
    assert [c.explore for c in a].count(True) == 4 and a[0].explore is False
    assert all(c.score == 0 for c in a if c.explore)
    assert [c.event_id for c in a] == [
        c.event_id for c in find_candidates(session, user, HIPHOP_FAN, now=NOW, explore=4)
    ]
    next_week = find_candidates(session, user, HIPHOP_FAN, now=NOW + timedelta(days=7), explore=4)
    assert {c.event_id for c in a if c.explore} != {c.event_id for c in next_week if c.explore}


def test_a_performer_without_genres_does_not_hide_a_scored_co_performer(session):
    user = make_user(session)
    ev = make_event(session, "1", [("Opener", "opener", None), ("Rap Act", "rap act", ["hip-hop-rap"])])
    got = find_candidates(session, user, HIPHOP_FAN, now=NOW, explore=0)
    assert [c.event_id for c in got] == [ev.id] and got[0].artist == "Rap Act"


def test_events_without_performers_are_skipped(session):
    user = make_user(session)
    session.add(
        Event(source="t", source_id="x", artist_name="?", artist_norm="", starts_at=NOW + timedelta(days=3))
    )
    session.commit()
    assert find_candidates(session, user, HIPHOP_FAN, now=NOW) == []


def test_a_user_with_no_genres_gets_only_explore_candidates(session):
    user = make_user(session)
    make_event(session, "1", [("Rap", "rap", ["hip-hop-rap"])])
    got = find_candidates(session, user, {"genres": {}, "artists": {}}, now=NOW, explore=5)
    assert got and all(c.explore for c in got)


def test_bucket_weights_of_nothing_is_empty():
    assert bucket_weights({}) == {} and bucket_weights({"quantum polka": 3.0}) == {}
