"""Ask Plex to make an extra copy of a video that old TVs can play (Plex calls this "Optimize").

Plex does the converting and keeps the original. One job runs at a time, as converting is
heavy work for the server and the copies take up space.
"""
import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import discord
import httpx
from sqlalchemy import select

from discord_app.db import Optimization
from discord_app.ui import SafeView
from discord_app.version_picker import size_text

log = logging.getLogger(__name__)

APPEAR_LIMIT = timedelta(minutes=10)  # for a new job to show up in Plex, or to be gone for good
TOTAL_LIMIT = timedelta(days=2)
OPTIMIZED = 42  # Plex's type number for optimized copies
AUDIO_KBPS = 250
CODECS = {"hevc": "x265", "h264": "x264"}


# Plex's own "TV" and "Mobile" presets keep x265, which old TVs can't play. For an "iOS" device
# Plex converts to x264, as long as its setting "Enable HEVC Optimization" is off. A device type
# that has run one job with the setting on keeps making x265 until Plex restarts.
DEVICE = "iOS"


@dataclass(frozen=True)
class Target:
    plex_name: str  # shown in Plex under Play Version, and used as a folder name
    label: str
    resolution: str
    frame: str
    kbps: int
    quality: int  # Plex's number for this bitrate and size


TARGETS = [
    Target("Old TV", "Old TV", "1080p", "1920x1080", 8000, 60),
    Target("Very old TV", "Very old or slow TV", "720p", "1280x720", 4000, 100),
]


class OptimizeError(Exception):
    """A problem to show to the user."""


def now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def estimated_size(video: dict, target: Target) -> int:
    """Bytes. Plex aims for the target's bitrate even if the original is smaller."""
    return (video.get("duration") or 0) // 1000 * (target.kbps + AUDIO_KBPS) * 1000 // 8


def original_media(video: dict) -> dict:
    return next((m for m in video.get("Media") or [] if m.get("proxyType") != OPTIMIZED), {})


def find_copy(video: dict, target_name: str) -> dict | None:
    return next(
        (m for m in video.get("Media") or [] if m.get("proxyType") == OPTIMIZED and m.get("target") == target_name), None
    )


def media_size(media: dict) -> int:
    return sum(p.get("size") or 0 for p in media.get("Part") or [])


def is_x265(media: dict) -> bool:
    return media.get("videoCodec") == "hevc"


def advice(video: dict) -> str:
    """Whether a copy is likely to help."""
    media = original_media(video)
    if is_x265(media):
        return "Your copy is x265, which many old TVs can't play. An optimized copy should help."
    if media.get("videoCodec") == "h264" and "10" not in str(media.get("videoProfile")):
        return "Your copy is already in a format most old TVs can play. An optimized copy may only help if it stutters."
    return "Your copy is in a format some old TVs can't play. An optimized copy may help."


def details_embed(title: str, video: dict, makes_x265: bool) -> discord.Embed:
    media = original_media(video)
    resolution, codec = str(media.get("videoResolution") or "?"), media.get("videoCodec") or "unknown"
    embed = discord.Embed(title=f"Optimize {title}"[:256], description=advice(video), color=0x3498DB)
    embed.add_field(
        name="You have",
        value=f"{resolution}{'p' if resolution.isdigit() else ''} {CODECS.get(codec, codec)}, {size_text(media_size(media))}",
        inline=False,
    )
    for target in TARGETS:
        if find_copy(video, target.plex_name):
            text = "Already made"
        else:
            text = f"{target.resolution}, about {size_text(estimated_size(video, target))} extra"
        embed.add_field(name=target.label, value=text)
    if makes_x265:
        embed.add_field(
            name="⚠️ This may not help an old TV",
            value="Plex is set to make x265 copies, which many old TVs can't play. The server owner can turn off "
            "**Enable HEVC Optimization** in Plex under Settings > Transcoder, and then restart Plex.",
            inline=False,
        )
    embed.set_footer(text="The original is kept. Converting can take hours, and I'll message you when it's done.")
    return embed


