import psycopg


async def delete_all_guild_data(db: psycopg.AsyncConnection, guild_id: int) -> None:
    """Delete every vote, anecdote, leaderboard entry, player, and choice label for the guild."""
    await db.execute("DELETE FROM votes WHERE guild_id = %s", (guild_id,))
    await db.execute("DELETE FROM anecdotes WHERE guild_id = %s", (guild_id,))
    await db.execute("DELETE FROM leaderboard WHERE guild_id = %s", (guild_id,))
    await db.execute("DELETE FROM players WHERE guild_id = %s", (guild_id,))
    await db.execute(
        "DELETE FROM anecdote_choice_labels WHERE guild_id = %s", (guild_id,)
    )
    await db.commit()


async def list_guild_ids_past_grace(
    db: psycopg.AsyncConnection, cutoff_iso: str
) -> list[int]:
    """Return guild ids removed before the cutoff, i.e. past their grace period."""
    try:
        async with db.cursor() as cursor:
            await cursor.execute(
                "SELECT guild_id FROM guilds WHERE removed_at IS NOT NULL AND removed_at < %s",
                (cutoff_iso,),
            )
            rows = await cursor.fetchall()
    except BaseException:
        await db.rollback()
        raise
    else:
        await db.rollback()
    return [row[0] for row in rows]
