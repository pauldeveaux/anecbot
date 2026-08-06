import psycopg

from anecbot.models.anecdote_choice import AnecdoteChoice
from anecbot.models.enums import AnecdoteState


async def get_or_create_label_id(
    db: psycopg.AsyncConnection, guild_id: int, label: str
) -> int:
    """Return the id of the shared label row for (guild_id, label), creating it if needed."""
    cursor = await db.execute(
        "INSERT INTO anecdote_choice_labels (guild_id, label) VALUES (%s, %s) "
        "ON CONFLICT (guild_id, label) DO UPDATE SET label = excluded.label "
        "RETURNING id",
        (guild_id, label),
    )
    row = await cursor.fetchone()
    await db.commit()
    assert row is not None
    return row[0]


async def insert_choice(
    db: psycopg.AsyncConnection, anecdote_id: int, label_id: int, is_correct: int
) -> int:
    """Insert a choice row for an anecdote pointing at a shared label, return its id."""
    cursor = await db.execute(
        "INSERT INTO anecdote_choices (anecdote_id, label_id, is_correct) "
        "VALUES (%s, %s, %s) RETURNING id",
        (anecdote_id, label_id, is_correct),
    )
    row = await cursor.fetchone()
    await db.commit()
    assert row is not None
    return row[0]


async def list_choices(
    db: psycopg.AsyncConnection, anecdote_id: int
) -> list[AnecdoteChoice]:
    """Return all MCQ choices for an anecdote, with their label text resolved."""
    cursor = await db.execute(
        "SELECT c.id, c.anecdote_id, l.label, c.is_correct "
        "FROM anecdote_choices c "
        "JOIN anecdote_choice_labels l ON l.id = c.label_id "
        "WHERE c.anecdote_id = %s",
        (anecdote_id,),
    )
    rows = await cursor.fetchall()
    return [
        AnecdoteChoice(id=row[0], anecdote_id=row[1], label=row[2], is_correct=row[3])
        for row in rows
    ]


async def repoint_label(
    db: psycopg.AsyncConnection, old_label_id: int, new_label_id: int
) -> None:
    """Repoint every choice using old_label_id to new_label_id instead."""
    await db.execute(
        "UPDATE anecdote_choices SET label_id = %s WHERE label_id = %s",
        (new_label_id, old_label_id),
    )
    await db.commit()


async def count_created_today(
    db: psycopg.AsyncConnection, guild_id: int, author_id: int
) -> int:
    """Count anecdotes created today (UTC) by the author in the guild."""
    cursor = await db.execute(
        "SELECT COUNT(*) FROM anecdotes "
        "WHERE guild_id = %s AND author_id = %s AND created_at::date = CURRENT_DATE",
        (guild_id, author_id),
    )
    row = await cursor.fetchone()
    assert row is not None
    return row[0]


async def has_any_for_user(
    db: psycopg.AsyncConnection, guild_id: int, user_id: int
) -> bool:
    """Return whether the user has authored any anecdote in the guild.

    Targets are stored as frozen text labels in anecdote_choices, not as a live reference to a
    player row, so being a past target never blocks a player row from being deleted.
    """
    cursor = await db.execute(
        "SELECT 1 FROM anecdotes WHERE guild_id = %s AND author_id = %s LIMIT 1",
        (guild_id, user_id),
    )
    row = await cursor.fetchone()
    return row is not None


async def delete_pending_by_author(
    db: psycopg.AsyncConnection, guild_id: int, author_id: int
) -> int:
    """Delete the author's own PENDING anecdotes in the guild, return the count deleted."""
    cursor = await db.execute(
        "DELETE FROM anecdotes WHERE guild_id = %s AND author_id = %s AND state = %s",
        (guild_id, author_id, AnecdoteState.PENDING),
    )
    await db.commit()
    return cursor.rowcount
