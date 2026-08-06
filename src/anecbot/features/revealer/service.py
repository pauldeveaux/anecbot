import logging
from datetime import datetime, timedelta, timezone
from typing import cast
from zoneinfo import ZoneInfo

import psycopg
import discord

from anecbot.features.anecdote.service import get_choices
from anecbot.features.leaderboard.service import award_points, publish_leaderboard
from anecbot.features.publisher.views import RatingOnlyView
from anecbot.features.quality_vote.service import quality_bonus
from anecbot.features.revealer.repository import claim_points_award, snapshot_ratings
from anecbot.models.anecdote import Anecdote
from anecbot.models.anecdote_choice import AnecdoteChoice
from anecbot.models.enums import AnecdoteState
from anecbot.models.guild import Guild
from anecbot.models.player import Player
from anecbot.models.quality_vote import QualityVote
from anecbot.models.vote import Vote
from anecbot.utils.player import display_name
from anecbot.utils.text import ZERO_WIDTH_SPACE, with_blank_lines
from anecbot.utils.time import next_reveal_datetime, parse_days_off, utcnow

logger = logging.getLogger(__name__)

MAX_VOTES_FIELD_LENGTH = 1000  # stay under Discord's 1024-char embed field value limit


def _format_rating(
    rating: int | None,
    user_id: int,
    original_ratings: dict[int, int] | None,
) -> str | None:
    """Format a rating with optional strikethrough when it changed since reveal."""
    if rating is None:
        return None
    if original_ratings is not None and user_id in original_ratings:
        old = original_ratings[user_id]
        if old != rating:
            return f"⭐ ~~{old}/5~~ {rating}/5"
    return f"⭐ {rating}/5"


async def get_due_reveals(
    db: psycopg.AsyncConnection, guild_id: int, now: datetime
) -> list[Anecdote]:
    """Return PUBLISHED anecdotes past their reveal time, plus any REVEALING (mid-crash-recovery)."""
    guild = await Guild.get(db, guild_id)
    if guild is None:
        return []

    days_off = parse_days_off(guild.days_off)
    tz = ZoneInfo(guild.timezone)
    published = await Anecdote.list(
        db, guild_id=guild_id, state=AnecdoteState.PUBLISHED
    )

    due = list(
        await Anecdote.list(db, guild_id=guild_id, state=AnecdoteState.REVEALING)
    )
    for anecdote in published:
        assert anecdote.published_at is not None
        published_at = datetime.fromisoformat(anecdote.published_at)
        reveal_at = next_reveal_datetime(
            published_at, guild.reveal_interval_days, guild.reveal_time, days_off, tz
        )
        if reveal_at <= now:
            due.append(anecdote)
    return due


def build_reveal_embed(
    anecdote: Anecdote,
    votes: list[Vote],
    quality_votes: list[QualityVote],
    players: dict[int, Player],
    discord_guild: discord.Guild | None,
    choices: list[AnecdoteChoice],
    original_ratings: dict[int, int] | None = None,
    grace_deadline: datetime | None = None,
) -> discord.Embed:
    """Build the embed showing the anecdote's content, votes summary, and spoiler answer.

    The target and each guessed option are resolved through the anecdote's own choices, not
    the players dict (which only resolves voters' display names — real Discord users). Each
    voter's guess and quality rating are merged onto a single line when they cast both.
    """
    embed = discord.Embed(title="🔍 Révélation !", color=discord.Color.purple())
    embed.add_field(
        name=ZERO_WIDTH_SPACE, value=with_blank_lines(anecdote.content), inline=False
    )

    choice_labels = {c.id: c.label for c in choices}
    correct = next(c for c in choices if c.is_correct)
    correct_value = correct.id
    target_name = correct.label

    vote_by_user = {v.user_id: v for v in votes}
    rating_by_user = {qv.user_id: qv.rating for qv in quality_votes}
    voter_ids = [*vote_by_user, *(u for u in rating_by_user if u not in vote_by_user)]

    lines = []
    for user_id in voter_ids:
        voter = players.get(user_id)
        voter_name = display_name(voter, discord_guild) if voter else str(user_id)
        vote = vote_by_user.get(user_id)
        rating = rating_by_user.get(user_id)
        rating_text = _format_rating(rating, user_id, original_ratings)
        if vote is not None:
            guessed_name = choice_labels.get(vote.voted_for_id, str(vote.voted_for_id))
            mark = "✅" if vote.voted_for_id == correct_value else "❌"
            line = f"{mark} {voter_name} → {guessed_name}"
            if rating_text is not None:
                line += f" · {rating_text}"
        else:
            assert rating_text is not None
            line = f"{voter_name} · {rating_text}"
        lines.append(line)

    if lines:
        votes_value = "\n".join(lines)
        if len(votes_value) > MAX_VOTES_FIELD_LENGTH:
            correct_count = sum(1 for v in votes if v.voted_for_id == correct_value)
            votes_value = f"✅ {correct_count}/{len(votes)} ont deviné juste"
    else:
        votes_value = "Aucun vote."

    embed.add_field(name="🗳️ Votes", value=votes_value, inline=False)
    embed.add_field(name="🎯 Réponse", value=f"|| {target_name} ||", inline=True)

    author = players.get(anecdote.author_id)
    author_name = (
        display_name(author, discord_guild) if author else str(anecdote.author_id)
    )
    embed.add_field(name="✍️ Auteur", value=author_name, inline=True)

    ratings = [qv.rating for qv in quality_votes]
    if ratings:
        average = sum(ratings) / len(ratings)
        bonus = quality_bonus(ratings)
        if original_ratings is not None:
            old_ratings_list = [
                original_ratings[qv.user_id]
                for qv in quality_votes
                if qv.user_id in original_ratings
            ]
            old_average = (
                sum(old_ratings_list) / len(old_ratings_list)
                if old_ratings_list
                else None
            )
            old_bonus = quality_bonus(old_ratings_list)
            if old_bonus != bonus and old_average is not None:
                average_value = (
                    f"~~{old_average:.1f}/5~~ {average:.1f}/5 "
                    f"({len(ratings)} vote(s)) → "
                    f"~~{old_bonus:+d}~~ {bonus:+d} pt(s) auteur"
                )
            else:
                average_value = f"{average:.1f}/5 ({len(ratings)} vote(s)) → {bonus:+d} pt(s) auteur"
        else:
            average_value = (
                f"{average:.1f}/5 ({len(ratings)} vote(s)) → {bonus:+d} pt(s) auteur"
            )
        embed.add_field(name="⭐ Note moyenne", value=average_value, inline=False)

    if grace_deadline is not None:
        from anecbot.utils.time import DISCORD_RELATIVE

        unix = int(grace_deadline.replace(tzinfo=timezone.utc).timestamp())
        embed.add_field(
            name="⏳ Notes modifiables",
            value=f"Jusqu'à <t:{unix}:{DISCORD_RELATIVE}>",
            inline=False,
        )

    return embed


