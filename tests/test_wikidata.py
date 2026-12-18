from datetime import datetime

import httpx
import pytest

from concerts.db import ArtistGenre
from concerts.genres import canon_genre, clean_tags, enrich
from concerts.wikidata import WikidataClient, WikidataError, _literal, parse_bindings

NOW = datetime(2026, 12, 18, 12, 0)


def row(name, item, genre, sl=10):
    return {
        "name": {"value": name},
        "item": {"value": f"http://www.wikidata.org/entity/{item}"},
        "genreLabel": {"value": genre},
        "sl": {"value": str(sl)},
    }


def client_for(handler, sleeps=None, **kw):
    return WikidataClient(
        "test-agent",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep=(sleeps if sleeps is not None else []).append,
        **kw,
    )


def ok(bindings):
    return httpx.Response(200, json={"results": {"bindings": bindings}})


def test_canon_genre_unifies_spellings_across_sources():
    assert canon_genre("Hip-Hop") == canon_genre("hip hop") == "hip hop"
    assert canon_genre("rock music") == "rock"
    assert canon_genre("  Electronic   Music ") == "electronic"
    assert clean_tags([{"name": "Hip-Hop", "count": 3}]) == ["hip hop"]


def test_parse_matches_one_item_and_dedupes_genres():
    rows = [
        row("Travis Scott", "Q1", "hip-hop"),
        row("Travis Scott", "Q1", "Hip Hop"),
        row("Travis Scott", "Q1", "trap music"),
    ]
    got = parse_bindings(["Travis Scott"], rows)["Travis Scott"]
    assert got.status == "matched" and got.genres == ["hip hop", "trap"] and got.mbid == "Q1"


def test_two_items_with_the_same_name_are_ambiguous_and_give_no_genres():
    rows = [row("Phoenix", "Q1", "indie pop"), row("Phoenix", "Q2", "heavy metal music")]
    got = parse_bindings(["Phoenix"], rows)["Phoenix"]
    assert got.status == "ambiguous" and got.genres == []


def test_a_vastly_more_notable_item_wins_a_name_clash():
    rows = [row("Drake", "Q33240", "hip-hop", sl=200), row("Drake", "Q9210637", "sea shanty", sl=3)]
    got = parse_bindings(["Drake"], rows)["Drake"]
    assert got.status == "matched" and got.genres == ["hip hop"]


def test_name_clash_stays_ambiguous_unless_one_clearly_dominates():
    close = [row("Phoenix", "Q1", "pop", sl=60), row("Phoenix", "Q2", "metal", sl=30)]
    assert parse_bindings(["Phoenix"], close)["Phoenix"].status == "ambiguous"
    obscure = [row("X", "Q1", "pop", sl=20), row("X", "Q2", "metal", sl=1)]  # top is below the floor
    assert parse_bindings(["X"], obscure)["X"].status == "ambiguous"


def test_a_namesake_without_genres_still_makes_the_name_ambiguous():
    rows = [
        row("Phoenix", "Q1", "indie pop", sl=60),
        {k: v for k, v in row("Phoenix", "Q2", "x", sl=40).items() if k != "genreLabel"},
    ]
    assert parse_bindings(["Phoenix"], rows)["Phoenix"].status == "ambiguous"


def test_a_dominant_item_without_genres_gives_no_genres_not_a_neighbours():
    bare = {k: v for k, v in row("X", "Q1", "x", sl=500).items() if k != "genreLabel"}
    rows = [bare, row("X", "Q2", "metal", sl=5)]
    assert parse_bindings(["X"], rows)["X"].status == "no_match"


def test_retry_after_junk_falls_back_to_the_default():
    from concerts.genres import retry_after_seconds

    assert retry_after_seconds("7") == 7.0
    assert retry_after_seconds(None) == 5.0
    for junk in ("nan", "inf", "-inf", "soon", ""):
        assert retry_after_seconds(junk) == 5.0


def test_unknown_names_and_unlabelled_genres_are_no_match():
    out = parse_bindings(["Nobody", "Odd"], [row("Odd", "Q9", "Q12345")])
    assert out["Nobody"].status == "no_match" and out["Odd"].status == "no_match"


def test_genre_list_is_capped():
    rows = [row("A", "Q1", f"genre{i}") for i in range(20)]
    assert len(parse_bindings(["A"], rows)["A"].genres) == 8


def test_literals_cannot_break_out_of_the_query():
    lit = _literal('Evil" } DELETE { ?s ?p ?o } #\n\\')
    assert lit.startswith('"') and lit.endswith('"')
    inner = lit[1:-1]
    assert '"' not in inner and "\\" not in inner and "\n" not in inner


