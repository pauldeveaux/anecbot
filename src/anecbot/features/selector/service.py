import math
import random
from datetime import datetime

import psycopg

from anecbot.features.selector.repository import (
    count_total_published,
    get_author_publish_distances_bulk,
    get_last_reveal_time,
)
from anecbot.models.anecdote import Anecdote
from anecbot.models.enums import AnecdoteState

AUTHOR_TAU_FRACTION = 0.1
AUTHOR_PENALTY_EXPONENT = 2

# The real draw counts every anecdote already drawn as publication history.
_DRAW_HISTORY_STATES = (AnecdoteState.PUBLISHED, AnecdoteState.REVEALED)

# Displayed probabilities are a snapshot as of the last reveal, so they only move once a day
# when the author is public anyway. Anecdotes drawn but not yet revealed stay in the pool and
# out of the publication history: otherwise, comparing one's own probability before and after
# a publication would hint at who wrote the anecdote up for vote (its author's weight drops, or
# they leave the pool entirely). Anecdotes submitted after the last reveal are left out until
# the next one, so a submission doesn't shift everyone else's numbers either.
_DISPLAY_POOL_STATES = (
    AnecdoteState.PENDING,
    AnecdoteState.RUNNING,
    AnecdoteState.PUBLISHED,
    AnecdoteState.REVEALING,
)
_DISPLAY_HISTORY_STATES = (AnecdoteState.REVEALED,)


def compute_age_weight(created_at: datetime, now: datetime) -> float:
    """Return a soft weight favoring anecdotes that have waited longer in the queue."""
    days_waiting = max((now - created_at).days, 0)
    return math.sqrt(days_waiting + 1)


def compute_author_weight(distances: list[int], tau: float) -> float:
    """Return a weight penalizing an author published frequently/recently, cumulative per anecdote."""
    activity = sum(math.exp(-distance / tau) for distance in distances)
    return (1 / (1 + activity)) ** AUTHOR_PENALTY_EXPONENT


async def _author_grouped_weights(
    db: psycopg.AsyncConnection,
    guild_id: int,
    anecdotes: list[Anecdote],
    now: datetime,
    history_states: tuple[AnecdoteState, ...] = _DRAW_HISTORY_STATES,
) -> tuple[dict[int, list[Anecdote]], dict[int, float], dict[int, float]]:
    """Return (anecdotes grouped by author_id, {author_id: weight}, {anecdote_id: age weight})."""
    total_published = await count_total_published(db, guild_id, history_states)
    tau = max(1.0, total_published * AUTHOR_TAU_FRACTION)

    anecdotes_by_author: dict[int, list[Anecdote]] = {}
    for anecdote in anecdotes:
        anecdotes_by_author.setdefault(anecdote.author_id, []).append(anecdote)

    distances_by_author = await get_author_publish_distances_bulk(
        db, guild_id, list(anecdotes_by_author), history_states
    )
    author_weight = {
        author_id: compute_author_weight(distances_by_author[author_id], tau)
        for author_id in anecdotes_by_author
    }
    age_weight = {
        anecdote.id: compute_age_weight(
            datetime.fromisoformat(anecdote.created_at), now
        )
        for anecdote in anecdotes
    }
    return anecdotes_by_author, author_weight, age_weight


async def select_pending_anecdote(
    db: psycopg.AsyncConnection,
    guild_id: int,
    now: datetime,
    rng: random.Random | None = None,
) -> Anecdote | None:
    """Two-stage weighted-random pick: an author first, then one of their PENDING anecdotes."""
    anecdotes = await Anecdote.list(db, guild_id=guild_id, state=AnecdoteState.PENDING)
    if not anecdotes:
        return None

    anecdotes_by_author, author_weight, age_weight = await _author_grouped_weights(
        db, guild_id, anecdotes, now
    )

    rng = rng or random.Random()
    author_ids = list(anecdotes_by_author)
    chosen_author = rng.choices(
        author_ids, weights=[author_weight[aid] for aid in author_ids], k=1
    )[0]

    author_anecdotes = anecdotes_by_author[chosen_author]
    return rng.choices(
        author_anecdotes,
        weights=[age_weight[a.id] for a in author_anecdotes],
        k=1,
    )[0]


async def compute_selection_probabilities(
    db: psycopg.AsyncConnection, guild_id: int, now: datetime
) -> dict[int, float]:
    """Return each anecdote's selection probability as of the last reveal, for display only.

    See _DISPLAY_POOL_STATES: the numbers only change on a reveal. Anecdotes submitted since
    are absent from the result. Before any reveal, the snapshot is taken at `now`.
    """
    as_of = await get_last_reveal_time(db, guild_id) or now
    anecdotes = [
        anecdote
        for state in _DISPLAY_POOL_STATES
        for anecdote in await Anecdote.list(db, guild_id=guild_id, state=state)
        if datetime.fromisoformat(anecdote.created_at) <= as_of
    ]
    if not anecdotes:
        return {}

    anecdotes_by_author, author_weight, age_weight = await _author_grouped_weights(
        db, guild_id, anecdotes, as_of, history_states=_DISPLAY_HISTORY_STATES
    )
    total_author_weight = sum(author_weight.values())

    probabilities: dict[int, float] = {}
    for author_id, author_anecdotes in anecdotes_by_author.items():
        author_prob = author_weight[author_id] / total_author_weight
        total_age_weight = sum(age_weight[a.id] for a in author_anecdotes)
        for anecdote in author_anecdotes:
            probabilities[anecdote.id] = author_prob * (
                age_weight[anecdote.id] / total_age_weight
            )
    return probabilities
