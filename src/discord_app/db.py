from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Integer, String, create_engine
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    mapped_column,
    sessionmaker,
)
from sqlalchemy.pool import StaticPool


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    auto_subscribe: Mapped[bool] = mapped_column(Boolean, default=True)
    dm_instead: Mapped[bool] = mapped_column(Boolean, default=False)
    discord_channel_id: Mapped[int] = mapped_column(Integer, nullable=True)


class UserEvent(Base):
    __tablename__ = "user_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    event_type: Mapped[str] = mapped_column(String(64))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)


class Replacement(Base):
    """A request to swap an existing file for another version."""

    __tablename__ = "replacements"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer)
    service: Mapped[str] = mapped_column(String(16))  # "radarr" | "sonarr"
    item_id: Mapped[int] = mapped_column(Integer)  # movie or series id
    season: Mapped[int | None] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(String)
    release_title: Mapped[str] = mapped_column(String)
    release_guid: Mapped[str] = mapped_column(String)
    targets: Mapped[list] = mapped_column(JSON)  # movie or episode ids to replace
    old_releases: Mapped[list] = mapped_column(JSON)
    last_history_id: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime)  # UTC
    state: Mapped[str] = mapped_column(String(16), default="active")  # active | done | failed
    detail: Mapped[str] = mapped_column(String, default="")
    download_id: Mapped[str | None] = mapped_column(String)
    command_id: Mapped[int | None] = mapped_column(Integer)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    stuck_since: Mapped[datetime | None] = mapped_column(DateTime)
    missing_since: Mapped[datetime | None] = mapped_column(DateTime)


class Optimization(Base):
    """A request for Plex to make an extra copy that old TVs can play."""

    __tablename__ = "optimizations"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer)
    rating_key: Mapped[str] = mapped_column(String)  # Plex's id for the movie or episode
    title: Mapped[str] = mapped_column(String)
    target: Mapped[str] = mapped_column(String)
    known_jobs: Mapped[list] = mapped_column(JSON)  # Plex jobs that existed before this one
    job_id: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime)  # UTC
    state: Mapped[str] = mapped_column(String(16), default="active")  # active | done | failed
    detail: Mapped[str] = mapped_column(String, default="")
    missing_since: Mapped[datetime | None] = mapped_column(DateTime)


class Request(Base):
    """A movie or season someone added and is waiting for."""

    __tablename__ = "requests"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer)
    service: Mapped[str] = mapped_column(String(16))  # "radarr" | "sonarr"
    item_id: Mapped[int] = mapped_column(Integer)  # movie or series id
    season: Mapped[int | None] = mapped_column(Integer)  # None for a movie
    title: Mapped[str] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(DateTime)  # UTC
    ready_since: Mapped[datetime | None] = mapped_column(DateTime)  # downloaded, but not seen in Plex yet
    state: Mapped[str] = mapped_column(String(16), default="active")  # active | done | removed | expired


class Announcement(Base):
    """A release message that has been posted."""

    __tablename__ = "announcements"
    release_id: Mapped[str] = mapped_column(String, primary_key=True)


class StuckDownload(Base):
    """A finished download that Radarr or Sonarr can't import, and whether the owner was told."""

    __tablename__ = "stuck_downloads"
    download_id: Mapped[str] = mapped_column(String, primary_key=True)  # "" marks that the first summary was sent
    service: Mapped[str] = mapped_column(String(16), default="")
    first_seen: Mapped[datetime] = mapped_column(DateTime)  # UTC
    reported: Mapped[bool] = mapped_column(Boolean, default=False)


def init_engine(db_path: str):
    # sqlite file; for in-memory tests, use sqlite://
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return engine


def make_session_factory(engine):
    return sessionmaker(bind=engine, expire_on_commit=False)
