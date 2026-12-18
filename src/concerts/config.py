from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "sqlite:///./concerts.db"
    # No guessable default: if unset, main.py generates a random per-process key (sessions reset on restart).
    session_secret: str = ""
    token_encryption_key: str = ""

    spotify_client_id: str = ""
    spotify_client_secret: str = ""
    spotify_redirect_uri: str = "http://127.0.0.1:8000/auth/callback"

    jambase_api_key: str = ""
    jambase_user_agent: str = "ConcertFinder/0.1 (personal, non-commercial)"
    # MusicBrainz throttles generic user agents hard. Their guidelines ask for contact info, e.g.
    # "ConcertFinder/0.1 ( you@example.com )". Set MUSICBRAINZ_USER_AGENT in .env if you want that.
    musicbrainz_user_agent: str = "ConcertFinder/0.1 (personal, non-commercial)"
    ticketmaster_api_key: str = ""
    lastfm_api_key: str = ""
    anthropic_api_key: str = ""

    default_lat: float = 47.6062
    default_lon: float = -122.3321
    default_radius_miles: int = 50
    lookahead_days: int = 180


settings = Settings()
