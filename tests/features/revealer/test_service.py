from datetime import datetime
from typing import cast

import discord
import psycopg
import pytest
import pytest_asyncio

from anecbot.features.anecdote.service import create_anecdote, get_correct_choice
from anecbot.features.publisher.views import RatingOnlyView
from anecbot.features.revealer.service import (
    build_reveal_embed,
    get_due_reveals,
    reveal_anecdote,
    reveal_due_anecdotes,
)
from anecbot.models.anecdote import Anecdote
from anecbot.models.anecdote_choice import AnecdoteChoice
from anecbot.models.guild import Guild
from anecbot.models.leaderboard import LeaderboardEntry
from anecbot.models.player import Player
from anecbot.models.quality_vote import QualityVote
from anecbot.models.vote import Vote
from anecbot.utils.text import with_blank_lines

GUILD_ID = 100
CHANNEL_ID = 555
AUTHOR_ID = 1
TARGET_ID = 2
VOTER_ID = 3
WRONG_CHOICE_ID = (
    -1
)  # never matches a real AnecdoteChoice id — stands in for "guessed wrong"


class _FakeMessage:
    """Stand-in for a sent discord.Message — records .edit() calls and the reply sent to it."""

    def __init__(self, message_id: int):
        self.id = message_id
        self.edit_kwargs: dict[str, object] | None = None
        self.reply_embed: discord.Embed | None = None
        self.reply_view: discord.ui.View | None = None

    async def edit(self, **kwargs: object) -> None:
        """Record exactly which kwargs edit() was called with."""
        self.edit_kwargs = kwargs


class _FakeChannel:
    """Stand-in for a Messageable channel — pre-seeded with fake messages."""

    def __init__(self, messages: dict[int, _FakeMessage]):
        self._messages = messages
        self.sent_embeds: list[discord.Embed | None] = []

    async def fetch_message(self, message_id: int) -> _FakeMessage:
        """Return the pre-seeded fake message matching the id."""
        return self._messages[message_id]

    async def send(
        self,
        *,
        embed: discord.Embed | None = None,
        view: discord.ui.View | None = None,
        reference: object | None = None,
    ) -> _FakeMessage:
        """Record a reply on the referenced message (the reveal), else the sent embed (leaderboard)."""
        if isinstance(reference, _FakeMessage):
            reference.reply_embed = embed
            reference.reply_view = view
            return _FakeMessage(message_id=reference.id + 1)
        self.sent_embeds.append(embed)
        return _FakeMessage(message_id=len(self.sent_embeds) + 9000)


class _FakeMember:
    """Stand-in for discord.Member — only display_name is used."""

    def __init__(self, name: str):
        self.display_name = name


class _FakeGuild:
    """Stand-in for discord.Guild — only get_member is used (via display_name)."""

    def __init__(self, guild_id: int, members: dict[int, _FakeMember] | None = None):
        self.id = guild_id
        self._members = members or {}

    def get_member(self, user_id: int) -> "_FakeMember | None":
        """Return the fake member matching the id, or None (falls back to user id)."""
        return self._members.get(user_id)


class _FakeBot:
    """Stand-in for discord.Client — get_channel/get_guild are used by the service."""

    def __init__(
        self, channels: dict[int, _FakeChannel], guild: _FakeGuild | None = None
    ):
        self._channels = channels
        self._guild = guild

    def get_channel(self, channel_id: int):
        """Return the fake channel for the given id, or None."""
        return self._channels.get(channel_id)

    def get_guild(self, guild_id: int):
        """Return the configured fake guild, or None."""
        return self._guild


@pytest_asyncio.fixture
async def players(db):
    """Create a guild (with a configured channel) plus author/target/voter players."""
    await Guild.upsert(
        db, GUILD_ID, channel_id=CHANNEL_ID, reveal_interval_days=1, reveal_time="13:30"
    )
    await Player.upsert(db, GUILD_ID, AUTHOR_ID, can_submit=1)
    await Player.upsert(db, GUILD_ID, TARGET_ID, can_be_target=1)
    await Player.upsert(db, GUILD_ID, VOTER_ID, can_submit=1)


async def _published_anecdote(
    db: psycopg.AsyncConnection, published_at: str, message_id: int = 999
) -> Anecdote:
    """Insert a PUBLISHED anecdote (with its MCQ choices) with a fixed published_at/message id."""
    created = await create_anecdote(
        db,
        GUILD_ID,
        AUTHOR_ID,
        "Un truc",
        target_label="Cible",
        choice_labels=["Autre"],
    )
    return await Anecdote.update(
        db,
        created.id,
        state="PUBLISHED",
        published_at=published_at,
        anecdote_message_id=message_id,
    )


