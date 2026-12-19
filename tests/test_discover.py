from contextlib import nullcontext
from datetime import datetime, timedelta

from concerts import discover as discover_module
from concerts.db import DiscoveryRun, Event, EventPerformer, Notification, User
from concerts.discover import main, run_for_user, store_picks
from concerts.llm import LlmError, LlmResult
from concerts.profile import compute_profile
from concerts.ranker import RankedPick, RankResult

NOW = datetime(2027, 1, 5, 12, 0)


class Fake:
    def __init__(self, *script):
        self.script, self.calls = list(script), 0

    def complete_json(self, system, prompt, schema, *, timeout=180.0):
        self.calls += 1
        step = self.script.pop(0) if self.script else self.script_default
        if isinstance(step, Exception):
            raise step
        return LlmResult(data=step, model="m", input_tokens=50, output_tokens=10, duration_ms=7)

    script_default = {"picks": []}


def setup(session, n_events=2):
    profile = compute_profile(
        {"short_term": [{"id": "1", "name": "Travis Scott", "genres": ["hip hop", "trap"]}]}, []
    )
    user = User(spotify_id="u", lookahead_days=180, profile_json=profile)
    session.add(user)
    events = []
    for i in range(n_events):
        ev = Event(
            source="t",
            source_id=str(i),
            artist_name=f"Rap {i}",
            artist_norm=f"rap {i}",
            venue="Showbox",
            city="Seattle",
            starts_at=NOW + timedelta(days=10 + i),
        )
        session.add(ev)
        session.flush()
        session.add(
            EventPerformer(
                event_id=ev.id, name=f"Rap {i}", norm=f"rap {i}", is_headliner=True, genres=["hip-hop-rap"]
            )
        )
        events.append(ev)
    session.commit()
    return user, events


def answer(events, reason="Sounds like Travis Scott."):
    return {"picks": [{"event_id": e.id, "score": 0.8, "reason": reason} for e in events]}


def test_stores_validated_picks_and_logs_the_run(session):
    user, events = setup(session)
    out = run_for_user(session, user, Fake(answer(events[:1])), now=NOW)
    assert out.result.source == "llm" and out.stored == 1
    n = session.query(Notification).one()
    assert (n.kind, n.user_id, n.event_id, n.score, n.reason) == (
        "discovery",
        user.id,
        events[0].id,
        8.0,
        "Sounds like Travis Scott.",
    )
    run = session.query(DiscoveryRun).one()
    assert (run.source, run.model, run.candidates, run.picks, run.input_tokens, run.output_tokens) == (
        "llm",
        "m",
        2,
        1,
        50,
        10,
    )
    assert run.prompt_version == "discovery_v3" and len(run.prompt_hash) == 16 and len(run.input_hash) == 16


def test_unchanged_input_is_not_sent_to_the_model_again(session):
    user, events = setup(session)
    fake = Fake(answer(events))
    run_for_user(session, user, fake, now=NOW)
    again = run_for_user(session, user, fake, now=NOW)
    assert fake.calls == 1 and again.skipped == "input unchanged since the last LLM run"
    forced = run_for_user(session, user, Fake(answer(events)), now=NOW, force=True)
    assert forced.result is not None


def test_changed_input_is_ranked_again(session):
    user, events = setup(session, n_events=1)
    fake = Fake(answer(events))
    run_for_user(session, user, fake, now=NOW)
    ev = Event(
        source="t",
        source_id="new",
        artist_name="New Rap",
        artist_norm="new rap",
        starts_at=NOW + timedelta(days=20),
    )
    session.add(ev)
    session.flush()
    session.add(
        EventPerformer(
            event_id=ev.id, name="New Rap", norm="new rap", is_headliner=True, genres=["hip-hop-rap"]
        )
    )
    session.commit()
    run_for_user(session, user, Fake(answer([ev])), now=NOW)
    assert session.query(Notification).count() == 2


