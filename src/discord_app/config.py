from pydantic import BaseModel
import os


# Default timeout (seconds) for outbound HTTP calls to services.
HTTP_TIMEOUT = 30.0


class Settings(BaseModel):
    plex_url: str | None = None
    plex_token: str | None = None
    plex_movies_section_id: int | None = None
    plex_shows_section_id: int | None = None
    plex_series_section_id: int | None = None
    sonarr_url: str | None = None
    sonarr_api_key: str | None = None
    sonarr_monitor: bool = True
    discord_token: str
    discord_client_id: int
    radarr_url: str
    radarr_api_key: str
    radarr_monitor: bool = True
    bot_max_content: int = 10
    db_path: str = "/app/data/slavarr.db"
    port: int = 3001
    invite_permissions: int = 414464720896
    sonarr_root_folder: str = "/tv"
    radarr_root_folder: str = "/movies"
    sonarr_root_folder_family: str = "/kidstv"
    radarr_root_folder_family: str = "/kidsmovies"
    transmission_url: str | None = None
    transmission_user: str | None = None
    transmission_password: str | None = None
    github_repo: str | None = None
    updates_channel_id: int | None = None
    github_token: str | None = None
    owner_discord_id: int | None = None


def load_settings() -> Settings:
    from dotenv import load_dotenv

    load_dotenv()
    
    sonarr_url = os.getenv("SONARR_URL")
    radarr_url = os.getenv("RADARR_URL")
    plex_url = os.getenv("PLEX_URL")

    required = ["DISCORD_TOKEN", "DISCORD_CLIENT_ID", "RADARR_URL", "RADARR_API_KEY"]
    if sonarr_url:
        required.append("SONARR_API_KEY")
    missing = [name for name in required if not os.getenv(name)]
    if missing:
        raise RuntimeError(f"Missing required settings: {', '.join(missing)}")

    settings = Settings(
        discord_token=os.getenv("DISCORD_TOKEN", ""),
        discord_client_id=int(os.getenv("DISCORD_CLIENT_ID", "0")),
        radarr_url=radarr_url.rstrip("/") if radarr_url else "http://localhost:7878",
        radarr_api_key=os.getenv("RADARR_API_KEY", ""),
        radarr_monitor=os.getenv("RADARR_MONITOR", "true").lower() == "true",
        sonarr_url=sonarr_url.rstrip("/") if sonarr_url else None,
        sonarr_api_key=os.getenv("SONARR_API_KEY"),
        sonarr_monitor=os.getenv("SONARR_MONITOR", "true").lower() == "true",
        sonarr_root_folder=os.getenv("SONARR_ROOT_FOLDER", "/tv"),
        radarr_root_folder=os.getenv("RADARR_ROOT_FOLDER", "/movies"),
        sonarr_root_folder_family=os.getenv("SONARR_ROOT_FOLDER_FAMILY", "/kidstv"),
        radarr_root_folder_family=os.getenv("RADARR_ROOT_FOLDER_FAMILY", "/kidsmovies"),
        bot_max_content=int(os.getenv("BOT_MAX_CONTENT", "10")),
        db_path=os.getenv("DB_PATH", "/app/data/slavarr.db"),
        port=int(os.getenv("PORT", "3001")),
        invite_permissions=int(os.getenv("INVITE_PERMISSIONS", "414464720896")),
        plex_url=plex_url.rstrip("/") if plex_url else None,
        plex_token=os.getenv("PLEX_TOKEN"),
        plex_movies_section_id=int(os.getenv("PLEX_MOVIES_SECTION_ID"))
        if os.getenv("PLEX_MOVIES_SECTION_ID")
        else None,
        plex_shows_section_id=int(os.getenv("PLEX_SHOWS_SECTION_ID"))
        if os.getenv("PLEX_SHOWS_SECTION_ID")
        else None,
        plex_series_section_id=int(os.getenv("PLEX_SERIES_SECTION_ID"))
        if os.getenv("PLEX_SERIES_SECTION_ID")
        else None,
        transmission_url=os.getenv("TRANSMISSION_URL"),
        transmission_user=os.getenv("TRANSMISSION_USER"),
        transmission_password=os.getenv("TRANSMISSION_PASSWORD"),
        github_repo=os.getenv("GITHUB_REPO"),
        updates_channel_id=int(os.getenv("UPDATES_CHANNEL_ID") or 0) or None,
        github_token=os.getenv("GITHUB_TOKEN"),
        owner_discord_id=int(os.getenv("OWNER_DISCORD_ID") or 0) or None,
    )
    
    # Debug logging
    import logging
    log = logging.getLogger(__name__)
    log.debug(f"Loaded config: SONARR_URL={settings.sonarr_url}, RADARR_URL={settings.radarr_url}, PLEX_URL={settings.plex_url}")
    
    return settings