async def _correct_choice_id(db: psycopg.AsyncConnection, anecdote_id: int) -> int:
    """Return the id of the anecdote's correct choice, to cast a matching vote."""
    return (await get_correct_choice(db, anecdote_id)).id


@pytest.mark.asyncio
async def test_get_due_reveals_returns_anecdote_past_reveal_time(db, players):
    """An anecdote published on a previous active day, past reveal_time, is due."""
    await _published_anecdote(db, "2026-07-13T15:00:00")  # Monday
    now = datetime(2026, 7, 14, 14, 0)  # Tuesday 14:00, past 13:30 reveal_time

    due = await get_due_reveals(db, GUILD_ID, now)

    assert len(due) == 1


@pytest.mark.asyncio
async def test_get_due_reveals_excludes_not_yet_due(db, players):
    """An anecdote whose reveal time hasn't arrived yet is excluded."""
    await _published_anecdote(db, "2026-07-13T15:00:00")  # Monday
    now = datetime(2026, 7, 14, 10, 0)  # Tuesday 10:00, before 13:30 reveal_time

    due = await get_due_reveals(db, GUILD_ID, now)

    assert due == []


@pytest.mark.asyncio
async def test_get_due_reveals_ignores_non_published(db, players):
    """PENDING anecdotes are never candidates (same for RUNNING/REVEALED)."""
    created = await Anecdote.create(
        db, guild_id=GUILD_ID, author_id=AUTHOR_ID, content="x"
    )
    now = datetime(2026, 7, 14, 14, 0)

    assert await get_due_reveals(db, GUILD_ID, now) == []
    assert created.state == "PENDING"


@pytest.mark.asyncio
async def test_get_due_reveals_includes_revealing_unconditionally(db, players):
    """A REVEALING anecdote (crashed mid-reveal) is always due, regardless of timing."""
    anecdote = await _published_anecdote(
        db, "2026-07-14T08:00:00"
    )  # not yet due by time
    await Anecdote.update(db, anecdote.id, state="REVEALING")
    now = datetime(2026, 7, 14, 8, 5)  # just after publication, well before reveal_time

    due = await get_due_reveals(db, GUILD_ID, now)

    assert [a.id for a in due] == [anecdote.id]


QUALITY_ONLY_ID = 999


def test_build_reveal_embed_shows_votes_and_spoiler():
    """The embed lists each vote with a correctness mark, merged with its quality rating."""
    anecdote = Anecdote(
        id=1, guild_id=GUILD_ID, author_id=AUTHOR_ID, content="Un truc drôle"
    )
    choices = [
        AnecdoteChoice(id=1, anecdote_id=1, label="Cible", is_correct=1),
        AnecdoteChoice(id=2, anecdote_id=1, label="Autre", is_correct=0),
    ]
    votes = [Vote(anecdote_id=1, user_id=VOTER_ID, voted_for_id=1)]
    quality_votes = [
        QualityVote(anecdote_id=1, user_id=VOTER_ID, rating=5),
        QualityVote(anecdote_id=1, user_id=QUALITY_ONLY_ID, rating=2),
    ]
    players = {
        AUTHOR_ID: Player(guild_id=GUILD_ID, user_id=AUTHOR_ID),
        VOTER_ID: Player(guild_id=GUILD_ID, user_id=VOTER_ID),
        QUALITY_ONLY_ID: Player(guild_id=GUILD_ID, user_id=QUALITY_ONLY_ID),
    }
    guild = _FakeGuild(
        GUILD_ID,
        {
            AUTHOR_ID: _FakeMember("Auteur"),
            VOTER_ID: _FakeMember("Votant"),
            QUALITY_ONLY_ID: _FakeMember("Noteur"),
        },
    )

    embed = build_reveal_embed(
        anecdote, votes, quality_votes, players, cast(discord.Guild, guild), choices
    )

    content_field = embed.fields[0]
    assert content_field.value == with_blank_lines("Un truc drôle")
    votes_field = next(f for f in embed.fields if f.name == "🗳️ Votes")
    votes_value = votes_field.value or ""
    assert "✅ Votant → Cible · ⭐ 5/5" in votes_value
    assert "Noteur · ⭐ 2/5" in votes_value
    answer_field = next(f for f in embed.fields if f.name == "🎯 Réponse")
    assert answer_field.value == "|| Cible ||"
    author_field = next(f for f in embed.fields if f.name == "✍️ Auteur")
    assert author_field.value == "Auteur"
    average_field = next(f for f in embed.fields if f.name == "⭐ Note moyenne")
    assert average_field.value == "3.5/5 (2 vote(s)) → +2 pt(s) auteur"
    # the average now lives in its own field, placed after Réponse/Auteur, not inside Votes
    assert list(embed.fields).index(average_field) > list(embed.fields).index(
        author_field
    )
    assert not any(f.name == "⭐ Qualité" for f in embed.fields)


