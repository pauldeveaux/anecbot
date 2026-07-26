import logging
from datetime import datetime, timedelta, timezone
from typing import cast

import psycopg
import discord

from anecbot.features.lifecycle.repository import (
    delete_all_guild_data,
    list_guild_ids_past_grace,
)
from anecbot.models.guild import Guild

logger = logging.getLogger(__name__)

GUILD_REMOVAL_GRACE_PERIOD = timedelta(days=7)


async def wipe_guild_data(db: psycopg.AsyncConnection, guild_id: int) -> None:
    """Delete all game data for the guild and stop the game."""
    await delete_all_guild_data(db, guild_id)
    await Guild.upsert(db, guild_id, started=0, started_at=None)
    logger.warning("All data wiped for guild %s", guild_id)


async def purge_guild(db: psycopg.AsyncConnection, guild_id: int) -> None:
    """Delete the guild's config row, cascading to all its related data.

    Called once a guild's removal grace period has elapsed: a stale channel_id or other config
    left behind would otherwise make the guild's row keep matching the batch loop's "started"
    checks after a later reinvite, without a valid channel to publish into.
    """
    await Guild.delete(db, guild_id)
    logger.warning("Guild %s purged (removal grace period elapsed)", guild_id)


async def mark_guild_removed(
    db: psycopg.AsyncConnection, guild_id: int, now: datetime
) -> None:
    """Flag the guild as removed, starting its grace period, without deleting its data.

    No-op if the guild was never configured (no row exists yet), since there is nothing to keep
    or purge in that case.
    """
    guild = await Guild.get(db, guild_id)
    if guild is None:
        return
    await Guild.update(db, guild_id, removed_at=now.isoformat())
    logger.warning("Guild %s removed (bot kicked, grace period started)", guild_id)


async def restore_guild(db: psycopg.AsyncConnection, guild_id: int) -> None:
    """Cancel a pending purge by clearing the guild's removed_at flag, if it was set."""
    guild = await Guild.get(db, guild_id)
    if guild is None or guild.removed_at is None:
        return
    await Guild.update(db, guild_id, removed_at=None)
    logger.info("Guild %s restored (bot re-invited within grace period)", guild_id)


async def purge_expired_removed_guilds(
    db: psycopg.AsyncConnection,
    now: datetime,
    grace_period: timedelta = GUILD_REMOVAL_GRACE_PERIOD,
) -> int:
    """Purge every removed guild whose grace period has elapsed. Returns the count purged."""
    cutoff = now - grace_period
    guild_ids = await list_guild_ids_past_grace(db, cutoff.isoformat())
    for guild_id in guild_ids:
        await purge_guild(db, guild_id)
    return len(guild_ids)


async def start_game(
    bot: discord.Client, db: psycopg.AsyncConnection, guild_id: int
) -> None:
    """Mark the game started and announce it publicly, first start vs. resume wording."""
    guild = await Guild.get(db, guild_id)
    assert guild is not None
    assert guild.channel_id is not None

    is_first_start = guild.started_at is None
    kwargs: dict[str, object] = {"started": 1}
    if is_first_start:
        kwargs["started_at"] = datetime.now(timezone.utc).isoformat()
    await Guild.upsert(db, guild_id, **kwargs)
    logger.info("Game started for guild %s", guild_id)

    channel = cast("discord.abc.Messageable | None", bot.get_channel(guild.channel_id))
    if channel is None:
        return
    if is_first_start:
        await channel.send(
            "🎉 Le jeu commence ! Les anecdotes seront publiées régulièrement dans ce channel. "
            "Utilisez `/rules` pour voir comment participer."
        )
    else:
        await channel.send(
            "▶️ Le jeu reprend ! Les publications recommencent selon la configuration."
        )


async def stop_game(
    bot: discord.Client, db: psycopg.AsyncConnection, guild_id: int
) -> None:
    """Mark the game stopped and announce it publicly."""
    guild = await Guild.get(db, guild_id)
    assert guild is not None
    assert guild.channel_id is not None

    await Guild.upsert(db, guild_id, started=0)
    logger.info("Game stopped for guild %s", guild_id)

    channel = cast("discord.abc.Messageable | None", bot.get_channel(guild.channel_id))
    if channel is None:
        return
    await channel.send(
        "⏸️ Le jeu est en pause. Plus aucune publication jusqu'à la reprise."
    )
