"""The /feedback form, which turns into a GitHub issue.

The repository is public, so the issue doesn't say who wrote it (the bot's log does), and
images are saved again without hidden data such as where a photo was taken.
"""
import asyncio
import io
import logging
import time
import uuid
from collections import defaultdict, deque

import discord
from PIL import Image, ImageOps

from discord_app.ui import report_error

log = logging.getLogger(__name__)

MAX_IMAGES = 5
MAX_IMAGE_BYTES = 15_000_000
MAX_SIDE = 2400  # pixels; larger images are scaled down
LIMIT, PERIOD = 5, 3600  # messages per person per hour
LABEL = "feedback"

Image.MAX_IMAGE_PIXELS = 60_000_000  # Pillow refuses images over twice this size


def clean_image(data: bytes) -> tuple[bytes, str]:
    """Check that this is an image and save it again without hidden data. Returns (data, extension)."""
    with Image.open(io.BytesIO(data), formats=("PNG", "JPEG", "WEBP", "GIF")) as image:
        kind = "jpg" if image.format == "JPEG" else "png"
        image = ImageOps.exif_transpose(image)
        image.thumbnail((MAX_SIDE, MAX_SIDE))
        # A new image carries over the pixels only
        pixels = image.convert("RGB" if kind == "jpg" else "RGBA")
        clean = Image.new(pixels.mode, pixels.size)
        clean.paste(pixels)
    out = io.BytesIO()
    clean.save(out, "JPEG" if kind == "jpg" else "PNG", **({"quality": 88} if kind == "jpg" else {"optimize": True}))
    return out.getvalue(), kind


def no_mentions(text: str) -> str:
    """Stop @names from notifying people on GitHub."""
    return text.replace("@", "@\u200b")


def issue_title(text: str) -> str:
    line = " ".join(no_mentions(text).strip().splitlines()[0].split())
    return "Feedback: " + (line if len(line) <= 80 else line[:79] + "…")


class FeedbackSender:
    def __init__(self, github):
        self.github = github
        self._recent: dict[int, deque] = defaultdict(deque)

    def allowed(self, user_id: int) -> bool:
        recent = self._recent[user_id]
        while recent and time.monotonic() - recent[0] > PERIOD:
            recent.popleft()
        return len(recent) < LIMIT

    async def send(self, user_id: int, text: str, attachments: list[discord.Attachment]) -> tuple[dict, int]:
        """Create the issue. Returns it, and how many images could not be added."""
        self._recent[user_id].append(time.monotonic())
        links = []
        for attachment in attachments[:MAX_IMAGES]:
            try:
                if attachment.size > MAX_IMAGE_BYTES:
                    raise ValueError("too large")
                data, extension = await asyncio.to_thread(clean_image, await attachment.read())
                links.append(await self.github.upload_image(f"{uuid.uuid4().hex}.{extension}", data))
            except Exception as e:  # the text matters more than an image
                log.warning("A feedback image was skipped: %r", e)
        skipped = len(attachments) - len(links)
        body = no_mentions(text.strip())
        if links:
            body += "\n\n" + "\n\n".join(f"![Image {n}]({link})" for n, link in enumerate(links, 1))
        if skipped:
            body += f"\n\n_{skipped} image(s) could not be added._"
        body += "\n\n---\n_Sent with `/feedback` in Discord._"
        return await self.github.create_issue(issue_title(text), body, [LABEL]), skipped


class FeedbackModal(discord.ui.Modal, title="Send feedback"):
    notice = discord.ui.TextDisplay(
        "This is posted **publicly** on GitHub, without your name. Please leave out anything private."
    )
    message = discord.ui.Label(
        text="What would you like to say?",
        component=discord.ui.TextInput(
            style=discord.TextStyle.paragraph, max_length=3500, placeholder="An idea, a problem, anything…"
        ),
    )
    images = discord.ui.Label(
        text="Images (optional)",
        description=f"Up to {MAX_IMAGES} screenshots or photos",
        component=discord.ui.FileUpload(required=False, min_values=0, max_values=MAX_IMAGES),
    )

    def __init__(self, sender: FeedbackSender):
        super().__init__(timeout=1800)
        self.sender = sender

    async def on_submit(self, interaction: discord.Interaction):
        text = self.message.component.value
        if not text.strip():
            await interaction.response.send_message("Please write something first.", ephemeral=True)
            return
        await interaction.response.defer(thinking=True, ephemeral=True)
        try:
            issue, skipped = await self.sender.send(interaction.user.id, text, list(self.images.component.values))
        except Exception as e:
            log.error("Feedback could not be sent: %r", e)
            # Give the text back, so it isn't lost
            copy = discord.File(io.BytesIO(text.encode()), "feedback.txt")
            await interaction.followup.send(
                "❌ GitHub didn't accept that. Please try again later. Here is what you wrote:", file=copy, ephemeral=True
            )
            return
        log.info("Feedback #%s was sent by %s (%s)", issue.get("number"), interaction.user, interaction.user.id)
        note = f"\n⚠️ {skipped} image(s) couldn't be added." if skipped else ""
        await interaction.followup.send(f"✅ Thank you! You can follow it here: <{issue['html_url']}>{note}", ephemeral=True)

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        log.error("Error in the feedback form", exc_info=error)
        await report_error(interaction)
