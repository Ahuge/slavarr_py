"""Tests for the Discord flows, with Radarr, Sonarr and Discord mocked."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import httpx
import pytest

import discord_app.discord_bot as b
from discord_app.ui import GENERIC_ERROR
from discord_app.version_picker import GrabButton
from discord_app.services.radarr import MovieResult, RadarrClient
from discord_app.services.sonarr import SeriesResult, SonarrClient

PROFILES = [{"id": 4, "name": "HD-1080p"}]
SEASONS = [{"seasonNumber": 1, "monitored": False}, {"seasonNumber": 2, "monitored": False}]


@pytest.fixture
def bot(sample_settings):
    bot = b.SlavarrBot(sample_settings)
    bot.radarr = AsyncMock(spec=RadarrClient)
    bot.radarr.summarize_queue_progress = RadarrClient.summarize_queue_progress
    bot.radarr.get_queue.return_value = []
    bot.radarr.add_movie.return_value = {"id": 1, "title": "Movie"}
    bot.sonarr = AsyncMock(spec=SonarrClient)
    bot.sonarr.summarize_series_progress = SonarrClient.summarize_series_progress
    bot.sonarr.summarize_queue_for_series = SonarrClient.summarize_queue_for_series
    bot.sonarr.build_monitored_seasons = lambda seasons, selected: [
        {**s, "monitored": s["seasonNumber"] in selected} for s in seasons
    ]
    bot.sonarr.get_queue.return_value = []
    bot.sonarr.add_series.return_value = {"id": 1, "title": "Show"}
    return bot


@pytest.fixture
def interaction(bot):
    i = MagicMock()
    i.client = bot
    i.response.defer = AsyncMock()
    i.response.send_message = AsyncMock()
    i.followup.send = AsyncMock(return_value=SimpleNamespace(id=99))
    i.followup.edit_message = AsyncMock()
    i.edit_original_response = AsyncMock()
    return i


@pytest.fixture(autouse=True)
def no_background_tracking():
    with patch.object(b.TrackView, "start_auto_update", AsyncMock()):
        yield


async def choose(select, interaction, *values):
    with patch.object(type(select), "values", list(values)):
        await select.callback(interaction)


def child(view, cls):
    return next(c for c in view.children if isinstance(c, cls))


def sent(interaction):
    return " | ".join(
        str(c.args[0] if c.args else c.kwargs.get("content"))
        for c in interaction.followup.send.call_args_list
    )


def http_error():
    return httpx.ConnectError("down")


def assert_discord_accepts(view):
    """Check Discord's limits, which the library does not enforce."""
    for row in view.to_components():
        for comp in row["components"]:
            options = comp.get("options")
            if options is not None:
                assert 1 <= len(options) <= 25
                assert comp["max_values"] <= len(options)
                assert all(1 <= len(o["value"]) <= 100 for o in options)
                assert len({o["value"] for o in options}) == len(options)


class TestAddMovie:
    @pytest.mark.parametrize("choice,folder", [(None, "/movies"), ("regular", "/movies"), ("family", "/kidsmovies")])
    async def test_library_choice_sets_folder(self, bot, interaction, choice, folder):
        view = b.MovieContentTypeView(9, PROFILES)
        if choice:
            await choose(child(view, b.ContentTypeSelect), interaction, choice)
        with patch.object(b, "maybe_offer_release_picker_for_movie", AsyncMock()):
            await choose(child(view, b.QualitySelect), interaction, "4|HD-1080p")
        kwargs = bot.radarr.add_movie.call_args.kwargs
        assert kwargs["root_folder_path"] == folder
        assert kwargs["quality_profile_id"] == 4

    async def test_failure_is_reported(self, bot, interaction):
        bot.radarr.add_movie.side_effect = http_error()
        view = b.MovieContentTypeView(9, PROFILES)
        await choose(child(view, b.QualitySelect), interaction, "4|HD-1080p")
        assert "Add failed" in sent(interaction)

    async def test_existing_movie_is_not_added(self, bot, interaction):
        view = b.MovieSelectView([MovieResult(title="M", tmdbId=9)], {9})
        await view.add_selected(interaction, 9)
        assert "already in Radarr" in sent(interaction)
        bot.radarr.list_quality_profiles.assert_not_called()


