"""Shared Discord UI helpers."""
import logging

import discord

log = logging.getLogger(__name__)

GENERIC_ERROR = "❌ Something went wrong talking to the media server. Please try again shortly."


async def report_error(interaction: discord.Interaction, message: str = GENERIC_ERROR):
    """Tell the user something failed, whether or not we already responded."""
    try:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except discord.HTTPException as e:
        log.warning("Could not report an error to the user: %s", e)


class SafeView(discord.ui.View):
    """View that reports unexpected errors instead of leaving the user waiting."""

    async def on_error(self, interaction: discord.Interaction, error: Exception, item):
        log.error("Error in %s", type(item).__name__, exc_info=error)
        await report_error(interaction)
