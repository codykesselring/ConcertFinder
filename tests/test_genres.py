from contextlib import nullcontext
from datetime import datetime, timedelta

import httpx

from concerts.db import ArtistGenre, Event, EventPerformer, User
from concerts.genres import (
    MusicBrainzClient,
    MusicBrainzError,
    artists_needing_genres,
    clean_tags,
    enrich,
    genre_map,
    main,
    pick_match,
    seed_from_events,
    with_genres,
)
from concerts.profile import apply_genre_map, compute_profile

NOW = datetime(2026, 12, 18, 12, 0)


def tag(name, count):
    return {"name": name, "count": count}


def hit(name, score=100, tags=(), mbid="id-1"):
    return {"id": mbid, "name": name, "score": score, "tags": list(tags)}


class Fake:
    """Stands in for MusicBrainzClient."""

    def __init__(self, answers=None, fail_on=None):
        self.answers, self.fail_on, self.calls = answers or {}, fail_on, []

    def find(self, name):
        self.calls.append(name)
        if name == self.fail_on:
            raise MusicBrainzError("MusicBrainz is throttling us (HTTP 503)")
        return self.answers[name]


def lk(status="matched", genres=("electronic",), mbid="m"):
    from concerts.genres import Lookup

    return Lookup(status, list(genres), mbid)


def test_clean_tags_ranks_by_votes_and_drops_junk():
    tags = [tag("seen live", 9), tag("edm", 8), tag("australian", 7), tag("electronic", 6), tag("bass", 0)]
    assert clean_tags(tags) == ["edm", "electronic"]
    assert clean_tags([tag("a", 1), tag("A", 2), tag("b", 1)], limit=2) == ["a", "b"]


def test_pick_match_requires_exact_name_and_high_score():
    assert pick_match("Ninajirachi", [hit("Ninajirachi", tags=[tag("edm", 8)])]).status == "matched"
    assert pick_match("Ninajirachi", [hit("Nina Jirachi Tribute", tags=[tag("edm", 8)])]).status == "no_match"
    assert (
        pick_match("Ninajirachi", [hit("Ninajirachi", score=60, tags=[tag("edm", 8)])]).status == "no_match"
    )


def test_pick_match_follows_a_rename_through_aliases():
    renamed = {**hit("Ye", tags=[tag("hip hop", 9)]), "aliases": [{"name": "Kanye West"}]}
    got = pick_match("Kanye West", [renamed])
    assert got.status == "matched" and got.genres == ["hip hop"]
    assert pick_match("Someone Else", [renamed]).status == "no_match"


def test_pick_match_refuses_to_guess_between_same_named_artists():
    twins = [hit("Phoenix", 100, [tag("indie", 3)], "a"), hit("Phoenix", 98, [tag("metal", 3)], "b")]
    assert (
        pick_match("Phoenix", twins) == pick_match("Phoenix", twins)
        and pick_match("Phoenix", twins).status == "ambiguous"
    )
    clear = [hit("Phoenix", 100, [tag("indie", 3)], "a"), hit("Phoenix", 80, [tag("metal", 3)], "b")]
    assert pick_match("Phoenix", clear).status == "no_match" or pick_match("Phoenix", clear).genres == [
        "indie"
    ]


def test_artist_with_no_usable_tags_is_no_match():
    assert pick_match("X", [hit("X", tags=[tag("seen live", 5)])]).status == "no_match"


def mb(handler, sleeps):
    return MusicBrainzClient(
        "test-agent", client=httpx.Client(transport=httpx.MockTransport(handler)), sleep=sleeps.append
    )


def test_client_parses_a_response_and_sends_user_agent():
    seen = {}

    def handler(req):
        seen["ua"], seen["q"] = req.headers["user-agent"], req.url.params["query"]
        return httpx.Response(200, json={"artists": [hit("Ninajirachi", tags=[tag("edm", 8)])]})

    got = mb(handler, []).find("Ninajirachi")
    assert got.status == "matched" and got.genres == ["edm"]
    assert seen == {"ua": "test-agent", "q": 'artist:"Ninajirachi"'}