class TestAddSeries:
    def wizard(self, existing_id=None, seasons=SEASONS):
        return b.SeriesAddWizardView(1, 2, PROFILES, seasons, {}, existing_id, existing_id is None)

    async def fill(self, view, interaction, content="regular", seasons=("1",)):
        await choose(child(view, b.ContentTypeSelect), interaction, content)
        await choose(child(view, b.SeriesQualitySelect), interaction, "4|HD-1080p")
        if seasons:
            await choose(child(view, b.SeasonMultiSelect), interaction, *seasons)
        await child(view, b.ConfirmSeriesAddButton).callback(interaction)

    @pytest.mark.parametrize("content,folder", [("regular", "/tv"), ("family", "/kidstv")])
    async def test_adds_with_folder_and_seasons(self, bot, interaction, content, folder):
        await self.fill(self.wizard(), interaction, content, ("2",))
        kwargs = bot.sonarr.add_series.call_args.kwargs
        assert kwargs["root_folder_path"] == folder
        assert [s["monitored"] for s in kwargs["seasons_override"]] == [False, True]

    async def test_requires_quality(self, bot, interaction):
        await child(self.wizard(), b.ConfirmSeriesAddButton).callback(interaction)
        assert "quality profile first" in sent(interaction)
        bot.sonarr.add_series.assert_not_called()

    async def test_requires_a_season_so_existing_ones_are_not_unmonitored(self, bot, interaction):
        await self.fill(self.wizard(existing_id=7), interaction, seasons=())
        assert "at least one season" in sent(interaction)
        bot.sonarr.update_series.assert_not_called()

    async def test_update_existing(self, bot, interaction):
        bot.sonarr.get_series_by_id.return_value = {"id": 7, "seasons": SEASONS}
        await self.fill(self.wizard(existing_id=7), interaction, "family", ("1", "2"))
        assert bot.sonarr.season_search.await_count == 2
        assert "✅ Series updated" in sent(interaction)
        assert "folder was not changed" in sent(interaction)

    async def test_update_leaves_other_seasons_alone(self, bot, interaction):
        seasons = [{"seasonNumber": n, "monitored": n < 30} for n in range(1, 32)]
        bot.sonarr.get_series_by_id.return_value = {"id": 7, "seasons": seasons}
        await self.fill(self.wizard(existing_id=7, seasons=seasons), interaction, seasons=("30",))
        updated = bot.sonarr.update_series.call_args.args[0]["seasons"]
        assert [s["seasonNumber"] for s in updated if s["monitored"]] == list(range(1, 31))

    async def test_failed_season_search_is_reported(self, bot, interaction):
        bot.sonarr.get_series_by_id.return_value = {"id": 7}
        bot.sonarr.season_search.side_effect = [None, http_error()]
        await self.fill(self.wizard(existing_id=7), interaction, seasons=("1", "2"))
        assert "could not be started for: S2" in sent(interaction)
        assert "✅ Series updated" not in sent(interaction)

    @pytest.mark.parametrize("count", [0, 3, 40])
    async def test_menus_fit_discord_limits(self, count):
        view = self.wizard(seasons=[{"seasonNumber": n} for n in range(count)])
        assert_discord_accepts(view)
        if count == 40:
            assert child(view, b.SeasonMultiSelect).options[-1].value == "39"


