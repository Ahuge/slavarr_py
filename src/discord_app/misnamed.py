"""Import the one episode of a season download that Sonarr can't place because its file is named after the whole season.

Only acts when there is a single answer: one such file, one episode the other files don't cover, and a similar size.
"""
import asyncio
import logging
from datetime import datetime, timezone
from statistics import median

log = logging.getLogger(__name__)

WHOLE_SEASON = "single episode file contains all episodes in season"
OVERRIDABLE = (WHOLE_SEASON, "episode file already imported at")  # the second is about the other files
SIZE_RANGE = (0.6, 1.6)  # compared to the other episodes; two episodes in one file would be about 2
LENGTH_RANGE = (0.75, 1.35)  # compared to the length Sonarr expects


def reasons(file: dict) -> list[str]:
    return [str(r.get("reason")).lower() for r in file.get("rejections") or []]


def aired(episode: dict) -> bool:
    try:
        return datetime.fromisoformat(episode["airDateUtc"].replace("Z", "+00:00")) <= datetime.now(timezone.utc)
    except (KeyError, AttributeError, ValueError, TypeError):
        return False


def match(preview: list[dict], episodes: list[dict]) -> tuple[dict, dict] | None:
    """The misnamed file and the episode it must be, or None if there is any doubt."""
    odd = [f for f in preview if any(r.startswith(WHOLE_SEASON) for r in reasons(f))]
    if len(odd) != 1 or not all(r.startswith(OVERRIDABLE) for r in reasons(odd[0])):
        return None
    file, others = odd[0], [f for f in preview if f is not odd[0]]
    if len(others) < 2 or not all(f.get("episodes") and f.get("size") for f in others):
        return None
    seasons = {e.get("seasonNumber") for f in preview for e in f.get("episodes") or []}
    if len(seasons) != 1 or not (file.get("path") and file.get("quality") and file.get("series")):
        return None
    covered = {e["id"] for f in others for e in f["episodes"]}
    missing = [e for e in episodes if e.get("seasonNumber") in seasons and aired(e) and e["id"] not in covered]
    if len(missing) != 1 or missing[0].get("hasFile"):
        return None
    typical = median(f["size"] / len(f["episodes"]) for f in others)
    if not SIZE_RANGE[0] <= (file.get("size") or 0) / typical <= SIZE_RANGE[1]:
        return None
    return file, missing[0]


def minutes(run_time) -> float | None:
    """'50:44' or '1:02:03' as minutes."""
    try:
        parts = [int(p) for p in str(run_time).split(".")[0].split(":")]
    except ValueError:
        return None
    seconds = 0
    for part in parts:
        seconds = seconds * 60 + part
    return seconds / 60 if len(parts) > 1 else None


def length_note(length: float | None, expected) -> str:
    if not length or not expected:
        return "I couldn't check its length, so please check that it's the right episode."
    text = f"It is {length:.0f} minutes long, and the episode should be about {expected}."
    if not LENGTH_RANGE[0] <= length / expected <= LENGTH_RANGE[1]:
        return f"⚠️ {text} Please check that it's the right episode."
    return text


async def fix(sonarr, download_id: str, series_id: int, *, wait: float = 3, tries: int = 40) -> str | None:
    """Import the misnamed episode. Returns a message for the owner, or None if nothing was imported."""
    if not await sonarr.renames_episodes():
        return None  # it would keep its bad name, which Plex can't place either
    found = match(await sonarr.preview_import(download_id), await sonarr.get_episode_list(series_id))
    if not found:
        return None
    file, episode = found
    command = await sonarr.import_files([{**file, "episodes": [episode], "releaseType": "singleEpisode"}], download_id)
    name = f"{file['series'].get('title')} S{episode['seasonNumber']:02d}E{episode['episodeNumber']:02d}"
    unconfirmed = (
        f"⏳ I asked Sonarr to import **{name}** from a file named after the whole season, "
        "but I couldn't confirm that it worked. Please check that it's there and is the right episode."
    )
    try:
        for _ in range(tries):
            await asyncio.sleep(wait)
            state = await sonarr.get_command(command["id"])
            running = bool(state) and state.get("status") in ("queued", "started")
            if not running:
                break
        now = next((e for e in await sonarr.get_episode_list(series_id) if e["id"] == episode["id"]), {})
    except Exception as e:
        log.warning("Could not check the import of the misnamed file in %s: %r", download_id, e)
        return unconfirmed
    if not now.get("hasFile"):
        if running:
            return unconfirmed
        log.warning("Import of the misnamed file in %s didn't work", download_id)
        return None
    try:
        info = (await sonarr.get_episode_file(now["episodeFileId"])).get("mediaInfo") or {}
    except Exception as e:
        log.warning("Could not read the imported file: %r", e)
        info = {}
    return (
        f"✅ I imported **{name}** ({episode.get('title')}). Its file was named after the whole season, "
        f"and it was the only episode missing. {length_note(minutes(info.get('runTime')), episode.get('runtime'))}"
    )
