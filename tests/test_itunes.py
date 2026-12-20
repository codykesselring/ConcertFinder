from contextlib import nullcontext

import httpx
import pytest

from concerts.db import ArtistGenre, User
from concerts.genres import Lookup, main
from concerts.itunes import ItunesClient, ItunesError, pick_genre
from concerts.profile import compute_profile


def r(name, genre):
    return {"artistName": name, "primaryGenreName": genre}


def test_an_exact_name_gives_its_genre():
    assert pick_genre("Lemtom", [r("Lemtom", "House")]) == Lookup("matched", ["house"])
    assert pick_genre("matt proxy", [r("Matt Proxy", "Hip-Hop/Rap")]).genres == ["hip hop/rap"]


def test_similar_names_do_not_count():
    assert pick_genre("Ckonrad", [r("DESTIN CONRAD", "R&B/Soul")]).status == "no_match"
    assert pick_genre("Vard.", [r("Vardis", "Rock")]).status == "no_match"


def test_namesakes_that_disagree_are_refused_but_agreeing_ones_are_fine():
    assert pick_genre("Cortex", [r("cortex", "R&B/Soul"), r("Cortex", "Jazz")]).status == "ambiguous"
    assert (
        pick_genre("Noxygen", [r("Noxygen", "Hip-Hop/Rap"), r("NOxygen", "Hip-Hop/Rap")]).status == "matched"
    )


def test_a_genre_the_taxonomy_cannot_place_says_nothing():
    assert pick_genre("SEATBELTS", [r("SEATBELTS", "Anime")]).status == "no_match"
    assert pick_genre("Nobody", []).status == "no_match"


def client(handler):
    return ItunesClient(min_interval=0, client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_the_client_parses_a_response():
    def handler(req):
        assert req.url.params["term"] == "Lemtom" and req.url.params["entity"] == "musicArtist"
        return httpx.Response(200, json={"results": [r("Lemtom", "House")]})

    assert client(handler).find("Lemtom").genres == ["house"]


@pytest.mark.parametrize("status", [403, 429, 503, 500])
def test_throttling_and_errors_stop_the_run_with_a_clean_message(status):
    with pytest.raises(ItunesError):
        client(lambda req: httpx.Response(status)).find("x")


def test_bad_json_and_transport_errors_are_clean():
    with pytest.raises(ItunesError, match="invalid JSON"):
        client(lambda req: httpx.Response(200, content=b"nope")).find("x")

    def boom(req):
        raise httpx.ConnectError("secret detail")

    with pytest.raises(ItunesError) as e:
        client(boom).find("x")
    assert "secret" not in str(e.value)


class Silent:
    source = "wikidata"

    def find(self, name):
        return Lookup("no_match", [])


class Apple:
    source = "itunes"

    def __init__(self):
        self.calls = []

    def find(self, name):
        self.calls.append(name)
        return Lookup("matched", ["house"]) if name == "Lemtom" else Lookup("no_match", [])


def test_the_genres_stage_tries_itunes_after_the_other_databases(session, capsys):
    prof = compute_profile({"short_term": [{"id": "1", "name": "Lemtom"}, {"id": "2", "name": "Zed"}]}, [])
    session.add(User(spotify_id="u", profile_json=prof))
    session.commit()
    apple = Apple()
    code = main(
        ["--no-llm"],
        client=Silent(),
        fallback_client=Silent(),
        itunes_client=apple,
        session_factory=lambda: nullcontext(session),
    )
    assert code == 0 and apple.calls == ["Lemtom", "Zed"]
    assert "iTunes: 2 still unlabelled, 2 looked up (1 matched" in capsys.readouterr().out
    row = session.get(ArtistGenre, "lemtom")
    assert (row.genres, row.source) == (["house"], "itunes")