class TestReleasePicker:
    def release(self, n, quality="WEBDL-720p"):
        return {
            "guid": f"https://indexer.example/{n}/" + "x" * 200,
            "indexerId": n,
            "indexer": "Example",
            "size": 2_000_000_000,
            "quality": {"quality": {"name": quality}},
        }

    NO = {"rejections": ["Not enough seeders: 0. Minimum seeders: 1"]}

    @pytest.mark.parametrize("rejections", [[], ["Release in queue is of equal or higher preference: WEBDL-1080p v1"]])
    async def test_not_offered_when_radarr_finds_one(self, bot, interaction, rejections):
        bot.radarr.get_releases.return_value = [self.release(1) | self.NO, self.release(2) | {"rejections": rejections}]
        await b.maybe_offer_release_picker_for_movie(interaction, 1, "HD - 720p/1080p")
        assert "will download by itself" in sent(interaction)
        assert "view" not in interaction.followup.send.call_args.kwargs

    async def test_not_offered_while_downloading(self, bot, interaction):
        bot.radarr.get_releases.return_value = [self.release(1) | self.NO]
        bot.radarr.get_queue.return_value = [{"movieId": 1}]
        await b.maybe_offer_release_picker_for_movie(interaction, 1, "HD-1080p")
        assert "will download by itself" in sent(interaction)

    async def test_offered_when_radarr_wants_nothing(self, bot, interaction):
        bot.radarr.get_releases.return_value = [self.release(1) | self.NO]
        bot.radarr.get_queue.return_value = [{"movieId": 2}]
        bot.replacer.start = AsyncMock()
        await b.maybe_offer_release_picker_for_movie(interaction, 1, "HD-1080p", title="Movie")
        view = interaction.followup.send.call_args.kwargs["view"]
        assert child(view, GrabButton).label == "Grab this version"  # nothing to replace yet
        await view.replace(interaction, view.releases[0])
        kwargs = bot.replacer.start.call_args.kwargs
        assert (kwargs["title"], kwargs["files"]) == ("Movie", {1: 0})

    async def test_lookup_failure_falls_back_to_search(self, bot, interaction):
        bot.radarr.get_releases.side_effect = http_error()
        await b.maybe_offer_release_picker_for_movie(interaction, 1, "HD-1080p")
        bot.radarr.trigger_movie_search.assert_awaited_once_with(1)

    async def test_series_picker(self, bot, interaction):
        await b.maybe_offer_release_picker_for_series(interaction, 1, None, "HD-1080p")
        assert "No missing aired episodes" in sent(interaction)
        episode = {"id": 3, "seasonNumber": 1}
        bot.sonarr.get_episode_list.return_value = [episode, {"id": 4, "seasonNumber": 1}, {"id": 5, "seasonNumber": 2}]
        bot.sonarr.get_releases_for_episode.return_value = [self.release(1) | self.NO]
        bot.replacer.start = AsyncMock()
        await b.maybe_offer_release_picker_for_series(interaction, 1, episode, "HD-1080p")
        view = interaction.followup.send.call_args.kwargs["view"]
        await view.replace(interaction, view.releases[0])
        assert bot.replacer.start.call_args.kwargs["files"] == {3: 0, 4: 0}
        bot.sonarr.get_episode_list.side_effect = http_error()
        await b.maybe_offer_release_picker_for_series(interaction, 1, episode, "HD-1080p")
        view = interaction.followup.send.call_args.kwargs["view"]
        await view.replace(interaction, view.releases[0])
        assert bot.replacer.start.call_args.kwargs["files"] == {3: 0}
        bot.sonarr.get_releases_for_episode.return_value = [self.release(1)]
        await b.maybe_offer_release_picker_for_series(interaction, 1, episode, "HD-1080p")
        assert "will download by themselves" in sent(interaction)


class TestEmbeds:
    async def test_movie_progress_uses_remaining_size(self, bot):
        bot.radarr.get_movie_by_id.return_value = {"title": "M", "year": 2024}
        bot.radarr.get_queue.return_value = [{"movieId": 1, "size": 100, "sizeleft": 75, "timeleft": "01:00"}]
        embed, done = await b._render_movie_embed(bot, 1)
        assert not done
        assert "25.0%" in next(f.value for f in embed.fields if f.name == "Progress")

    async def test_movie_done_and_missing(self, bot):
        bot.radarr.get_movie_by_id.return_value = {"title": "M", "year": 2024, "movieFile": {"id": 1}}
        assert (await b._render_movie_embed(bot, 1))[1] is True
        bot.radarr.get_movie_by_id.return_value = None
        embed, done = await b._render_movie_embed(bot, 1)
        assert done and "not found" in embed.description

    async def test_missing_series_is_an_embed(self, bot):
        bot.sonarr.get_series_by_id.return_value = None
        embed, done = await b._render_series_embed(bot, 1)
        assert isinstance(embed, discord.Embed) and done

    async def test_transmission_failure_does_not_break_progress(self, bot):
        bot.transmission = AsyncMock()
        bot.transmission.get_by_hash.side_effect = http_error()
        bot.sonarr.get_series_by_id.return_value = {
            "title": "S",
            "statistics": {"episodeFileCount": 1, "totalEpisodeCount": 4, "percentOfEpisodes": 25.0},
        }
        bot.sonarr.get_queue.return_value = [{"seriesId": 1, "downloadId": "abc"}]
        embed, done = await b._render_series_embed(bot, 1)
        assert not done
        assert any("Downloading" in f.value for f in embed.fields)


