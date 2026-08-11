import logging
from datetime import datetime
from typing import cast

import psycopg
import discord

from anecbot.features.leaderboard.repository import (
    claim_leaderboard_reset,
    count_accused_by_label,
    count_correct_votes_by_user,
    count_revealed_by_author,
    count_votes_by_user,
    delete_all_entries,
    mark_leaderboard_published,
)
from anecbot.features.quality_vote.service import quality_bonus
from anecbot.models.enums import LeaderboardKind
from anecbot.models.guild import Guild
from anecbot.models.leaderboard import LeaderboardEntry
from anecbot.models.player import Player
from anecbot.models.vote import Vote
from anecbot.utils.player import display_name

logger = logging.getLogger(__name__)

MAX_LEADERBOARD_ENTRIES = 20


async def _add_points(
    db: psycopg.AsyncConnection, guild_id: int, user_id: int, points: int
) -> None:
    """Increment a user's leaderboard points by the given amount, floored at 0."""
    entry = await LeaderboardEntry.get(db, guild_id, user_id)
    current = entry.points if entry else 0
    await LeaderboardEntry.upsert(
        db, guild_id, user_id, points=max(0, current + points)
    )


async def adjust_points(
    db: psycopg.AsyncConnection, guild_id: int, user_id: int, delta: int
) -> None:
    """Apply a point delta to a user's leaderboard entry (can be negative), floored at 0."""
    await _add_points(db, guild_id, user_id, delta)


async def award_points(
    db: psycopg.AsyncConnection,
    guild_id: int,
    votes: list[Vote],
    correct_value: int,
    author_id: int,
    quality_ratings: list[int],
) -> None:
    """Award +1 to each correct voter and a quality-based bonus to the anecdote's author.

    correct_value is a user_id in roster mode or an anecdote_choices.id in custom mode —
    whatever Vote.voted_for_id means for this anecdote. The author's bonus is derived from
    quality_ratings via quality_vote.service.quality_bonus — 0 if no quality votes were cast.
    """
    for vote in votes:
        if vote.voted_for_id == correct_value:
            await _add_points(db, guild_id, vote.user_id, 1)
    await _add_points(db, guild_id, author_id, quality_bonus(quality_ratings))


def build_player_entries(
    rows: list[tuple[int, str]],
    players: dict[int, Player],
    discord_guild: discord.Guild | None,
) -> list[tuple[int, str]]:
    """Build (user_id, label) pairs for each row, capped to MAX_LEADERBOARD_ENTRIES.

    label is the full "rank. name — value" line shown in the leaderboard embed.
    """
    shown = rows[:MAX_LEADERBOARD_ENTRIES]
    entries = []
    for rank, (user_id, value) in enumerate(shown, start=1):
        player = players.get(user_id)
        name = display_name(player, discord_guild) if player else str(user_id)
        entries.append((user_id, f"{rank}. {name} — {value}"))
    return entries


def build_ranked_embed(
    title: str,
    rows: list[tuple[int, str]],
    empty_message: str,
    players: dict[int, Player],
    discord_guild: discord.Guild | None,
) -> discord.Embed:
    """Build a ranked leaderboard embed, listing each entry's rank/name/value, capped to a top-N."""
    player_entries = build_player_entries(rows, players, discord_guild)
    remaining = len(rows) - len(player_entries)

    if not rows:
        description = empty_message
    else:
        description = "\n".join(label for _, label in player_entries)
        if remaining > 0:
            description += f"\n... et {remaining} joueur(s) de plus"

    return discord.Embed(
        title=title, description=description, color=discord.Color.gold()
    )


def build_label_ranked_embed(
    title: str, rows: list[tuple[str, str]], empty_message: str
) -> discord.Embed:
    """Build a ranked embed for a label-keyed leaderboard (not tied to a Discord user_id).

    Unlike build_ranked_embed, rows are already display-ready text (e.g. an anecdote target's
    interned label), so there's no Player/display-name resolution step.
    """
    shown = rows[:MAX_LEADERBOARD_ENTRIES]
    remaining = len(rows) - len(shown)

    if not rows:
        description = empty_message
    else:
        description = "\n".join(
            f"{rank}. {label} — {value}"
            for rank, (label, value) in enumerate(shown, start=1)
        )
        if remaining > 0:
            description += f"\n... et {remaining} de plus"

    return discord.Embed(
        title=title, description=description, color=discord.Color.gold()
    )


