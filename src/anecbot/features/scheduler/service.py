import logging
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import psycopg
import discord

from anecbot.features.leaderboard.service import (
    claim_leaderboard_reset_cycle,
    mark_leaderboard_reset_published,
    publish_leaderboard,
    reset_leaderboard,
)
from anecbot.features.lifecycle.service import purge_expired_removed_guilds
from anecbot.features.next.repository import last_published_at
from anecbot.features.publisher.service import (
    finalize_revealed_anecdotes,
    publish_and_open_voting,
    recover_stuck_publications,
)
from anecbot.models.anecdote import Anecdote
from anecbot.features.revealer.service import reveal_due_anecdotes
from anecbot.models.enums import AnecdoteState, LeaderboardResetMode
from anecbot.models.guild import Guild
from anecbot.utils.time import (
    UTC,
    add_months,
    clamped_month_date,
    next_active_day,
    parse_days_off,
    parse_time,
    to_local,
)

logger = logging.getLogger(__name__)


async def _list_active_started_guilds(db: psycopg.AsyncConnection) -> list[Guild]:
    """Return started guilds that are not in their removal grace period."""
    return [
        guild for guild in await Guild.list(db, started=1) if guild.removed_at is None
    ]


def is_publication_due(
    last_published: datetime | None,
    interval_days: int,
    publish_time: str,
    days_off: set[int],
    now: datetime,
    tz: ZoneInfo = UTC,
) -> bool:
    """Return whether a publication is due now, given the last one (or None if never)."""
    local_now = to_local(now, tz)
    target_time = parse_time(publish_time)
    if last_published is None:
        today = local_now.date()
        return today.weekday() not in days_off and local_now.time() >= target_time
    local_last = to_local(last_published, tz)
    target_date = next_active_day(local_last.date(), interval_days, days_off)
    return local_now.date() >= target_date and local_now.time() >= target_time


async def check_publication_for_guild(
    bot: discord.Client, db: psycopg.AsyncConnection, guild: Guild, now: datetime
) -> bool:
    """Trigger publication for the guild if due. Returns whether it was triggered."""
    if not guild.started or guild.channel_id is None:
        return False

    await recover_stuck_publications(bot, db, guild.guild_id)

    days_off = parse_days_off(guild.days_off)
    last_pub_str = await last_published_at(db, guild.guild_id)
    last_pub = datetime.fromisoformat(last_pub_str) if last_pub_str else None
    tz = ZoneInfo(guild.timezone)

    if not is_publication_due(
        last_pub, guild.interval_days, guild.publish_time, days_off, now, tz
    ):
        return False

    await publish_and_open_voting(bot, db, guild.guild_id)
    return True


async def check_publications(
    bot: discord.Client, db: psycopg.AsyncConnection, now: datetime
) -> int:
    """Check every started guild and trigger publication where due. Returns the count triggered."""
    guilds = await _list_active_started_guilds(db)
    triggered = 0
    for guild in guilds:
        try:
            if await check_publication_for_guild(bot, db, guild, now):
                triggered += 1
        except Exception:
            logger.exception("Publication check failed for guild %s", guild.guild_id)
    return triggered


async def check_reveal_for_guild(
    bot: discord.Client, db: psycopg.AsyncConnection, guild: Guild, now: datetime
) -> int:
    """Reveal every due anecdote for the guild if it's active. Returns the count revealed."""
    if not guild.started or guild.channel_id is None:
        return 0
    revealed = await reveal_due_anecdotes(bot, db, guild.guild_id, now)
    return len(revealed)


async def check_reveals(
    bot: discord.Client, db: psycopg.AsyncConnection, now: datetime
) -> int:
    """Check every started guild and reveal anecdotes where due. Returns the total revealed."""
    guilds = await _list_active_started_guilds(db)
    total = 0
    for guild in guilds:
        try:
            total += await check_reveal_for_guild(bot, db, guild, now)
        except Exception:
            logger.exception("Reveal check failed for guild %s", guild.guild_id)
    return total