class Optimizer:
    def __init__(self, bot):
        self.bot = bot
        self._lock = asyncio.Lock()

    def _active(self, session) -> Optimization | None:
        return session.scalars(select(Optimization).where(Optimization.state == "active")).first()

    async def start(self, *, rating_key: str, title: str, target: Target, user_id: int):
        async with self._lock:  # two people may press the button together
            with self.bot.Session() as session:
                job = self._active(session)
            if job:
                raise OptimizeError(f"Plex is still working on **{job.title}**. Only one copy is made at a time.")
            video, library_id = await self.bot.plex.get_video(rating_key)
            if find_copy(video, target.plex_name):
                raise OptimizeError("That copy already exists.")
            before = {i.get("id") for i in await self.bot.plex.optimize_jobs()}
            job = Optimization(
                user_id=user_id, rating_key=str(rating_key), title=title, target=target.plex_name,
                known_jobs=sorted(i for i in before if i), created_at=now(),
            )
            # Saved first, so a restart can't lose track of it
            with self.bot.Session() as session:
                session.add(job)
                session.commit()
            try:
                await self.bot.plex.start_optimize(rating_key, library_id, video.get("title") or title, target, DEVICE)
            except Exception:
                with self.bot.Session() as session:
                    session.delete(session.get(Optimization, job.id))
                    session.commit()
                raise

    async def tick(self):
        """Check on the active job."""
        with self.bot.Session() as session:
            job = self._active(session)
            if not job:
                return
            try:
                message = await self._advance(job)
            except httpx.HTTPError as e:
                gone = isinstance(e, httpx.HTTPStatusError) and e.response.status_code == 404
                if not gone and now() - job.created_at <= TOTAL_LIMIT:
                    log.warning("Optimize %s (%s) will be checked again: %r", job.id, job.title, e)
                    return
                message = self._fail(job, "It is no longer in Plex." if gone else "Plex couldn't be reached for 2 days.")
            session.commit()
        if message:
            log.info("Optimize %s (%s): %s %s", job.id, job.title, job.state, job.detail)
            await self.bot.notify(job.user_id, message)

    async def _advance(self, job: Optimization) -> str | None:
        """Returns a message for the user once the job is over."""
        video, _ = await self.bot.plex.get_video(job.rating_key)
        item = self._find_item(job, await self.bot.plex.optimize_jobs())
        status = (item or {}).get("Status") or {}
        copy = find_copy(video, job.target)
        if copy and media_size(copy) and (not item or status.get("state") == "complete"):
            job.state, job.detail = "done", size_text(media_size(copy))
            text = f"✅ An optimized copy of **{job.title}** is ready ({job.detail})."
            if is_x265(copy):
                return text + " ⚠️ Plex made it in x265, so an old TV may still not play it. Please tell the server owner."
            return text + " If the TV doesn't choose it by itself, use **Play Version** in Plex."
        if item:
            job.job_id = item["id"]
            job.missing_since = None
            if status.get("state") == "complete" and not status.get("itemsSuccessfulCount"):
                return self._fail(job, "Plex couldn't convert it.")
        else:
            job.missing_since = job.missing_since or now()
            if now() - job.missing_since > APPEAR_LIMIT:
                return self._fail(job, "It was cancelled in Plex." if job.job_id else "Plex never started it.")
        if now() - job.created_at > TOTAL_LIMIT:
            return self._fail(job, "It took more than 2 days. Plex may still finish it.")
        return None

    @staticmethod
    def _find_item(job: Optimization, items: list[dict]) -> dict | None:
        """The Plex job we started: by its id, or the new one for this video."""
        if job.job_id:
            return next((i for i in items if i.get("id") == job.job_id), None)
        return next(
            (
                i for i in items
                if i.get("id") not in job.known_jobs and i.get("target") == job.target
                and str((i.get("Location") or {}).get("uri")).endswith(f"%2F{job.rating_key}")
            ),
            None,
        )

    @staticmethod
    def _fail(job: Optimization, reason: str) -> str:
        job.state, job.detail = "failed", reason
        return f"❌ Couldn't make an optimized copy of **{job.title}**. {reason}"


class OptimizeView(SafeView):
    """One button for each kind of copy. Pressing it is the confirmation."""

    def __init__(self, optimizer: Optimizer, rating_key: str, title: str, video: dict, timeout: float | None = 300.0):
        super().__init__(timeout=timeout)
        self.optimizer, self.rating_key, self.title = optimizer, rating_key, title
        for target in TARGETS:
            self.add_item(TargetButton(target, video))


class TargetButton(discord.ui.Button):
    def __init__(self, target: Target, video: dict):
        super().__init__(
            label=f"{target.label} ({target.resolution}, ~{size_text(estimated_size(video, target))})",
            style=discord.ButtonStyle.primary if target is TARGETS[0] else discord.ButtonStyle.secondary,
            disabled=find_copy(video, target.plex_name) is not None,
        )
        self.target = target

    async def callback(self, interaction: discord.Interaction):
        view: OptimizeView = self.view  # type: ignore
        await interaction.response.edit_message(content="⏳ Asking Plex…", view=None)
        try:
            await view.optimizer.start(
                rating_key=view.rating_key, title=view.title, target=self.target, user_id=interaction.user.id
            )
        except OptimizeError as e:
            await interaction.edit_original_response(content=f"ℹ️ {e}", view=view)
            return
        except Exception as e:
            log.warning("Optimize could not start: %r", e)
            await interaction.edit_original_response(content="❌ Plex didn't accept that. Please try again.", view=view)
            return
        log.info("%s asked for an optimized copy of %s", interaction.user, view.title)
        view.stop()
        await interaction.edit_original_response(
            content=f"✅ Plex is making the copy ({self.target.label}). I'll message you when it's ready."
        )