async def reveal_anecdote(
    bot: discord.Client, db: psycopg.AsyncConnection, anecdote: Anecdote
) -> Anecdote:
    """Close voting, award points, reply with the reveal, mark REVEALED.

    Split into two checkpoints (PUBLISHED -> REVEALING -> REVEALED) so a crash mid-flight can
    resume safely: award_points is gated by the points_awarded flag (claimed atomically before
    awarding), so a retry after a crash never awards points twice; once REVEALING is reached,
    only the reply-sending step (guarded by reveal_message_id) can still run again.
    """
    guild = await Guild.get(db, anecdote.guild_id)
    assert guild is not None
    assert guild.channel_id is not None
    assert anecdote.anecdote_message_id is not None

    channel = cast("discord.abc.Messageable | None", bot.get_channel(guild.channel_id))
    assert channel is not None
    message = await channel.fetch_message(anecdote.anecdote_message_id)

    votes = await Vote.list(db, anecdote_id=anecdote.id)
    quality_votes = await QualityVote.list(db, anecdote_id=anecdote.id)
    quality_ratings = [qv.rating for qv in quality_votes]
    players = {p.user_id: p for p in await Player.list(db, guild_id=anecdote.guild_id)}
    discord_guild = bot.get_guild(anecdote.guild_id)

    choices = await get_choices(db, anecdote.id)
    correct_value = next(c.id for c in choices if c.is_correct)

    if anecdote.state == AnecdoteState.PUBLISHED:
        await message.edit(view=None)
        if await claim_points_award(db, anecdote.id):
            await snapshot_ratings(db, anecdote.id)
            await award_points(
                db,
                anecdote.guild_id,
                votes,
                correct_value,
                anecdote.author_id,
                quality_ratings,
            )
        anecdote = await Anecdote.update(db, anecdote.id, state=AnecdoteState.REVEALING)
        logger.info("Anecdote %s revealed for guild %s", anecdote.id, anecdote.guild_id)

    if anecdote.reveal_message_id is None:
        grace_deadline = utcnow() + timedelta(minutes=guild.rating_grace_period_minutes)
        embed = build_reveal_embed(
            anecdote,
            votes,
            quality_votes,
            players,
            discord_guild,
            choices,
            grace_deadline=grace_deadline,
        )
        rating_view = RatingOnlyView(anecdote.id)
        reply = await channel.send(embed=embed, view=rating_view, reference=message)
        anecdote = await Anecdote.update(db, anecdote.id, reveal_message_id=reply.id)

    return await Anecdote.update(
        db, anecdote.id, state=AnecdoteState.REVEALED, revealed_at=utcnow().isoformat()
    )


async def reveal_due_anecdotes(
    bot: discord.Client, db: psycopg.AsyncConnection, guild_id: int, now: datetime
) -> list[Anecdote]:
    """Reveal every due anecdote in the guild, including any left REVEALING from a crash."""
    due = await get_due_reveals(db, guild_id, now)
    revealed = [await reveal_anecdote(bot, db, anecdote) for anecdote in due]
    if revealed:
        await publish_leaderboard(bot, db, guild_id)
    return revealed
