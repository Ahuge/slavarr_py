"""How the bot introduces itself: /help, a welcome for new members, and release messages."""
import asyncio
import logging

import discord

from discord_app.db import Announcement

log = logging.getLogger(__name__)

COLOR = 0x5865F2

# Every command must be listed here; a test checks that
HELP = [
    ("🎬 Movies", [
        ("movie_add", "Add a movie. I'll message you when it's ready"),
        ("movie_status", "See how a download is going"),
        ("movie_versions", "Pick a version yourself, or swap a bad copy"),
        ("movie_optimize", "Make an extra copy for an old TV"),
    ]),
    ("📺 Shows", [
        ("series_add", "Add seasons of a show. I'll message you when they're ready"),
        ("series_status", "See how a show's downloads are going"),
        ("series_versions", "Pick a version of a season or episode, or swap a bad one"),
        ("series_optimize", "Make an extra copy of an episode for an old TV"),
    ]),
    ("💬 Other", [
        ("replacements", "Check on the copies you asked to swap"),
        ("feedback", "Send an idea or report a problem"),
        ("help", "Show this list"),
    ]),
]

# The first one is posted once in the updates channel after it is deployed.
# To announce a new release, add it at the top with a new id.
RELEASES = [
    (
        "2026-12-21",
        "🎉 I've learned some new tricks!",
        "**Pick your version**\n"
        "`/movie_versions` and `/series_versions` show the size, quality and seeders of every version. "
        "✅ is good, ⚠️ has a warning and 🔴 is best avoided, and I'll tell you why. "
        "Not sure? Press **Pick for me**.\n\n"
        "**Swap a bad copy**\n"
        "Got a version with bad sound or picture? Use the same commands to choose another. Your current copy "
        "stays until the new one is ready, and `/replacements` shows how it's going.\n\n"
        "**Got an old TV?**\n"
        "`/movie_optimize` and `/series_optimize` make an extra copy that older TVs can play.\n\n"
        "**Family library**\n"
        "When you add something, choose **Regular** or **Family**.\n\n"
        "**Tell us what you think**\n"
        "`/feedback` takes ideas, problems and screenshots. It's posted publicly, without your name.\n\n"
        "Type `/help` to see everything I can do.",
    ),
]


def help_embed(title: str = "What I can do", intro: str | None = None) -> discord.Embed:
    embed = discord.Embed(
        title=title, color=COLOR,
        description=intro or "Type `/` in a channel to use these. Most answers are only visible to you.",
    )
    for group, commands in HELP:
        embed.add_field(name=group, value="\n".join(f"`/{name}` {text}" for name, text in commands), inline=False)
    return embed


async def welcome(member: discord.Member):
    """Greet a new member privately, or in the server if they don't accept direct messages."""
    if member.bot:
        return
    embed = help_embed(
        f"Welcome to {member.guild.name}!"[:256],
        "I'm the bot that adds movies and shows to Plex. Start with `/movie_add` or `/series_add` in the server. "
        "Here is everything I can do:",
    )
    try:
        await member.send(embed=embed)
        return
    except discord.HTTPException as e:
        log.info("A new member doesn't accept direct messages: %s", e)
    if member.guild.system_channel:
        try:
            await member.guild.system_channel.send(
                f"👋 Welcome {member.mention}! I add movies and shows to Plex. Type `/help` to see what I can do."
            )
        except discord.HTTPException as e:
            log.warning("Could not welcome a new member: %s", e)


class Announcer:
    """Posts the newest release message once."""

    def __init__(self, bot):
        self.bot = bot
        self._lock = asyncio.Lock()  # Discord can report "ready" more than once

    async def run(self):
        channel_id = self.bot.settings.updates_channel_id
        if not channel_id:
            return
        release_id, title, text = RELEASES[0]
        async with self._lock:
            with self.bot.Session() as session:
                if session.get(Announcement, release_id):
                    return
            try:
                channel = self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)
                await channel.send(
                    "@everyone",
                    embed=discord.Embed(title=title, description=text, color=COLOR),
                    allowed_mentions=discord.AllowedMentions(everyone=True),
                )
            except discord.HTTPException as e:
                log.warning("The release message could not be posted; it will be tried at the next start: %s", e)
                return
            with self.bot.Session() as session:
                session.add(Announcement(release_id=release_id))
                session.commit()
            log.info("Posted the release message %s", release_id)
