"""Broad taste: what the dashboard shows, what the ranking model sees, and how shortlist slots are shared."""

from datetime import datetime, timedelta

from concerts.db import Event, EventPerformer, User
from concerts.discovery import Candidate, find_candidates, scoring_weights, select_diverse
from concerts.ranker import PROMPT_VERSION, build_user_message, listener_block, load_prompt
from concerts.taxonomy import artists_outside_top_taste, label_for, taste_summary
from concerts.views import render_dashboard

NOW = datetime(2027, 1, 5, 12, 0)


def artist(name, weight, genres):
    return {"name": name, "norm": name.lower(), "weight": weight, "genres": genres, "followed": False}


def profile_of(*artists):
    arts = {str(i): a for i, a in enumerate(artists)}
    fine: dict[str, float] = {}
    for a in artists:
        for g in a["genres"]:
            fine[g] = fine.get(g, 0.0) + a["weight"]
    return {"artists": arts, "genres": dict(sorted(fine.items(), key=lambda kv: -kv[1])), "has_genres": True}


# 50% rap (spread over many micro-genres), 25% pop, 10% jazz, 15% nothing known
MIXED = profile_of(
    artist("Rapper A", 20, ["southern hip hop", "trap"]),
    artist("Rapper B", 30, ["hardcore hip hop", "gangsta rap", "cloud rap"]),
    artist("Pop Star", 25, ["pop"]),
    artist("Jazz Band", 10, ["jazz"]),
    artist("Mystery", 15, []),
)


def test_taste_summary_reports_broad_shares_that_add_up_and_the_unknown_share_separately():
    s = taste_summary(MIXED)
    assert dict(s.shares) == {"hip-hop-rap": 50.0, "pop": 25.0, "jazz": 10.0}
    assert s.uncategorized_pct == 15.0 and s.uncategorized == ["Mystery"]
    assert round(sum(p for _, p in s.shares) + s.uncategorized_pct, 1) == 100.0
    assert [b for b, _ in s.shares] == ["hip-hop-rap", "pop", "jazz"]  # biggest first


def test_an_artist_in_two_buckets_splits_its_weight_evenly():
    s = taste_summary(profile_of(artist("Pop Rapper", 10, ["pop rap"])))
    assert dict(s.shares) == {"hip-hop-rap": 50.0, "pop": 50.0}


def test_empty_or_unknown_profiles_do_not_crash():
    assert taste_summary({"artists": {}}).shares == []
    s = taste_summary(profile_of(artist("Nobody", 3, [])))
    assert s.shares == [] and s.uncategorized_pct == 100.0


def test_labels_are_human_readable_with_a_safe_fallback():
    assert label_for("hip-hop-rap") == "Hip hop & rap" and label_for("rhythm-and-blues-soul") == "R&B & soul"
    assert label_for("some-new-bucket") == "Some new bucket"


def test_artists_outside_the_top_taste_show_the_rest_of_the_person():
    assert artists_outside_top_taste(MIXED, 5) == [
        "Pop Star",
        "Jazz Band",
    ]  # not the rappers, not the unknown
    assert artists_outside_top_taste({"artists": {}}) == []
    assert artists_outside_top_taste(MIXED, 1) == ["Pop Star"]


def test_scoring_weights_take_the_winner_take_all_edge_off():
    w = scoring_weights(MIXED)
    assert w["hip-hop-rap"] == 1.0 and 0.5 < w["pop"] < 1.0 and w["jazz"] < w["pop"]
    # raw pop would be 0.5; sqrt lifts it to ~0.71 but never above the biggest taste
    assert abs(w["pop"] - 0.5**0.5) < 0.001


def cand(i, bucket, score):
    return Candidate(
        i, f"A{i}", [f"A{i}"], "V", "Seattle", NOW + timedelta(days=i), [bucket], score, False, [bucket]
    )


def test_every_taste_gets_shortlist_slots_instead_of_only_the_biggest():
    weights = {"hip-hop-rap": 1.0, "pop": 0.5, "jazz": 0.3}
    ranked = [cand(i, "hip-hop-rap", 1.0 - i * 0.001) for i in range(30)]  # rap acts score highest
    ranked += [cand(100 + i, "pop", 0.5 - i * 0.001) for i in range(10)]
    ranked += [cand(200 + i, "jazz", 0.3 - i * 0.001) for i in range(10)]
    ranked.sort(key=lambda c: -c.score)
    picked = select_diverse(ranked, weights, top=20)
    by_bucket = {b: sum(1 for c in picked if c.genres == [b]) for b in weights}
    assert len(picked) == 20
    assert by_bucket["pop"] >= 4 and by_bucket["jazz"] >= 2  # they get a share, not zero
    assert by_bucket["hip-hop-rap"] > by_bucket["pop"]  # the biggest taste still gets the most
    # within a taste, the best candidates win the slots
    assert {c.event_id for c in picked if c.genres == ["jazz"]} >= {200, 201}