class TestTracking:
    def view(self, *results):
        view = b.TrackMovieView(1)
        view._message_id = 99
        view.render = AsyncMock(side_effect=results)
        return view

    async def test_recovers_from_a_failed_request(self, interaction):
        view = self.view(http_error(), ("embed", False), ("embed", True))
        await view._auto_update(interaction, 0, 10)
        assert view.render.await_count == 3
        assert interaction.followup.edit_message.await_count == 2

    async def test_gives_up_and_tells_the_user(self, interaction):
        view = self.view(*[http_error() for _ in range(5)])
        await view._auto_update(interaction, 0, 30)
        last = interaction.followup.edit_message.call_args.kwargs["content"]
        assert "repeated errors" in last and "/movie_status" in last
        assert all(c.disabled for c in view.children)

    async def test_announces_the_time_limit(self, interaction):
        await self.view(("embed", False), ("embed", False))._auto_update(interaction, 0, 2)
        assert "have ended" in interaction.followup.edit_message.call_args.kwargs["content"]

    async def test_stops_when_message_is_deleted(self, interaction):
        gone = discord.NotFound(MagicMock(status=404, reason="gone"), "gone")
        interaction.followup.edit_message.side_effect = gone
        view = self.view(("embed", False), ("embed", False))
        await view._auto_update(interaction, 0, 10)
        assert view.render.await_count == 1

    async def test_stop_button(self, interaction):
        view = self.view(("embed", False))
        await child(view, b.StopTrackingButton).callback(interaction)
        await view._auto_update(interaction, 0, 10)
        view.render.assert_not_called()

    async def test_refresh_button(self, interaction):
        view = self.view(("embed", False))
        await child(view, b.RefreshButton).callback(interaction)
        interaction.response.defer.assert_awaited_once_with()
        assert interaction.edit_original_response.call_args.kwargs["embed"] == "embed"


class TestErrorsReachTheUser:
    @pytest.mark.parametrize("responded", [True, False])
    async def test_view_errors(self, interaction, responded):
        interaction.response.is_done = MagicMock(return_value=responded)
        await b.SafeView().on_error(interaction, http_error(), MagicMock())
        target = interaction.followup.send if responded else interaction.response.send_message
        target.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)

    async def test_command_errors(self, bot, interaction):
        assert bot.tree.on_error == bot.on_command_failure
        interaction.response.is_done = MagicMock(return_value=True)
        await bot.tree.on_error(interaction, discord.app_commands.AppCommandError("x"))
        interaction.followup.send.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)

    def test_every_view_is_safe(self):
        views = [v for v in vars(b).values() if isinstance(v, type) and issubclass(v, discord.ui.View)]
        assert views and all(issubclass(v, b.SafeView) for v in views)


class TestCommands:
    async def test_movie_add_survives_a_failed_existence_check(self, bot, interaction):
        bot.radarr.search_movies.return_value = [MovieResult(title="M", year=2024, tmdbId=9)]
        bot.radarr.get_existing_by_tmdb.side_effect = http_error()
        await b.ContentCommands.movie_add.callback(b.ContentCommands(bot), interaction, "m")
        assert "Pick a result" in sent(interaction)

    async def test_movie_add_search_failure(self, bot, interaction):
        bot.radarr.search_movies.side_effect = http_error()
        await b.ContentCommands.movie_add.callback(b.ContentCommands(bot), interaction, "m")
        assert "Search failed" in sent(interaction)

    async def test_movie_status_shows_progress(self, bot, interaction):
        bot.radarr.search_movies.return_value = [MovieResult(title="M", tmdbId=9)]
        bot.radarr.get_movie_by_tmdb.return_value = {"id": 1, "title": "M", "year": 2024}
        bot.radarr.get_queue.return_value = [{"movieId": 1, "size": 100, "sizeleft": 40, "status": "downloading"}]
        await b.ContentCommands.movie_status.callback(b.ContentCommands(bot), interaction, "m")
        embed = interaction.followup.send.call_args.kwargs["embed"]
        assert any("60.0%" in f.value for f in embed.fields)


