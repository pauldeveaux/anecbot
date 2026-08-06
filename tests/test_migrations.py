import shutil
from pathlib import Path

import pytest

from anecbot.features.anecdote.repository import list_choices
from anecbot.models.anecdote_choice_label import AnecdoteChoiceLabel
from anecbot.models.database import run_migrations
from anecbot.models.guild import Guild
from anecbot.models.player import Player

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"
PRE_LABEL_MIGRATION_CUTOFF = 9

GUILD_ID = 100


def _parse_migration_number(filename: str) -> int:
    """Extract the leading migration number from a filename like '0009_foo.sql'."""
    return int(filename.split("_")[0])


async def _insert_anecdote(db, *, state: str) -> int:
    """Insert an anecdote row (pre-0010 schema has no bearing here) and return its id."""
    cursor = await db.execute(
        "INSERT INTO anecdotes (guild_id, author_id, content, state) "
        "VALUES (%s, %s, %s, %s) RETURNING id",
        (GUILD_ID, 1, "anecdote", state),
    )
    row = await cursor.fetchone()
    await db.commit()
    assert row is not None
    return row[0]


async def _insert_legacy_choice(
    db, anecdote_id: int, label: str, is_correct: int
) -> None:
    """Insert a choice the old way (plain text label), as it would exist pre-migration 0010."""
    await db.execute(
        "INSERT INTO anecdote_choices (anecdote_id, label, is_correct) VALUES (%s, %s, %s)",
        (anecdote_id, label, is_correct),
    )
    await db.commit()


@pytest.mark.asyncio
async def test_migration_0010_preserves_every_existing_choice_across_all_states(
    db_connection, tmp_path
):
    """Every anecdote_choices row created before label interning existed must keep resolving to
    its original label text after migration 0010, regardless of the parent anecdote's state
    (PENDING/PUBLISHED/REVEALING/REVEALED) — including anecdotes not yet revealed.

    Also asserts that identical label text reused across anecdotes (e.g. the same roster target
    named on every anecdote) collapses into a single shared row instead of staying duplicated.
    """
    pre_migrations_dir = tmp_path / "pre_0010"
    pre_migrations_dir.mkdir()
    for migration_file in MIGRATIONS_DIR.iterdir():
        if _parse_migration_number(migration_file.name) <= PRE_LABEL_MIGRATION_CUTOFF:
            shutil.copy(migration_file, pre_migrations_dir / migration_file.name)

    db = db_connection
    await run_migrations(db, pre_migrations_dir)
    await Guild.upsert(db, GUILD_ID)
    await Player.upsert(db, GUILD_ID, 1, can_submit=1)

    anecdotes_by_state = {
        state: await _insert_anecdote(db, state=state)
        for state in ("PENDING", "PUBLISHED", "REVEALING", "REVEALED")
    }
    # Every anecdote shares the exact same target/wrong-choice label text, exactly like a roster
    # whose active targets haven't changed between submissions.
    for anecdote_id in anecdotes_by_state.values():
        await _insert_legacy_choice(db, anecdote_id, "Cible", is_correct=1)
        await _insert_legacy_choice(db, anecdote_id, "Autre joueur", is_correct=0)

    await run_migrations(db, MIGRATIONS_DIR)

    for state, anecdote_id in anecdotes_by_state.items():
        choices = await list_choices(db, anecdote_id)
        labels_by_correctness = {c.label: bool(c.is_correct) for c in choices}
        assert labels_by_correctness == {"Cible": True, "Autre joueur": False}, (
            f"choices mismatch for {state} anecdote"
        )

    shared_labels = await AnecdoteChoiceLabel.list(db, guild_id=GUILD_ID)
    assert {label.label for label in shared_labels} == {"Cible", "Autre joueur"}
    assert len(shared_labels) == 2
