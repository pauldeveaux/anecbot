import psycopg


async def claim_points_award(db: psycopg.AsyncConnection, anecdote_id: int) -> bool:
    """Atomically claim the points award for the anecdote; return False if already claimed."""
    cursor = await db.execute(
        "UPDATE anecdotes SET points_awarded = 1 WHERE id = %s AND points_awarded = 0",
        (anecdote_id,),
    )
    await db.commit()
    return cursor.rowcount > 0


async def snapshot_ratings(db: psycopg.AsyncConnection, anecdote_id: int) -> None:
    """Copy each quality vote's current rating into rating_at_reveal."""
    await db.execute(
        "UPDATE anecdote_quality_votes SET rating_at_reveal = rating "
        "WHERE anecdote_id = %s",
        (anecdote_id,),
    )
    await db.commit()