def test_client_honors_retry_after_then_succeeds():
    calls, sleeps = {"n": 0}, []

    def handler(req):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(503, headers={"Retry-After": "7"})
        return httpx.Response(200, json={"artists": []})

    assert mb(handler, sleeps).find("Nobody").status == "no_match"
    assert calls["n"] == 2 and 7.0 in sleeps


def test_client_gives_up_with_a_clean_error_when_throttled_persistently():
    sleeps = []
    try:
        mb(lambda r: httpx.Response(503), sleeps).find("X")
    except MusicBrainzError as e:
        assert "503" in str(e)
    else:
        raise AssertionError("expected MusicBrainzError")
    assert max(sleeps) <= 30.0  # Retry-After is capped


def test_unparseable_name_is_no_match_for_that_artist_not_a_failure():
    assert mb(lambda r: httpx.Response(400), []).find("Bad\\Name").status == "no_match"


def test_special_characters_are_stripped_from_the_query():
    seen = {}

    def handler(req):
        seen["q"] = req.url.params["query"]
        return httpx.Response(200, json={"artists": []})

    mb(handler, []).find('A\\B "C"')
    assert seen["q"] == 'artist:"A B  C "'


def test_client_wraps_transport_errors():
    def handler(req):
        raise httpx.ConnectError("boom", request=req)

    try:
        mb(handler, []).find("X")
    except MusicBrainzError as e:
        assert str(e) == "MusicBrainz request failed: ConnectError"
    else:
        raise AssertionError("expected MusicBrainzError")


def add_event_with_performer(session, name, norm, genres):
    ev = Event(source="jambase", source_id=norm, artist_name=name, artist_norm=norm, starts_at=NOW)
    session.add(ev)
    session.flush()
    session.add(EventPerformer(event_id=ev.id, name=name, norm=norm, is_headliner=True, genres=genres))
    session.commit()


def test_seed_from_events_adds_missing_and_never_overwrites(session):
    add_event_with_performer(session, "Ninajirachi", "ninajirachi", ["electronic", "pop"])
    add_event_with_performer(session, "Known", "known", ["rock"])
    session.add(ArtistGenre(norm="known", name="Known", genres=["jazz"], source="musicbrainz"))
    session.commit()
    assert seed_from_events(session) == 1
    assert session.get(ArtistGenre, "ninajirachi").source == "jambase"
    assert session.get(ArtistGenre, "known").genres == ["jazz"]


def test_enrich_looks_up_only_what_is_missing_and_caches_misses(session):
    session.add(ArtistGenre(norm="cached", name="Cached", genres=["pop"], source="jambase"))
    session.commit()
    fake = Fake({"New": lk(genres=["edm"]), "Obscure": lk("no_match", [])})
    res = enrich(session, [("Cached", "cached"), ("New", "new"), ("Obscure", "obscure")], fake, now=NOW)
    assert fake.calls == ["New", "Obscure"]
    assert (res.already_cached, res.looked_up, res.matched, res.no_match) == (1, 2, 1, 1)
    assert session.get(ArtistGenre, "new").genres == ["edm"]

    again = Fake()
    res2 = enrich(session, [("Obscure", "obscure")], again, now=NOW + timedelta(days=1))
    assert again.calls == [] and res2.already_cached == 1  # recent miss is not retried


def test_old_misses_are_retried(session):
    session.add(
        ArtistGenre(norm="o", name="O", genres=[], source="musicbrainz", status="no_match", fetched_at=NOW)
    )
    session.commit()
    fake = Fake({"O": lk(genres=["folk"])})
    enrich(session, [("O", "o")], fake, now=NOW + timedelta(days=31))
    assert fake.calls == ["O"] and session.get(ArtistGenre, "o").status == "matched"


def test_enrich_respects_budget_and_dry_run(session):
    fake = Fake({n: lk() for n in "ab"})
    res = enrich(session, [("a", "a"), ("b", "b"), ("c", "c")], fake, max_lookups=2, now=NOW)
    assert res.looked_up == 2 and res.deferred == 1
    dry = enrich(session, [("z", "z")], None, now=NOW)
    assert dry.deferred == 1 and session.get(ArtistGenre, "z") is None


