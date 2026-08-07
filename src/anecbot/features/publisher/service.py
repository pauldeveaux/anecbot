import logging
import random
from datetime import datetime
from typing import cast
from zoneinfo import ZoneInfo

import psycopg
import discord

from anecbot.features.anecdote.service import get_choices, get_media, resolve_media_urls
from anecbot.features.leaderboard.service import (
    adjust_points,
    build_leaderboard_embed,
)
from anecbot.features.publisher.views import McqView, RatingOnlyView
from anecbot.features.quality_vote.service import quality_bonus
from anecbot.features.revealer.repository import snapshot_ratings
from anecbot.features.revealer.service import build_reveal_embed
from anecbot.features.selector.service import select_pending_anecdote
from anecbot.models.anecdote import Anecdote
from anecbot.models.enums import AnecdoteState
from anecbot.models.guild import Guild
from anecbot.models.leaderboard import LeaderboardEntry
from anecbot.models.player import Player
from anecbot.models.quality_vote import QualityVote
from anecbot.models.vote import Vote
from anecbot.utils.text import ZERO_WIDTH_SPACE, with_blank_lines
from anecbot.utils.time import (
    discord_timestamp_full_relative,
    next_reveal_datetime,
    parse_days_off,
    utcnow,
)

logger = logging.getLogger(__name__)


async def build_mcq_options(
    db: psycopg.AsyncConnection, anecdote: Anecdote
) -> list[tuple[str, int]]:
    """Build the MCQ's (label, value) options from the anecdote's own choices, shuffled."""
    choices = await get_choices(db, anecdote.id)
    random.shuffle(choices)
    return [(c.label, c.id) for c in choices]


def build_anecdote_embed(
    anecdote: Anecdote,
    image_url: str | None = None,
    reveal_at: datetime | None = None,
) -> list[discord.Embed]:
    """Build the embed(s) announcing a new anecdote, with an optional image and reveal date.

    The reveal date lives in its own trailing embed rather than a field on the main one: a
    Discord embed always renders its image below all of its fields, so putting the reveal date
    as a field on the same embed as the image would push the image above the anecdote's own
    text but below the reveal date — a second embed keeps the image directly under the text.
    """
    embed = discord.Embed(title="📝 Nouvelle anecdote !", color=discord.Color.blue())
    embed.add_field(
        name=ZERO_WIDTH_SPACE, value=with_blank_lines(anecdote.content), inline=False
    )
    if image_url is not None:
        embed.set_image(url=image_url)
    embeds = [embed]
    if reveal_at is not None:
        reveal_embed = discord.Embed(color=discord.Color.blue())
        reveal_embed.add_field(
            name="🔍 Révélation prévue",
            value=discord_timestamp_full_relative(reveal_at),
            inline=False,
        )
        embeds.append(reveal_embed)
    return embeds


async def resolve_image_url(
    bot: discord.Client, db: psycopg.AsyncConnection, anecdote_id: int
) -> str | None:
    """Return the anecdote's image url, if any, refreshed in case it's an attachment link."""
    media_urls = await resolve_media_urls(bot, await get_media(db, anecdote_id))
    return media_urls[0] if media_urls else None


async def publish_next_anecdote(
    bot: discord.Client, db: psycopg.AsyncConnection, guild_id: int
) -> Anecdote | None:
    """Publish a weighted-random PENDING anecdote for the guild and transition it to RUNNING.

    The state transition and anecdote_message_id are written together in a single update right
    after the message is sent, so a crash never leaves an anecdote RUNNING without its message id
    (which would otherwise make crash recovery unable to tell a message was already sent).
    """
    anecdote = await select_pending_anecdote(db, guild_id, utcnow())
    if anecdote is None:
        return None

    guild = await Guild.get(db, guild_id)
    assert guild is not None
    assert guild.channel_id is not None
    channel = cast("discord.abc.Messageable | None", bot.get_channel(guild.channel_id))
    assert channel is not None

    image_url = await resolve_image_url(bot, db, anecdote.id)
    embeds = build_anecdote_embed(anecdote, image_url)
    message = await channel.send(embeds=embeds)

    logger.info("Anecdote %s published for guild %s", anecdote.id, guild_id)
    return await Anecdote.update(
        db, anecdote.id, state=AnecdoteState.RUNNING, anecdote_message_id=message.id
    )


