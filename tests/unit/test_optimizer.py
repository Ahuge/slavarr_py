"""Tests for making optimized copies, against a fake Plex server that answers like the real one."""
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

import discord_app.discord_bot as b
import discord_app.optimizer as o
from discord_app.db import init_engine, make_session_factory
from discord_app.services.plex import PlexClient

TV, MOBILE = o.TARGETS


class FakePlex:
    def __init__(self):
        self.media = [{"videoCodec": "hevc", "videoProfile": "main 10", "videoResolution": "1080", "Part": [{"size": 4_200_000_000}]}]
        # An old, finished job for the same movie must never be mistaken for ours
        self.jobs = [self.job(1, "complete", MOBILE, ok=1)]
        self.requests, self.down, self.gone, self.accepts, self.x265 = [], False, False, True, False

    @staticmethod
    def job(job_id, state, target, ok=0):
        return {
            "id": job_id, "title": "Movie", "target": target.plex_name, "Status": {"state": state, "itemsSuccessfulCount": ok},
            "Location": {"uri": "library://lib/item/%2Flibrary%2Fmetadata%2F7"},
        }

    def finish(self, target=TV, codec="h264"):
        self.jobs[-1] = self.job(self.jobs[-1]["id"], "complete", target, ok=1)
        self.media.append({"proxyType": 42, "target": target.plex_name, "videoCodec": codec, "Part": [{"size": 7_000_000_000}]})

    def handle(self, request):
        if self.down:
            raise httpx.ConnectError("down")
        path, params = request.url.path, request.url.params
        if request.method == "PUT":
            self.requests.append(dict(params))
            if not self.accepts:
                return httpx.Response(400)
            self.jobs.append(self.job(2, "pending", next(t for t in o.TARGETS if t.plex_name == params["Item[target]"])))
            return httpx.Response(200)
        if path == "/library/metadata/7" and self.gone:
            return httpx.Response(404)
        data = {
            "/library/metadata/7": {"librarySectionUUID": "lib", "Metadata": [
                {"title": "Movie", "duration": 7_200_000, "Media": self.media}]},
            "/library/metadata/3/allLeaves": {"Metadata": [
                {"ratingKey": "7", "parentIndex": 1, "index": 2}, {"ratingKey": "8", "parentIndex": 2, "index": 2}]},
            "/playlists": {"Metadata": [{"key": "/playlists/9/items"}]},
            "/playlists/9/items": {"Item": self.jobs},
            "/:/prefs": {"Setting": [{"id": "TranscoderHEVCOptimize", "value": self.x265}]},
        }
        return httpx.Response(200, json={"MediaContainer": data[path]})


class Harness:
    def __init__(self):
        self.server = FakePlex()
        plex = PlexClient("http://plex", "token", movies_section_id=1, shows_section_id=2)
        plex._client = httpx.AsyncClient(transport=httpx.MockTransport(self.server.handle))
        self.bot = SimpleNamespace(plex=plex, Session=make_session_factory(init_engine(":memory:")), notify=AsyncMock())
        self.optimizer = o.Optimizer(self.bot)
        self.clock = o.now()

    async def start(self, target=TV, title="Movie (2024)"):
        await self.optimizer.start(rating_key="7", title=title, target=target, user_id=5)

    async def tick(self, minutes=1, times=1):
        for _ in range(times):
            self.clock += timedelta(minutes=minutes)
            await self.optimizer.tick()

    @property
    def active(self):
        with self.bot.Session() as session:
            return self.optimizer._active(session)

    @property
    def message(self):
        self.bot.notify.assert_awaited_once()
        user, text = self.bot.notify.call_args.args
        assert user == 5
        return text


@pytest.fixture
def h(monkeypatch):
    h = Harness()
    monkeypatch.setattr(o, "now", lambda: h.clock)
    return h


class TestJob:
    async def test_from_start_to_finish(self, h):
        await h.start()
        request = h.server.requests[0]
        assert request["Item[Device][profile]"] == "iOS" and request["Item[MediaSettings][maxVideoBitrate]"] == "8000"
        assert request["Item[locationID]"] == "-1"
        assert request["Item[Location][uri]"] == "library://lib/item/%2Flibrary%2Fmetadata%2F7"
        await h.tick(times=30)
        h.bot.notify.assert_not_called()
        assert h.active.job_id == 2
        h.server.finish()
        await h.tick()
        assert "is ready (7.0 GB)" in h.message and "Play Version" in h.message
        assert not h.active
        await h.tick()
        h.bot.notify.assert_awaited_once()

    async def test_copy_that_old_tvs_cannot_play_is_flagged(self, h):
        await h.start()
        h.server.finish(codec="hevc")
        await h.tick()
        assert "may still not play it" in h.message

    async def test_one_at_a_time(self, h):
        await h.start()
        with pytest.raises(o.OptimizeError, match="still working on"):
            await h.start(MOBILE, "Another")
        assert len(h.server.requests) == 1

    async def test_existing_copy_is_not_made_again(self, h):
        h.server.finish(MOBILE)
        with pytest.raises(o.OptimizeError, match="already exists"):
            await h.start(MOBILE)
        assert not h.server.requests and not h.active

    async def test_refusal_leaves_nothing_behind(self, h):
        h.server.accepts = False
        with pytest.raises(httpx.HTTPStatusError):
            await h.start()
        assert not h.active

    @pytest.mark.parametrize("change,reason", [
        (lambda s: s.jobs.__setitem__(-1, s.job(2, "complete", TV)), "couldn't convert"),
        (lambda s: s.jobs.pop(), "cancelled in Plex"),
        (lambda s: setattr(s, "gone", True), "no longer in Plex"),
    ])
    async def test_failures(self, h, change, reason):
        await h.start()
        await h.tick()
        change(h.server)
        await h.tick(times=15)
        assert reason in h.message and not h.active

    async def test_never_started(self, h):
        await h.start()
        h.server.jobs.pop()
        await h.tick(times=15)
        assert "never started" in h.message

    async def test_outage_is_survived_but_not_forever(self, h):
        await h.start()
        h.server.down = True
        await h.tick(times=60)
        h.bot.notify.assert_not_called()
        assert h.active
        await h.tick(minutes=3 * 24 * 60)
        assert "couldn't be reached" in h.message and not h.active

    async def test_too_slow(self, h):
        await h.start()
        await h.tick(minutes=3 * 24 * 60)
        assert "more than 2 days" in h.message


