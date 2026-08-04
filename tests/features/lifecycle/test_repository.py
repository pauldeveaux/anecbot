import psycopg
import pytest

from anecbot.features.lifecycle.repository import list_guild_ids_past_grace
from anecbot.models.guild import Guild

GUILD_ID = 100


@pytest.mark.asyncio
async def test_list_guild_ids_past_grace_leaves_no_open_transaction(db):
    """The connection is idle (not left mid-transaction) once the query returns."""
    await Guild.upsert(db, GUILD_ID, removed_at="2020-01-01T00:00:00")

    await list_guild_ids_past_grace(db, "2026-01-01T00:00:00")

    assert db.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