def test_client_sends_one_query_for_the_batch_and_maps_results_back():
    seen = {}

    def handler(req):
        seen["calls"] = seen.get("calls", 0) + 1
        seen["ua"] = req.headers["user-agent"]
        seen["body"] = req.content.decode()
        return ok([row("Kanye West", "Q15935", "hip-hop")])

    out = client_for(handler).find_many(["Kanye West", "Unknown Band"])
    assert seen["calls"] == 1 and seen["ua"] == "test-agent"
    assert "Kanye+West" in seen["body"] and "Unknown+Band" in seen["body"]
    assert "%40en" in seen["body"] and "%40mul" in seen["body"]  # both label language tags are matched
    assert out["Kanye West"].genres == ["hip hop"] and out["Unknown Band"].status == "no_match"


def test_names_with_quotes_still_map_back_to_the_original_name():
    name = 'The "Quoted" Band'
    cleaned = "The  Quoted  Band"
    out = client_for(lambda r: ok([row(cleaned, "Q5", "rock")])).find_many([name])
    assert out[name].status == "matched"


def test_client_retries_503_honoring_retry_after():
    calls, sleeps = {"n": 0}, []

    def handler(req):
        calls["n"] += 1
        return httpx.Response(503, headers={"Retry-After": "4"}) if calls["n"] == 1 else ok([])

    assert client_for(handler, sleeps).find_many(["X"])["X"].status == "no_match"
    assert calls["n"] == 2 and 4.0 in sleeps


def test_client_raises_clean_errors():
    with pytest.raises(WikidataError, match="HTTP 503"):
        client_for(lambda r: httpx.Response(503)).find_many(["X"])
    with pytest.raises(WikidataError, match="HTTP 400"):
        client_for(lambda r: httpx.Response(400)).find_many(["X"])
    with pytest.raises(WikidataError, match="unexpected response"):
        client_for(lambda r: httpx.Response(200, json={"nope": 1})).find_many(["X"])

    def boom(req):
        raise httpx.ConnectError("boom", request=req)

    with pytest.raises(WikidataError) as e:
        client_for(boom).find_many(["X"])
    assert str(e.value) == "Wikidata request failed: ConnectError"


def test_enrich_uses_batches_and_records_the_wikidata_source(session):
    batches = []

    def handler(req):
        batches.append(req.content.decode())
        return ok([row("A", "Q1", "pop"), row("B", "Q2", "rock")])

    artists = [(n, n.lower()) for n in "ABCDE"]
    res = enrich(session, artists, client_for(handler, batch_size=2), now=NOW)
    assert len(batches) == 3  # 5 artists in batches of 2
    assert (res.matched, res.no_match, res.looked_up) == (2, 3, 5)
    assert session.get(ArtistGenre, "a").source == "wikidata"
    assert session.get(ArtistGenre, "a").genres == ["pop"]


def test_a_miss_from_another_provider_does_not_block_wikidata(session):
    session.add(
        ArtistGenre(norm="a", name="A", genres=[], source="musicbrainz", status="no_match", fetched_at=NOW)
    )
    session.commit()
    res = enrich(session, [("A", "a")], client_for(lambda r: ok([row("A", "Q1", "pop")])), now=NOW)
    assert res.matched == 1 and session.get(ArtistGenre, "a").source == "wikidata"
    # ...but wikidata's own recent miss is respected
    res2 = enrich(session, [("B", "b")], client_for(lambda r: ok([])), now=NOW)
    again = enrich(session, [("B", "b")], client_for(lambda r: ok([row("B", "Q2", "rock")])), now=NOW)
    assert res2.no_match == 1 and again.already_cached == 1


def test_retry_misses_looks_again_at_recent_misses(session):
    enrich(session, [("B", "b")], client_for(lambda r: ok([])), now=NOW)
    res = enrich(
        session, [("B", "b")], client_for(lambda r: ok([row("B", "Q2", "rock")])), now=NOW, retry_misses=True
    )
    assert res.matched == 1 and session.get(ArtistGenre, "b").genres == ["rock"]


def test_enrich_keeps_finished_batches_when_a_later_one_fails(session):
    calls = {"n": 0}

    def handler(req):
        calls["n"] += 1
        return ok([row("A", "Q1", "pop")]) if calls["n"] == 1 else httpx.Response(400)

    res = enrich(session, [("A", "a"), ("B", "b"), ("C", "c")], client_for(handler, batch_size=1), now=NOW)
    assert session.get(ArtistGenre, "a").status == "matched"
    assert res.stopped_early and res.deferred == 2