def test_build_reveal_embed_no_votes():
    """With no votes at all (guess or quality), the Votes field says so."""
    anecdote = Anecdote(id=1, guild_id=GUILD_ID, author_id=AUTHOR_ID, content="x")
    choices = [AnecdoteChoice(id=1, anecdote_id=1, label="Cible", is_correct=1)]

    embed = build_reveal_embed(anecdote, [], [], {}, None, choices)

    votes_field = next(f for f in embed.fields if f.name == "🗳️ Votes")
    assert votes_field.value == "Aucun vote."


def test_build_reveal_embed_falls_back_to_count_when_votes_list_too_long():
    """Beyond the field length cap, the per-voter list is replaced by a numeric summary."""
    anecdote = Anecdote(id=1, guild_id=GUILD_ID, author_id=AUTHOR_ID, content="x")
    choices = [AnecdoteChoice(id=1, anecdote_id=1, label="Cible", is_correct=1)]
    players = {i: Player(guild_id=GUILD_ID, user_id=i) for i in range(100)}
    guild = _FakeGuild(
        GUILD_ID,
        {i: _FakeMember(f"Joueur avec un nom long {i}") for i in range(100)},
    )
    votes = [
        Vote(anecdote_id=1, user_id=i, voted_for_id=1 if i % 2 == 0 else 999 + i)
        for i in range(100)
    ]
    quality_votes = [QualityVote(anecdote_id=1, user_id=i, rating=5) for i in range(10)]

    embed = build_reveal_embed(
        anecdote, votes, quality_votes, players, cast(discord.Guild, guild), choices
    )

    votes_field = next(f for f in embed.fields if f.name == "🗳️ Votes")
    assert votes_field.value == "✅ 50/100 ont deviné juste"
    average_field = next(f for f in embed.fields if f.name == "⭐ Note moyenne")
    assert average_field.value == "5.0/5 (10 vote(s)) → +3 pt(s) auteur"


@pytest.mark.asyncio
async def test_reveal_anecdote_transitions_to_revealed(db, players):
    """Revealing removes the original message's view, replies with the results and the rating
    buttons, and sets REVEALED."""
    anecdote = await _published_anecdote(db, "2026-07-13T15:00:00")
    correct_id = await _correct_choice_id(db, anecdote.id)
    await Vote.upsert(db, anecdote.id, VOTER_ID, voted_for_id=correct_id)
    message = _FakeMessage(999)
    channel = _FakeChannel({999: message})
    bot = _FakeBot({CHANNEL_ID: channel}, guild=_FakeGuild(GUILD_ID))

    result = await reveal_anecdote(cast(discord.Client, bot), db, anecdote)

    assert result.state == "REVEALED"
    assert message.edit_kwargs == {"view": None}
    assert isinstance(message.reply_view, RatingOnlyView)
    assert message.reply_embed is not None
    content_field = message.reply_embed.fields[0]
    assert content_field.value == with_blank_lines("Un truc")

    stored = await Anecdote.get(db, anecdote.id)
    assert stored is not None
    assert stored.state == "REVEALED"


@pytest.mark.asyncio
async def test_reveal_anecdote_awards_points_to_correct_voter_and_quality_bonus(
    db, players
):
    """The correct voter gets +1; the author gets the quality bonus from cast ratings."""
    anecdote = await _published_anecdote(db, "2026-07-13T15:00:00")
    correct_id = await _correct_choice_id(db, anecdote.id)
    await Vote.upsert(db, anecdote.id, VOTER_ID, voted_for_id=correct_id)
    await QualityVote.upsert(db, anecdote.id, VOTER_ID, rating=5, guild_id=GUILD_ID)
    channel = _FakeChannel({999: _FakeMessage(999)})
    bot = _FakeBot({CHANNEL_ID: channel}, guild=_FakeGuild(GUILD_ID))

    await reveal_anecdote(cast(discord.Client, bot), db, anecdote)

    voter_entry = await LeaderboardEntry.get(db, GUILD_ID, VOTER_ID)
    assert voter_entry is not None
    assert voter_entry.points == 1
    author_entry = await LeaderboardEntry.get(db, GUILD_ID, AUTHOR_ID)
    assert author_entry is not None
    assert author_entry.points == 3


