from datetime import datetime

import psycopg

from anecbot.models.enums import AnecdoteState

_PUBLISHED_OR_REVEALED = (AnecdoteState.PUBLISHED, AnecdoteState.REVEALED)


async def count_total_published(
    db: psycopg.AsyncConnection,
    guild_id: int,
    states: tuple[AnecdoteState, ...] = _PUBLISHED_OR_REVEALED,
) -> int:
    """Count every anecdote ever in the guild in `states` (default: PUBLISHED/REVEALED)."""
    state_placeholders = ", ".join("%s" for _ in states)
    cursor = await db.execute(
        "SELECT COUNT(*) FROM anecdotes "
        f"WHERE guild_id = %s AND state IN ({state_placeholders})",
        (guild_id, *states),
    )
    row = await cursor.fetchone()
    assert row is not None
    return row[0]


async def get_author_publish_distances(
    db: psycopg.AsyncConnection, guild_id: int, author_id: int
) -> list[int]:
    """For each of the author's past published anecdotes, count how many others were published since."""
    cursor = await db.execute(
        "SELECT ("
        "  SELECT COUNT(*) FROM anecdotes b"
        "  WHERE b.guild_id = a.guild_id AND b.state IN (%s, %s)"
        "  AND b.published_at > a.published_at"
        ") AS distance "
        "FROM anecdotes a "
        "WHERE a.guild_id = %s AND a.author_id = %s AND a.state IN (%s, %s)",
        (*_PUBLISHED_OR_REVEALED, guild_id, author_id, *_PUBLISHED_OR_REVEALED),
    )
    rows = await cursor.fetchall()
    return [row[0] for row in rows]


async def get_author_publish_distances_bulk(
    db: psycopg.AsyncConnection,
    guild_id: int,
    author_ids: list[int],
    states: tuple[AnecdoteState, ...] = _PUBLISHED_OR_REVEALED,
) -> dict[int, list[int]]:
    """Same as get_author_publish_distances, batched, with history limited to `states`."""
    if not author_ids:
        return {}
    placeholders = ", ".join("%s" for _ in author_ids)
    state_placeholders = ", ".join("%s" for _ in states)
    cursor = await db.execute(
        "SELECT a.author_id, ("
        "  SELECT COUNT(*) FROM anecdotes b"
        f"  WHERE b.guild_id = a.guild_id AND b.state IN ({state_placeholders})"
        "  AND b.published_at > a.published_at"
        ") AS distance "
        "FROM anecdotes a "
        f"WHERE a.guild_id = %s AND a.author_id IN ({placeholders}) "
        f"AND a.state IN ({state_placeholders})",
        (*states, guild_id, *author_ids, *states),
    )
    rows = await cursor.fetchall()
    result: dict[int, list[int]] = {author_id: [] for author_id in author_ids}
    for author_id, distance in rows:
        result[author_id].append(distance)
    return result


async def get_last_reveal_time(
    db: psycopg.AsyncConnection, guild_id: int
) -> datetime | None:
    """Return when the guild's latest anecdote was revealed, or None if none has a revealed_at."""
    cursor = await db.execute(
        "SELECT MAX(revealed_at) FROM anecdotes WHERE guild_id = %s AND state = %s",
        (guild_id, AnecdoteState.REVEALED),
    )
    row = await cursor.fetchone()
    assert row is not None
    return datetime.fromisoformat(row[0]) if row[0] is not None else None
