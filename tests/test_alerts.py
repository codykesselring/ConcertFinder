from datetime import datetime, timedelta

from concerts.alerts import KIND, find_matches, refresh_alerts, upcoming_alerts
from concerts.db import Event, EventPerformer, Notification, User
from concerts.profile import compute_profile, normalize_name

NOW = datetime(2026, 12, 18, 15, 0)


def make_user(session, sid="u1", **kw):
    u = User(spotify_id=sid, display_name=sid, **kw)
    session.add(u)
    session.commit()
    return u


def make_event(session, sid, performers, days=10, hours=20, name="Show"):
    """performers: list of names, headliner first."""
    start = (NOW + timedelta(days=days)).replace(hour=hours, minute=0)
    e = Event(
        source="jambase",
        source_id=sid,
        artist_name=performers[0] if performers else name,
        artist_norm=normalize_name(performers[0]) if performers else "",
        venue="Venue",
        city="Seattle",
        starts_at=start,
        url="https://tix.example/" + sid,
        performers=[
            EventPerformer(name=p, norm=normalize_name(p), is_headliner=(i == 0))
            for i, p in enumerate(performers)
        ],
    )
    session.add(e)
    session.commit()
    return e


def profile_of(*names, followed=()):
    top = {"short_term": [{"id": n, "name": n} for n in names]}
    return compute_profile(top, [{"id": n, "name": n} for n in followed])


def test_headliner_and_support_matches_with_role_in_reason(session):
    user = make_user(session)
    e1 = make_event(session, "1", ["Kanye West", "Opener"])
    e2 = make_event(session, "2", ["Someone", "Future"])
    m = find_matches(session, user, profile_of("Kanye West", "Future"), now=NOW)
    assert m[e1.id][1] == "Kanye West (headliner)"
    assert m[e2.id][1] == "Future (support)"


def test_non_matching_events_are_not_alerts(session):
    user = make_user(session)
    make_event(session, "1", ["Totally Different Band"])
    assert find_matches(session, user, profile_of("Kanye West"), now=NOW) == {}


def test_matching_uses_normalized_names(session):
    user = make_user(session)
    e = make_event(session, "1", ["Tyler, The Creator"])
    assert e.id in find_matches(session, user, profile_of("Tyler The Creator"), now=NOW)


def test_exact_only_no_partial_name_matches(session):
    user = make_user(session)
    make_event(session, "1", ["Future Islands"])  # a different artist than "Future"
    assert find_matches(session, user, profile_of("Future"), now=NOW) == {}


def test_events_without_performers_never_match(session):
    user = make_user(session)
    make_event(session, "1", [], name="Summer Jam")
    assert find_matches(session, user, profile_of("Summer Jam"), now=NOW) == {}


def test_past_events_and_events_beyond_lookahead_are_excluded(session):
    user = make_user(session, lookahead_days=30)
    make_event(session, "past", ["Kanye West"], days=-2)
    make_event(session, "far", ["Kanye West"], days=90)
    ok = make_event(session, "ok", ["Kanye West"], days=5)
    assert list(find_matches(session, user, profile_of("Kanye West"), now=NOW)) == [ok.id]


def test_last_day_of_the_lookahead_window_is_included_but_the_day_after_is_not(session):
    user = make_user(session, lookahead_days=30)
    last = make_event(session, "last", ["Kanye West"], days=30, hours=21)  # 9pm on day 30
    after = make_event(session, "after", ["Kanye West"], days=31, hours=0)  # just past the window
    found = find_matches(session, user, profile_of("Kanye West"), now=NOW)
    assert last.id in found and after.id not in found


def test_concurrent_duplicate_insert_is_absorbed_not_raised(session, monkeypatch):
    """Simulate losing a race: another request created the alert after our existence check."""
    user = make_user(session)
    e = make_event(session, "1", ["Kanye West"])
    session.add(Notification(user_id=user.id, event_id=e.id, kind=KIND, score=1.0))
    session.commit()

    real, calls = session.scalars, {"n": 0}

    def blind_first_lookup(stmt):
        calls["n"] += 1
        return iter([]) if calls["n"] == 1 else real(stmt)  # first check wrongly sees nothing

    monkeypatch.setattr(session, "scalars", blind_first_lookup)
    assert refresh_alerts(session, user, profile_of("Kanye West"), now=NOW) == 0  # no exception
    assert session.query(Notification).count() == 1


def test_tonights_show_still_counts_even_if_it_started_earlier_today(session):
    user = make_user(session)
    tonight = make_event(session, "t", ["Kanye West"], days=0, hours=8)  # 8am, now is 3pm
    assert tonight.id in find_matches(session, user, profile_of("Kanye West"), now=NOW)


def test_one_notification_per_event_even_if_several_performers_match(session):
    user = make_user(session)
    e = make_event(session, "1", ["Kanye West", "Future"])
    assert refresh_alerts(session, user, profile_of("Kanye West", "Future"), now=NOW) == 1
    assert session.query(Notification).filter_by(event_id=e.id).count() == 1


def test_refresh_is_idempotent(session):
    user = make_user(session)
    make_event(session, "1", ["Kanye West"])
    p = profile_of("Kanye West")
    assert refresh_alerts(session, user, p, now=NOW) == 1
    assert refresh_alerts(session, user, p, now=NOW) == 0
    assert session.query(Notification).count() == 1


def test_new_event_creates_only_the_new_alert(session):
    user = make_user(session)
    make_event(session, "1", ["Kanye West"])
    p = profile_of("Kanye West")
    refresh_alerts(session, user, p, now=NOW)
    make_event(session, "2", ["Kanye West"], days=20)
    assert refresh_alerts(session, user, p, now=NOW) == 1


def test_alerts_are_isolated_per_user(session):
    a, b = make_user(session, "a"), make_user(session, "b")
    make_event(session, "1", ["Kanye West"])
    refresh_alerts(session, a, profile_of("Kanye West"), now=NOW)
    assert len(upcoming_alerts(session, a, now=NOW)) == 1
    assert upcoming_alerts(session, b, now=NOW) == []
    refresh_alerts(session, b, profile_of("Somebody Else"), now=NOW)
    assert upcoming_alerts(session, b, now=NOW) == []


def test_upcoming_alerts_sorted_soonest_first_and_hide_past(session):
    user = make_user(session)
    late = make_event(session, "late", ["Kanye West"], days=30)
    soon = make_event(session, "soon", ["Kanye West"], days=3)
    old = make_event(session, "old", ["Kanye West"], days=-1)
    p = profile_of("Kanye West")
    for e in (late, soon, old):
        session.add(Notification(user_id=user.id, event_id=e.id, kind=KIND, score=1.0))
    session.commit()
    assert [n.event_id for n in upcoming_alerts(session, user, now=NOW)] == [soon.id, late.id]
    assert p  # profile unused by this query; alerts come from stored notifications only


def test_followed_artist_counts_as_listening(session):
    user = make_user(session)
    e = make_event(session, "1", ["Westside Gunn"])
    p = profile_of(followed=["Westside Gunn"])
    assert e.id in find_matches(session, user, p, now=NOW)


def test_empty_profile_makes_no_alerts(session):
    user = make_user(session)
    make_event(session, "1", ["Kanye West"])
    assert refresh_alerts(session, user, {"artists": {}}, now=NOW) == 0