class TestSeriesCommands:
    @pytest.fixture(autouse=True)
    def show(self, bot):
        bot.sonarr.search_series.return_value = [SeriesResult(title="Show", year=2020, tvdbId=5, tmdbId=6)]
        bot.sonarr.get_series_by_tvdb_or_tmdb.return_value = {
            "id": 8, "title": "Show", "seasons": SEASONS,
            "statistics": {"episodeFileCount": 1, "totalEpisodeCount": 4, "percentOfEpisodes": 25.0},
        }

    async def run(self, bot, interaction, command):
        await command.callback(b.ContentCommands(bot), interaction, "show")
        return interaction.followup.send.call_args

    @pytest.mark.parametrize("in_sonarr,in_plex", [(True, True), (True, False), (False, True)])
    async def test_ticked_only_when_in_sonarr_and_plex(self, bot, interaction, in_sonarr, in_plex):
        bot.sonarr.get_existing_by_ids.return_value = {"id": 8} if in_sonarr else None
        bot.plex = AsyncMock()
        bot.plex.series_exists.return_value = in_plex
        view = (await self.run(bot, interaction, b.ContentCommands.series_add)).kwargs["view"]
        label = child(view, b.SeriesSelect).options[0].label
        assert label.startswith("✅") is (in_sonarr and in_plex)

    async def test_choosing_a_show_opens_the_wizard(self, bot, interaction):
        bot.sonarr.list_quality_profiles.return_value = PROFILES
        bot.sonarr.season_file_counts.return_value = {1: {"total": 2, "have": 2}, 2: {"total": 2, "have": 1}}
        view = (await self.run(bot, interaction, b.ContentCommands.series_add)).kwargs["view"]
        await choose(child(view, b.SeriesSelect), interaction, "tvdb:5|tmdb:6")
        wizard = interaction.followup.send.call_args.kwargs["view"]
        assert wizard.existing_id == 8
        labels = [o.label for o in child(wizard, b.SeasonMultiSelect).options]
        assert "✅" in labels[0] and "➖" in labels[1]

    async def test_status(self, bot, interaction):
        bot.sonarr.get_queue.return_value = [
            {"seriesId": 8, "downloadId": "H", "size": 100, "sizeleft": 25, "status": "downloading", "timeleft": "00:10"}
        ]
        bot.transmission = AsyncMock()
        bot.transmission.get_by_hash.return_value = {"percentDone": 0.75}
        bot.transmission.human_status = lambda t: "downloading"
        embed = (await self.run(bot, interaction, b.ContentCommands.series_status)).kwargs["embed"]
        values = {f.name: f.value for f in embed.fields}
        assert values["Progress"] == "1/4 episodes (25.0%)"
        assert "75.0%" in values["Queue"] and values["Transmission"].startswith("downloading | 75.0%")

    @pytest.mark.parametrize("command", ["series_add", "series_status"])
    async def test_nothing_found_failed_or_not_configured(self, bot, interaction, command):
        command = getattr(b.ContentCommands, command)
        bot.sonarr.search_series.return_value = []
        assert "No series found" in (await self.run(bot, interaction, command)).args[0]
        bot.sonarr.search_series.side_effect = http_error()
        assert "failed" in (await self.run(bot, interaction, command)).args[0].lower()
        bot.sonarr = None
        await self.run(bot, interaction, command)
        assert "not configured" in interaction.response.send_message.call_args.args[0]

    async def test_status_of_an_unknown_show(self, bot, interaction):
        bot.sonarr.get_series_by_tvdb_or_tmdb.return_value = None
        assert "Not in Sonarr" in (await self.run(bot, interaction, b.ContentCommands.series_status)).args[0]


