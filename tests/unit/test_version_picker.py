"""Tests for browsing and grabbing versions."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

import discord_app.discord_bot as b
import discord_app.version_picker as vp
from discord_app.replacer import ReplaceError, Replacer
from discord_app.services.radarr import MovieResult, RadarrClient
from discord_app.services.sonarr import SeriesResult, SonarrClient

HAVE_FILE = "Existing file meets cutoff: Bluray-1080p"


def release(n=1, **extra):
    return {
        "guid": f"https://indexer.example/{n}/" + "x" * 200,
        "indexerId": n,
        "indexer": "Example",
        "title": f"Movie.2024.Release.{n}",
        "size": 4_200_000_000,
        "quality": {"quality": {"name": "WEBDL-1080p"}},
        "languages": [{"id": 1, "name": "English"}],
        "seeders": 35,
        "leechers": 2,
        "age": 12,
        "rejections": [],
        **extra,
    }


def fields(embed):
    return {f.name: f.value for f in embed.fields}


@pytest.fixture
def interaction():
    i = MagicMock()
    i.response.defer = AsyncMock()
    i.response.send_message = AsyncMock()
    i.response.edit_message = AsyncMock()
    i.followup.send = AsyncMock(return_value=SimpleNamespace(id=1))
    i.edit_original_response = AsyncMock()
    return i


def child(view, cls, label=None):
    return next(c for c in view.children if isinstance(c, cls) and label in (None, getattr(c, "label", None)))


async def select(view, interaction, value):
    item = child(view, vp.VersionSelect)
    with patch.object(vp.VersionSelect, "values", [value]):
        await item.callback(interaction)


class TestDetails:
    def test_existing_file_is_not_a_concern(self):
        r = release(rejections=[
            HAVE_FILE, "Unable to determine release group for the existing file", "Not enough seeders: 1. Minimum seeders: 2",
        ])
        assert vp.concerns(r) == ["Only 1 seeder(s)"]
        assert vp.replaces_file(r)
        assert not vp.replaces_file(release())

    @pytest.mark.parametrize("extra,level,reasons", [
        ({}, vp.GOOD, []),
        ({"seeders": None}, vp.GOOD, []),  # Usenet has no seeders
        ({"seeders": 0, "rejections": ["Not enough seeders: 0. Minimum seeders: 1"]},
         vp.BAD, ["No seeders, may never finish"]),
        ({"size": 25_000_000_000}, vp.GOOD, []),
        ({"size": 61_200_000_000, "rejections": [
            "Custom Formats  have score 0 below Movie's profile minimum 50", "Remux-1080p is not wanted in profile"]},
         vp.BAD, ["Huge file (61.2 GB)", "Remux-1080p is turned off on this server"]),
        ({"size": 61_200_000_000, "seasonNumber": 1, "fullSeason": True}, vp.GOOD, []),  # normal for a season
        ({"size": 12_100_000_000, "rejections": ["Custom Formats  have score 0 below Movie's profile minimum 50"]},
         vp.WARN, ["Bigger than the server prefers"]),
        ({"rejections": ["Custom Formats  have score 0 below Series profile minimum 50"]},
         vp.WARN, ["Not a format the server prefers"]),
        ({"rejections": ["30.1 GB is larger than maximum allowed 11.8 GB (for Star Wars)"]},
         vp.WARN, ["Over the server's 11.8 GB limit"]),
        ({"rejections": ["Quality for release in queue already meets cutoff: Bluray-1080p v1"]},
         vp.WARN, ["Another version is already downloading"]),
        ({"rejections": ["English is wanted, but found French"]}, vp.WARN, ["Language is French, not English"]),
        ({"rejections": ["Something new"], "avoid": "Replaced before"}, vp.WARN, ["Replaced before", "Something new"]),
    ])
    def test_warning_level_and_reasons(self, extra, level, reasons):
        r = release(**extra)
        assert vp.concerns(r) == reasons
        assert vp.severity(r) == level
        assert vp.release_embed(r).color.value == vp.COLORS[level]
        assert ("🔴 Not recommended" in fields(vp.release_embed(r))) == (level == vp.BAD)

    def test_reason_is_shown_in_the_list(self):
        assert vp.option_description(release()) == "Movie.2024.Release.1"
        assert vp.option_description(release(seeders=0)) == "No seeders, may never finish • Movie.2024.Release.1"
        many = vp.option_description(release(rejections=["a", "b", "c", "d"], title="t" * 200))
        assert many.startswith("a, b (+2 more) • ttt") and len(many) == 100

    def test_red_goes_last(self):
        red, yellow, green = release(1, seeders=0), release(2, rejections=["x"]), release(3, seeders=1)
        view = vp.VersionPickerView(AsyncMock(), [red, yellow, green], "movie_status")
        assert view.releases == [{**r, "avoid": None} for r in (green, yellow, red)]
        assert [str(o.emoji) for o in child(view, vp.VersionSelect).options] == ["✅", "⚠️", "🔴"]
        assert "✅ 1 good, ⚠️ 1 with a warning, 🔴 1 not recommended." in view.summary()

    def test_sorting(self):
        bad = release(1, rejections=["No seeders"])
        single, pack = release(2, rejections=[HAVE_FILE]), release(3, fullSeason=True)
        assert vp.sort_releases([bad, single, {"title": "no guid"}, pack]) == [pack, single, bad]

    def test_best_version_comes_first(self):
        def movie(n, resolution, score, seeders, **extra):
            return release(n, quality={"quality": {"resolution": resolution}}, customFormatScore=score, seeders=seeders, **extra)

        hd = movie(1, 720, 999, 500)
        popular, quiet = movie(2, 1080, 965, 171), movie(3, 1080, 965, 6)
        plain = movie(4, 1080, 60, 900)
        unwanted = movie(5, 2160, 999, 999, rejections=["Bluray-2160p is not wanted in profile"])
        assert vp.sort_releases([hd, unwanted, plain, quiet, popular]) == [popular, quiet, plain, hd, unwanted]

    def test_server_order_beats_resolution(self):
        bluray = release(1, quality={"quality": {"resolution": 1080}}, releaseWeight=3, seeders=900)
        web = release(2, quality={"quality": {"resolution": 1080}}, releaseWeight=1)
        web_720 = release(3, quality={"quality": {"resolution": 720}}, releaseWeight=2)
        assert vp.sort_releases([bluray, web_720, web]) == [web, web_720, bluray]

    def test_label(self):
        assert vp.option_label(release()) == "WEBDL-1080p • 4.2 GB • 35 seeders"
        assert vp.option_label(release(seasonNumber=1, episodeNumbers=[3, 4])).startswith("S01E03E04 • ")
        assert vp.option_label(release(seasonNumber=2, fullSeason=True)).startswith("Season 2 (full) • ")

    def test_embed(self):
        f = fields(vp.release_embed(release(rejections=[HAVE_FILE, "Bad thing"], customFormats=[{"name": "HDR"}])))
        assert f["Quality"] == "WEBDL-1080p"
        assert f["Seeders / leechers"] == "35 / 2"
        assert f["Language"] == "English"
        assert f["Tags"] == "HDR"
        assert "Bad thing" in f["⚠️ Possible problems"]
        assert "ℹ️ You already have a copy" in f

    def test_sparse_and_oversized_data(self):
        vp.release_embed({"guid": "x"})
        embed = vp.release_embed(release(title="t" * 500, rejections=["r" * 900, "s" * 900]))
        assert len(embed.title) <= 256
        assert all(len(v) <= 1024 for v in fields(embed).values())


class TestPicker:
    def picker(self, count=2):
        return vp.VersionPickerView(AsyncMock(), [release(n) for n in range(count)], "movie_status")

    @pytest.mark.parametrize("count,pages", [(1, 1), (25, 1), (26, 2), (100, 4)])
    async def test_fits_discord_limits(self, count, pages):
        view = self.picker(count)
        assert view.pages == pages
        for view.page in range(pages):
            view.rebuild()
            options = child(view, vp.VersionSelect).options
            assert 1 <= len(options) <= 25
            for o in options:
                assert len(o.value) <= 100 and len(o.label) <= 100 and len(o.description) <= 100

    async def test_select_then_grab(self, interaction):
        view = self.picker()
        assert child(view, vp.GrabButton).disabled
        await select(view, interaction, "1")
        assert "Release.1" in interaction.response.edit_message.call_args.kwargs["embed"].title
        view.service.post_release.assert_not_called()
        await child(view, vp.GrabButton).callback(interaction)
        view.service.post_release.assert_awaited_once_with(release(1)["guid"], 1)
        assert interaction.response.edit_message.call_args.kwargs["view"] is None
        assert "/movie_status" in interaction.edit_original_response.call_args.kwargs["content"]

    async def test_failed_grab_can_be_retried(self, interaction):
        view = self.picker()
        view.service.post_release.side_effect = httpx.ConnectError("down")
        await select(view, interaction, "0")
        await child(view, vp.GrabButton).callback(interaction)
        kwargs = interaction.edit_original_response.call_args.kwargs
        assert "Couldn't grab" in kwargs["content"] and kwargs["view"] is view

    async def test_replace_problem_is_explained(self, interaction):
        replace = AsyncMock(side_effect=ReplaceError("Already on its way."))
        view = vp.VersionPickerView(AsyncMock(), [release()], "movie_status", replace=replace)
        await select(view, interaction, "0")
        await child(view, vp.GrabButton).callback(interaction)
        assert "Already on its way" in interaction.edit_original_response.call_args.kwargs["content"]

    async def test_pick_for_me_is_off_when_everything_has_problems(self):
        view = vp.VersionPickerView(AsyncMock(), [release(rejections=["No seeders"])], "movie_status")
        assert child(view, vp.PickForMeButton).disabled

    async def test_changing_page_clears_the_selection(self, interaction):
        view = self.picker(30)
        await select(view, interaction, "0")
        await child(view, vp.PageButton, "Next ▶").callback(interaction)
        assert (view.page, view.selected) == (1, None)
        assert child(view, vp.GrabButton).disabled
        assert child(view, vp.VersionSelect).options[0].value == "25"
        await child(view, vp.PageButton, "◀ Previous").callback(interaction)
        assert view.page == 0


class TestCommands:
    @pytest.fixture
    def cog(self):
        bot = MagicMock(
            radarr=AsyncMock(spec=RadarrClient), sonarr=AsyncMock(spec=SonarrClient), replacer=AsyncMock(spec=Replacer)
        )
        bot.replacer.releases_to_avoid.return_value = {}
        bot.sonarr.search_series.return_value = [SeriesResult(title="S", tvdbId=5)]
        bot.sonarr.get_series_by_tvdb_or_tmdb.return_value = {"id": 8, "title": "Show"}
        bot.sonarr.get_episode_list.return_value = [
            {"id": 80, "seasonNumber": 1, "episodeNumber": 1},
            {"id": 81, "seasonNumber": 1, "episodeNumber": 2},
        ]
        return b.ContentCommands(bot)

    async def movie(self, cog, interaction):
        await b.ContentCommands.movie_versions.callback(cog, interaction, "m")
        return interaction.followup.send.call_args

    async def series(self, cog, interaction, *args):
        await b.ContentCommands.series_versions.callback(cog, interaction, "s", *args)
        return interaction.followup.send.call_args

    async def test_movie_finds_the_one_in_the_library(self, cog, interaction):
        radarr = cog.bot.radarr
        radarr.search_movies.return_value = [MovieResult(title="A", tmdbId=1), MovieResult(title="B", tmdbId=2)]
        radarr.get_movie_by_tmdb.side_effect = [
            None,
            {"id": 7, "title": "B", "year": 2024, "movieFile": {"id": 70, "size": 2e9, "quality": {"quality": {"name": "DVD"}}}},
        ]
        radarr.get_releases.return_value = [release()]
        call = await self.movie(cog, interaction)
        radarr.get_releases.assert_awaited_once_with(7)
        assert "You have: DVD, 2.0 GB" in call.args[0]
        assert call.kwargs["view"].service is radarr

    async def test_replacing_a_movie(self, cog, interaction):
        radarr = cog.bot.radarr
        radarr.search_movies.return_value = [MovieResult(title="B", tmdbId=2)]
        radarr.get_movie_by_tmdb.return_value = {
            "id": 7, "title": "B", "year": 2024, "movieFile": {"id": 70, "quality": {}, "size": 1}
        }
        radarr.get_releases.return_value = [release(1), release(2)]
        cog.bot.replacer.releases_to_avoid.return_value = {release(1)["title"]: "This is the version you have now"}
        view = (await self.movie(cog, interaction)).kwargs["view"]
        await child(view, vp.PickForMeButton).callback(interaction)
        assert view.releases[view.selected]["title"] == release(2)["title"]  # not the current one
        cog.bot.replacer.start.assert_not_called()
        button = child(view, vp.GrabButton)
        assert button.label == "Replace my copy"
        await button.callback(interaction)
        kwargs = cog.bot.replacer.start.call_args.kwargs
        assert (kwargs["service"], kwargs["item_id"], kwargs["files"]) == ("radarr", 7, {7: 70})
        radarr.post_release.assert_not_called()

    async def test_picking_before_there_is_a_copy(self, cog, interaction):
        radarr = cog.bot.radarr
        radarr.search_movies.return_value = [MovieResult(title="B", tmdbId=2)]
        radarr.get_movie_by_tmdb.return_value = {"id": 7, "title": "B", "year": 2024}
        radarr.get_releases.return_value = [release(1)]
        view = (await self.movie(cog, interaction)).kwargs["view"]
        await child(view, vp.PickForMeButton).callback(interaction)
        button = child(view, vp.GrabButton)
        assert button.label == "Grab this version"
        await button.callback(interaction)
        assert cog.bot.replacer.start.call_args.kwargs["files"] == {7: 0}
        assert "when it is ready" in interaction.edit_original_response.call_args.kwargs["content"]

    async def test_current_version_is_recognised_without_history(self, cog, interaction):
        radarr = cog.bot.radarr
        radarr.search_movies.return_value = [MovieResult(title="B", tmdbId=2)]
        same = release(1)
        radarr.get_movie_by_tmdb.return_value = {
            "id": 7, "title": "B", "year": 2024,
            "movieFile": {"id": 70, "quality": same["quality"], "size": same["size"] * 0.99},
        }
        radarr.get_releases.return_value = [same, release(2, size=8_000_000_000)]
        view = (await self.movie(cog, interaction)).kwargs["view"]
        assert vp.concerns(view.releases[0]) == []
        assert vp.concerns(view.releases[1]) == ["This looks like the version you have now"]

    async def test_replacing_a_season(self, cog, interaction):
        sonarr = cog.bot.sonarr
        sonarr.get_episode_list.return_value = [
            {"id": 80, "seasonNumber": 1, "episodeNumber": 1, "episodeFileId": 500},
            {"id": 81, "seasonNumber": 1, "episodeNumber": 2, "episodeFileId": 0},
        ]
        sonarr.get_releases_for_season.return_value = [release()]
        call = await self.series(cog, interaction, 1)
        assert "1 of 2 episode(s)" in call.args[0]
        await call.kwargs["view"].replace(interaction, release())
        kwargs = cog.bot.replacer.start.call_args.kwargs
        assert (kwargs["files"], kwargs["season"]) == ({80: 500, 81: 0}, 1)

    async def test_bad_version_button_uses_the_latest_file(self, cog, interaction):
        cog.show_movie_versions = AsyncMock()
        cog.bot.radarr.get_movie_by_id.return_value = {"id": 7, "movieFile": {"id": 71}}
        view = b.BadVersionView(cog, {"id": 7, "movieFile": {"id": 70}})
        await view.children[0].callback(interaction)
        assert cog.show_movie_versions.call_args.args[1]["movieFile"]["id"] == 71

    async def test_movie_not_added_or_no_versions(self, cog, interaction):
        radarr = cog.bot.radarr
        radarr.search_movies.return_value = [MovieResult(title="A", tmdbId=1)]
        radarr.get_movie_by_tmdb.return_value = None
        assert "/movie_add" in (await self.movie(cog, interaction)).args[0]
        radarr.get_movie_by_tmdb.return_value = {"id": 7, "title": "A", "year": 2024}
        radarr.get_releases.return_value = []
        assert "No versions" in (await self.movie(cog, interaction)).args[0]

    async def test_series_season_and_episode(self, cog, interaction):
        sonarr = cog.bot.sonarr
        sonarr.get_releases_for_season.return_value = [release()]
        sonarr.get_releases_for_episode.return_value = [release()]
        assert "season 1" in (await self.series(cog, interaction, 1)).args[0]
        sonarr.get_releases_for_season.assert_awaited_once_with(8, 1)
        assert "S01E02" in (await self.series(cog, interaction, 1, 2)).args[0]
        sonarr.get_releases_for_episode.assert_awaited_once_with(81)

    async def test_series_errors(self, cog, interaction):
        assert "no such season" in (await self.series(cog, interaction, 9)).args[0]
        cog.bot.sonarr.get_series_by_tvdb_or_tmdb.return_value = None
        assert "/series_add" in (await self.series(cog, interaction, 1)).args[0]
        cog.bot.sonarr = None
        await self.series(cog, interaction, 1)
        interaction.response.send_message.assert_awaited_once()


async def test_sonarr_release_searches():
    seen = []

    def handler(request):
        seen.append(dict(request.url.params))
        return httpx.Response(200, json=[{"guid": "g"}])

    client = SonarrClient("http://host", "key")
    await client.close()
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    assert await client.get_releases_for_season(8, 1) == [{"guid": "g"}]
    await client.get_releases_for_episode(81)
    assert seen == [{"seriesId": "8", "seasonNumber": "1"}, {"episodeId": "81"}]
    await client.close()
