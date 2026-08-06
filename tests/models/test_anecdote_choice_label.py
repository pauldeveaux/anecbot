import pytest
import psycopg
import pytest_asyncio

from anecbot.models.anecdote_choice_label import AnecdoteChoiceLabel
from anecbot.models.guild import Guild

GUILD_ID = 100
OTHER_GUILD_ID = 999


@pytest_asyncio.fixture(autouse=True)
async def guilds(db):
    """Create the guilds these labels reference (guild_id has an FK to guilds)."""
    await Guild.upsert(db, GUILD_ID)
    await Guild.upsert(db, OTHER_GUILD_ID)


@pytest.mark.asyncio
async def test_get_returns_none_when_missing(db):
    """AnecdoteChoiceLabel.get returns None for a nonexistent label."""
    assert await AnecdoteChoiceLabel.get(db, 999) is None


@pytest.mark.asyncio
async def test_create_with_defaults(db):
    """AnecdoteChoiceLabel.create inserts a row with the given guild and text."""
    result = await AnecdoteChoiceLabel.create(
        db, guild_id=GUILD_ID, label="Le stagiaire"
    )
    assert isinstance(result, AnecdoteChoiceLabel)
    assert result.id >= 1
    assert result.guild_id == GUILD_ID
    assert result.label == "Le stagiaire"


@pytest.mark.asyncio
async def test_list_by_guild(db):
    """AnecdoteChoiceLabel.list filters by guild_id."""
    await AnecdoteChoiceLabel.create(db, guild_id=GUILD_ID, label="Paul")
    await AnecdoteChoiceLabel.create(db, guild_id=GUILD_ID, label="Melox")
    await AnecdoteChoiceLabel.create(db, guild_id=OTHER_GUILD_ID, label="Other guild")

    result = await AnecdoteChoiceLabel.list(db, guild_id=GUILD_ID)
    assert {label.label for label in result} == {"Paul", "Melox"}


@pytest.mark.asyncio
async def test_unique_constraint_per_guild_and_label(db):
    """The same (guild_id, label) pair can't be inserted twice."""
    await AnecdoteChoiceLabel.create(db, guild_id=GUILD_ID, label="Paul")
    with pytest.raises(psycopg.IntegrityError):
        await AnecdoteChoiceLabel.create(db, guild_id=GUILD_ID, label="Paul")


@pytest.mark.asyncio
async def test_same_label_allowed_across_different_guilds(db):
    """The same label text can exist independently in two different guilds."""
    first = await AnecdoteChoiceLabel.create(db, guild_id=GUILD_ID, label="Paul")
    second = await AnecdoteChoiceLabel.create(db, guild_id=OTHER_GUILD_ID, label="Paul")
    assert first.id != second.id


@pytest.mark.asyncio
async def test_delete(db):
    """AnecdoteChoiceLabel.delete removes the row and reports it existed."""
    label = await AnecdoteChoiceLabel.create(db, guild_id=GUILD_ID, label="Paul")
    assert await AnecdoteChoiceLabel.delete(db, label.id) is True
    assert await AnecdoteChoiceLabel.get(db, label.id) is None


@pytest.mark.asyncio
async def test_cascade_delete_on_guild_removal(db):
    """Deleting the guild row cascades to its choice labels."""
    label = await AnecdoteChoiceLabel.create(db, guild_id=GUILD_ID, label="Paul")
    await Guild.delete(db, GUILD_ID)
    assert await AnecdoteChoiceLabel.get(db, label.id) is None