async def send_empty_queue_warning(
    bot: discord.Client, db: psycopg.AsyncConnection, guild: Guild
) -> None:
    """Send a one-time warning that there's nothing to publish, unless already sent."""
    if guild.queue_empty_warned:
        return
    assert guild.channel_id is not None
    channel = cast("discord.abc.Messageable | None", bot.get_channel(guild.channel_id))
    assert channel is not None
    await channel.send("⚠️ Aucune anecdote à publier aujourd'hui.")
    await Guild.update(db, guild.guild_id, queue_empty_warned=1)
    logger.info("Empty-queue warning sent for guild %s", guild.guild_id)


async def finish_publishing(
    bot: discord.Client, db: psycopg.AsyncConnection, guild: Guild, anecdote: Anecdote
) -> Anecdote:
    """Open voting on an already-RUNNING anecdote and transition it to PUBLISHED."""
    assert anecdote.anecdote_message_id is not None
    assert guild.channel_id is not None

    channel = cast("discord.abc.Messageable | None", bot.get_channel(guild.channel_id))
    assert channel is not None
    message = await channel.fetch_message(anecdote.anecdote_message_id)

    published_at = utcnow()
    days_off = parse_days_off(guild.days_off)
    reveal_at = next_reveal_datetime(
        published_at,
        guild.reveal_interval_days,
        guild.reveal_time,
        days_off,
        ZoneInfo(guild.timezone),
    )

    options = await build_mcq_options(db, anecdote)
    view = McqView(anecdote.id, options)
    image_url = await resolve_image_url(bot, db, anecdote.id)
    embeds = build_anecdote_embed(anecdote, image_url, reveal_at)
    await message.edit(embeds=embeds, view=view)

    return await Anecdote.update(
        db,
        anecdote.id,
        state=AnecdoteState.PUBLISHED,
        published_at=published_at.isoformat(),
    )


async def finalize_revealed_anecdotes(
    bot: discord.Client,
    db: psycopg.AsyncConnection,
    guild_id: int,
    anecdotes: list[Anecdote],
) -> None:
    """Close rating grace period on the given REVEALED anecdotes and update scores if needed.

    Only the anecdotes passed in are touched — never every REVEALED anecdote in the guild's
    history — so an anecdote whose own grace deadline hasn't expired yet isn't closed early just
    because a different anecdote in the same guild happened to expire first.
    """
    guild = await Guild.get(db, guild_id)
    if guild is None or guild.channel_id is None:
        return

    channel = cast("discord.abc.Messageable | None", bot.get_channel(guild.channel_id))
    if channel is None:
        return

    any_bonus_changed = False
    discord_guild = bot.get_guild(guild_id)

    for anecdote in anecdotes:
        quality_votes = await QualityVote.list(db, anecdote_id=anecdote.id)
        current_ratings = [qv.rating for qv in quality_votes]
        original_ratings = [
            qv.rating_at_reveal
            for qv in quality_votes
            if qv.rating_at_reveal is not None
        ]
        current_bonus = quality_bonus(current_ratings)
        original_bonus = quality_bonus(original_ratings)

        if current_bonus != original_bonus:
            any_bonus_changed = True
            await adjust_points(
                db, guild_id, anecdote.author_id, current_bonus - original_bonus
            )

        if anecdote.reveal_message_id is not None:
            try:
                reveal_msg = await channel.fetch_message(anecdote.reveal_message_id)
                votes = await Vote.list(db, anecdote_id=anecdote.id)
                players = {
                    p.user_id: p for p in await Player.list(db, guild_id=guild_id)
                }
                choices = await get_choices(db, anecdote.id)
                original_map = {
                    qv.user_id: qv.rating_at_reveal
                    for qv in quality_votes
                    if qv.rating_at_reveal is not None
                }
                embed = build_reveal_embed(
                    anecdote,
                    votes,
                    quality_votes,
                    players,
                    discord_guild,
                    choices,
                    original_ratings=original_map,
                )
                await reveal_msg.edit(embed=embed, view=None)
            except discord.NotFound:
                pass

        await snapshot_ratings(db, anecdote.id)
        await Anecdote.update(db, anecdote.id, revealed_at=None)

    if any_bonus_changed and guild.leaderboard_message_id is not None:
        try:
            lb_msg = await channel.fetch_message(guild.leaderboard_message_id)
            entries = await LeaderboardEntry.list(db, guild_id=guild_id)
            if entries:
                players = {
                    p.user_id: p for p in await Player.list(db, guild_id=guild_id)
                }
                lb_embed = build_leaderboard_embed(entries, players, discord_guild)
                await lb_msg.edit(embed=lb_embed)
        except discord.NotFound:
            pass


