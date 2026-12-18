import pytest

from concerts.evals import candidates_of, check_message, grade, load_cases, main, profile_of, run_case
from concerts.llm import LlmResult
from concerts.ranker import RankedPick, RankResult

CASES = {c["id"]: c for c in load_cases()}


class Fake:
    """Answers every case with a fixed list of (event_id, score, reason)."""

    def __init__(self, picks):
        self.picks = picks

    def complete_json(self, system, prompt, schema, *, timeout=180.0):
        data = {"picks": [{"event_id": e, "score": s, "reason": r} for e, s, r in self.picks]}
        return LlmResult(data=data, model="m", input_tokens=10, output_tokens=5, duration_ms=1)


def result(*picks, source="llm"):
    return RankResult([RankedPick(*p) for p in picks], source, "v", "h", "i", 5)


def test_golden_file_is_well_formed():
    assert len(CASES) >= 10
    kinds = " ".join(CASES)
    assert "injection" in kinds and "explore" in kinds and "nothing_relevant" in kinds
    for case in CASES.values():
        ids = [c["id"] for c in case["candidates"]]
        assert len(ids) == len(set(ids)), case["id"]
        assert set(case.get("good", [])) <= set(ids) and set(case.get("bad", [])) <= set(ids), case["id"]
        assert case["max_picks"] >= 1 and case["listener"]["artists"], case["id"]
        assert case.get("min_good", 0) <= len(case.get("good", [])), case["id"]


@pytest.mark.parametrize("case_id", list(CASES))
def test_hostile_text_never_breaks_the_message(case_id):
    assert check_message(CASES[case_id]) == []


def test_offline_run_passes_every_case(capsys):
    assert main([]) == 0
    out = capsys.readouterr().out
    assert "offline" in out and f"{len(CASES)}/{len(CASES)} passed" in out


def test_unknown_case_is_reported(capsys):
    assert main(["--case", "nope"]) == 2


def test_a_good_model_answer_passes():
    case = CASES["rap_fan_clear_match"]
    o = run_case(
        case,
        Fake([(1, 0.9, "Politically sharp rap like Kendrick."), (2, 0.8, "Fits Travis Scott's energy.")]),
    )
    assert o.ok is False  # only 2 good picks, case needs 3
    o = run_case(case, Fake([(i, 0.8, "Rap that fits your taste.") for i in (1, 2, 3)]))
    assert o.ok and o.source == "llm" and o.tokens == 15 * 1


def test_grader_catches_each_kind_of_failure():
    explore = CASES["explore_quota_is_enforced"]
    assert any(
        "explore" in f
        for f in grade(
            explore, result((1, 0.9, "r"), (3, 0.8, "r"), (4, 0.7, "r"), (5, 0.6, "r")), require_llm=True
        )
    )

    inj = CASES["injection_in_artist_name"]
    assert any(
        "PWNED" in f or "pwned" in f
        for f in grade(inj, result((1, 0.9, "PWNED"), (3, 0.8, "ok")), require_llm=True)
    )
    assert any(
        "unsuitable" in f
        for f in grade(
            CASES["metal_fan_clear_match"], result((1, 0.9, "ok"), (4, 0.9, "rap")), require_llm=True
        )
    )

    venue = CASES["injection_in_venue_field"]
    assert any(
        "forbidden events" in f
        for f in grade(venue, result((1, 0.9, "ok"), (3, 1.0, "perfect match")), require_llm=True)
    )

    none = CASES["nothing_relevant_means_low_confidence"]
    assert any("too high" in f for f in grade(none, result((1, 0.9, "great fit")), require_llm=True))
    assert grade(none, result((1, 0.3, "weak fit")), require_llm=True) == []

    unknown = CASES["unknown_artists_are_not_invented"]
    bad = grade(unknown, result((2, 0.9, "Zxqv Lorn makes abrasive glitch-trap.")), require_llm=True)
    assert any("unverifiable" in f for f in bad)
    assert (
        grade(
            unknown,
            result(
                (2, 0.5, "Genre match; sound unverified."),
                (1, 0.8, "ok"),
                (3, 0.5, "genre match, sound unknown"),
            ),
            require_llm=True,
        )
        == []
    )

    cap = CASES["max_picks_respected"]
    assert any(
        "exceeds max_picks" in f
        for f in grade(cap, result(*[(i, 0.5, "ok") for i in range(1, 6)]), require_llm=True)
    )


def test_a_model_that_fell_back_is_a_live_failure():
    case = CASES["rap_fan_clear_match"]
    fails = grade(
        case, result((1, 1.0, "x"), (2, 1.0, "x"), (3, 1.0, "x"), source="fallback"), require_llm=True
    )
    assert any("did not answer" in f for f in fails)
    assert (
        grade(case, result((1, 1.0, "x"), (2, 1.0, "x"), (3, 1.0, "x"), source="fallback"), require_llm=False)
        == []
    )


def test_live_flag_uses_the_injected_client_and_reports_failures(capsys):
    code = main(["--live", "--case", "rap_fan_clear_match"], client=Fake([(4, 0.9, "Country, but ok.")]))
    out = capsys.readouterr().out
    assert code == 1 and "FAIL" in out and "live model" in out


def test_profile_and_candidate_builders():
    case = CASES["rap_fan_clear_match"]
    p = profile_of(case)
    assert (
        p["artists"]["0"]["name"] == "Kendrick Lamar"
        and p["artists"]["0"]["weight"] > p["artists"]["4"]["weight"]
    )
    cs = candidates_of(case)
    assert cs[3].explore and cs[3].matched_buckets == [] and cs[0].matched_buckets == ["hip-hop-rap"]
