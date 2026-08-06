import logging
from collections.abc import Sequence

import discord
import psycopg

from anecbot.features.anecdote.repository import (
    count_created_today,
    delete_pending_by_author,
    get_or_create_label_id,
    has_any_for_user,
    insert_choice,
    list_choices,
    repoint_label,
)
from anecbot.models.anecdote import Anecdote
from anecbot.models.anecdote_choice import AnecdoteChoice
from anecbot.models.anecdote_choice_label import AnecdoteChoiceLabel
from anecbot.models.anecdote_media import AnecdoteMedia
from anecbot.models.enums import AnecdoteState
from anecbot.models.guild import Guild

logger = logging.getLogger(__name__)


async def daily_limit_status(
    db: psycopg.AsyncConnection, guild_id: int, author_id: int
) -> tuple[bool, int]:
    """Return (reached, limit) for the author's daily submission limit."""
    guild = await Guild.get(db, guild_id)
    assert guild is not None
    if guild.daily_limit == 0:
        return False, 0
    count = await count_created_today(db, guild_id, author_id)
    return count >= guild.daily_limit, guild.daily_limit


async def create_anecdote(
    db: psycopg.AsyncConnection,
    guild_id: int,
    author_id: int,
    content: str,
    *,
    target_label: str,
    choice_labels: Sequence[str],
    media: Sequence[AnecdoteMedia] = (),
) -> Anecdote:
    """Create a new anecdote in PENDING state with its MCQ choices, clear the empty-queue flag.

    target_label and choice_labels are always plain text — resolved from the guild's roster at
    submission time if the author picked a registered player, or typed freely for a custom
    target — so there's a single representation regardless of how the target was chosen.

    media is a sequence of AnecdoteMedia used as plain data carriers (their id/anecdote_id/
    position fields are ignored and re-derived here, matching the collection order).
    """
    anecdote = await Anecdote.create(
        db, guild_id=guild_id, author_id=author_id, content=content
    )
    target_label_id = await get_or_create_label_id(db, guild_id, target_label)
    await insert_choice(db, anecdote.id, target_label_id, is_correct=1)
    for label in choice_labels:
        label_id = await get_or_create_label_id(db, guild_id, label)
        await insert_choice(db, anecdote.id, label_id, is_correct=0)
    for position, item in enumerate(media):
        await AnecdoteMedia.create(
            db,
            anecdote_id=anecdote.id,
            position=position,
            media_url=item.media_url,
            dm_channel_id=item.dm_channel_id,
            dm_message_id=item.dm_message_id,
            attachment_index=item.attachment_index,
        )
    await Guild.update(db, guild_id, queue_empty_warned=0)
    logger.info("Anecdote %s created for guild %s", anecdote.id, guild_id)
    return anecdote


async def backfill_migrated_target_labels(
    bot: discord.Client, db: psycopg.AsyncConnection
) -> int:
    """Resolve migration-backfilled numeric choice labels to real display names, once.

    migrations/0002_anecdote_choices.sql backfilled anecdote_choices from the dropped target_id
    column using the raw user id as text, since Discord display names aren't reachable from SQL.
    Once the bot is ready and has its member cache, replace any resolvable purely-numeric label
    with the member's current display name — including on already-REVEALED anecdotes, since a
    startup race could have let one reveal before this ran, leaving its choices with raw ids
    forever otherwise. Rewriting a REVEALED anecdote's labels doesn't touch the Discord message
    already sent for it; it only keeps the stored data consistent. Safe to call on every startup:
    once a label is resolved it's no longer numeric, so there's nothing left to redo on later runs.

    Label text is shared across anecdotes (anecdote_choice_labels), so resolving one numeric label
    fixes every anecdote choice that used it at once — resolved counts distinct labels fixed, not
    choice rows. If the resolved display name collides with a label already stored for the guild
    (e.g. also used as a custom target), choices are repointed to that existing row instead of
    renaming in place, to avoid violating the (guild_id, label) uniqueness constraint.
    """
    resolved = 0
    for label_row in await AnecdoteChoiceLabel.list(db):
        if not label_row.label.isdigit():
            continue
        guild = bot.get_guild(label_row.guild_id)
        if guild is None:
            continue
        member = guild.get_member(int(label_row.label))
        if member is None:
            continue
        new_label_id = await get_or_create_label_id(
            db, label_row.guild_id, member.display_name
        )
        if new_label_id != label_row.id:
            await repoint_label(db, label_row.id, new_label_id)
            await AnecdoteChoiceLabel.delete(db, label_row.id)
        resolved += 1
    if resolved:
        logger.info("Resolved %d migration-backfilled choice label(s)", resolved)
    return resolved


