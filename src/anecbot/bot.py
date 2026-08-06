import asyncio
import logging
import sys
from pathlib import Path

import discord
import psycopg
from discord import app_commands
from discord.ext import commands, tasks

from anecbot.features.anecdote.service import backfill_migrated_target_labels
from anecbot.features.lifecycle.service import mark_guild_removed, restore_guild
from anecbot.features.publisher.service import restore_active_views
from anecbot.features.release_notes.service import announce_release_if_new
from anecbot.features.scheduler.service import (
    check_guild_grace_expirations,
    check_leaderboard_resets,
    check_publications,
    check_rating_grace_periods,
    check_reveals,
)
from anecbot.utils.config import Settings
from anecbot.utils.time import utcnow
from anecbot.models.database import close_db, init_db

logger = logging.getLogger(__name__)


async def _windows_ctrl_c_wakeup() -> None:
    """Wake the event loop every second so Ctrl+C is caught promptly.

    Windows' SelectorEventLoop (required here for psycopg's async mode) blocks in a native
    select() call until the next scheduled event — up to a minute away, e.g. batch_loop — during
    which a pending Ctrl+C can't be delivered. A frequent no-op keeps that wait short.
    """
    while True:
        await asyncio.sleep(1)


class Bot(commands.Bot):
    """Bot subclass with a database connection attribute."""

    db: psycopg.AsyncConnection


def create_bot(settings: Settings) -> Bot:
    """Create and configure the Discord bot with database lifecycle hooks."""
    intents = discord.Intents.default()
    intents.members = True
    intents.message_content = True

    bot = Bot(command_prefix="!", intents=intents)
    views_restored = False
    setup_done = asyncio.Event()

    @bot.event
    async def on_ready():
        """Sync command tree, clear stale guild-specific commands, restore MCQ views once."""
        for guild in bot.guilds:
            bot.tree.clear_commands(guild=guild)
            await bot.tree.sync(guild=guild)
        await bot.tree.sync()
        logger.info(
            "Logged in as %s (guilds: %d, commands synced)", bot.user, len(bot.guilds)
        )

        nonlocal views_restored
        if not views_restored:
            await backfill_migrated_target_labels(bot, bot.db)
            await restore_active_views(bot, bot.db)
            await announce_release_if_new(
                bot, bot.db, Path(settings.release_notes_path)
            )
            views_restored = True
        setup_done.set()

    @bot.event
    async def on_guild_remove(guild: discord.Guild):
        """Start the guild's removal grace period once the bot is no longer a member."""
        await mark_guild_removed(bot.db, guild.id, utcnow())

    @bot.event
    async def on_guild_join(guild: discord.Guild):
        """Cancel a pending purge if the bot is re-invited within the grace period."""
        await restore_guild(bot.db, guild.id)

    @tasks.loop(minutes=1)
    async def batch_loop() -> None:
        """Run one batch tick: reveals, publications, leaderboard resets, grace expirations."""
        try:
            await check_reveals(bot, bot.db, utcnow())
            await check_rating_grace_periods(bot, bot.db, utcnow())
            await check_publications(bot, bot.db, utcnow())
            await check_leaderboard_resets(bot, bot.db, utcnow())
            await check_guild_grace_expirations(bot.db, utcnow())
        except Exception:
            logger.exception("Batch tick failed")

    @batch_loop.before_loop
    async def before_batch_loop() -> None:
        """Wait for on_ready's startup setup to finish, then align to the next round minute.

        bot.wait_until_ready() alone isn't enough: discord.py flips its internal ready flag
        before the on_ready handler above (which runs the migration label backfill and view
        restoration) has actually finished running, since the handler is dispatched as a
        fire-and-forget task rather than awaited. Without this, the batch loop's first tick can
        reveal an anecdote whose choice labels haven't been backfilled from raw ids yet.
        """
        await bot.wait_until_ready()
        await setup_done.wait()
        now = utcnow()
        await asyncio.sleep(60 - now.second - now.microsecond / 1_000_000)

    async def setup_hook() -> None:
        """Initialize the database, load cogs, and start background tasks."""
        if sys.platform == "win32":
            asyncio.ensure_future(_windows_ctrl_c_wakeup())
        bot.db = await init_db(
            settings.database_url,
            Path(settings.migrations_dir),
            Path(settings.backup_dir),
        )
        logger.info("Database initialized")
        await bot.load_extension("anecbot.cogs")
        logger.info("Cogs loaded")
        batch_loop.start()

    bot.setup_hook = setup_hook

    @bot.event
    async def on_interaction(interaction: discord.Interaction):
        """Log all incoming interactions."""
        logger.debug(
            "Interaction: type=%s, command=%s, data=%s",
            interaction.type,
            interaction.command.name if interaction.command else "none",
            interaction.data,
        )

    @bot.tree.error
    async def on_app_command_error(
        interaction: discord.Interaction, error: app_commands.AppCommandError
    ):
        """Handle slash command errors with ephemeral French messages."""
        if isinstance(error, app_commands.MissingPermissions):
            await interaction.response.send_message(
                "❌ Tu n'as pas la permission d'utiliser cette commande.",
                ephemeral=True,
            )
        else:
            command_name = (
                interaction.command.name if interaction.command else "unknown"
            )
            logger.error("Unhandled command error in '%s': %s", command_name, error)
            logger.debug(
                "Command error interaction data (%s): %s",
                command_name,
                interaction.data,
            )
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "❌ Une erreur est survenue.",
                    ephemeral=True,
                )

    _original_close = bot.close

    async def close() -> None:
        """Stop background tasks and close the database connection before shutting down."""
        batch_loop.cancel()
        if hasattr(bot, "db"):
            await close_db(bot.db)
        await _original_close()

    bot.close = close

    return bot
