import asyncio
import logging
import discord
from discord import app_commands
from discord.ext import commands, tasks
from discord_app.about import Announcer, help_embed, welcome
from discord_app.config import Settings
from discord_app.db import init_engine, make_session_factory, User
from discord_app.services.radarr import RadarrClient, MovieResult
from discord_app.services.github import GitHubClient
from discord_app.services.plex import PlexClient
from discord_app.services.sonarr import SonarrClient, SeriesResult

from discord_app.services.transmission import TransmissionClient
from discord_app.feedback import FeedbackModal, FeedbackSender
from discord_app.optimizer import Optimizer, OptimizeView, details_embed
from discord_app.replacer import Replacer
from discord_app.stuck import StuckWatcher
from discord_app.request_tracker import RequestTracker
from discord_app.ui import SafeView, report_error
from discord_app.version_picker import VersionPickerView, is_wanted, looks_like, quality_name, size_text

log = logging.getLogger(__name__)

class SlavarrBot(commands.Bot):
    def __init__(self, settings: Settings, **kwargs):
        intents = discord.Intents.default()
        intents.members = True  # to welcome new members; must also be on in the Developer Portal
        super().__init__(command_prefix="!", intents=intents, **kwargs)
        self.settings = settings
        self.radarr = RadarrClient(settings.radarr_url, settings.radarr_api_key)
        self.plex = (
            PlexClient(
                settings.plex_url,
                settings.plex_token,
                settings.plex_movies_section_id,
                settings.plex_shows_section_id,
            )
            if getattr(settings, "plex_url", None)
            and getattr(settings, "plex_token", None)
            else None
        )
        self.sonarr = (
            SonarrClient(settings.sonarr_url, settings.sonarr_api_key)
            if getattr(settings, "sonarr_url", None)
            else None
        )
        self.transmission = None
        if settings.transmission_url:
            self.transmission = TransmissionClient(
                settings.transmission_url,
                settings.transmission_user,
                settings.transmission_password,
            )
        self.engine = init_engine(settings.db_path)
        self.Session = make_session_factory(self.engine)
        self.replacer = Replacer(self)
        self.optimizer = Optimizer(self)
        self.requests = RequestTracker(self)
        self.stuck = StuckWatcher(self)
        self.announcer = Announcer(self)
        self.github = (
            GitHubClient(settings.github_token, settings.github_repo)
            if settings.github_token and settings.github_repo
            else None
        )
        self.feedback = FeedbackSender(self.github) if self.github else None
        self.discord_connected = False
        self.tree.error(self.on_command_failure)

    async def on_command_failure(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ):
        log.error("Slash command failed", exc_info=error)
        await report_error(interaction)

    async def notify(self, user_id: int, message: str) -> bool:
        """Send a direct message, if the user allows them. Returns whether it was sent."""
        try:
            user = self.get_user(user_id) or await self.fetch_user(user_id)
            await user.send(message)
            return True
        except discord.HTTPException as e:
            log.warning("Could not send a direct message: %s", e)
            return False

    async def on_ready(self):
        self.discord_connected = True
        await self.announcer.run()

    async def on_member_join(self, member: discord.Member):
        await welcome(member)

    async def on_resumed(self):
        self.discord_connected = True

    async def on_disconnect(self):
        self.discord_connected = False

    @tasks.loop(minutes=1)
    async def replacement_loop(self):
        try:
            await self.replacer.tick()
        except Exception:
            log.exception("Replacement check failed")

    @replacement_loop.before_loop
    async def before_replacement_loop(self):
        await self.wait_until_ready()

    @tasks.loop(minutes=1)
    async def optimize_loop(self):
        try:
            await self.optimizer.tick()
        except Exception as e:
            log.warning("Optimize check failed: %r", e)

    @optimize_loop.before_loop
    async def before_optimize_loop(self):
        await self.wait_until_ready()

    @tasks.loop(minutes=5)
    async def request_loop(self):
        try:
            await self.requests.tick()
        except Exception:
            log.exception("Request check failed")

    @request_loop.before_loop
    async def before_request_loop(self):
        await self.wait_until_ready()

    @tasks.loop(minutes=30)
    async def stuck_loop(self):
        try:
            await self.stuck.tick()
        except Exception:
            log.exception("Stuck download check failed")

    @stuck_loop.before_loop
    async def before_stuck_loop(self):
        await self.wait_until_ready()

    async def setup_hook(self):
        self.replacement_loop.start()
        if self.settings.owner_discord_id:
            self.stuck_loop.start()
        self.request_loop.start()
        if self.plex:
            self.optimize_loop.start()
        # register slash commands globally
        await self.tree.sync()
        # Log invite URL
        perms = discord.Permissions(permissions=self.settings.invite_permissions)
        invite = discord.utils.oauth_url(
            client_id=self.settings.discord_client_id,
            scopes=("bot", "applications.commands"),
            permissions=perms,
        )
        log.info("Invite the bot using: %s", invite)

    async def close(self):
        self.discord_connected = False
        self.replacement_loop.cancel()
        self.optimize_loop.cancel()
        self.request_loop.cancel()
        self.stuck_loop.cancel()
        for service in (self.radarr, self.sonarr, self.plex, self.transmission, self.github):
            if service:
                await service.close()
        await super().close()


bot: SlavarrBot | None = None

WILL_MESSAGE = "I'll message you when it's ready to watch."

# ===== Movie Flow =====