def test_enrich_stops_early_when_throttled_and_keeps_progress(session):
    fake = Fake({"a": lk(), "c": lk()}, fail_on="b")
    res = enrich(session, [("a", "a"), ("b", "b"), ("c", "c")], fake, now=NOW)
    assert fake.calls == ["a", "b"]  # did not keep hammering after the failure
    assert res.stopped_early and res.deferred == 2
    assert session.get(ArtistGenre, "a") is not None


def test_with_genres_fills_gaps_without_touching_spotify_genres_or_the_original(session):
    session.add(ArtistGenre(norm="kanye west", name="Kanye West", genres=["hip hop"], source="musicbrainz"))
    session.add(ArtistGenre(norm="bad", name="Bad", genres=["x"], source="musicbrainz", status="ambiguous"))
    session.commit()
    profile = compute_profile(
        {
            "short_term": [
                {"id": "1", "name": "Kanye West"},
                {"id": "2", "name": "Bad"},
                {"id": "3", "name": "S", "genres": ["rock"]},
            ]
        },
        [],
    )
    out = with_genres(session, profile)
    assert out["artists"]["1"]["genres"] == ["hip hop"]
    assert out["artists"]["2"]["genres"] == []  # ambiguous rows are never used
    assert out["artists"]["3"]["genres"] == ["rock"]
    assert out["has_genres"] and set(out["genres"]) == {"hip hop", "rock"}
    assert profile["artists"]["1"]["genres"] == []  # original (cached JSON) untouched


def test_apply_genre_map_weights_genres_by_artist_weight():
    p = compute_profile({"short_term": [{"id": "1", "name": "A"}, {"id": "2", "name": "B"}]}, [])
    apply_genre_map(p, {"a": ["pop"], "b": ["pop", "rock"]})
    assert p["genres"]["pop"] > p["genres"]["rock"]


def test_artists_needing_genres_orders_by_weight_and_skips_ones_with_genres():
    p = compute_profile(
        {
            "short_term": [
                {"id": "1", "name": "Top"},
                {"id": "2", "name": "Has", "genres": ["x"]},
                {"id": "3", "name": "Low"},
            ]
        },
        [],
    )
    assert artists_needing_genres(p) == [("Top", "top"), ("Low", "low")]


def test_genre_map_only_returns_matched_rows(session):
    session.add_all(
        [
            ArtistGenre(norm="a", name="a", genres=["x"], source="jambase"),
            ArtistGenre(norm="b", name="b", genres=[], source="musicbrainz", status="no_match"),
        ]
    )
    session.commit()
    assert genre_map(session, ["a", "b", "c"]) == {"a": ["x"]}


def user_with_profile(session):
    u = User(spotify_id="u", profile_json=compute_profile({"short_term": [{"id": "1", "name": "New"}]}, []))
    session.add(u)
    session.commit()


def test_cli_dry_run_makes_no_calls_and_no_writes(session, capsys):
    user_with_profile(session)
    code = main(["--dry-run"], client=Fake(), session_factory=lambda: nullcontext(session))
    assert code == 0 and "DRY RUN: 1 artists lack genres" in capsys.readouterr().out
    assert session.query(ArtistGenre).count() == 0


def test_cli_enriches_and_reports(session, capsys):
    user_with_profile(session)
    fake = Fake({"New": lk(genres=["edm"])})
    assert main([], client=fake, session_factory=lambda: nullcontext(session)) == 0
    assert "1 looked up (1 matched" in capsys.readouterr().out
    assert session.get(ArtistGenre, "new").genres == ["edm"]


def test_cli_returns_nonzero_when_throttled(session, capsys):
    user_with_profile(session)
    fake = Fake(fail_on="New")
    assert main([], client=fake, session_factory=lambda: nullcontext(session)) == 1
    assert "Stopped early" in capsys.readouterr().out


def three_artists(session):
    names = [{"id": str(i), "name": n} for i, n in enumerate(["Alpha", "Beta", "Gamma"])]
    session.add(User(spotify_id="u3", profile_json=compute_profile({"short_term": names}, [])))
    session.commit()


