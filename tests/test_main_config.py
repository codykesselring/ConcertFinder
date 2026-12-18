from concerts import main


def test_configured_session_secret_is_used(monkeypatch):
    monkeypatch.setattr(main.settings, "session_secret", "from-env")
    assert main.session_secret() == "from-env"


def test_missing_session_secret_gets_random_key_not_a_guessable_default(monkeypatch, caplog):
    monkeypatch.setattr(main.settings, "session_secret", "")
    with caplog.at_level("WARNING"):
        a, b = main.session_secret(), main.session_secret()
    assert a != b and len(a) >= 32
    assert "dev-only-change-me" not in (a, b)
    assert "SESSION_SECRET is not set" in caplog.text