class MovieSelect(discord.ui.Select):
    def __init__(self, results: list[MovieResult], already: set[int]):
        options = []
        for r in results[:25]:
            if not r.tmdbId:
                continue
            label = f"{r.title} ({r.year})" if r.year else r.title
            description = (r.overview or "")[:90]
            # Mark existing items in label
            if r.tmdbId in already:
                label = f"✅ {label}"
                description = "Already in Radarr/Plex"
            options.append(
                discord.SelectOption(
                    label=label[:100], value=str(r.tmdbId), description=description
                )
            )
        super().__init__(
            placeholder="Select a movie to add…",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        tmdb_id = int(self.values[0])
        view: MovieSelectView = self.view  # type: ignore
        await view.add_selected(interaction, tmdb_id)


class MovieSelectView(SafeView):
    def __init__(
        self,
        results: list[MovieResult],
        already: set[int],
        monitored: bool = True,
        timeout: float | None = 60.0,
    ):
        super().__init__(timeout=timeout)
        self.results = results
        self.already = already
        self.monitored = monitored
        self.add_item(MovieSelect(results, already))

    async def add_selected(self, interaction: discord.Interaction, tmdb_id: int):
        assert isinstance(interaction.client, SlavarrBot)
        bot: SlavarrBot = interaction.client
        await interaction.response.defer(thinking=True, ephemeral=True)
        if tmdb_id in self.already:
            text = "ℹ️ That movie is already in Radarr."
            try:
                movie = await bot.radarr.get_movie_by_tmdb(tmdb_id)
            except Exception as e:
                log.warning("Movie lookup failed: %r", e)
                movie = None
            if movie and await bot.requests.add_movie(interaction.user.id, movie):
                text += f" It isn't downloaded yet. {WILL_MESSAGE}"
            await interaction.followup.send(text, ephemeral=True)
            return
        # Start content type + quality selection flow
        profiles = await bot.radarr.list_quality_profiles()
        
        # Create a combined view with content type first, then quality
        view = MovieContentTypeView(tmdb_id, profiles)
        await interaction.followup.send(
            "Select content type and quality profile:",
            view=view,
            ephemeral=True
        )


class ContentTypeSelect(discord.ui.Select):
    """Select content type: Regular or Family"""
    def __init__(self, kind: str):
        options = [
            discord.SelectOption(label="Regular", value="regular", emoji="🎬", default=True),
            discord.SelectOption(label="Family", value="family", emoji="👶"),
        ]
        super().__init__(
            placeholder="Regular or Family content?",
            min_values=1,
            max_values=1,
            options=options,
        )
        self.kind = kind

    async def callback(self, interaction: discord.Interaction):
        view: MovieContentTypeView | SeriesContentTypeView = self.view
        view.content_type = self.values[0]
        await interaction.response.defer(ephemeral=True)
        await interaction.followup.send(
            f"Content type set to **{'Regular' if self.values[0] == 'regular' else 'Family'}**. Now pick a quality profile.",
            ephemeral=True
        )


class MovieContentTypeView(SafeView):
    def __init__(self, tmdb_id: int, profiles: list[dict], timeout: float | None = 120.0):
        super().__init__(timeout=timeout)
        self.tmdb_id = tmdb_id
        self.content_type = "regular"  # default
        self.add_item(ContentTypeSelect("movie"))
        self.add_item(QualitySelect(profiles, kind="movie", payload={"tmdb_id": tmdb_id}))


class SeriesContentTypeView(SafeView):
    def __init__(self, tvdb_id: int | None, tmdb_id: int | None, profiles: list[dict], timeout: float | None = 180.0):
        super().__init__(timeout=timeout)
        self.tvdb_id = tvdb_id
        self.tmdb_id = tmdb_id
        self.content_type = "regular"  # default
        self.add_item(ContentTypeSelect("series"))
        self.add_item(SeriesQualitySelect(profiles))


class QualityOnlyMovieView(SafeView):
    def __init__(self, tmdb_id: int, timeout: float | None = 120.0):
        super().__init__(timeout=timeout)
        self.tmdb_id = tmdb_id


# ===== Series Flow =====


class SeriesSelect(discord.ui.Select):
    def __init__(
        self,
        results: list[SeriesResult],
        already_tvdb: set[int],
        already_tmdb: set[int],
    ):
        options = []
        for r in results[:25]:
            id_label = r.tvdbId or r.tmdbId
            if not id_label:
                continue
            label = f"{r.title} ({r.year})" if r.year else r.title
            description = (r.overview or "")[:90]
            exists = (r.tvdbId in already_tvdb) or (
                r.tmdbId in already_tmdb if r.tmdbId else False
            )
            if exists:
                label = f"✅ {label}"
                description = "Already in Sonarr/Plex"
            # value encodes both ids: tvdb:xxx|tmdb:yyy
            value = f"tvdb:{r.tvdbId or 0}|tmdb:{r.tmdbId or 0}"
            options.append(
                discord.SelectOption(
                    label=label[:100], value=value, description=description
                )
            )
        super().__init__(
            placeholder="Select a series to add…",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        raw = self.values[0]
        parts = dict(p.split(":") for p in raw.split("|"))
        tvdb_id = int(parts.get("tvdb", "0"))
        tmdb_id = int(parts.get("tmdb", "0"))
        view: SeriesSelectView = self.view  # type: ignore
        await view.add_selected(
            interaction,
            tvdb_id if tvdb_id > 0 else None,
            tmdb_id if tmdb_id > 0 else None,
        )


class SeriesSelectView(SafeView):
    def __init__(
        self,
        results: list[SeriesResult],
        already_tvdb: set[int],
        already_tmdb: set[int],
        monitored: bool = True,
        timeout: float | None = 60.0,
    ):
        super().__init__(timeout=timeout)
        self.results = results
        self.already_tvdb = already_tvdb
        self.already_tmdb = already_tmdb
        self.monitored = monitored
        self.add_item(SeriesSelect(results, already_tvdb, already_tmdb))

    async def add_selected(
        self, interaction: discord.Interaction, tvdb_id: int | None, tmdb_id: int | None
    ):
        assert isinstance(interaction.client, SlavarrBot)
        bot: SlavarrBot = interaction.client
        await interaction.response.defer(thinking=True, ephemeral=True)
        # Launch the Season + Quality wizard (works for new or existing series)
        profiles = await bot.sonarr.list_quality_profiles()
        # Gather base season list from lookup (for new) and per-season file counts if it already exists
        lookup = await bot.sonarr.series_lookup(tvdb_id, tmdb_id)
        existing = await bot.sonarr.get_series_by_tvdb_or_tmdb(tvdb_id, tmdb_id)
        log.info(f"Series lookup: tvdb={tvdb_id}, tmdb={tmdb_id}, existing_id={existing.get('id') if existing else None}")
        existing_counts = await bot.sonarr.season_file_counts(existing["id"]) if existing and existing.get("id") else {}
        seasons_source = (existing.get("seasons") if existing else (lookup.get("seasons") if lookup else [])) or []
        log.info(f"Seasons source: {[(s.get('seasonNumber'), s.get('monitored')) for s in seasons_source]}")
        is_new = existing is None
        log.info(f"Is new series: {is_new}")
        view = SeriesAddWizardView(tvdb_id, tmdb_id, profiles, seasons_source, existing_counts, existing_id=(existing["id"] if existing else None), is_new_series=is_new)
        await interaction.followup.send("Pick a quality profile and the seasons you want:", view=view, ephemeral=True)


class ContentCommands(commands.Cog):
    def __init__(self, bot: SlavarrBot):
        self.bot = bot

    @app_commands.command(name="movie_add", description="Search Radarr and add a movie")
    @app_commands.describe(query="Movie title to search")
    async def movie_add(self, interaction: discord.Interaction, query: str):
        await interaction.response.defer(thinking=True, ephemeral=True)
        try:
            results = await self.bot.radarr.search_movies(query)
            if not results:
                await interaction.followup.send("No movies found.", ephemeral=True)
                return
            # existence check per result
            already = set()
            plex_already = set()
            # check up to first 10 to keep latency bounded
            for r in results[:10]:
                if r.tmdbId:
                    try:
                        existing = await self.bot.radarr.get_existing_by_tmdb(r.tmdbId)
                        if existing:
                            already.add(r.tmdbId)
                    except Exception as e:
                        log.warning("Radarr existence check failed: %r", e)
                # Plex check
                if self.bot.plex and (r.tmdbId or r.imdbId):
                    try:
                        in_plex = await self.bot.plex.movie_exists(
                            tmdb_id=r.tmdbId,
                            imdb_id=r.imdbId,
                            title=r.title,
                            year=r.year,
                        )
                        if in_plex and r.tmdbId:
                            plex_already.add(r.tmdbId)
                    except Exception as e:
                        log.warning("Plex movie check failed: %s", type(e).__name__)
            # Pass union for label; keep sets separate for messaging if you want later
            union = already.union(plex_already)
            view = MovieSelectView(results, union)
            await interaction.followup.send("Pick a result:", view=view, ephemeral=True)
        except Exception as e:
            log.exception("Search failed: %s", e)
            await interaction.followup.send(
                "Search failed. Check Radarr settings.", ephemeral=True
            )

    @app_commands.command(
        name="series_add", description="Search Sonarr and add a series"
    )
    @app_commands.describe(query="Series title to search")
    async def series_add(self, interaction: discord.Interaction, query: str):
        if not self.bot.sonarr:
            await interaction.response.send_message(
                "Sonarr is not configured.", ephemeral=True
            )
            return
        await interaction.response.defer(thinking=True, ephemeral=True)
        try:
            results = await self.bot.sonarr.search_series(query)
            if not results:
                await interaction.followup.send("No series found.", ephemeral=True)
                return
            # existence checks
            plex_already_tvdb, plex_already_tmdb = set(), set()
            already_tvdb, already_tmdb = set(), set()
            for r in results[:10]:
                tvdb_id = r.tvdbId
                tmdb_id = r.tmdbId
                try:
                    existing = await self.bot.sonarr.get_existing_by_ids(
                        tvdb_id, tmdb_id
                    )
                    if existing:
                        if tvdb_id:
                            already_tvdb.add(tvdb_id)
                        if tmdb_id:
                            already_tmdb.add(tmdb_id)
                except Exception as e:
                    log.warning("Sonarr existence check failed: %r", e)
                # Plex check
                if self.bot.plex and (r.tvdbId or r.tmdbId):
                    try:
                        in_plex_series = await self.bot.plex.series_exists(
                            tvdb_id=r.tvdbId,
                            tmdb_id=r.tmdbId,
                            title=r.title,
                            year=r.year,
                            series_section_id=getattr(
                                self.bot.settings, "plex_series_section_id", None
                            ),
                        )
                        if in_plex_series:
                            if r.tvdbId:
                                plex_already_tvdb.add(r.tvdbId)
                            if r.tmdbId:
                                plex_already_tmdb.add(r.tmdbId)
                    except Exception as e:
                        log.warning("Plex series check failed: %s", type(e).__name__)
            # merge sets for marking
            merged_tvdb = already_tvdb.intersection(plex_already_tvdb)
            merged_tmdb = already_tmdb.intersection(plex_already_tmdb)
            view = SeriesSelectView(results, merged_tvdb, merged_tmdb, monitored=True)
            await interaction.followup.send("Pick a result:", view=view, ephemeral=True)
        except Exception as e:
            log.exception("Search failed: %s", e)
            await interaction.followup.send(
                "Search failed. Check Sonarr settings.", ephemeral=True
            )

    @app_commands.command(
        name="movie_status",
        description="Check the status of a movie in Radarr (and Transmission if downloading)",
    )
    @app_commands.describe(query="Movie title to check")
    async def movie_status(self, interaction: discord.Interaction, query: str):
        await interaction.response.defer(thinking=True, ephemeral=True)
        try:
            results = await self.bot.radarr.search_movies(query)
        except Exception as e:
            log.exception("Radarr search failed: %s", e)
            await interaction.followup.send("Radarr search failed.", ephemeral=True)
            return
        if not results:
            await interaction.followup.send("No movies found.", ephemeral=True)
            return
        m = results[0]
        movie = await self.bot.radarr.get_movie_by_tmdb(m.tmdbId) if m.tmdbId else None
        if not movie:
            await interaction.followup.send("Not in Radarr yet.", ephemeral=True)
            return
        movie_id = movie["id"]
        downloaded = bool(movie.get("movieFile"))
        queue = await self.bot.radarr.get_queue()
        q = self.bot.radarr.summarize_queue_progress(queue, movie_id)
        t_line = None
        if q and self.bot.transmission and q.get("downloadId"):
            try:
                t = await self.bot.transmission.get_by_hash(q["downloadId"])
                if t:
                    t_line = f"{self.bot.transmission.human_status(t)} | {(t.get('percentDone',0.0)*100):.1f}% | {t.get('rateDownload',0)} B/s | eta {t.get('eta','?')}"
            except Exception as e:
                log.warning("Transmission lookup failed: %r", e)
        color = 0x2ECC71 if downloaded else (0xF39C12 if q else 0x95A5A6)
        embed = discord.Embed(
            title=f"{movie.get('title')} ({movie.get('year')})", color=color
        )
        state = (
            "✅ Downloaded" if downloaded else ("⬇️ Downloading" if q else "❌ Missing")
        )
        embed.add_field(name="State", value=state, inline=False)
        if q:
            pct = None
            size = q.get("size") or 0
            if size > 0:
                try:
                    pct = 100 * (1 - (q.get("sizeleft", 0) / size))
                except Exception:
                    pct = None
            qline = f"{q.get('status','queue')}"
            if pct is not None:
                qline += f" | {pct:.1f}%"
            if q.get("timeleft"):
                qline += f" | time left {q.get('timeleft')}"
            embed.add_field(name="Queue", value=qline, inline=False)
        if t_line:
            embed.add_field(name="Transmission", value=t_line, inline=False)
        if downloaded:
            await interaction.followup.send(embed=embed, view=BadVersionView(self, movie), ephemeral=True)
        else:
            await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(
        name="series_status",
        description="Check the status of a series in Sonarr (and Transmission if downloading)",
    )
    @app_commands.describe(query="Series title to check")
    async def series_status(self, interaction: discord.Interaction, query: str):
        if not self.bot.sonarr:
            await interaction.response.send_message(
                "Sonarr is not configured.", ephemeral=True
            )
            return
        await interaction.response.defer(thinking=True, ephemeral=True)
        try:
            results = await self.bot.sonarr.search_series(query)
        except Exception as e:
            log.exception("Sonarr search failed: %s", e)
            await interaction.followup.send("Sonarr search failed.", ephemeral=True)
            return
        if not results:
            await interaction.followup.send("No series found.", ephemeral=True)
            return
        s = results[0]
        series = await self.bot.sonarr.get_series_by_tvdb_or_tmdb(s.tvdbId, s.tmdbId)
        if not series:
            await interaction.followup.send("Not in Sonarr yet.", ephemeral=True)
            return
        series_id = series["id"]
        stats = self.bot.sonarr.summarize_series_progress(series)
        q_items = await self.bot.sonarr.get_queue()
        q_for_series = self.bot.sonarr.summarize_queue_for_series(q_items, series_id)
        t_line = None
        if q_for_series and self.bot.transmission:
            for qi in q_for_series:
                thash = qi.get("downloadId")
                if not thash:
                    continue
                try:
                    t = await self.bot.transmission.get_by_hash(thash)
                    if t:
                        t_line = f"{self.bot.transmission.human_status(t)} | {(t.get('percentDone',0.0)*100):.1f}% | {t.get('rateDownload',0)} B/s | eta {t.get('eta','?')}"
                        break
                except Exception as e:
                    log.warning("Transmission lookup failed: %r", e)
        pct = stats.get("percentOfEpisodes") or 0
        color = 0x2ECC71 if pct >= 99.9 else (0xF39C12 if q_for_series else 0x95A5A6)
        embed = discord.Embed(title=series.get("title"), color=color)
        embed.add_field(
            name="Progress",
            value=f"{stats.get('episodeFileCount',0)}/{stats.get('totalEpisodeCount',0)} episodes ({pct:.1f}%)",
            inline=False,
        )
        if q_for_series:
            first = q_for_series[0]
            pct_q = None
            size = first.get("size") or 0
            if size > 0:
                try:
                    pct_q = 100 * (1 - (first.get("sizeleft", 0) / size))
                except Exception:
                    pct_q = None
            qline = f"{first.get('status','queue')}"
            if pct_q is not None:
                qline += f" | {pct_q:.1f}%"
            if first.get("timeleft"):
                qline += f" | time left {first.get('timeleft')}"
            embed.add_field(name="Queue", value=qline, inline=False)
        if t_line:
            embed.add_field(name="Transmission", value=t_line, inline=False)
        embed.set_footer(text="Bad version? Use /series_versions to replace it.")
        await interaction.followup.send(embed=embed, ephemeral=True)

    async def _find_movie(self, query: str) -> dict | None:
        """The best match that is already in Radarr."""
        for result in (await self.bot.radarr.search_movies(query))[:5]:
            movie = await self.bot.radarr.get_movie_by_tmdb(result.tmdbId) if result.tmdbId else None
            if movie:
                return movie
        return None

    async def _find_series(self, query: str) -> dict | None:
        """The best match that is already in Sonarr."""
        for result in (await self.bot.sonarr.search_series(query))[:5]:
            series = await self.bot.sonarr.get_series_by_tvdb_or_tmdb(result.tvdbId, result.tmdbId)
            if series:
                return series
        return None

    @app_commands.command(
        name="movie_versions", description="Compare available versions of a movie and pick one to download"
    )
    @app_commands.describe(query="Movie title (must already be added)")
    async def movie_versions(self, interaction: discord.Interaction, query: str):
        await interaction.response.defer(thinking=True, ephemeral=True)
        movie = await self._find_movie(query)
        if not movie:
            await interaction.followup.send("That movie isn't in Radarr yet. Add it with `/movie_add`.", ephemeral=True)
            return
        await self.show_movie_versions(interaction, movie)

    async def show_movie_versions(self, interaction: discord.Interaction, movie: dict):
        """Send the version picker for a movie. The interaction must be deferred."""
        name = f"{movie.get('title')} ({movie.get('year')})"
        title = f"**{name}**"
        current = movie.get("movieFile")
        options = {
            "replace": pick_movie(self.bot, movie["id"], name, current["id"] if current else 0),
            "has_copy": bool(current),
        }
        if current:
            title += f"\nYou have: {quality_name(current)}, {size_text(current.get('size'))}."
            options["avoid"] = await self.bot.replacer.releases_to_avoid("radarr", movie["id"], None, {current["id"]})
        releases = await self.bot.radarr.get_releases(movie["id"])
        if current:
            # Files added before Radarr kept history can only be recognised by their size
            for r in releases:
                if r.get("title") and looks_like(r, current):
                    options["avoid"].setdefault(r["title"], "This looks like the version you have now")
        await self._send_versions(interaction, self.bot.radarr, releases, title, "movie_status", **options)

    @app_commands.command(
        name="series_versions", description="Compare available versions of a season or episode and pick one"
    )
    @app_commands.describe(
        query="Series title (must already be added)",
        season="Season number (0 for specials)",
        episode="Episode number (leave empty for the whole season)",
    )
    async def series_versions(
        self,
        interaction: discord.Interaction,
        query: str,
        season: app_commands.Range[int, 0],
        episode: app_commands.Range[int, 1] | None = None,
    ):
        if not self.bot.sonarr:
            await interaction.response.send_message("Sonarr is not configured.", ephemeral=True)
            return
        await interaction.response.defer(thinking=True, ephemeral=True)
        sonarr = self.bot.sonarr
        series = await self._find_series(query)
        if not series:
            await interaction.followup.send("That show isn't in Sonarr yet. Add it with `/series_add`.", ephemeral=True)
            return
        episodes = [
            e for e in await sonarr.get_episode_list(series["id"])
            if e.get("seasonNumber") == season and episode in (None, e.get("episodeNumber"))
        ]
        if not episodes:
            await interaction.followup.send(f"**{series.get('title')}** has no such season or episode.", ephemeral=True)
            return
        if episode is None:
            name = f"{series.get('title')}, season {season}"
            releases = await sonarr.get_releases_for_season(series["id"], season)
        else:
            name = f"{series.get('title')}, S{season:02d}E{episode:02d}"
            releases = await sonarr.get_releases_for_episode(episodes[0]["id"])
        title = f"**{name}**"
        files = {e["id"]: e.get("episodeFileId") or 0 for e in episodes}
        have = {file_id for file_id in files.values() if file_id}
        options = {"replace": pick_episodes(self.bot, series["id"], name, season, files), "has_copy": bool(have)}
        if have:
            title += f"\nYou have {sum(map(bool, files.values()))} of {len(files)} episode(s)."
            options["avoid"] = await self.bot.replacer.releases_to_avoid("sonarr", series["id"], season, have)
        await self._send_versions(interaction, sonarr, releases, title, "series_status", **options)

    @app_commands.command(name="movie_optimize", description="Make an extra copy of a movie for an old TV")
    @app_commands.describe(query="Movie title (must be in Plex)")
    async def movie_optimize(self, interaction: discord.Interaction, query: str):
        if not self.bot.plex:
            await interaction.response.send_message("Plex is not configured.", ephemeral=True)
            return
        await interaction.response.defer(thinking=True, ephemeral=True)
        movie = await self._find_movie(query)
        item = movie and await self.bot.plex.find_movie(
            tmdb_id=movie.get("tmdbId"), imdb_id=movie.get("imdbId"), title=movie.get("title"), year=movie.get("year")
        )
        if not item:
            await interaction.followup.send("That movie isn't in Plex yet.", ephemeral=True)
            return
        await self._send_optimize(interaction, item["ratingKey"], f"{movie.get('title')} ({movie.get('year')})")

    @app_commands.command(name="series_optimize", description="Make an extra copy of an episode for an old TV")
    @app_commands.describe(
        query="Series title (must be in Plex)", season="Season number (0 for specials)", episode="Episode number"
    )
    async def series_optimize(
        self,
        interaction: discord.Interaction,
        query: str,
        season: app_commands.Range[int, 0],
        episode: app_commands.Range[int, 1],
    ):
        if not (self.bot.plex and self.bot.sonarr):
            await interaction.response.send_message("Plex or Sonarr is not configured.", ephemeral=True)
            return
        await interaction.response.defer(thinking=True, ephemeral=True)
        series = await self._find_series(query)
        show = series and await self.bot.plex.find_series(
            tvdb_id=series.get("tvdbId"), tmdb_id=series.get("tmdbId"), title=series.get("title"), year=series.get("year")
        )
        if not show:
            await interaction.followup.send("That show isn't in Plex yet.", ephemeral=True)
            return
        name = f"{series.get('title')}, S{season:02d}E{episode:02d}"
        item = await self.bot.plex.find_episode(show["ratingKey"], season, episode)
        if not item:
            await interaction.followup.send(f"**{name}** isn't in Plex.", ephemeral=True)
            return
        await self._send_optimize(interaction, item["ratingKey"], name)

    async def _send_optimize(self, interaction: discord.Interaction, rating_key: str, title: str):
        video, _ = await self.bot.plex.get_video(rating_key)
        embed = details_embed(title, video, await self.bot.plex.makes_x265_copies())
        view = OptimizeView(self.bot.optimizer, rating_key, title, video)
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)

    @app_commands.command(name="help", description="See everything this bot can do")
    async def help(self, interaction: discord.Interaction):
        await interaction.response.send_message(embed=help_embed(), ephemeral=True)

    @app_commands.command(name="feedback", description="Send an idea or report a problem")
    async def feedback(self, interaction: discord.Interaction):
        if not self.bot.feedback:
            await interaction.response.send_message("Feedback is not set up yet.", ephemeral=True)
        elif not self.bot.feedback.allowed(interaction.user.id):
            await interaction.response.send_message("That's a lot of feedback! Please try again in an hour.", ephemeral=True)
        else:
            await interaction.response.send_modal(FeedbackModal(self.bot.feedback))

    @app_commands.command(name="replacements", description="Check on the versions you picked")
    async def replacements(self, interaction: discord.Interaction):
        icons = {"active": "⏳", "done": "✅", "failed": "❌"}
        lines = [
            f"{icons.get(job.state, '•')} **{job.title}**: {job.detail or job.release_title}"[:180]
            for job in self.bot.replacer.recent(interaction.user.id)
        ]
        await interaction.response.send_message(
            "\n".join(lines) or "You haven't picked any versions yet.", ephemeral=True
        )

    async def _send_versions(self, interaction, service, releases, title, status_command, **options):
        view = VersionPickerView(service, releases, status_command, **options)
        if not view.releases:
            await interaction.followup.send(f"{title}\nNo versions are available right now.", ephemeral=True)
            return
        await interaction.followup.send(f"{title}\n{view.summary()}", view=view, ephemeral=True)


class BadVersionView(SafeView):
    """Offers to replace a downloaded movie."""

    def __init__(self, cog: ContentCommands, movie: dict, timeout: float | None = 300.0):
        super().__init__(timeout=timeout)
        self.cog = cog
        self.movie = movie

    @discord.ui.button(label="Bad version? Replace it", style=discord.ButtonStyle.secondary, emoji="👎")
    async def replace(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(thinking=True, ephemeral=True)
        # Look it up again, in case the file changed since this message was sent
        movie = await self.cog.bot.radarr.get_movie_by_id(self.movie["id"]) or self.movie
        await self.cog.show_movie_versions(interaction, movie)


class SeriesAddWizardView(SafeView):
    """
    Combined UI: choose content type + quality profile + one or more seasons, then confirm.
    If the series exists, we update monitored seasons and optionally profile;
    if new, we add with only the selected seasons monitored.
    """
    def __init__(self, tvdb_id: int | None, tmdb_id: int | None, profiles: list[dict], seasons_source: list[dict], season_counts: dict[int, dict], existing_id: int | None, is_new_series: bool = False, timeout: float | None = 180.0):
        super().__init__(timeout=timeout)
        self.tvdb_id = tvdb_id
        self.tmdb_id = tmdb_id
        self.profiles = profiles
        self.seasons_source = seasons_source
        self.season_counts = season_counts
        self.existing_id = existing_id
        self.is_new_series = is_new_series
        self.selected_quality_id: int | None = None
        self.selected_seasons: set[int] = set()
        self.content_type = "regular"  # default
        self.add_item(ContentTypeSelect("series"))
        self.add_item(SeriesQualitySelect(profiles))
        self.add_item(SeasonMultiSelect(seasons_source, season_counts, is_new_series))
        self.add_item(ConfirmSeriesAddButton())

class SeriesQualitySelect(discord.ui.Select):
    def __init__(self, profiles: list[dict]):
        options = [discord.SelectOption(label=p["name"][:100], value=f"{p['id']}|{p['name']}") for p in profiles[:25]]
        super().__init__(placeholder="Choose a quality profile…", min_values=1, max_values=1, options=options)
    async def callback(self, interaction: discord.Interaction):
        view: SeriesAddWizardView = self.view  # type: ignore
        qid_s, qlabel = self.values[0].split("|", 1)
        view.selected_quality_id = int(qid_s)
        await interaction.response.defer(ephemeral=True)
        await interaction.followup.send(f"Quality set to **{qlabel}**. Now select seasons and hit **Add/Update**.", ephemeral=True)

class SeasonMultiSelect(discord.ui.Select):
    """
    Multiselect of seasons; labels show how many episodes already have files.
    """
    def __init__(self, seasons_source: list[dict], season_counts: dict[int, dict], is_new_series: bool = False):
        opts: list[discord.SelectOption] = []
        for s in seasons_source:
            num = s.get("seasonNumber")
            if num is None:
                continue
            if is_new_series:
                # Don't show counts for new series (we don't know yet)
                status = "○"
                label = f"Season {num}  {status}"
            else:
                counts = season_counts.get(num, {"total": 0, "have": 0})
                total, have = counts.get("total", 0), counts.get("have", 0)
                status = "✅" if total and have >= total else ("➖" if have > 0 else "○")
                label = f"Season {num}  {status}  ({have}/{total} eps)"
            opts.append(discord.SelectOption(label=label[:100], value=str(num)))
        placeholder = "Select one or more seasons…"
        if len(opts) > 25:  # Discord allows at most 25 options
            opts = opts[-25:]
            placeholder = "Select seasons (latest 25 shown)…"
        super().__init__(placeholder=placeholder, min_values=1 if opts else 0, max_values=min(25, len(opts) or 1), options=opts or [discord.SelectOption(label="No seasons", value="none")])
    async def callback(self, interaction: discord.Interaction):
        view: SeriesAddWizardView = self.view  # type: ignore
        view.selected_seasons = set(int(v) for v in self.values if v.isdigit())
        await interaction.response.defer(ephemeral=True)
        pretty = ", ".join(sorted([f"S{n}" for n in view.selected_seasons], key=lambda x: int(x[1:])))
        await interaction.followup.send(f"Selected seasons: {pretty or '(none)'}", ephemeral=True)

class ConfirmSeriesAddButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Add / Update Series", style=discord.ButtonStyle.success)
    async def callback(self, interaction: discord.Interaction):
        assert isinstance(interaction.client, SlavarrBot)
        bot: SlavarrBot = interaction.client
        view: SeriesAddWizardView = self.view  # type: ignore
        await interaction.response.defer(thinking=True, ephemeral=True)
        if not view.selected_quality_id:
            await interaction.followup.send("Please choose a quality profile first.", ephemeral=True)
            return
        if view.seasons_source and not view.selected_seasons:
            await interaction.followup.send("Please choose at least one season first.", ephemeral=True)
            return
        try:
            if view.existing_id:
                # Update existing: set quality + monitored flags, then search selected seasons
                series = await bot.sonarr.get_series_by_id(view.existing_id)
                if not series:
                    await interaction.followup.send("Could not load existing series.", ephemeral=True)
                    return
                series["qualityProfileId"] = view.selected_quality_id
                # Only switch the chosen seasons on; leave the others as they are
                series["seasons"] = [
                    {**s, "monitored": True} if s.get("seasonNumber") in view.selected_seasons else s
                    for s in series.get("seasons") or []
                ]
                await bot.sonarr.update_series(series)
                # Trigger searches for each selected season
                failed = []
                for sn in sorted(view.selected_seasons):
                    try:
                        await bot.sonarr.season_search(view.existing_id, sn)
                    except Exception as e:
                        log.warning("Season search failed for series %s season %s: %r", view.existing_id, sn, e)
                        failed.append(f"S{sn}")
                message = "✅ Series updated with selected seasons and profile. Other seasons were left as they were."
                if failed:
                    message = f"⚠️ Series updated, but the search could not be started for: {', '.join(failed)}."
                if await bot.requests.add_series(interaction.user.id, series, view.selected_seasons):
                    message += f" {WILL_MESSAGE}"
                if view.content_type == "family":
                    message += "\nℹ️ This series is already in Sonarr, so its library folder was not changed."
                await interaction.followup.send(message, ephemeral=True)
            else:
                # New add with selected seasons monitored only
                seasons_override = bot.sonarr.build_monitored_seasons(view.seasons_source, view.selected_seasons)
                content_type = getattr(view, "content_type", "regular")
                root_folder = (
                    bot.settings.sonarr_root_folder_family if content_type == "family"
                    else bot.settings.sonarr_root_folder
                )
                data = await bot.sonarr.add_series(
                    tvdb_id=view.tvdb_id,
                    tmdb_id=view.tmdb_id,
                    quality_profile_id=view.selected_quality_id,
                    root_folder_path=root_folder,
                    monitored=True,
                    seasons_override=seasons_override,
                )
                seasons = view.selected_seasons or {
                    s["seasonNumber"] for s in data.get("seasons") or [] if s.get("monitored")
                }
                waiting = await bot.requests.add_series(interaction.user.id, data, seasons, is_new=True)
                series_view = TrackSeriesView(series_id=data["id"])
                msg = await interaction.followup.send(
                    f"✅ Series added with selected seasons monitored. {WILL_MESSAGE if waiting else ''} Tracking started:",
                    view=series_view,
                    ephemeral=True
                )
                await series_view.start_auto_update(interaction, msg)
        except Exception as e:
            log.exception("Series add/update failed: %s", e)
            await interaction.followup.send("❌ Failed to add/update the series. Please check Sonarr config.", ephemeral=True)


# ===================== Request Tracking (Live Updates) =====================

def _progress_bar(pct: float | None, width: int = 20) -> str:
    if pct is None:
        return "∙" * width
    pct = max(0.0, min(100.0, pct))
    filled = int(round((pct / 100.0) * width))
    return "█" * filled + "░" * (width - filled)

def _first_poster(item: dict) -> str | None:
    """
    Try to extract a poster URL from *arr entity images.
    Prefer remoteUrl, fall back to url.
    """
    imgs = item.get("images") or []
    for im in imgs:
        if im.get("coverType") == "poster":
            return im.get("remoteUrl") or im.get("url")
    return None

async def _render_movie_embed(bot: "SlavarrBot", movie_id: int) -> tuple[discord.Embed, bool]:
    """Build a rich embed for a movie; returns (embed, done)."""
    # library state
    movie = await bot.radarr.get_movie_by_id(movie_id)
    if not movie:
        emb = discord.Embed(title="Movie", description="⚠️ Movie not found in Radarr.", color=0xe74c3c)
        return emb, True
    title = f"{movie.get('title')} ({movie.get('year')})"
    downloaded = bool(movie.get("movieFile"))
    # queue state
    q = bot.radarr.summarize_queue_progress(await bot.radarr.get_queue(), movie_id)
    pct = None
    eta = None
    if q:
        size = q.get("size") or 0
        if size > 0:
            try:
                pct = 100 * (1 - (q.get("sizeleft", 0) / size))
            except Exception:
                pct = None
        eta = q.get("timeleft")
    t_details = None
    if q and bot.transmission and q.get("downloadId"):
        try:
            t = await bot.transmission.get_by_hash(q["downloadId"])
            if t:
                t_pct = (t.get("percentDone",0.0)*100.0)
                t_rate = t.get("rateDownload",0)
                t_eta = t.get("eta","?")
                t_details = f"{bot.transmission.human_status(t)} • {t_pct:.1f}% • {t_rate} B/s • eta {t_eta}"
        except Exception as e:
            log.warning("Transmission lookup failed: %r", e)
    color = 0x2ecc71 if downloaded else (0xf39c12 if q else 0x95a5a6)
    emb = discord.Embed(title=title, color=color)
    poster = _first_poster(movie)
    if poster:
        emb.set_thumbnail(url=poster)
    if downloaded:
        emb.add_field(name="State", value="✅ Downloaded", inline=False)
        return emb, True
    if q:
        bar = _progress_bar(pct)
        eta_txt = f" • ETA {eta}" if eta else ""
        emb.add_field(name="State", value="⬇️ Downloading", inline=True)
        pct_str = f"{pct:.1f}" if pct is not None else "0.0"
        emb.add_field(name="Progress", value=f"`{bar}` {pct_str}%{eta_txt}", inline=False)
        if t_details:
            emb.add_field(name="Transmission", value=t_details, inline=False)
        return emb, False
    emb.add_field(name="State", value="🕘 Queued / Waiting for a matching release", inline=False)
    return emb, False


async def _render_series_embed(bot: "SlavarrBot", series_id: int) -> tuple[discord.Embed, bool]:
    """Series-wide progress embed; done when nearly complete or no queue."""
    series = await bot.sonarr.get_series_by_id(series_id) if bot.sonarr else None
    if not series:
        emb = discord.Embed(title="Series", description="⚠️ Series not found in Sonarr.", color=0xe74c3c)
        return emb, True
    stats = bot.sonarr.summarize_series_progress(series)
    have = stats.get("episodeFileCount",0)
    total = stats.get("totalEpisodeCount",0)
    pct = stats.get("percentOfEpisodes") or (100.0 * have / total if total else 0.0)
    q_items = await bot.sonarr.get_queue()
    active = bot.sonarr.summarize_queue_for_series(q_items, series_id)
    title = series.get("title")
    bar = _progress_bar(pct)
    color = 0x2ecc71 if pct >= 99.9 else (0xf39c12 if active else 0x95a5a6)
    emb = discord.Embed(title=title, color=color)
    poster = _first_poster(series)
    if poster:
        emb.set_thumbnail(url=poster)
    emb.add_field(name="Progress", value=f"`{bar}` {pct:.1f}%  ({have}/{total} eps)", inline=False)
    if active:
        # try to enrich first item with Transmission
        t_details = None
        if bot.transmission:
            for qi in active:
                if qi.get("downloadId"):
                    try:
                        t = await bot.transmission.get_by_hash(qi["downloadId"])
                        if t:
                            t_pct = (t.get("percentDone",0.0)*100.0)
                            t_rate = t.get("rateDownload",0)
                            t_eta = t.get("eta","?")
                            t_details = f"{bot.transmission.human_status(t)} • {t_pct:.1f}% • {t_rate} B/s • eta {t_eta}"
                            break
                    except Exception as e:
                        log.warning("Transmission lookup failed: %r", e)
        emb.add_field(name="State", value="⬇️ Downloading", inline=True)
        if t_details:
            emb.add_field(name="Transmission", value=t_details, inline=False)
        return emb, False
    # done when ~complete or nothing actively downloading; Sonarr may still index new eps later
    done = pct >= 99.9
    emb.add_field(name="State", value=("✅ Complete" if done else "🕘 Waiting / Idle"), inline=True)
    return emb, done

class TrackView(SafeView):
    """Keeps one message updated with download progress."""

    MAX_FAILURES = 5  # consecutive failed updates before giving up
    status_command = ""

    def __init__(self, timeout: float | None = 300.0):
        super().__init__(timeout=timeout)
        self._task: asyncio.Task | None = None
        self._stopped = False
        self._message_id: int | None = None
        self.add_item(RefreshButton())
        self.add_item(StopTrackingButton())

    async def render(self, bot: "SlavarrBot") -> tuple[discord.Embed, bool]:
        """Return (embed, done)."""
        raise NotImplementedError

    async def start_auto_update(self, interaction: discord.Interaction, message: discord.Message,
                                interval_sec: float = 10, max_iters: int = 30):
        """Kick off a background loop editing the same ephemeral message."""
        self._message_id = message.id
        if self._task and not self._task.done():
            return
        self._task = asyncio.create_task(self._auto_update(interaction, interval_sec, max_iters))

    async def _auto_update(self, interaction: discord.Interaction, interval_sec: float, max_iters: int):
        failures = 0
        for _ in range(max_iters):
            if self._stopped:
                return
            try:
                emb, done = await self.render(interaction.client)  # type: ignore
                if self._stopped:
                    return
                await interaction.followup.edit_message(self._message_id, embed=emb, view=self)
            except discord.NotFound:
                log.info("Tracking message is gone; stopping updates")
                return
            except Exception as e:
                failures += 1
                log.warning("Tracking update failed (%d/%d): %r", failures, self.MAX_FAILURES, e)
                if failures >= self.MAX_FAILURES:
                    await self._end(interaction, "⚠️ Live updates stopped because of repeated errors.")
                    return
            else:
                failures = 0
                if done:
                    return
            await asyncio.sleep(interval_sec)
        if not self._stopped:
            await self._end(interaction, "⏸️ Live updates have ended.")

    async def _end(self, interaction: discord.Interaction, reason: str):
        """Tell the user that updates stopped, and how to check again."""
        self._stopped = True
        for item in self.children:
            item.disabled = True  # type: ignore
        try:
            await interaction.followup.edit_message(
                self._message_id, content=f"{reason} Use `/{self.status_command}` to check again.", view=self
            )
        except Exception as e:
            log.warning("Could not announce the end of tracking: %r", e)


class TrackMovieView(TrackView):
    status_command = "movie_status"

    def __init__(self, movie_id: int, timeout: float | None = 300.0):
        super().__init__(timeout=timeout)
        self.movie_id = movie_id

    async def render(self, bot: "SlavarrBot") -> tuple[discord.Embed, bool]:
        return await _render_movie_embed(bot, self.movie_id)


class TrackSeriesView(TrackView):
    status_command = "series_status"

    def __init__(self, series_id: int, timeout: float | None = 300.0):
        super().__init__(timeout=timeout)
        self.series_id = series_id

    async def render(self, bot: "SlavarrBot") -> tuple[discord.Embed, bool]:
        return await _render_series_embed(bot, self.series_id)


class RefreshButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Refresh now", style=discord.ButtonStyle.primary)

    async def callback(self, interaction: discord.Interaction):
        view: TrackView = self.view  # type: ignore
        # No "thinking" message: the result replaces the tracked one
        await interaction.response.defer()
        emb, _ = await view.render(interaction.client)  # type: ignore
        await interaction.edit_original_response(embed=emb, view=view)


class StopTrackingButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Stop tracking", style=discord.ButtonStyle.danger)

    async def callback(self, interaction: discord.Interaction):
        view: TrackView = self.view  # type: ignore
        view._stopped = True
        await interaction.response.defer()
        for item in view.children:
            item.disabled = True  # type: ignore
        await interaction.edit_original_response(view=view)
        await interaction.followup.send("🛑 Tracking stopped.", ephemeral=True)


async def create_bot(settings: Settings) -> SlavarrBot:
    global bot
    bot = SlavarrBot(settings=settings)
    await bot.add_cog(ContentCommands(bot))
    return bot


class QualityOnlySeriesView(SafeView):
    def __init__(
        self, tvdb_id: int | None, tmdb_id: int | None, timeout: float | None = 120.0
    ):
        super().__init__(timeout=timeout)
        self.tvdb_id = tvdb_id
        self.tmdb_id = tmdb_id


class QualitySelect(discord.ui.Select):
    def __init__(self, profiles: list[dict], kind: str, payload: dict):
        self.kind = kind
        self.payload = payload  # carries tmdb_id or tvdb/tmdb ids; we also include selected profile label to detect expectations
        options = [
            discord.SelectOption(label=p["name"][:100], value=f"{p['id']}|{p['name']}")
            for p in profiles[:25]
        ]
        super().__init__(
            placeholder="Choose a quality profile…",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        assert isinstance(interaction.client, SlavarrBot)
        bot: SlavarrBot = interaction.client
        raw = self.values[0]
        qid_s, qlabel = raw.split("|", 1)
        qid = int(qid_s)
        await interaction.response.defer(thinking=True, ephemeral=True)
        
        # Get root folder based on content type
        view = self.view
        content_type = getattr(view, "content_type", "regular")
        root_folder = (
            bot.settings.radarr_root_folder_family if content_type == "family" 
            else bot.settings.radarr_root_folder
        )
        
        try:
            if self.kind == "movie":
                tmdb_id = self.payload["tmdb_id"]
                data = await bot.radarr.add_movie(
                    tmdb_id=tmdb_id,
                    quality_profile_id=qid,
                    root_folder_path=root_folder,
                    monitored=bot.settings.radarr_monitor,
                )
                waiting = await bot.requests.add_movie(interaction.user.id, data)
                # After successful add, offer tracking (with background updates) + validate releases
                movie_view = TrackMovieView(movie_id=data["id"])
                msg = await interaction.followup.send(
                    content=f"🎬 Request added. {WILL_MESSAGE if waiting else ''} Tracking started:",
                    view=movie_view,
                    ephemeral=True
                )
                await movie_view.start_auto_update(interaction, msg)
                await maybe_offer_release_picker_for_movie(
                    interaction, data["id"], expected_quality_label=qlabel, title=data.get("title") or "Your movie"
                )
            else:
                tvdb_id = self.payload.get("tvdb_id")
                tmdb_id = self.payload.get("tmdb_id")
                content_type = getattr(self.view, "content_type", "regular")
                root_folder = (
                    bot.settings.sonarr_root_folder_family if content_type == "family"
                    else bot.settings.sonarr_root_folder
                )
                data = await bot.sonarr.add_series(
                    tvdb_id=tvdb_id,
                    tmdb_id=tmdb_id,
                    quality_profile_id=qid,
                    root_folder_path=root_folder,
                    monitored=bot.settings.sonarr_monitor
                    if hasattr(bot.settings, "sonarr_monitor")
                    else True,
                )
                title = data.get("title") or "Series"
                # Pick a representative missing aired monitored episode
                ep = None
                try:
                    eps = await bot.sonarr.get_episode_list(data["id"])
                    ep = bot.sonarr.pick_missing_aired_monitored_episode(eps)
                except Exception:
                    ep = None
                # Offer tracking (series-wide) with background updates, then fallback picker if needed
                series_view = TrackSeriesView(series_id=data["id"])
                msg = await interaction.followup.send(
                    content="📺 Series added. Tracking started:",
                    view=series_view,
                    ephemeral=True
                )
                await series_view.start_auto_update(interaction, msg)
                await maybe_offer_release_picker_for_series(
                    interaction,
                    series_id=data["id"],
                    episode=ep,
                    expected_quality_label=qlabel,
                    title=title,
                )
        except Exception as e:
            log.exception("Add failed: %s", e)
            await interaction.followup.send(
                "❌ Add failed (check quality profile or *arr config).", ephemeral=True
            )


# ============== Release fallback helpers & views ==============


def pick_movie(bot: SlavarrBot, movie_id: int, title: str, file_id: int = 0):
    """What the version picker does with the chosen release of a movie."""
    async def pick(i: discord.Interaction, release: dict):
        await bot.replacer.start(
            service="radarr", item_id=movie_id, title=title, files={movie_id: file_id}, release=release, user_id=i.user.id,
        )
    return pick


def pick_episodes(bot: SlavarrBot, series_id: int, title: str, season: int, files: dict[int, int]):
    """What the version picker does with the chosen release of a season or episode."""
    async def pick(i: discord.Interaction, release: dict):
        await bot.replacer.start(
            service="sonarr", item_id=series_id, title=title, files=files, release=release, user_id=i.user.id, season=season,
        )
    return pick


async def already_downloading(service, key: str, item_id: int) -> bool:
    try:
        return any(q.get(key) == item_id for q in await service.get_queue())
    except Exception as e:
        log.warning("Queue lookup failed: %r", e)
        return False


async def maybe_offer_release_picker_for_movie(
    interaction: discord.Interaction, movie_id: int, expected_quality_label: str, title: str = "Your movie"
):
    """
    Adding a movie makes Radarr search and download by itself. Only offer a choice if it found nothing it wants.
    """
    assert isinstance(interaction.client, SlavarrBot)
    bot: SlavarrBot = interaction.client
    try:
        releases = await bot.radarr.get_releases(movie_id)
    except Exception as e:
        log.warning("Release lookup failed: %r", e)
        releases = []
    if any(map(is_wanted, releases)) or await already_downloading(bot.radarr, "movieId", movie_id):
        # success path
        await interaction.followup.send(
            "✅ Found a good version, so it will download by itself. To choose another, use `/movie_versions`.", ephemeral=True
        )
        return
    # Offer picker of available releases
    if not releases:
        # trigger search to refresh
        try:
            await bot.radarr.trigger_movie_search(movie_id)
            await interaction.followup.send(
                f"ℹ️ No cached releases matched **{expected_quality_label}**. Triggered a fresh Radarr search; try again in a moment.",
                ephemeral=True,
            )
        except Exception:
            await interaction.followup.send(
                f"ℹ️ No cached releases matched **{expected_quality_label}** and search could not be triggered.",
                ephemeral=True,
            )
        return
    view = VersionPickerView(
        bot.radarr, releases, "movie_status", replace=pick_movie(bot, movie_id, title), has_copy=False
    )
    await interaction.followup.send(
        f"⚠️ Nothing that suits **{expected_quality_label}** right now. {view.summary()}",
        view=view,
        ephemeral=True,
    )


async def maybe_offer_release_picker_for_series(
    interaction: discord.Interaction,
    series_id: int,
    episode: dict | None,
    expected_quality_label: str,
    title: str = "Your show",
):
    """
    Adding a series makes Sonarr search by itself. Only offer a choice if it wants nothing for this episode.
    """
    assert isinstance(interaction.client, SlavarrBot)
    bot: SlavarrBot = interaction.client
    if not episode:
        await interaction.followup.send(
            "✅ Series added. (No missing aired episodes to validate releases.)",
            ephemeral=True,
        )
        return
    try:
        releases = await bot.sonarr.get_releases_for_episode(episode["id"])
    except Exception as e:
        log.warning("Release lookup failed: %r", e)
        releases = []
    if any(map(is_wanted, releases)) or await already_downloading(bot.sonarr, "episodeId", episode["id"]):
        await interaction.followup.send(
            "✅ Found good versions, so they will download by themselves. To choose others, use `/series_versions`.", ephemeral=True
        )
        return
    if not releases:
        try:
            await bot.sonarr.trigger_series_search(series_id)
            await interaction.followup.send(
                f"ℹ️ No cached releases matched **{expected_quality_label}**. Triggered a fresh Sonarr search; try again in a moment.",
                ephemeral=True,
            )
        except Exception:
            await interaction.followup.send(
                f"ℹ️ No cached releases matched **{expected_quality_label}** and search could not be triggered.",
                ephemeral=True,
            )
        return
    season = episode.get("seasonNumber") or 0
    try:
        episodes = await bot.sonarr.get_episode_list(series_id)
    except Exception as e:  # the show is added, so this must not look like a failed add
        log.warning("Episode lookup failed: %r", e)
        episodes = []
    files = {
        e["id"]: e.get("episodeFileId") or 0 for e in episodes if e.get("seasonNumber") == season
    } or {episode["id"]: 0}
    view = VersionPickerView(
        bot.sonarr, releases, "series_status", has_copy=False,
        replace=pick_episodes(bot, series_id, f"{title}, season {season}", season, files),
    )
    await interaction.followup.send(
        f"⚠️ Nothing that suits **{expected_quality_label}** right now. {view.summary()}",
        view=view,
        ephemeral=True,
    )