async def publish_and_open_voting(
    bot: discord.Client, db: psycopg.AsyncConnection, guild_id: int
) -> Anecdote | None:
    """Publish the next anecdote with its MCQ, or warn once if the queue is empty."""
    guild = await Guild.get(db, guild_id)
    assert guild is not None

    anecdote = await publish_next_anecdote(bot, db, guild_id)
    if anecdote is None:
        await send_empty_queue_warning(bot, db, guild)
        return None

    return await finish_publishing(bot, db, guild, anecdote)


async def recover_stuck_publications(
    bot: discord.Client, db: psycopg.AsyncConnection, guild_id: int
) -> int:
    """Recover anecdotes stuck in RUNNING from a previous crash. Returns the count recovered."""
    guild = await Guild.get(db, guild_id)
    if guild is None or guild.channel_id is None:
        return 0

    stuck = await Anecdote.list(db, guild_id=guild_id, state=AnecdoteState.RUNNING)
    for anecdote in stuck:
        if anecdote.anecdote_message_id is not None:
            await finish_publishing(bot, db, guild, anecdote)
        else:
            await Anecdote.update(db, anecdote.id, state=AnecdoteState.PENDING)
    return len(stuck)


async def refresh_published_reveal_dates(
    bot: discord.Client, db: psycopg.AsyncConnection, guild_id: int
) -> None:
    """Update the displayed reveal date on every PUBLISHED anecdote's message."""
    guild = await Guild.get(db, guild_id)
    if guild is None or guild.channel_id is None:
        return

    channel = cast("discord.abc.Messageable | None", bot.get_channel(guild.channel_id))
    if channel is None:
        return

    days_off = parse_days_off(guild.days_off)
    tz = ZoneInfo(guild.timezone)
    published = await Anecdote.list(
        db, guild_id=guild_id, state=AnecdoteState.PUBLISHED
    )

    for anecdote in published:
        if anecdote.anecdote_message_id is None or anecdote.published_at is None:
            continue
        published_at = datetime.fromisoformat(anecdote.published_at)
        reveal_at = next_reveal_datetime(
            published_at, guild.reveal_interval_days, guild.reveal_time, days_off, tz
        )
        message = await channel.fetch_message(anecdote.anecdote_message_id)
        image_url = await resolve_image_url(bot, db, anecdote.id)
        embeds = build_anecdote_embed(anecdote, image_url, reveal_at)
        await message.edit(embeds=embeds)


async def restore_active_views(
    bot: discord.Client, db: psycopg.AsyncConnection
) -> None:
    """Re-register a persistent MCQ view for every still-open anecdote, once on startup.

    McqView instances only live in memory for the process that created them, so a restart
    otherwise leaves already-published messages with a select menu nothing responds to.
    """
    published = await Anecdote.list(db, state=AnecdoteState.PUBLISHED)
    restored = 0
    for anecdote in published:
        if anecdote.anecdote_message_id is None:
            continue
        guild = await Guild.get(db, anecdote.guild_id)
        if guild is None or guild.channel_id is None:
            continue
        if bot.get_guild(anecdote.guild_id) is None:
            continue

        options = await build_mcq_options(db, anecdote)
        view = McqView(anecdote.id, options)
        bot.add_view(view, message_id=anecdote.anecdote_message_id)
        restored += 1

    logger.info("Restored %d/%d MCQ view(s)", restored, len(published))

    revealed = await Anecdote.list(db, state=AnecdoteState.REVEALED)
    restored_rating = 0
    for anecdote in revealed:
        if anecdote.reveal_message_id is None or anecdote.revealed_at is None:
            continue
        guild = await Guild.get(db, anecdote.guild_id)
        if guild is None or guild.channel_id is None:
            continue
        if bot.get_guild(anecdote.guild_id) is None:
            continue

        view = RatingOnlyView(anecdote.id)
        bot.add_view(view, message_id=anecdote.reveal_message_id)
        restored_rating += 1

    logger.info("Restored %d/%d rating view(s)", restored_rating, len(revealed))