@pytest.mark.asyncio
async def test_reveal_anecdote_no_points_for_wrong_voter(db, players):
    """A voter who guessed wrong gets no point; the author gets no bonus without quality votes."""
    anecdote = await _published_anecdote(db, "2026-07-13T15:00:00")
    await Vote.upsert(db, anecdote.id, VOTER_ID, voted_for_id=WRONG_CHOICE_ID)
    channel = _FakeChannel({999: _FakeMessage(999)})
    bot = _FakeBot({CHANNEL_ID: channel}, guild=_FakeGuild(GUILD_ID))

    await reveal_anecdote(cast(discord.Client, bot), db, anecdote)

    voter_entry = await LeaderboardEntry.get(db, GUILD_ID, VOTER_ID)
    assert voter_entry is None
    author_entry = await LeaderboardEntry.get(db, GUILD_ID, AUTHOR_ID)
    assert author_entry is not None
    assert author_entry.points == 0


@pytest.mark.asyncio
async def test_reveal_anecdote_author_gets_malus_for_low_quality(db, players):
    """A low average quality rating deducts points from the author at reveal."""
    await LeaderboardEntry.upsert(db, GUILD_ID, AUTHOR_ID, points=5)
    anecdote = await _published_anecdote(db, "2026-07-13T15:00:00")
    await QualityVote.upsert(db, anecdote.id, VOTER_ID, rating=1, guild_id=GUILD_ID)
    channel = _FakeChannel({999: _FakeMessage(999)})
    bot = _FakeBot({CHANNEL_ID: channel}, guild=_FakeGuild(GUILD_ID))

    await reveal_anecdote(cast(discord.Client, bot), db, anecdote)

    author_entry = await LeaderboardEntry.get(db, GUILD_ID, AUTHOR_ID)
    assert author_entry is not None
    assert author_entry.points == 4


@pytest.mark.asyncio
async def test_reveal_anecdote_author_points_floor_at_zero(db, players):
    """A malus larger than the author's current total floors at 0 at reveal, not negative."""
    anecdote = await _published_anecdote(db, "2026-07-13T15:00:00")
    await QualityVote.upsert(db, anecdote.id, VOTER_ID, rating=1, guild_id=GUILD_ID)
    channel = _FakeChannel({999: _FakeMessage(999)})
    bot = _FakeBot({CHANNEL_ID: channel}, guild=_FakeGuild(GUILD_ID))

    await reveal_anecdote(cast(discord.Client, bot), db, anecdote)

    author_entry = await LeaderboardEntry.get(db, GUILD_ID, AUTHOR_ID)
    assert author_entry is not None
    assert author_entry.points == 0


@pytest.mark.asyncio
async def test_reveal_anecdote_resumes_from_revealing_without_reawarding(db, players):
    """Resuming a REVEALING anecdote (points already awarded) sends the reply but no extra points."""
    anecdote = await _published_anecdote(db, "2026-07-13T15:00:00")
    correct_id = await _correct_choice_id(db, anecdote.id)
    await Vote.upsert(db, anecdote.id, VOTER_ID, voted_for_id=correct_id)
    # Simulate a crash right after points were awarded but before the reply was sent.
    await LeaderboardEntry.upsert(db, GUILD_ID, VOTER_ID, points=1)
    await LeaderboardEntry.upsert(db, GUILD_ID, AUTHOR_ID, points=1)
    anecdote = await Anecdote.update(db, anecdote.id, state="REVEALING")
    message = _FakeMessage(999)
    channel = _FakeChannel({999: message})
    bot = _FakeBot({CHANNEL_ID: channel}, guild=_FakeGuild(GUILD_ID))

    result = await reveal_anecdote(cast(discord.Client, bot), db, anecdote)

    assert result.state == "REVEALED"
    assert result.reveal_message_id is not None
    assert message.reply_embed is not None
    voter_entry = await LeaderboardEntry.get(db, GUILD_ID, VOTER_ID)
    assert voter_entry is not None
    assert voter_entry.points == 1
    author_entry = await LeaderboardEntry.get(db, GUILD_ID, AUTHOR_ID)
    assert author_entry is not None
    assert author_entry.points == 1


