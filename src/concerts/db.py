"""Multi-user schema. SQLite for local dev, Postgres in production (set DATABASE_URL)."""

from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Engine,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    inspect,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker

from .config import settings

engine = create_engine(settings.database_url, future=True)
SessionLocal = sessionmaker(engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    spotify_id: Mapped[str] = mapped_column(String(64), unique=True)
    display_name: Mapped[str | None] = mapped_column(String(128))
    # Refresh token is stored encrypted (Fernet). Never log it.
    refresh_token_enc: Mapped[str | None] = mapped_column(Text)
    lat: Mapped[float] = mapped_column(Float, default=settings.default_lat)
    lon: Mapped[float] = mapped_column(Float, default=settings.default_lon)
    radius_miles: Mapped[int] = mapped_column(Integer, default=settings.default_radius_miles)
    lookahead_days: Mapped[int] = mapped_column(Integer, default=settings.lookahead_days)
    profile_json: Mapped[dict | None] = mapped_column(JSON)
    profile_updated_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    notifications: Mapped[list["Notification"]] = relationship(back_populates="user")


class Event(Base):
    """Shared across users: one row per real-world show."""

    __tablename__ = "events"
    id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(String(32))  # e.g. ticketmaster
    source_id: Mapped[str] = mapped_column(String(64))
    artist_name: Mapped[str] = mapped_column(String(256))
    artist_norm: Mapped[str] = mapped_column(String(256), index=True)
    venue: Mapped[str | None] = mapped_column(String(256))
    city: Mapped[str | None] = mapped_column(String(128))
    lat: Mapped[float | None] = mapped_column(Float)
    lon: Mapped[float | None] = mapped_column(Float)
    starts_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    url: Mapped[str | None] = mapped_column(Text)
    performers: Mapped[list["EventPerformer"]] = relationship(
        cascade="all, delete-orphan", back_populates="event"
    )
    __table_args__ = (UniqueConstraint("source", "source_id"),)


class EventPerformer(Base):
    """Every act on an event's bill (artist_name on Event is just the headliner)."""

    __tablename__ = "event_performers"
    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id"), index=True)
    name: Mapped[str] = mapped_column(String(256))
    norm: Mapped[str] = mapped_column(String(256), index=True)  # profile.normalize_name
    is_headliner: Mapped[bool] = mapped_column(Boolean, default=False)
    genres: Mapped[list | None] = mapped_column(JSON)  # provider genre tags, e.g. ["punk"]
    event: Mapped[Event] = relationship(back_populates="performers")


class ArtistGenre(Base):
    """Shared cache of genres per normalized artist name (not user-specific).

    status: 'matched' (genres usable), 'no_match' (no confident hit), 'ambiguous' (several
    different artists share the name, so we refuse to guess).
    """

    __tablename__ = "artist_genres"

    norm: Mapped[str] = mapped_column(String(300), primary_key=True)
    name: Mapped[str] = mapped_column(String(300))
    genres: Mapped[list] = mapped_column(JSON, default=list)
    source: Mapped[str] = mapped_column(String(20))  # 'jambase' | 'musicbrainz'
    status: Mapped[str] = mapped_column(String(12), default="matched")
    mbid: Mapped[str | None] = mapped_column(String(40), nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class Notification(Base):
    """Web inbox item. kind: 'listening_match' (artist you listen to is playing) | 'discovery'."""

    __tablename__ = "notifications"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id"))
    kind: Mapped[str] = mapped_column(String(24))
    score: Mapped[float | None] = mapped_column(Float)  # discovery fit 0-10
    reason: Mapped[str | None] = mapped_column(Text)  # LLM one-liner
    # Discovery: the performer the suggestion is about. May be a support act, not the headliner.
    subject: Mapped[str | None] = mapped_column(String(160))
    # Discovery: up to 3 artists the user listens to that this one resembles (validated by the ranker).
    similar: Mapped[list | None] = mapped_column(JSON)
    feedback: Mapped[str | None] = mapped_column(String(16))  # 'liked' | 'rejected'
    read_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    user: Mapped[User] = relationship(back_populates="notifications")
    event: Mapped[Event] = relationship()
    __table_args__ = (UniqueConstraint("user_id", "event_id", "kind"),)  # no duplicate alerts


class DiscoveryRun(Base):
    """One execution of the discovery ranker for a user: provenance, usage and outcome."""

    __tablename__ = "discovery_runs"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    ran_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    source: Mapped[str] = mapped_column(String(12))  # 'llm' | 'fallback'
    prompt_version: Mapped[str] = mapped_column(String(32))
    prompt_hash: Mapped[str] = mapped_column(String(16))
    input_hash: Mapped[str] = mapped_column(String(16), index=True)  # same input => skip the LLM
    model: Mapped[str | None] = mapped_column(String(64))
    candidates: Mapped[int] = mapped_column(Integer, default=0)
    picks: Mapped[int] = mapped_column(Integer, default=0)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    note: Mapped[str | None] = mapped_column(Text)  # e.g. why we fell back (never prompt content)


class PlaylistRun(Base):
    __tablename__ = "playlist_runs"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    spotify_playlist_id: Mapped[str] = mapped_column(String(64))
    url: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class PlaylistEntry(Base):
    """An artist the listener chose to put in their playlist, and the songs found for them. The
    Spotify playlist is always rewritten from these rows, so the page and Spotify cannot disagree."""

    __tablename__ = "playlist_entries"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    key: Mapped[str] = mapped_column(String(160))  # normalized artist name
    artist: Mapped[str] = mapped_column(String(160))
    uris: Mapped[list] = mapped_column(JSON, default=list)  # Spotify track uris
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    __table_args__ = (UniqueConstraint("user_id", "key"),)


# Columns added after a table first shipped. `create_all` never alters an existing table, so a local
# database created by an older version would break. This stopgap only ADDs missing nullable columns
# (SQLite dev). A deployed database needs real migrations (Alembic) first; see PLAN.md.
ADDED_COLUMNS = {("notifications", "subject"): "VARCHAR(160)", ("notifications", "similar"): "JSON"}


def add_missing_columns(bind: Engine) -> list[str]:
    insp = inspect(bind)
    added = []
    for (table, column), ddl_type in ADDED_COLUMNS.items():
        if insp.has_table(table) and column not in {c["name"] for c in insp.get_columns(table)}:
            with bind.begin() as conn:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl_type}"))
            added.append(f"{table}.{column}")
    return added


def init_db() -> None:
    Base.metadata.create_all(engine)
    add_missing_columns(engine)