def build_leaderboard_embed(
    entries: list[LeaderboardEntry],
    players: dict[int, Player],
    discord_guild: discord.Guild | None,
) -> discord.Embed:
    """Build the header embed for the points leaderboard, capped to a top-N."""
    ranked = sorted(entries, key=lambda e: e.points, reverse=True)
    rows = [(e.user_id, f"{e.points} pt(s)") for e in ranked]
    return build_ranked_embed(
        "🏆 Classement", rows, "Aucun point pour l'instant.", players, discord_guild
    )


async def get_ranked_entries(
    db: psycopg.AsyncConnection, guild_id: int, kind: LeaderboardKind
) -> list[tuple[int, str]]:
    """Return (user_id, formatted_value) pairs for the given leaderboard kind, ranked descending."""
    if kind == LeaderboardKind.POINTS:
        entries = await LeaderboardEntry.list(db, guild_id=guild_id)
        ranked = sorted(entries, key=lambda e: e.points, reverse=True)
        return [(e.user_id, f"{e.points} pt(s)") for e in ranked]

    if kind == LeaderboardKind.VOTES:
        rows = await count_votes_by_user(db, guild_id)
        return [(user_id, f"{count} vote(s)") for user_id, count in rows]

    if kind == LeaderboardKind.PUBLISHED:
        rows = await count_revealed_by_author(db, guild_id)
        return [(user_id, f"{count} anecdote(s)") for user_id, count in rows]

    votes_cast = dict(await count_votes_by_user(db, guild_id))
    correct_votes = await count_correct_votes_by_user(db, guild_id)
    ranked = sorted(
        (
            (user_id, correct_votes.get(user_id, 0), cast_count)
            for user_id, cast_count in votes_cast.items()
            if cast_count > 0
        ),
        key=lambda row: (row[1] / row[2], row[2]),
        reverse=True,
    )
    return [
        (user_id, f"{correct}/{cast} ({correct / cast * 100:.0f}%)")
        for user_id, correct, cast in ranked
    ]


async def get_accused_ranking(
    db: psycopg.AsyncConnection, guild_id: int
) -> list[tuple[str, str]]:
    """Return (label, formatted_value) pairs ranking accused-most-often targets, descending."""
    rows = await count_accused_by_label(db, guild_id)
    return [(label, f"{count} accusation(s)") for label, count in rows]


async def publish_leaderboard(
    bot: discord.Client, db: psycopg.AsyncConnection, guild_id: int
) -> None:
    """Send the current leaderboard standings to the guild's channel."""
    guild = await Guild.get(db, guild_id)
    if guild is None or guild.channel_id is None:
        return

    channel = cast("discord.abc.Messageable | None", bot.get_channel(guild.channel_id))
    if channel is None:
        return

    entries = await LeaderboardEntry.list(db, guild_id=guild_id)
    if not entries:
        return

    players = {p.user_id: p for p in await Player.list(db, guild_id=guild_id)}
    discord_guild = bot.get_guild(guild_id)
    embed = build_leaderboard_embed(entries, players, discord_guild)

    message = await channel.send(embed=embed)
    await Guild.upsert(db, guild_id, leaderboard_message_id=message.id)


async def claim_leaderboard_reset_cycle(
    db: psycopg.AsyncConnection, guild_id: int
) -> bool:
    """Atomically claim the leaderboard reset cycle; return False if one is already in progress."""
    return await claim_leaderboard_reset(db, guild_id)


async def mark_leaderboard_reset_published(
    db: psycopg.AsyncConnection, guild_id: int
) -> None:
    """Record that the pre-reset standings message was sent for the current cycle."""
    await mark_leaderboard_published(db, guild_id)


async def reset_leaderboard(
    db: psycopg.AsyncConnection, guild_id: int, now: datetime
) -> None:
    """Clear every leaderboard entry, stamp the reset time, and clear the reset checkpoint."""
    await delete_all_entries(db, guild_id)
    await Guild.upsert(
        db,
        guild_id,
        last_leaderboard_reset_at=now.isoformat(),
        leaderboard_reset_in_progress=0,
        leaderboard_reset_published=0,
    )
    logger.info("Leaderboard reset for guild %s", guild_id)
