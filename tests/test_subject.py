"""Discovery suggestions can be about a support act: the page must name that artist, not the headliner."""

from datetime import datetime, timedelta

from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

from concerts.db import Event, EventPerformer, Notification, User, add_missing_columns
from concerts.discover import fill_subjects, run_for_user, store_picks
from concerts.discovery import Candidate
from concerts.llm import LlmResult
from concerts.profile import compute_profile
from concerts.ranker import RankedPick, RankResult
from concerts.views import render_suggestions

NOW = datetime(2027, 1, 5, 12, 0)


def event_with_support(session, headliner="Jhené Aiko", support="Swae Lee"):
    e = Event(
        source="t",
        source_id="x",
        artist_name=headliner,
        artist_norm=headliner.lower(),
        venue="Arena",
        city="Seattle",
        starts_at=NOW + timedelta(days=10),
    )
    session.add(e)
    session.flush()
    session.add(EventPerformer(event_id=e.id, name=headliner, norm=headliner.lower(), is_headliner=True))
    session.add(EventPerformer(event_id=e.id, name=support, norm=support.lower(), genres=["hip-hop-rap"]))
    session.commit()
    return e


def cand(event_id, artist):
    return Candidate(event_id, artist, [artist], "Arena", "Seattle", NOW, ["hip-hop-rap"], 1.0, False, [])


def user(session):
    u = User(
        spotify_id="u",
        profile_json=compute_profile({"short_term": [{"id": "1", "name": "A", "genres": ["rock"]}]}, []),
    )
    session.add(u)
    session.commit()
    return u


def test_a_pick_about_a_support_act_is_named_and_the_headliner_is_shown_as_context(session):
    u = user(session)
    e = event_with_support(session)
    n = Notification(
        user_id=u.id, event_id=e.id, kind="discovery", score=8, reason="Melodic trap.", subject="Swae Lee"
    )
    session.add(n)
    session.commit()
    html = render_suggestions([n], "t")
    assert '<div class="artist">Swae Lee</div>' in html and "with Jhené Aiko" in html


def test_headliner_picks_and_old_rows_without_a_subject_render_as_before(session):
    u = user(session)
    e = event_with_support(session)
    same = Notification(user_id=u.id, event_id=e.id, kind="discovery", subject="jhené aiko")
    old = Notification(user_id=u.id, event_id=e.id, kind="listening_match", subject=None)
    session.add_all([same, old])
    session.commit()
    for n in (same, old):
        html = render_suggestions([n], "t")
        assert '<div class="artist">' in html and "with " not in html


def test_subject_text_is_escaped(session):
    u = user(session)
    e = event_with_support(session)
    n = Notification(user_id=u.id, event_id=e.id, kind="discovery", subject="<script>x</script>")
    session.add(n)
    session.commit()
    html = render_suggestions([n], "t")
    assert "<script>" not in html and "&lt;script&gt;" in html


def test_store_picks_records_the_subject(session):
    u = user(session)
    e = event_with_support(session)
    result = RankResult([RankedPick(e.id, 0.8, "r")], "llm", "v", "h", "i", 1)
    store_picks(session, u, result, {e.id: "Swae Lee"})
    assert session.query(Notification).one().subject == "Swae Lee"


def test_fill_subjects_repairs_old_rows_and_leaves_set_ones_and_other_users_alone(session):
    u = user(session)
    other = User(spotify_id="o")
    session.add(other)
    session.commit()
    e = event_with_support(session)
    old = Notification(user_id=u.id, event_id=e.id, kind="discovery", reason="r")
    theirs = Notification(user_id=other.id, event_id=e.id, kind="discovery", reason="r")
    session.add_all([old, theirs])
    session.commit()
    assert fill_subjects(session, u, [cand(e.id, "Swae Lee")]) == 1
    assert old.subject == "Swae Lee" and theirs.subject is None
    old.subject = "Kept"
    session.commit()
    assert fill_subjects(session, u, [cand(e.id, "Other")]) == 0 and old.subject == "Kept"


def test_the_pipeline_stores_the_candidate_artist_end_to_end(session):
    u = user(session)
    e = event_with_support(session)

    class Fake:
        def complete_json(self, system, prompt, schema, *, timeout=180.0):
            data = {"picks": [{"event_id": e.id, "score": 0.9, "reason": "Fits."}]}
            return LlmResult(data=data, model="m", input_tokens=1, output_tokens=1, duration_ms=1)

    u.profile_json = compute_profile(
        {"short_term": [{"id": "1", "name": "Travis Scott", "genres": ["hip hop", "trap"]}]}, []
    )
    session.commit()
    run_for_user(session, u, Fake(), now=NOW)
    assert session.query(Notification).one().subject == "Swae Lee"


def test_an_old_database_gains_the_column_without_losing_rows():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    with engine.begin() as c:
        c.execute(text("CREATE TABLE notifications (id INTEGER PRIMARY KEY, reason TEXT)"))
        c.execute(text("INSERT INTO notifications (id, reason) VALUES (1, 'kept')"))
    assert add_missing_columns(engine) == ["notifications.subject", "notifications.similar"]
    assert add_missing_columns(engine) == []  # idempotent
    with engine.connect() as c:
        assert c.execute(text("SELECT reason, subject, similar FROM notifications")).one() == (
            "kept",
            None,
            None,
        )


def test_missing_tables_are_left_to_create_all():
    engine = create_engine("sqlite://")
    assert add_missing_columns(engine) == []
