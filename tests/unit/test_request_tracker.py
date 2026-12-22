"""Tests for the "it's ready" messages."""
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

import discord_app.request_tracker as t
from discord_app.db import init_engine, make_session_factory

MOVIE = {"id": 1, "title": "Movie", "tmdbId": 9, "year": 2024}
SHOW = {"id": 7, "title": "Show", "tvdbId": 8}


def episode(season, number, have=False, aired=True, monitored=True):
    return {
        "seasonNumber": season, "episodeNumber": number, "hasFile": have, "monitored": monitored,
        "airDateUtc": "2020-01-01T00:00:00Z" if aired else "2999-01-01T00:00:00Z",
    }


class Harness:
    def __init__(self):
        self.bot = SimpleNamespace(
            radarr=AsyncMock(), sonarr=AsyncMock(), plex=AsyncMock(), notify=AsyncMock(),
            Session=make_session_factory(init_engine(":memory:")),
        )
        self.bot.radarr.get_movie_by_id.return_value = dict(MOVIE)
        self.bot.sonarr.get_series_by_id.return_value = dict(SHOW)
        self.bot.sonarr.get_episode_list.return_value = []
        self.bot.plex.find_movie.return_value = {"ratingKey": "1"}
        self.bot.plex.find_series.return_value = {"ratingKey": "2"}
        self.bot.plex.find_episode.return_value = {"ratingKey": "3"}
        self.tracker = t.RequestTracker(self.bot)
        self.clock = t.now()

    def downloaded(self):
        self.bot.radarr.get_movie_by_id.return_value = {**MOVIE, "movieFile": {"id": 1}}

    def episodes(self, *episodes):
        self.bot.sonarr.get_episode_list.return_value = list(episodes)

    async def tick(self, minutes=5):
        self.clock += timedelta(minutes=minutes)
        await self.tracker.tick()

    @property
    def messages(self):
        return [c.args for c in self.bot.notify.call_args_list]

    @property
    def active(self):
        with self.bot.Session() as session:
            return len(self.tracker._active(session))


@pytest.fixture
def h(monkeypatch):
    h = Harness()
    monkeypatch.setattr(t, "now", lambda: h.clock)
    return h


class TestMovie:
    async def test_one_message_when_ready(self, h):
        assert await h.tracker.add_movie(5, MOVIE)
        await h.tick()
        assert not h.messages
        h.downloaded()
        await h.tick()
        await h.tick()
        assert h.messages == [(5, "🍿 **Movie** is ready to watch!")]

    async def test_already_downloaded_is_not_tracked(self, h):
        assert not await h.tracker.add_movie(5, {**MOVIE, "hasFile": True})
        assert h.active == 0

    async def test_asking_twice_gives_one_message_and_everyone_is_told(self, h):
        for user in (5, 5, 6):
            assert await h.tracker.add_movie(user, MOVIE)
        h.downloaded()
        await h.tick()
        assert [user for user, _ in h.messages] == [5, 6]
        h.bot.radarr.get_movie_by_id.assert_awaited_once()

    @pytest.mark.parametrize("plex", [{"return_value": None}, {"side_effect": httpx.ConnectError("down")}])
    async def test_waits_for_plex_but_not_forever(self, h, plex):
        h.bot.plex.find_movie.configure_mock(**plex)
        await h.tracker.add_movie(5, MOVIE)
        h.downloaded()
        await h.tick()
        await h.tick(20)
        assert not h.messages
        await h.tick(10)
        assert "give it a little longer" in h.messages[0][1]

    async def test_waiting_starts_again_if_the_file_disappears(self, h):
        h.bot.plex.find_movie.return_value = None
        await h.tracker.add_movie(5, MOVIE)
        h.downloaded()
        await h.tick()
        h.bot.radarr.get_movie_by_id.return_value = dict(MOVIE)
        await h.tick(60)
        h.downloaded()
        await h.tick()
        assert not h.messages

    async def test_works_without_plex(self, h):
        h.bot.plex = None
        await h.tracker.add_movie(5, MOVIE)
        h.downloaded()
        await h.tick()
        assert h.messages == [(5, "🍿 **Movie** is ready to watch!")]

    async def test_removed_and_expired(self, h):
        await h.tracker.add_movie(5, MOVIE)
        await h.tick(60 * 24 * 366)
        assert "after a year" in h.messages[0][1]
        await h.tracker.add_movie(5, MOVIE)
        h.bot.radarr.get_movie_by_id.return_value = None
        await h.tick()
        assert "was removed" in h.messages[1][1]
        assert h.active == 0

    async def test_outages_are_survived_and_do_not_block_others(self, h):
        await h.tracker.add_movie(5, MOVIE)
        await h.tracker.add_series(5, SHOW, {1})
        h.episodes(episode(1, 1, have=True))
        h.bot.radarr.get_movie_by_id.side_effect = httpx.ConnectError("down")
        await h.tick()
        assert len(h.messages) == 1 and "Show" in h.messages[0][1]
        h.bot.radarr.get_movie_by_id.side_effect = None
        h.downloaded()
        h.bot.notify.side_effect = [OSError("Discord down"), None]
        await h.tick()
        assert h.active == 1
        await h.tick()
        assert h.active == 0


class TestSeries:
    async def test_season_is_ready_when_all_aired_episodes_are(self, h):
        assert await h.tracker.add_series(5, SHOW, {1}, is_new=True)
        await h.tick()  # Sonarr hasn't loaded the episodes yet
        h.episodes(episode(1, 1, have=True), episode(1, 2), episode(1, 3, aired=False), episode(2, 1))
        await h.tick()
        assert not h.messages
        h.episodes(episode(1, 1, have=True), episode(1, 2, have=True), episode(1, 3, aired=False), episode(2, 1))
        await h.tick()
        assert len(h.messages) == 1 and "**Show**, season 1:" in h.messages[0][1]
        h.bot.plex.find_episode.assert_awaited_with("2", 1, 2)

    async def test_complete_seasons_are_left_out(self, h):
        h.episodes(episode(1, 1, have=True), episode(2, 1, have=True), episode(2, 2, monitored=False))
        assert await h.tracker.add_series(5, SHOW, {1, 2})
        assert h.active == 1
        assert not await h.tracker.add_series(5, SHOW, {1})

    async def test_seasons_ready_together_share_a_message(self, h):
        await h.tracker.add_series(5, SHOW, {0, 1, 2, 3}, is_new=True)
        h.episodes(*(episode(n, 1, have=n != 3) for n in range(4)))
        await h.tick()
        assert len(h.messages) == 1 and "specials, season 1 and season 2:" in h.messages[0][1]
        assert h.active == 1

    async def test_nothing_aired_or_unmonitored(self, h):
        assert not t.season_ready([episode(1, 1, aired=False)], 1)
        assert not t.season_ready([{"seasonNumber": 1, "monitored": True}], 1)
        assert t.season_ready([episode(1, 1, have=True), episode(1, 2, monitored=False)], 1)

    async def test_removed_is_said_once(self, h):
        await h.tracker.add_series(5, SHOW, {1, 2})
        h.bot.sonarr.get_series_by_id.return_value = None
        await h.tick()
        await h.tick()
        assert len(h.messages) == 1

    async def test_failure_does_not_break_the_add(self, h):
        h.bot.sonarr.get_episode_list.side_effect = httpx.ConnectError("down")
        assert not await h.tracker.add_series(5, SHOW, {1})