class TestDetails:
    def test_size_estimate(self):
        # Checked against a real copy: a 4h11m movie at 720p came to 7.96 GB
        assert o.estimated_size({"duration": 15_068_179}, MOBILE) == pytest.approx(7_958_242_111, rel=0.02)

    @pytest.mark.parametrize("codec,profile,text", [
        ("hevc", "main 10", "is x265"), ("h264", "high", "already in a format"), ("h264", "high 10", "some old TVs"),
        ("mpeg4", None, "some old TVs"),
    ])
    def test_advice(self, codec, profile, text):
        assert text in o.advice({"Media": [{"videoCodec": codec, "videoProfile": profile}]})

    def test_embed(self):
        video = {"duration": 7_200_000, "Media": FakePlex().media + [{"proxyType": 42, "target": MOBILE.plex_name}]}
        fields = {f.name: f.value for f in o.details_embed("Movie", video, True).fields}
        assert fields["You have"] == "1080p x265, 4.2 GB"
        assert "about 7.4 GB" in fields["Old TV"] and fields["Very old or slow TV"] == "Already made"
        assert any("may not help" in name for name in fields)
        assert len(o.details_embed("t" * 500, {}, False).title) <= 256


class TestCommands:
    @pytest.fixture
    def cog(self, h):
        h.bot.optimizer = h.optimizer
        h.bot.radarr = AsyncMock()
        h.bot.radarr.search_movies.return_value = [SimpleNamespace(tmdbId=1), SimpleNamespace(tmdbId=2)]
        h.bot.radarr.get_movie_by_tmdb.side_effect = lambda i: {"title": "Movie", "year": 2024, "tmdbId": 2} if i == 2 else None
        h.bot.sonarr = AsyncMock()
        h.bot.sonarr.search_series.return_value = [SimpleNamespace(tvdbId=1, tmdbId=None)]
        h.bot.sonarr.get_series_by_tvdb_or_tmdb.return_value = {"title": "Show", "tvdbId": 1}
        h.bot.plex.find_movie = AsyncMock(return_value={"ratingKey": "7"})
        h.bot.plex.find_series = AsyncMock(return_value={"ratingKey": "3"})
        return b.ContentCommands(h.bot)

    @pytest.fixture
    def interaction(self):
        i = MagicMock()
        i.user.id = 5
        i.response = AsyncMock()
        i.followup = AsyncMock()
        i.edit_original_response = AsyncMock()
        return i

    async def test_movie(self, h, cog, interaction):
        await cog.movie_optimize.callback(cog, interaction, "movie")
        sent = interaction.followup.send.call_args.kwargs
        assert sent["ephemeral"] and "Movie (2024)" in sent["embed"].title
        assert not h.server.requests  # nothing happens before a button is pressed
        assert not any("may not help" in f.name for f in sent["embed"].fields)
        button = sent["view"].children[0]
        await button.callback(interaction)
        assert len(h.server.requests) == 1
        assert "I'll message you" in interaction.edit_original_response.call_args.kwargs["content"]
        await button.callback(interaction)
        assert "still working" in interaction.edit_original_response.call_args.kwargs["content"]

    async def test_warns_when_plex_makes_x265_copies(self, h, cog, interaction):
        h.server.x265 = True
        await cog.movie_optimize.callback(cog, interaction, "movie")
        assert any("may not help" in f.name for f in interaction.followup.send.call_args.kwargs["embed"].fields)

    async def test_plex_failure_can_be_retried(self, h, cog, interaction):
        await cog.movie_optimize.callback(cog, interaction, "movie")
        view = interaction.followup.send.call_args.kwargs["view"]
        h.server.down = True
        await view.children[1].callback(interaction)
        kwargs = interaction.edit_original_response.call_args.kwargs
        assert "didn't accept" in kwargs["content"] and kwargs["view"] is view

    async def test_episode(self, cog, interaction):
        await cog.series_optimize.callback(cog, interaction, "show", 1, 2)
        assert "Show, S01E02" in interaction.followup.send.call_args.kwargs["embed"].title
        await cog.series_optimize.callback(cog, interaction, "show", 1, 99)
        assert "isn't in Plex" in interaction.followup.send.call_args.args[0]

    async def test_missing_titles(self, h, cog, interaction):
        h.bot.plex.find_movie.return_value = h.bot.plex.find_series.return_value = None
        await cog.movie_optimize.callback(cog, interaction, "movie")
        assert "isn't in Plex yet" in interaction.followup.send.call_args.args[0]
        await cog.series_optimize.callback(cog, interaction, "show", 1, 2)
        assert "isn't in Plex yet" in interaction.followup.send.call_args.args[0]

    async def test_without_plex(self, h, cog, interaction):
        h.bot.plex = None
        await cog.movie_optimize.callback(cog, interaction, "movie")
        await cog.series_optimize.callback(cog, interaction, "show", 1, 2)
        assert interaction.response.send_message.await_count == 2