async def get_choices(
    db: psycopg.AsyncConnection, anecdote_id: int
) -> list[AnecdoteChoice]:
    """Return all MCQ choices for an anecdote (the target and its wrong choices)."""
    return await list_choices(db, anecdote_id)


async def get_media(
    db: psycopg.AsyncConnection, anecdote_id: int
) -> list[AnecdoteMedia]:
    """Return an anecdote's images in display order."""
    media = await AnecdoteMedia.list(db, anecdote_id=anecdote_id)
    return sorted(media, key=lambda m: m.position)


async def resolve_media_urls(
    bot: discord.Client, media_items: Sequence[AnecdoteMedia]
) -> list[str]:
    """Return each media item's current URL, refreshing attachment-sourced ones from their DM.

    Discord's attachment CDN URLs are signed and expire (~24h), so a URL stored at submission
    time can go stale by the time the anecdote is published or its embed is later rebuilt. An
    item is only re-fetched when it carries a dm_message_id (i.e. came from an attachment). If
    the source DM message is no longer reachable, that item is skipped (logged) rather than
    failing the whole batch.
    """
    urls = []
    for item in media_items:
        if item.dm_message_id is None:
            urls.append(item.media_url)
            continue
        assert item.dm_channel_id is not None
        try:
            channel = bot.get_channel(item.dm_channel_id) or await bot.fetch_channel(
                item.dm_channel_id
            )
            message = await channel.fetch_message(item.dm_message_id)  # type: ignore[union-attr]
            urls.append(message.attachments[item.attachment_index or 0].url)
        except (discord.HTTPException, IndexError) as error:
            logger.warning(
                "Could not refresh media %s for anecdote %s: %s",
                item.id,
                item.anecdote_id,
                error,
            )
    return urls


async def get_correct_choice(
    db: psycopg.AsyncConnection, anecdote_id: int
) -> AnecdoteChoice:
    """Return the choice that is the anecdote's actual target."""
    choices = await get_choices(db, anecdote_id)
    return next(c for c in choices if c.is_correct)


async def get_pending_by_author(
    db: psycopg.AsyncConnection, guild_id: int, author_id: int
) -> list[Anecdote]:
    """Return the author's PENDING anecdotes in the guild, most recent first."""
    anecdotes = await Anecdote.list(
        db, guild_id=guild_id, author_id=author_id, state=AnecdoteState.PENDING
    )
    return sorted(anecdotes, key=lambda a: (a.created_at, a.id), reverse=True)


async def get_owned_pending_anecdote(
    db: psycopg.AsyncConnection, anecdote_id: int, author_id: int
) -> Anecdote | None:
    """Return the anecdote if it exists, belongs to author_id, and is still PENDING."""
    anecdote = await Anecdote.get(db, anecdote_id)
    if (
        anecdote is None
        or anecdote.author_id != author_id
        or anecdote.state != AnecdoteState.PENDING
    ):
        return None
    return anecdote


async def update_content(
    db: psycopg.AsyncConnection, anecdote_id: int, content: str
) -> Anecdote:
    """Update a PENDING anecdote's content."""
    return await Anecdote.update(db, anecdote_id, content=content)


async def delete_anecdote(db: psycopg.AsyncConnection, anecdote_id: int) -> bool:
    """Delete an anecdote, return True if it existed."""
    return await Anecdote.delete(db, anecdote_id)


async def player_has_anecdotes(
    db: psycopg.AsyncConnection, guild_id: int, user_id: int
) -> bool:
    """Return whether the player has authored any anecdote in the guild."""
    return await has_any_for_user(db, guild_id, user_id)


async def discard_pending_anecdotes(
    db: psycopg.AsyncConnection, guild_id: int, author_id: int
) -> int:
    """Delete the author's own PENDING anecdotes (e.g. when they leave), return count deleted."""
    return await delete_pending_by_author(db, guild_id, author_id)
