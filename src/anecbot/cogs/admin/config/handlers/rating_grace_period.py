import logging

import discord

from anecbot.cogs.admin.base import get_db
from anecbot.models.guild import Guild

logger = logging.getLogger(__name__)


async def handle(interaction: discord.Interaction, minutes: int):
    """Set the rating grace period in minutes after reveal."""
    assert interaction.guild_id is not None
    if minutes < 0:
        await interaction.response.send_message(
            "❌ La durée doit être positive.",
            ephemeral=True,
        )
        return
    await Guild.upsert(
        get_db(interaction), interaction.guild_id, rating_grace_period_minutes=minutes
    )
    logger.info(
        "Rating grace period set to %s min for guild %s",
        minutes,
        interaction.guild_id,
    )
    await interaction.response.send_message(
        f"✅ Période de grâce pour les notes configurée : {minutes} minute(s)",
        ephemeral=True,
    )