class TestMovieStatus:
    async def run(self, bot, interaction):
        await b.ContentCommands.movie_status.callback(b.ContentCommands(bot), interaction, "m")
        return interaction.followup.send.call_args

    async def test_downloaded_movie_offers_a_replacement(self, bot, interaction):
        bot.radarr.search_movies.return_value = [MovieResult(title="M", tmdbId=9)]
        bot.radarr.get_movie_by_tmdb.return_value = {"id": 1, "title": "M", "year": 2024, "movieFile": {"id": 70}}
        assert isinstance((await self.run(bot, interaction)).kwargs["view"], b.BadVersionView)

    async def test_missing_or_failed(self, bot, interaction):
        bot.radarr.search_movies.return_value = []
        assert "No movies found" in (await self.run(bot, interaction)).args[0]
        bot.radarr.search_movies.return_value = [MovieResult(title="M", tmdbId=9)]
        bot.radarr.get_movie_by_tmdb.return_value = None
        assert "Not in Radarr" in (await self.run(bot, interaction)).args[0]
        bot.radarr.search_movies.side_effect = http_error()
        assert "failed" in (await self.run(bot, interaction)).args[0]


class TestConnectionState:
    async def test_tracks_discord_connection(self, bot):
        assert not bot.discord_connected
        await bot.on_ready()
        assert bot.discord_connected
        await bot.on_disconnect()
        assert not bot.discord_connected
        await bot.on_resumed()
        assert bot.discord_connected

    async def test_close_closes_every_service(self, bot):
        bot.plex, bot.transmission = AsyncMock(), AsyncMock()
        with patch.object(b.commands.Bot, "close", AsyncMock()):
            await bot.close()
        for service in (bot.radarr, bot.sonarr, bot.plex, bot.transmission):
            service.close.assert_awaited_once()


class TestReadyMessages:
    """What people add is remembered, so they can be told when it's ready."""

    @pytest.fixture(autouse=True)
    def user(self, interaction):
        interaction.user.id = 5

    def waiting(self, bot):
        with bot.Session() as session:
            return [(r.user_id, r.service, r.item_id, r.season) for r in bot.requests._active(session)]

    async def test_movie(self, bot, interaction):
        view = b.MovieContentTypeView(9, PROFILES)
        with patch.object(b, "maybe_offer_release_picker_for_movie", AsyncMock()):
            await choose(child(view, b.QualitySelect), interaction, "4|HD-1080p")
        assert self.waiting(bot) == [(5, "radarr", 1, None)]
        assert b.WILL_MESSAGE in sent(interaction)

    @pytest.mark.parametrize("have", [True, False])
    async def test_movie_someone_else_added(self, bot, interaction, have):
        bot.radarr.get_movie_by_tmdb.return_value = {"id": 1, "title": "M", "hasFile": have}
        await b.MovieSelectView([MovieResult(title="M", tmdbId=9)], {9}).add_selected(interaction, 9)
        assert (b.WILL_MESSAGE in sent(interaction)) is not have
        assert len(self.waiting(bot)) == (0 if have else 1)

    async def test_new_series(self, bot, interaction):
        await TestAddSeries().fill(TestAddSeries().wizard(), interaction, seasons=("2",))
        assert self.waiting(bot) == [(5, "sonarr", 1, 2)]
        assert b.WILL_MESSAGE in sent(interaction)

    async def test_existing_series(self, bot, interaction):
        bot.sonarr.get_series_by_id.return_value = {"id": 7, "title": "Show", "seasons": SEASONS}
        bot.sonarr.get_episode_list.return_value = [{"seasonNumber": 1, "episodeNumber": 1, "hasFile": True}]
        await TestAddSeries().fill(TestAddSeries().wizard(existing_id=7), interaction, seasons=("1", "2"))
        assert self.waiting(bot) == [(5, "sonarr", 7, 2)]
        assert b.WILL_MESSAGE in sent(interaction)