def test_a_fallback_run_does_not_block_a_retry_next_time(session):
    user, events = setup(session)
    bad = Fake(LlmError("claude timed out after 180s"), LlmError("claude timed out after 180s"))
    first = run_for_user(session, user, bad, now=NOW)
    assert first.result.source == "fallback" and first.stored == 2  # deterministic picks still delivered
    good = Fake(answer(events))
    second = run_for_user(session, user, good, now=NOW)
    assert second.skipped is None and good.calls == 1  # fallback runs never count as 'already ranked'


def test_dry_run_writes_nothing_but_returns_the_picks(session):
    user, events = setup(session)
    out = run_for_user(session, user, Fake(answer(events)), now=NOW, dry_run=True)
    assert (
        out.result.picks
        and session.query(Notification).count() == 0
        and session.query(DiscoveryRun).count() == 0
    )


def test_skips_users_without_a_profile_or_candidates(session):
    user = User(spotify_id="x", profile_json=None)
    session.add(user)
    session.commit()
    assert run_for_user(session, user, Fake(), now=NOW).skipped == "no profile yet"
    user.profile_json = compute_profile({"short_term": [{"id": "1", "name": "A", "genres": ["rock"]}]}, [])
    assert run_for_user(session, user, Fake(), now=NOW).skipped == "no candidates in the window"


def test_store_picks_is_idempotent_and_scoped_to_the_user(session):
    user, events = setup(session)
    other = User(spotify_id="o")
    session.add(other)
    session.commit()
    result = RankResult([RankedPick(events[0].id, 0.5, "r")], "llm", "v", "h", "i", 1)
    assert store_picks(session, user, result) == 1
    assert store_picks(session, user, result) == 0
    assert store_picks(session, other, result) == 1
    assert session.query(Notification).count() == 2


def test_one_users_crash_does_not_stop_the_other_users(session, capsys, monkeypatch):
    first, events = setup(session)
    second = User(spotify_id="second", lookahead_days=180, profile_json=first.profile_json)
    session.add(second)
    session.commit()
    real = discover_module.run_for_user

    def flaky(sess, user, *a, **kw):
        if user.id == first.id:
            raise RuntimeError("db hiccup")
        return real(sess, user, *a, **kw)

    monkeypatch.setattr(discover_module, "run_for_user", flaky)
    code = main(["--no-llm"], client=Fake(), session_factory=lambda: nullcontext(session))
    out = capsys.readouterr().out
    assert code == 1 and f"user {first.id}: FAILED" in out and "db hiccup" not in out
    assert (
        session.query(Notification).filter_by(user_id=second.id).count() == 2
    )  # the other user still got theirs


def test_cli_dry_run_prints_picks(session, capsys):
    user, events = setup(session)
    code = main(["--dry-run"], client=Fake(answer(events[:1])), session_factory=lambda: nullcontext(session))
    out = capsys.readouterr().out
    assert code == 0 and "llm, 1 picks from 2 candidates" in out and "[dry run]" in out
    assert "Rap 0 (Showbox" in out and "Sounds like Travis Scott." in out
    assert session.query(Notification).count() == 0


def test_cli_no_llm_uses_the_fallback_without_calling_the_model(session, capsys):
    setup(session)
    fake = Fake()
    code = main(["--no-llm"], client=fake, session_factory=lambda: nullcontext(session))
    assert code == 0 and fake.calls == 0 and "fallback" in capsys.readouterr().out
    assert session.query(Notification).count() == 2


def test_cli_exits_nonzero_when_the_model_failed_and_fallback_was_used(session, capsys):
    setup(session)
    fake = Fake(LlmError("claude exited with code 1: x"), LlmError("claude exited with code 1: x"))
    assert main([], client=fake, session_factory=lambda: nullcontext(session)) == 1
    assert "note: LLM failed, used fallback" in capsys.readouterr().out