def is_leaderboard_reset_due(
    last_reset: datetime | None,
    mode: LeaderboardResetMode,
    interval: int,
    anchor: int | None,
    reset_time: str,
    now: datetime,
    tz: ZoneInfo = UTC,
) -> bool:
    """Return whether the leaderboard reset is due now, given the last reset (or None if never)."""
    if mode == LeaderboardResetMode.NEVER:
        return False

    local_now = to_local(now, tz)
    local_last = to_local(last_reset, tz) if last_reset is not None else None
    target_time = parse_time(reset_time)

    if mode == LeaderboardResetMode.DAILY:
        if local_last is None:
            return local_now.time() >= target_time
        target_dt = datetime.combine(
            local_last.date() + timedelta(days=interval), target_time
        )
        return local_now >= target_dt

    if mode == LeaderboardResetMode.WEEKLY:
        assert anchor is not None
        if local_last is None:
            current_monday = local_now.date() - timedelta(days=local_now.weekday())
            target_date = current_monday + timedelta(days=anchor)
        else:
            target_date = local_last.date() + timedelta(weeks=interval)
        return local_now >= datetime.combine(target_date, target_time)

    if mode == LeaderboardResetMode.MONTHLY:
        assert anchor is not None
        if local_last is None:
            target_date = clamped_month_date(local_now.year, local_now.month, anchor)
        else:
            year, month = add_months(local_last.year, local_last.month, interval)
            target_date = clamped_month_date(year, month, anchor)
        return local_now >= datetime.combine(target_date, target_time)

    assert anchor is not None
    if local_last is None:
        target_date = date(local_now.year, 1, 1) + timedelta(days=anchor - 1)
    else:
        target_date = date(local_last.year + interval, 1, 1) + timedelta(
            days=anchor - 1
        )
    return local_now >= datetime.combine(target_date, target_time)


async def check_leaderboard_reset_for_guild(
    bot: discord.Client, db: psycopg.AsyncConnection, guild: Guild, now: datetime
) -> bool:
    """Publish final standings and reset the leaderboard for the guild if due.

    Split into two checkpoints (claimed -> published -> reset) so a crash mid-flight can resume
    without silently re-triggering the due-check forever: once claimed, only the not-yet-completed
    steps (publish, then reset) are retried.
    """
    if not guild.started or guild.channel_id is None:
        return False

    if guild.leaderboard_reset_in_progress:
        if not guild.leaderboard_reset_published:
            await publish_leaderboard(bot, db, guild.guild_id)
            await mark_leaderboard_reset_published(db, guild.guild_id)
        await reset_leaderboard(db, guild.guild_id, now)
        return True

    last_reset = (
        datetime.fromisoformat(guild.last_leaderboard_reset_at)
        if guild.last_leaderboard_reset_at
        else None
    )
    tz = ZoneInfo(guild.timezone)

    if not is_leaderboard_reset_due(
        last_reset,
        guild.leaderboard_reset_mode,
        guild.leaderboard_reset_interval,
        guild.leaderboard_reset_anchor,
        guild.leaderboard_reset_time,
        now,
        tz,
    ):
        return False

    if not await claim_leaderboard_reset_cycle(db, guild.guild_id):
        return False

    await publish_leaderboard(bot, db, guild.guild_id)
    await mark_leaderboard_reset_published(db, guild.guild_id)
    await reset_leaderboard(db, guild.guild_id, now)
    return True


async def check_leaderboard_resets(
    bot: discord.Client, db: psycopg.AsyncConnection, now: datetime
) -> int:
    """Check every started guild and reset the leaderboard where due. Returns the count triggered."""
    guilds = await _list_active_started_guilds(db)
    triggered = 0
    for guild in guilds:
        try:
            if await check_leaderboard_reset_for_guild(bot, db, guild, now):
                triggered += 1
        except Exception:
            logger.exception(
                "Leaderboard reset check failed for guild %s", guild.guild_id
            )
    return triggered


async def check_rating_grace_period_for_guild(
    bot: discord.Client, db: psycopg.AsyncConnection, guild: Guild, now: datetime
) -> int:
    """Finalize REVEALED anecdotes whose rating grace period has expired. Returns count finalized."""
    if not guild.started or guild.channel_id is None:
        return 0

    revealed = await Anecdote.list(
        db, guild_id=guild.guild_id, state=AnecdoteState.REVEALED
    )
    expired = []
    for anecdote in revealed:
        if anecdote.revealed_at is None:
            continue
        revealed_at = datetime.fromisoformat(anecdote.revealed_at)
        truncated = revealed_at.replace(second=0, microsecond=0)
        deadline = truncated + timedelta(minutes=guild.rating_grace_period_minutes)
        if now >= deadline:
            expired.append(anecdote)

    if expired:
        logger.info(
            "Rating grace period expired for %d anecdote(s) in guild %s",
            len(expired),
            guild.guild_id,
        )
        await finalize_revealed_anecdotes(bot, db, guild.guild_id, expired)
    return len(expired)


async def check_rating_grace_periods(
    bot: discord.Client, db: psycopg.AsyncConnection, now: datetime
) -> int:
    """Check every started guild and finalize expired rating grace periods."""
    guilds = await _list_active_started_guilds(db)
    total = 0
    for guild in guilds:
        try:
            total += await check_rating_grace_period_for_guild(bot, db, guild, now)
        except Exception:
            logger.exception(
                "Rating grace period check failed for guild %s", guild.guild_id
            )
    return total


async def check_guild_grace_expirations(
    db: psycopg.AsyncConnection, now: datetime
) -> int:
    """Purge every removed guild whose grace period has elapsed. Returns the count purged."""
    return await purge_expired_removed_guilds(db, now)
