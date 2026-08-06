from datetime import datetime, timedelta

import pytest

from anecbot.features.lifecycle.service import (
    mark_guild_removed,
    purge_expired_removed_guilds,
    purge_guild,
    restore_guild,
    wipe_guild_data,
)
from anecbot.models.anecdote import Anecdote
from anecbot.models.anecdote_choice_label import AnecdoteChoiceLabel
from anecbot.models.enums import AnecdoteState
from anecbot.models.guild import Guild
from anecbot.models.leaderboard import LeaderboardEntry
from anecbot.models.player import Player
from anecbot.models.vote import Vote

GUILD_ID = 100
OTHER_GUILD_ID = 200
AUTHOR_ID = 1
TARGET_ID = 2
VOTER_ID = 3


@pytest.mark.asyncio
async def test_wipe_guild_data_clears_everything_and_stops_game(db):
    """Votes, anecdotes, leaderboard entries, players, and choice labels are all deleted."""
    await Guild.upsert(db, GUILD_ID, started=1, started_at="2026-01-01T00:00:00")
    await Player.upsert(db, GUILD_ID, AUTHOR_ID, can_submit=1)
    await Player.upsert(db, GUILD_ID, TARGET_ID, can_be_target=1)
    anecdote = await Anecdote.create(
        db,
        guild_id=GUILD_ID,
        author_id=AUTHOR_ID,
        content="anecdote",
        state=AnecdoteState.PUBLISHED,
    )
    await Vote.upsert(db, anecdote.id, VOTER_ID, voted_for_id=TARGET_ID)
    await LeaderboardEntry.upsert(db, GUILD_ID, AUTHOR_ID, points=5)
    label = await AnecdoteChoiceLabel.create(db, guild_id=GUILD_ID, label="Cible")

    await wipe_guild_data(db, GUILD_ID)

    assert await Anecdote.list(db, guild_id=GUILD_ID) == []
    assert await Player.list(db, guild_id=GUILD_ID) == []
    assert await LeaderboardEntry.list(db, guild_id=GUILD_ID) == []
    assert await Vote.list(db, anecdote_id=anecdote.id) == []
    assert await AnecdoteChoiceLabel.get(db, label.id) is None
    guild = await Guild.get(db, GUILD_ID)
    assert guild is not None
    assert guild.started == 0
    assert guild.started_at is None


@pytest.mark.asyncio
async def test_wipe_guild_data_does_not_touch_other_guilds(db):
    """Only the target guild's data is deleted."""
    await Guild.upsert(db, GUILD_ID)
    await Guild.upsert(db, OTHER_GUILD_ID)
    await Player.upsert(db, OTHER_GUILD_ID, AUTHOR_ID, can_submit=1)

    await wipe_guild_data(db, GUILD_ID)

    other_players = await Player.list(db, guild_id=OTHER_GUILD_ID)
    assert len(other_players) == 1


@pytest.mark.asyncio
async def test_purge_guild_deletes_the_guild_row_and_everything_linked_to_it(db):
    """Deleting the guild row cascades to votes, anecdotes, leaderboard entries, players, and
    choice labels."""
    await Guild.upsert(db, GUILD_ID, started=1, started_at="2026-01-01T00:00:00")
    await Player.upsert(db, GUILD_ID, AUTHOR_ID, can_submit=1)
    await Player.upsert(db, GUILD_ID, TARGET_ID, can_be_target=1)
    anecdote = await Anecdote.create(
        db,
        guild_id=GUILD_ID,
        author_id=AUTHOR_ID,
        content="anecdote",
        state=AnecdoteState.PUBLISHED,
    )
    await Vote.upsert(db, anecdote.id, VOTER_ID, voted_for_id=TARGET_ID)
    await LeaderboardEntry.upsert(db, GUILD_ID, AUTHOR_ID, points=5)
    label = await AnecdoteChoiceLabel.create(db, guild_id=GUILD_ID, label="Cible")

    await purge_guild(db, GUILD_ID)

    assert await Guild.get(db, GUILD_ID) is None
    assert await Anecdote.list(db, guild_id=GUILD_ID) == []
    assert await Player.list(db, guild_id=GUILD_ID) == []
    assert await LeaderboardEntry.list(db, guild_id=GUILD_ID) == []
    assert await Vote.list(db, anecdote_id=anecdote.id) == []
    assert await AnecdoteChoiceLabel.get(db, label.id) is None