@pytest.mark.asyncio
async def test_reveal_anecdote_does_not_reaward_points_on_retry_from_published(
    db, players
):
    """A crash after award_points but before the REVEALING write must not double-award on retry."""
    anecdote = await _published_anecdote(db, "2026-07-13T15:00:00")
    correct_id = await _correct_choice_id(db, anecdote.id)
    await Vote.upsert(db, anecdote.id, VOTER_ID, voted_for_id=correct_id)
    channel = _FakeChannel({999: _FakeMessage(999)})
    bot = _FakeBot({CHANNEL_ID: channel}, guild=_FakeGuild(GUILD_ID))

    await reveal_anecdote(cast(discord.Client, bot), db, anecdote)
    # Simulate a crash that rolled the anecdote back to PUBLISHED after points were already
    # awarded (e.g. a retried batch tick re-reading a stale in-memory anecdote).
    stale = await Anecdote.update(db, anecdote.id, state="PUBLISHED")
    channel2 = _FakeChannel({999: _FakeMessage(999)})
    bot2 = _FakeBot({CHANNEL_ID: channel2}, guild=_FakeGuild(GUILD_ID))

    await reveal_anecdote(cast(discord.Client, bot2), db, stale)

    voter_entry = await LeaderboardEntry.get(db, GUILD_ID, VOTER_ID)
    assert voter_entry is not None
    assert voter_entry.points == 1
    author_entry = await LeaderboardEntry.get(db, GUILD_ID, AUTHOR_ID)
    assert author_entry is not None
    assert author_entry.points == 0


@pytest.mark.asyncio
async def test_reveal_anecdote_resumes_from_revealing_with_reply_already_sent(
    db, players
):
    """Resuming a REVEALING anecdote whose reply already went out doesn't send a second one."""
    anecdote = await _published_anecdote(db, "2026-07-13T15:00:00")
    await LeaderboardEntry.upsert(db, GUILD_ID, AUTHOR_ID, points=1)
    anecdote = await Anecdote.update(
        db, anecdote.id, state="REVEALING", reveal_message_id=1000
    )
    message = _FakeMessage(999)
    channel = _FakeChannel({999: message})
    bot = _FakeBot({CHANNEL_ID: channel}, guild=_FakeGuild(GUILD_ID))

    result = await reveal_anecdote(cast(discord.Client, bot), db, anecdote)

    assert result.state == "REVEALED"
    assert message.reply_embed is None
    author_entry = await LeaderboardEntry.get(db, GUILD_ID, AUTHOR_ID)
    assert author_entry is not None
    assert author_entry.points == 1


@pytest.mark.asyncio
async def test_reveal_due_anecdotes_reveals_only_due_ones(db, players):
    """Only anecdotes past their reveal time are revealed; others are left PUBLISHED."""
    due = await _published_anecdote(db, "2026-07-13T15:00:00", message_id=999)
    not_due = await _published_anecdote(db, "2026-07-14T09:00:00", message_id=1000)
    channel = _FakeChannel({999: _FakeMessage(999), 1000: _FakeMessage(1000)})
    bot = _FakeBot({CHANNEL_ID: channel}, guild=_FakeGuild(GUILD_ID))
    now = datetime(2026, 7, 14, 14, 0)

    revealed = await reveal_due_anecdotes(cast(discord.Client, bot), db, GUILD_ID, now)

    assert [a.id for a in revealed] == [due.id]
    still_published = await Anecdote.get(db, not_due.id)
    assert still_published is not None
    assert still_published.state == "PUBLISHED"


@pytest.mark.asyncio
async def test_reveal_due_anecdotes_publishes_leaderboard_once(db, players):
    """The leaderboard is posted exactly once after the batch, not per anecdote."""
    await _published_anecdote(db, "2026-07-13T15:00:00", message_id=999)
    second = await create_anecdote(
        db,
        GUILD_ID,
        AUTHOR_ID,
        "Autre",
        target_label="Cible",
        choice_labels=["Autre choix"],
    )
    await Anecdote.update(
        db,
        second.id,
        state="PUBLISHED",
        published_at="2026-07-13T16:00:00",
        anecdote_message_id=1000,
    )
    channel = _FakeChannel({999: _FakeMessage(999), 1000: _FakeMessage(1000)})
    bot = _FakeBot({CHANNEL_ID: channel}, guild=_FakeGuild(GUILD_ID))
    now = datetime(2026, 7, 14, 14, 0)

    revealed = await reveal_due_anecdotes(cast(discord.Client, bot), db, GUILD_ID, now)

    assert len(revealed) == 2
    assert len(channel.sent_embeds) == 1


