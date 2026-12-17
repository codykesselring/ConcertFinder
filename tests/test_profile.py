from concerts.profile import FOLLOW_BONUS, compute_profile, normalize_name, top_artists_by_weight


def A(i, name, genres=()):
    return {"id": i, "name": name, "genres": list(genres)}


def test_normalize_name():
    assert normalize_name("Artist feat. Someone") == "artist"
    assert normalize_name("Florence + The Machine") == "florence the machine"
    assert normalize_name("Simon & Garfunkel") == "simon and garfunkel"
    assert normalize_name("  AC/DC ") == "acdc"


def test_recent_listening_outweighs_long_term():
    top = {
        "short_term": [A("a", "A", ["rock"]), A("b", "B", ["jazz"])],
        "long_term": [A("b", "B", ["jazz"]), A("a", "A", ["rock"])],
    }
    p = compute_profile(top, [])
    # A: 3*1 + 1*0.5 = 3.5 ; B: 3*0.5 + 1*1 = 2.5
    assert p["artists"]["a"]["weight"] > p["artists"]["b"]["weight"]
    assert [a["name"] for a in top_artists_by_weight(p, 2)] == ["A", "B"]


def test_follow_bonus_applied_once_and_creates_artist():
    followed = [A("z", "Z", ["folk"]), A("z", "Z", ["folk"])]
    p = compute_profile({}, followed)
    assert p["artists"]["z"]["weight"] == FOLLOW_BONUS
    assert p["artists"]["z"]["followed"] is True


def test_genre_weights_sum_artist_weights():
    top = {"medium_term": [A("a", "A", ["indie", "rock"]), A("b", "B", ["indie"])]}
    p = compute_profile(top, [])
    wa, wb = p["artists"]["a"]["weight"], p["artists"]["b"]["weight"]
    assert p["genres"]["indie"] == round(wa + wb, 4)
    assert p["genres"]["rock"] == round(wa, 4)
    assert list(p["genres"])[0] == "indie"  # sorted by weight desc


def test_missing_genres_are_tolerated():
    p = compute_profile({"short_term": [{"id": "a", "name": "A"}]}, [])
    assert p["has_genres"] is False
    assert p["artists"]["a"]["genres"] == []


def test_empty_inputs():
    p = compute_profile({}, [])
    assert p == {"artists": {}, "genres": {}, "has_genres": False}