def test_a_tiny_taste_is_not_guaranteed_a_slot_but_can_still_win_one_on_score():
    weights = {"hip-hop-rap": 1.0, "christian": 0.02}  # under one slot's worth, under the floor
    ranked = [cand(i, "hip-hop-rap", 0.9 - i * 0.001) for i in range(30)] + [cand(100, "christian", 0.2)]
    ranked.sort(key=lambda c: -c.score)
    assert all(c.event_id != 100 for c in select_diverse(ranked, weights, top=10))
    ranked.append(cand(101, "christian", 0.95))  # a genuinely strong match still gets in
    ranked.sort(key=lambda c: -c.score)
    assert any(c.event_id == 101 for c in select_diverse(ranked, weights, top=10))


def test_a_taste_with_few_candidates_leaves_its_unused_slots_to_the_best_remaining():
    weights = {"hip-hop-rap": 1.0, "pop": 1.0}
    ranked = [cand(i, "hip-hop-rap", 1.0 - i * 0.001) for i in range(30)] + [cand(100, "pop", 0.2)]
    ranked.sort(key=lambda c: -c.score)
    picked = select_diverse(ranked, weights, top=10)
    assert len(picked) == 10 and any(c.event_id == 100 for c in picked)  # the lone pop act is kept


def test_select_diverse_returns_everything_when_there_is_room_and_is_deterministic():
    weights = {"hip-hop-rap": 1.0}
    ranked = [cand(i, "hip-hop-rap", 1.0) for i in range(3)]
    assert select_diverse(ranked, weights, top=10) == ranked
    many = [cand(i, "hip-hop-rap", 1.0) for i in range(30)]
    assert [c.event_id for c in select_diverse(many, weights, 5)] == [
        c.event_id for c in select_diverse(many, weights, 5)
    ]


def test_find_candidates_surfaces_a_pop_act_for_a_rap_and_pop_listener(session):
    user = User(spotify_id="u", lookahead_days=180)
    session.add(user)
    for i in range(12):  # many rap shows that would fill a small shortlist on their own
        add_event(session, f"Rap {i}", ["hip-hop-rap"], i + 1)
    add_event(session, "The Pop Act", ["pop"], 20)
    session.commit()
    got = find_candidates(session, user, MIXED, now=NOW, top=6, explore=0)
    assert "The Pop Act" in [c.artist for c in got]


def add_event(session, name, genres, days):
    e = Event(
        source="t",
        source_id=name,
        artist_name=name,
        artist_norm=name.lower(),
        venue="V",
        city="Seattle",
        starts_at=NOW + timedelta(days=days),
    )
    session.add(e)
    session.flush()
    session.add(EventPerformer(event_id=e.id, name=name, norm=name.lower(), is_headliner=True, genres=genres))


def test_the_model_sees_the_broad_split_and_the_rest_of_the_persons_artists():
    block = listener_block(MIXED, 5)
    assert block["taste"][0] == {"genre": "Hip hop & rap", "percent": 50.0}
    assert {"genre": "Pop", "percent": 25.0} in block["taste"]
    assert block["unclassified_percent"] == 15.0 and block["also_listens_to"] == ["Pop Star", "Jazz Band"]
    msg = build_user_message(MIXED, [], 5)
    assert "Hip hop \\u0026 rap" in msg and "Pop Star" in msg  # '&' is escaped in the data block


def test_prompt_v2_tells_the_model_to_cover_the_whole_spread():
    text, h = load_prompt()
    assert PROMPT_VERSION == "discovery_v3" and len(h) == 16
    assert "`taste`" in text and "`also_listens_to`" in text and "WHOLE spread" in text
    assert not any(ord(c) < 32 and c not in "\n\t" for c in text)  # no stray control characters
    assert load_prompt("discovery_v1")[1] != h and load_prompt("discovery_v2")[1] != h  # old versions kept


def test_dashboard_shows_broad_shares_with_the_micro_genres_tucked_away():
    html = render_dashboard(
        name="x",
        alerts_html="",
        suggestions_html="",
        artists=[],
        genres=[("southern hip hop", 5.0)],
        genre_note=False,
        artist_count=5,
        taste=taste_summary(MIXED),
    )
    assert "Hip hop &amp; rap" in html and "50%" in html and "Pop" in html and "25%" in html
    assert "Not categorized yet" in html and "Mystery" in html and "15%" in html
    assert "<details" in html and "southern hip hop" in html  # the fine genres are still there, collapsed
    assert html.index("Hip hop &amp; rap") < html.index("<details")