def test_build_reveal_embed_strikethrough_changed_ratings():
    """Changed ratings since reveal are shown with strikethrough old value."""
    anecdote = Anecdote(id=1, guild_id=GUILD_ID, author_id=AUTHOR_ID, content="Un truc")
    choices = [
        AnecdoteChoice(id=1, anecdote_id=1, label="Cible", is_correct=1),
    ]
    votes = [Vote(anecdote_id=1, user_id=VOTER_ID, voted_for_id=1)]
    quality_votes = [
        QualityVote(anecdote_id=1, user_id=VOTER_ID, rating=5, rating_at_reveal=2),
    ]
    players = {
        AUTHOR_ID: Player(guild_id=GUILD_ID, user_id=AUTHOR_ID),
        VOTER_ID: Player(guild_id=GUILD_ID, user_id=VOTER_ID),
    }
    guild = _FakeGuild(GUILD_ID, {VOTER_ID: _FakeMember("Votant")})

    embed = build_reveal_embed(
        anecdote,
        votes,
        quality_votes,
        players,
        cast(discord.Guild, guild),
        choices,
        original_ratings={VOTER_ID: 2},
    )

    votes_field = next(f for f in embed.fields if f.name == "🗳️ Votes")
    assert "~~2/5~~ 5/5" in (votes_field.value or "")
    average_field = next(f for f in embed.fields if f.name == "⭐ Note moyenne")
    assert "~~2.0/5~~" in (average_field.value or "")
    assert "5.0/5" in (average_field.value or "")


def test_build_reveal_embed_no_strikethrough_when_unchanged():
    """Ratings unchanged since reveal are shown normally, no strikethrough."""
    anecdote = Anecdote(id=1, guild_id=GUILD_ID, author_id=AUTHOR_ID, content="Un truc")
    choices = [
        AnecdoteChoice(id=1, anecdote_id=1, label="Cible", is_correct=1),
    ]
    votes = [Vote(anecdote_id=1, user_id=VOTER_ID, voted_for_id=1)]
    quality_votes = [
        QualityVote(anecdote_id=1, user_id=VOTER_ID, rating=3, rating_at_reveal=3),
    ]
    players = {
        AUTHOR_ID: Player(guild_id=GUILD_ID, user_id=AUTHOR_ID),
        VOTER_ID: Player(guild_id=GUILD_ID, user_id=VOTER_ID),
    }
    guild = _FakeGuild(GUILD_ID, {VOTER_ID: _FakeMember("Votant")})

    embed = build_reveal_embed(
        anecdote,
        votes,
        quality_votes,
        players,
        cast(discord.Guild, guild),
        choices,
        original_ratings={VOTER_ID: 3},
    )

    votes_field = next(f for f in embed.fields if f.name == "🗳️ Votes")
    assert "~~" not in (votes_field.value or "")
    assert "⭐ 3/5" in (votes_field.value or "")


@pytest.mark.asyncio
async def test_reveal_anecdote_snapshots_ratings(db, players):
    """Reveal copies each quality vote's current rating into rating_at_reveal."""
    anecdote = await _published_anecdote(db, "2026-07-13T15:00:00")
    await QualityVote.upsert(db, anecdote.id, VOTER_ID, rating=4, guild_id=GUILD_ID)
    channel = _FakeChannel({999: _FakeMessage(999)})
    bot = _FakeBot({CHANNEL_ID: channel}, guild=_FakeGuild(GUILD_ID))

    await reveal_anecdote(cast(discord.Client, bot), db, anecdote)

    qv = await QualityVote.get(db, anecdote.id, VOTER_ID)
    assert qv is not None
    assert qv.rating_at_reveal == 4


@pytest.mark.asyncio
async def test_reveal_due_anecdotes_does_not_publish_when_nothing_revealed(db, players):
    """No leaderboard is posted when there's nothing due to reveal."""
    channel = _FakeChannel({})
    bot = _FakeBot({CHANNEL_ID: channel}, guild=_FakeGuild(GUILD_ID))
    now = datetime(2026, 7, 14, 14, 0)

    revealed = await reveal_due_anecdotes(cast(discord.Client, bot), db, GUILD_ID, now)

    assert revealed == []
    assert channel.sent_embeds == []