class Primary(Fake):
    source = "wikidata"  # a different provider from the fallback, as in production


def test_artists_the_first_provider_cannot_label_get_a_second_try_with_the_fallback(session, capsys):
    three_artists(session)
    primary = Primary(
        {"Alpha": lk(genres=["electronic"]), "Beta": lk("no_match", []), "Gamma": lk("no_match", [])}
    )
    fallback = Fake({"Beta": lk(genres=["hip hop"]), "Gamma": lk("no_match", [])})
    code = main([], client=primary, fallback_client=fallback, session_factory=lambda: nullcontext(session))
    out = capsys.readouterr().out
    assert code == 0 and "MusicBrainz fallback: 2 still unlabelled, 2 looked up (1 matched" in out
    assert fallback.calls == ["Beta", "Gamma"]  # Alpha was already labelled: never sent to the fallback
    assert session.get(ArtistGenre, "beta").genres == ["hip hop"]
    assert session.get(ArtistGenre, "beta").source == "musicbrainz"  # provenance is recorded


def test_the_fallback_is_skipped_when_everything_is_labelled(session, capsys):
    three_artists(session)
    primary = Primary({n: lk(genres=["edm"]) for n in ("Alpha", "Beta", "Gamma")})
    fallback = Fake()
    assert (
        main([], client=primary, fallback_client=fallback, session_factory=lambda: nullcontext(session)) == 0
    )
    assert fallback.calls == [] and "MusicBrainz fallback" not in capsys.readouterr().out


def test_a_throttled_fallback_is_a_warning_and_keeps_what_it_found(session, capsys):
    three_artists(session)
    primary = Primary({n: lk("no_match", []) for n in ("Alpha", "Beta", "Gamma")})
    fallback = Fake({"Alpha": lk(genres=["house"])}, fail_on="Beta")
    code = main([], client=primary, fallback_client=fallback, session_factory=lambda: nullcontext(session))
    out = capsys.readouterr().out
    assert code == 0 and "MusicBrainz stopped early (the next run continues)" in out
    assert session.get(ArtistGenre, "alpha").genres == ["house"]  # progress before the throttle is kept
    assert (
        session.get(ArtistGenre, "gamma") is None or session.get(ArtistGenre, "gamma").source != "musicbrainz"
    )


def test_a_throttled_primary_still_fails_the_stage_and_skips_the_fallback(session, capsys):
    three_artists(session)
    primary = Primary(fail_on="Alpha")
    fallback = Fake()
    assert (
        main([], client=primary, fallback_client=fallback, session_factory=lambda: nullcontext(session)) == 1
    )
    assert fallback.calls == []


def test_dry_run_never_touches_the_fallback(session):
    three_artists(session)
    fallback = Fake()
    main(
        ["--dry-run"],
        client=Primary(),
        fallback_client=fallback,
        session_factory=lambda: nullcontext(session),
    )
    assert fallback.calls == []


def test_the_fallback_works_through_many_unlabelled_artists_over_several_runs(session, monkeypatch, capsys):
    """More unlabelled artists than one run's budget: no artist may be starved by the ones ahead of it."""
    import concerts.genres as g

    clock = iter(datetime(2027, 1, 1) + timedelta(minutes=i) for i in range(1000))
    monkeypatch.setattr(g, "_now", lambda: next(clock))  # a real clock can tie within one test
    monkeypatch.setattr(g, "FALLBACK_LOOKUPS", 2)
    names = [f"Artist{i}" for i in range(6)]
    session.add(
        User(
            spotify_id="many",
            profile_json=compute_profile(
                {"short_term": [{"id": str(i), "name": n} for i, n in enumerate(names)]}, []
            ),
        )
    )
    session.commit()
    tried: list[str] = []
    for _ in range(3):
        primary = Primary({n: lk("no_match", []) for n in names})
        fallback = Fake({n: lk("no_match", []) for n in names})
        main([], client=primary, fallback_client=fallback, session_factory=lambda: nullcontext(session))
        tried += fallback.calls
        assert len(fallback.calls) == 2
    assert sorted(tried) == sorted(names)  # three runs of two covered all six, none twice
