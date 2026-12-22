"""Tell people when the movie or season they asked for can be watched."""
import asyncio
import logging
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from discord_app.db import Request

log = logging.getLogger(__name__)

PLEX_LIMIT = timedelta(minutes=30)  # Plex may never show it, for example when it numbers episodes differently
TOTAL_LIMIT = timedelta(days=365)


def now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def has_aired(episode: dict) -> bool:
    try:
        aired = datetime.fromisoformat(episode["airDateUtc"].replace("Z", "+00:00"))
    except (KeyError, AttributeError, ValueError):
        return False  # no date yet
    return aired.replace(tzinfo=None) <= now()


def season_ready(episodes: list[dict], season: int) -> bool:
    """Whether every episode that can be downloaded so far is there."""
    episodes = [e for e in episodes if e.get("seasonNumber") == season]
    missing = [e for e in episodes if not e.get("hasFile") and e.get("monitored") and has_aired(e)]
    return any(e.get("hasFile") for e in episodes) and not missing


def season_name(season: int) -> str:
    return "specials" if season == 0 else f"season {season}"


def join(names: list[str]) -> str:
    return " and ".join(filter(None, [", ".join(names[:-1]), names[-1]]))


class RequestTracker:
    def __init__(self, bot):
        self.bot = bot
        self._lock = asyncio.Lock()

    async def add_movie(self, user_id: int, movie: dict) -> bool:
        """Returns whether the user will get a message. Never fails, as the request itself has worked."""
        try:
            if movie.get("movieFile") or movie.get("hasFile"):
                return False
            self._save(user_id, "radarr", movie["id"], movie.get("title") or "Your movie", [None])
            return True
        except Exception:
            log.exception("Could not remember a movie request")
            return False

    async def add_series(self, user_id: int, series: dict, seasons, is_new: bool = False) -> bool:
        """Like add_movie. Seasons that are already complete are left out."""
        try:
            episodes = [] if is_new else await self.bot.sonarr.get_episode_list(series["id"])
            # The chosen seasons were only just switched on, so Sonarr may not show their episodes as monitored yet
            episodes = [{**e, "monitored": True} for e in episodes]
            waiting = [n for n in sorted(seasons) if not season_ready(episodes, n)]
            self._save(user_id, "sonarr", series["id"], series.get("title") or "Your show", waiting)
            return bool(waiting)
        except Exception:
            log.exception("Could not remember a series request")
            return False

    def _active(self, session):
        return session.scalars(select(Request).where(Request.state == "active").order_by(Request.id)).all()

    def _save(self, user_id: int, service: str, item_id: int, title: str, seasons: list):
        with self.bot.Session() as session:
            known = {(r.user_id, r.service, r.item_id, r.season) for r in self._active(session)}
            for season in seasons:
                if (user_id, service, item_id, season) not in known:
                    session.add(Request(
                        user_id=user_id, service=service, item_id=item_id, season=season, title=title, created_at=now(),
                    ))
            session.commit()

    async def tick(self):
        """Check everything people are waiting for."""
        async with self._lock:
            with self.bot.Session() as session:
                active = self._active(session)
            items = defaultdict(list)
            for request in active:
                items[request.service, request.item_id].append(request)
            for (service, item_id), requests in items.items():
                try:
                    await (self._check_movie if service == "radarr" else self._check_series)(item_id, requests)
                except Exception as e:  # one problem must not hold up the others
                    log.warning("Requests for %s %s will be checked again: %r", service, item_id, e)

    async def _check_movie(self, movie_id: int, requests: list[Request]):
        movie = await self.bot.radarr.get_movie_by_id(movie_id)
        if not movie:
            return await self._removed(requests)
        ready = bool(movie.get("movieFile"))
        in_plex = ready and await self._in_plex(self._movie_in_plex, movie)
        await self._update(requests, {None: ready}, {None: in_plex})

    async def _check_series(self, series_id: int, requests: list[Request]):
        series = await self.bot.sonarr.get_series_by_id(series_id)
        if not series:
            return await self._removed(requests)
        episodes = await self.bot.sonarr.get_episode_list(series_id)
        ready, in_plex = {}, {}
        for season in {r.season for r in requests}:
            ready[season] = season_ready(episodes, season)
            if ready[season]:
                last = max(e["episodeNumber"] for e in episodes if e.get("seasonNumber") == season and e.get("hasFile"))
                in_plex[season] = await self._in_plex(self._episode_in_plex, series, season, last)
        await self._update(requests, ready, in_plex)

    async def _in_plex(self, look_up, *args) -> bool:
        if not self.bot.plex:
            return True
        try:
            return await look_up(*args)
        except Exception as e:
            log.warning("Could not look in Plex: %r", e)
            return False

    async def _movie_in_plex(self, movie: dict) -> bool:
        return await self.bot.plex.find_movie(
            tmdb_id=movie.get("tmdbId"), imdb_id=movie.get("imdbId"), title=movie.get("title"), year=movie.get("year")
        ) is not None

    async def _episode_in_plex(self, series: dict, season: int, episode: int) -> bool:
        show = await self.bot.plex.find_series(
            tvdb_id=series.get("tvdbId"), tmdb_id=series.get("tmdbId"), title=series.get("title"), year=series.get("year")
        )
        return bool(show and await self.bot.plex.find_episode(show["ratingKey"], season, episode))

    async def _update(self, requests: list[Request], ready: dict, in_plex: dict):
        """Both dicts are by season, which is None for a movie."""
        finished, expired = defaultdict(list), []
        for request in requests:
            if ready[request.season]:
                since = request.ready_since or now()
                if in_plex[request.season] or now() - since >= PLEX_LIMIT:
                    finished[request.user_id].append(request)
                elif not request.ready_since:
                    self._set([request], ready_since=since)
            elif now() - request.created_at > TOTAL_LIMIT:
                expired.append(request)
            elif request.ready_since:  # the file is gone again
                self._set([request], ready_since=None)
        for user_id, group in finished.items():
            text = f"🍿 **{group[0].title}** is ready to watch!"
            if group[0].season is not None:
                names = join([season_name(r.season) for r in sorted(group, key=lambda r: r.season)])
                text = f"🍿 **{group[0].title}**, {names}: every episode that's out so far is ready to watch!"
            if not all(in_plex[r.season] for r in group):
                text += " If you don't see it in Plex yet, give it a little longer."
            await self._finish(user_id, group, "done", text)
        await self._end(expired, "expired", "still isn't available after a year, so I've stopped waiting for it.")

    async def _removed(self, requests: list[Request]):
        await self._end(requests, "removed", "was removed from the server, so I've stopped waiting for it.")

    async def _end(self, requests: list[Request], state: str, reason: str):
        groups = defaultdict(list)
        for request in requests:
            groups[request.user_id].append(request)
        for user_id, group in groups.items():
            await self._finish(user_id, group, state, f"ℹ️ **{group[0].title}** {reason}")

    async def _finish(self, user_id: int, requests: list[Request], state: str, message: str):
        # Sent first: if Discord can't be reached, the next check tries again
        await self.bot.notify(user_id, message)
        self._set(requests, state=state)
        log.info("Request for %s: %s", requests[0].title, state)

    def _set(self, requests: list[Request], **values):
        with self.bot.Session() as session:
            for request in requests:
                row = session.get(Request, request.id)
                for name, value in values.items():
                    setattr(row, name, value)
            session.commit()
