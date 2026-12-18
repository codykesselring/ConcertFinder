import pytest

from concerts import main


def use(monkeypatch, *, secret, database_url):
    monkeypatch.setattr(main.settings, "session_secret", secret)
    monkeypatch.setattr(main.settings, "database_url", database_url)


def test_configured_session_secret_is_used(monkeypatch):
    use(monkeypatch, secret="from-env", database_url="postgresql://db/app")
    assert main.session_secret() == "from-env"


def test_dev_without_secret_gets_random_key_not_a_guessable_default(monkeypatch, caplog):
    use(monkeypatch, secret="", database_url="sqlite:///./concerts.db")
    with caplog.at_level("WARNING"):
        a, b = main.session_secret(), main.session_secret()
    assert a != b and len(a) >= 32
    assert "dev-only-change-me" not in (a, b)
    assert "SESSION_SECRET is not set" in caplog.text


def test_deployment_without_secret_fails_at_startup(monkeypatch):
    use(monkeypatch, secret="", database_url="postgresql://db/app")
    with pytest.raises(RuntimeError, match="SESSION_SECRET must be set"):
        main.session_secret()


def test_dashboard_shows_section_degrades_to_a_notice_when_alert_matching_fails(session, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("db hiccup")

    monkeypatch.setattr(main, "refresh_alerts", boom)
    html = main.shows_section(session, object(), {"artists": {}})
    assert "Could not load show alerts" in html and "db hiccup" not in html  # no internals leaked


def test_dashboard_shows_section_renders_attribution_when_empty(session):
    user = main.User(spotify_id="u")
    session.add(user)
    session.commit()
    html = main.shows_section(session, user, {"artists": {}})
    assert "No upcoming shows" in html and "JamBase" in html


def test_cookies_are_https_only_outside_dev(monkeypatch):
    use(monkeypatch, secret="x", database_url="postgresql://db/app")
    assert main.session_options() == {"secret_key": "x", "https_only": True}
    use(monkeypatch, secret="x", database_url="sqlite:///./concerts.db")
    assert main.session_options() == {"secret_key": "x", "https_only": False}