@pytest.mark.asyncio
async def test_purge_guild_does_not_touch_other_guilds(db):
    """Only the target guild's row and data are deleted."""
    await Guild.upsert(db, GUILD_ID)
    await Guild.upsert(db, OTHER_GUILD_ID)
    await Player.upsert(db, OTHER_GUILD_ID, AUTHOR_ID, can_submit=1)

    await purge_guild(db, GUILD_ID)

    assert await Guild.get(db, OTHER_GUILD_ID) is not None
    other_players = await Player.list(db, guild_id=OTHER_GUILD_ID)
    assert len(other_players) == 1


@pytest.mark.asyncio
async def test_mark_guild_removed_sets_removed_at_and_leaves_data_intact(db):
    """Marking a guild removed flags it but keeps its config and data untouched."""
    await Guild.upsert(db, GUILD_ID, started=1, channel_id=1)
    await Player.upsert(db, GUILD_ID, AUTHOR_ID, can_submit=1)
    now = datetime(2026, 7, 25, 10, 25, 59)

    await mark_guild_removed(db, GUILD_ID, now)

    guild = await Guild.get(db, GUILD_ID)
    assert guild is not None
    assert guild.removed_at == now.isoformat()
    assert guild.started == 1
    assert guild.channel_id == 1
    assert await Player.list(db, guild_id=GUILD_ID) != []


@pytest.mark.asyncio
async def test_mark_guild_removed_noop_if_guild_never_configured(db):
    """No row exists yet (bot kicked before any config command ran) — nothing to flag."""
    await mark_guild_removed(db, GUILD_ID, datetime(2026, 7, 25, 10, 25, 59))

    assert await Guild.get(db, GUILD_ID) is None


@pytest.mark.asyncio
async def test_restore_guild_clears_removed_at(db):
    """Re-inviting within the grace period cancels the pending purge."""
    await Guild.upsert(db, GUILD_ID, removed_at="2026-07-25T10:25:59")

    await restore_guild(db, GUILD_ID)

    guild = await Guild.get(db, GUILD_ID)
    assert guild is not None
    assert guild.removed_at is None


@pytest.mark.asyncio
async def test_restore_guild_noop_if_not_removed(db):
    """A guild that was never removed is left untouched."""
    await Guild.upsert(db, GUILD_ID, started=1)

    await restore_guild(db, GUILD_ID)

    guild = await Guild.get(db, GUILD_ID)
    assert guild is not None
    assert guild.started == 1


@pytest.mark.asyncio
async def test_restore_guild_noop_if_no_row(db):
    """A brand-new guild with no row yet doesn't raise and stays absent."""
    await restore_guild(db, GUILD_ID)

    assert await Guild.get(db, GUILD_ID) is None


@pytest.mark.asyncio
async def test_purge_expired_removed_guilds_purges_only_past_the_grace_period(db):
    """Guilds removed more than the grace period ago are purged; recent ones are kept."""
    now = datetime(2026, 8, 1, 0, 0, 0)
    expired_guild = GUILD_ID
    recent_guild = OTHER_GUILD_ID
    active_guild = 300
    await Guild.upsert(
        db, expired_guild, removed_at=(now - timedelta(days=8)).isoformat()
    )
    await Guild.upsert(
        db, recent_guild, removed_at=(now - timedelta(days=6)).isoformat()
    )
    await Guild.upsert(db, active_guild, started=1)

    purged = await purge_expired_removed_guilds(db, now, grace_period=timedelta(days=7))

    assert purged == 1
    assert await Guild.get(db, expired_guild) is None
    assert await Guild.get(db, recent_guild) is not None
    assert await Guild.get(db, active_guild) is not None
