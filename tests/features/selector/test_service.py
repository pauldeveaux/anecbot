import math
import random
from datetime import datetime

import psycopg
import pytest
import pytest_asyncio

from anecbot.features.selector.service import (
    compute_age_weight,
    compute_author_weight,
    compute_selection_probabilities,
    select_pending_anecdote,
)
from anecbot.models.anecdote import Anecdote
from anecbot.models.guild import Guild
from anecbot.models.player import Player

GUILD_ID = 100
AUTHOR_ID = 1
PROLIFIC_AUTHOR_ID = 2
TARGET_ID = 3
THIRD_AUTHOR_ID = 4


@pytest_asyncio.fixture
async def players(db):
    """Create a guild plus three authors and a target player."""
    await Guild.upsert(db, GUILD_ID)
    await Player.upsert(db, GUILD_ID, AUTHOR_ID, can_submit=1)
    await Player.upsert(db, GUILD_ID, PROLIFIC_AUTHOR_ID, can_submit=1)
    await Player.upsert(db, GUILD_ID, THIRD_AUTHOR_ID, can_submit=1)
    await Player.upsert(db, GUILD_ID, TARGET_ID, can_be_target=1)


async def _pending(
    db: psycopg.AsyncConnection, author_id: int, created_at: str
) -> Anecdote:
    """Create a PENDING anecdote with a fixed created_at."""
    return await Anecdote.create(
        db,
        guild_id=GUILD_ID,
        author_id=author_id,
        content="x",
        created_at=created_at,
    )


async def _published(
    db: psycopg.AsyncConnection, author_id: int, published_at: str
) -> Anecdote:
    """Create a PUBLISHED anecdote with a fixed published_at."""
    created = await Anecdote.create(
        db, guild_id=GUILD_ID, author_id=author_id, content="x"
    )
    return await Anecdote.update(
        db, created.id, state="PUBLISHED", published_at=published_at
    )


async def _revealed(
    db: psycopg.AsyncConnection,
    author_id: int,
    published_at: str,
    revealed_at: str | None = None,
) -> Anecdote:
    """Create a REVEALED anecdote with a fixed published_at (and optional revealed_at)."""
    published = await _published(db, author_id, published_at)
    return await Anecdote.update(
        db, published.id, state="REVEALED", revealed_at=revealed_at
    )


# --- compute_age_weight ---


def test_compute_age_weight_same_day_is_one():
    """An anecdote submitted today has weight 1."""
    now = datetime(2026, 7, 15, 10, 0)
    assert compute_age_weight(now, now) == 1.0


def test_compute_age_weight_grows_with_sqrt_of_days():
    """N days waiting -> weight sqrt(N + 1), not linear."""
    created_at = datetime(2026, 7, 5, 10, 0)
    now = datetime(2026, 7, 15, 10, 0)  # 10 days later

    assert compute_age_weight(created_at, now) == pytest.approx(math.sqrt(11))


def test_compute_age_weight_never_negative_for_future_created_at():
    """A created_at somehow after now (clock skew) doesn't produce a negative weight."""
    created_at = datetime(2026, 7, 16, 10, 0)
    now = datetime(2026, 7, 15, 10, 0)

    assert compute_age_weight(created_at, now) == 1.0


def test_compute_age_weight_grows_slower_than_linear():
    """The sqrt curve is deliberately soft: 100 days doesn't weigh 100x a same-day one."""
    now = datetime(2026, 10, 15, 10, 0)
    created_at = datetime(2026, 7, 15, 10, 0)  # ~100 days earlier

    weight = compute_age_weight(created_at, now)

    assert weight < 15  # sqrt(101) ~= 10.05, nowhere near a linear 101x


# --- compute_author_weight ---


def test_compute_author_weight_no_history_is_neutral():
    """An author never published before gets no penalty."""
    assert compute_author_weight([], tau=5.0) == 1.0


def test_compute_author_weight_single_recent_publication_is_penalized():
    """A single very recent publication (distance 0) noticeably lowers the weight."""
    weight = compute_author_weight([0], tau=5.0)

    assert weight == pytest.approx((1 / (1 + math.exp(0))) ** 2)
    assert weight < 1.0


def test_compute_author_weight_old_publication_barely_matters():
    """A publication far in the past (large distance) decays back toward neutral."""
    weight = compute_author_weight([1000], tau=5.0)

    assert weight == pytest.approx(1.0, abs=1e-6)


def test_compute_author_weight_multiple_recent_penalized_more_than_one():
    """Several recent publications stack up and penalize more than a single one."""
    single = compute_author_weight([0], tau=5.0)
    multiple = compute_author_weight([0, 1, 2], tau=5.0)

    assert multiple < single


def test_compute_author_weight_never_reaches_exactly_zero():
    """Even an extreme amount of recent activity keeps the weight strictly positive."""
    weight = compute_author_weight([0] * 1000, tau=5.0)

    assert weight > 0.0


# --- select_pending_anecdote ---


@pytest.mark.asyncio
async def test_select_pending_anecdote_returns_none_when_empty(db, players):
    """No PENDING anecdotes -> None."""
    now = datetime(2026, 7, 15, 10, 0)

    assert await select_pending_anecdote(db, GUILD_ID, now) is None


@pytest.mark.asyncio
async def test_select_pending_anecdote_single_candidate_always_wins(db, players):
    """With only one PENDING anecdote, it's always selected regardless of weight."""
    anecdote = await _pending(db, AUTHOR_ID, "2026-07-15T10:00:00")
    now = datetime(2026, 7, 15, 10, 0)

    result = await select_pending_anecdote(db, GUILD_ID, now)

    assert result is not None
    assert result.id == anecdote.id


@pytest.mark.asyncio
async def test_select_pending_anecdote_favors_never_published_author(db, players):
    """With one anecdote per author, stage 1 is purely author recency (age never crosses the
    author boundary in the two-stage model): the never-published author is favored over a
    just-published one, across many deterministic draws."""
    favored = await _pending(db, AUTHOR_ID, "2026-01-01T00:00:00")
    await _pending(db, PROLIFIC_AUTHOR_ID, "2026-07-15T00:00:00")

    # The prolific author has just published several anecdotes very recently.
    await _published(db, PROLIFIC_AUTHOR_ID, "2026-07-13T00:00:00")
    await _published(db, PROLIFIC_AUTHOR_ID, "2026-07-14T00:00:00")
    await _published(db, PROLIFIC_AUTHOR_ID, "2026-07-15T00:00:00")

    now = datetime(2026, 7, 15, 0, 0)
    rng = random.Random(42)

    picks = [
        await select_pending_anecdote(db, GUILD_ID, now, rng=rng) for _ in range(200)
    ]

    favored_count = sum(1 for p in picks if p is not None and p.id == favored.id)
    assert (
        favored_count > 100
    )  # clear majority, not the ~overwhelming margin age used to add


@pytest.mark.asyncio
async def test_select_pending_anecdote_deterministic_with_seeded_rng(db, players):
    """The same seed produces the same sequence of picks."""
    await _pending(db, AUTHOR_ID, "2026-07-01T00:00:00")
    await _pending(db, PROLIFIC_AUTHOR_ID, "2026-07-10T00:00:00")
    now = datetime(2026, 7, 15, 0, 0)

    picks_a = [
        (await select_pending_anecdote(db, GUILD_ID, now, rng=random.Random(7))).id  # type: ignore[union-attr]
        for _ in range(20)
    ]
    picks_b = [
        (await select_pending_anecdote(db, GUILD_ID, now, rng=random.Random(7))).id  # type: ignore[union-attr]
        for _ in range(20)
    ]

    assert picks_a == picks_b


# --- compute_selection_probabilities ---


@pytest.mark.asyncio
async def test_compute_selection_probabilities_empty_queue(db, players):
    """No PENDING anecdotes -> empty dict."""
    now = datetime(2026, 7, 15, 10, 0)

    assert await compute_selection_probabilities(db, GUILD_ID, now) == {}


@pytest.mark.asyncio
async def test_compute_selection_probabilities_sum_to_one(db, players):
    """Probabilities across the whole PENDING queue always sum to 1."""
    await _pending(db, AUTHOR_ID, "2026-07-01T00:00:00")
    await _pending(db, PROLIFIC_AUTHOR_ID, "2026-07-10T00:00:00")
    await _pending(db, AUTHOR_ID, "2026-07-12T00:00:00")
    now = datetime(2026, 7, 15, 0, 0)

    probabilities = await compute_selection_probabilities(db, GUILD_ID, now)

    assert len(probabilities) == 3
    assert sum(probabilities.values()) == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_compute_selection_probabilities_single_candidate_is_certain(db, players):
    """A single PENDING anecdote has probability 1.0."""
    anecdote = await _pending(db, AUTHOR_ID, "2026-07-15T00:00:00")
    now = datetime(2026, 7, 15, 0, 0)

    probabilities = await compute_selection_probabilities(db, GUILD_ID, now)

    assert probabilities == {anecdote.id: pytest.approx(1.0)}


@pytest.mark.asyncio
async def test_compute_selection_probabilities_favors_never_published_author(
    db, players
):
    """With one anecdote per author, the never-published author's anecdote gets a higher
    probability than the just-published one's — a pure author-level effect."""
    favored = await _pending(db, AUTHOR_ID, "2026-01-01T00:00:00")
    recent = await _pending(db, PROLIFIC_AUTHOR_ID, "2026-07-15T00:00:00")
    await _revealed(db, PROLIFIC_AUTHOR_ID, "2026-07-14T00:00:00")
    now = datetime(2026, 7, 15, 0, 0)

    probabilities = await compute_selection_probabilities(db, GUILD_ID, now)

    assert probabilities[favored.id] > probabilities[recent.id]


@pytest.mark.asyncio
async def test_compute_selection_probabilities_unchanged_by_publication(db, players):
    """Publishing an anecdote doesn't move anyone's displayed probability: comparing it
    before/after a publication must not hint at who wrote the anecdote up for vote."""
    mine = await _pending(db, AUTHOR_ID, "2026-07-01T00:00:00")
    drawn = await _pending(db, PROLIFIC_AUTHOR_ID, "2026-07-01T00:00:00")
    await _pending(db, THIRD_AUTHOR_ID, "2026-07-01T00:00:00")
    await _revealed(db, THIRD_AUTHOR_ID, "2026-07-10T00:00:00")
    now = datetime(2026, 7, 15, 0, 0)

    before = await compute_selection_probabilities(db, GUILD_ID, now)
    await Anecdote.update(
        db, drawn.id, state="PUBLISHED", published_at="2026-07-15T00:00:00"
    )
    after = await compute_selection_probabilities(db, GUILD_ID, now)

    assert after == pytest.approx(before)
    assert after[mine.id] == pytest.approx(before[mine.id])


@pytest.mark.asyncio
async def test_compute_selection_probabilities_updates_on_reveal(db, players):
    """Once the drawn anecdote is revealed (author public), it leaves the pool and joins the
    history, so the displayed probabilities move."""
    mine = await _pending(db, AUTHOR_ID, "2026-07-01T00:00:00")
    drawn = await _pending(db, PROLIFIC_AUTHOR_ID, "2026-07-01T00:00:00")
    now = datetime(2026, 7, 15, 0, 0)

    await Anecdote.update(
        db, drawn.id, state="PUBLISHED", published_at="2026-07-15T00:00:00"
    )
    published = await compute_selection_probabilities(db, GUILD_ID, now)
    await Anecdote.update(db, drawn.id, state="REVEALED")
    revealed = await compute_selection_probabilities(db, GUILD_ID, now)

    assert published[mine.id] == pytest.approx(0.5)
    assert revealed == {mine.id: pytest.approx(1.0)}


@pytest.mark.asyncio
async def test_select_pending_anecdote_still_penalizes_unrevealed_publication(
    db, players
):
    """The real draw keeps counting a PUBLISHED-not-yet-revealed anecdote as history: only
    the displayed probabilities are frozen."""
    favored = await _pending(db, AUTHOR_ID, "2026-07-15T00:00:00")
    await _pending(db, PROLIFIC_AUTHOR_ID, "2026-07-15T00:00:00")
    for day in range(10, 16):
        await _published(db, PROLIFIC_AUTHOR_ID, f"2026-07-{day}T00:00:00")
    now = datetime(2026, 7, 15, 0, 0)
    rng = random.Random(5)

    picks = [
        await select_pending_anecdote(db, GUILD_ID, now, rng=rng) for _ in range(200)
    ]

    favored_count = sum(1 for p in picks if p is not None and p.id == favored.id)
    assert favored_count > 120


@pytest.mark.asyncio
async def test_compute_selection_probabilities_excludes_submissions_after_last_reveal(
    db, players
):
    """An anecdote submitted after the last reveal has no probability yet and doesn't shift
    anyone else's until the next reveal."""
    await _revealed(
        db, THIRD_AUTHOR_ID, "2026-07-14T08:00:00", revealed_at="2026-07-14T20:00:00"
    )
    mine = await _pending(db, AUTHOR_ID, "2026-07-10T00:00:00")
    other = await _pending(db, PROLIFIC_AUTHOR_ID, "2026-07-10T00:00:00")
    now = datetime(2026, 7, 15, 10, 0)

    before = await compute_selection_probabilities(db, GUILD_ID, now)
    late = await _pending(db, THIRD_AUTHOR_ID, "2026-07-15T09:00:00")
    after = await compute_selection_probabilities(db, GUILD_ID, now)

    assert late.id not in after
    assert after == pytest.approx(before)
    assert after[mine.id] == pytest.approx(0.5)
    assert after[other.id] == pytest.approx(0.5)


@pytest.mark.asyncio
async def test_compute_selection_probabilities_age_frozen_at_last_reveal(db, players):
    """Age weights are taken at the last reveal, not at `now`: the numbers don't drift
    between two reveals."""
    await _revealed(
        db, THIRD_AUTHOR_ID, "2026-07-14T08:00:00", revealed_at="2026-07-14T20:00:00"
    )
    await _pending(db, AUTHOR_ID, "2026-07-01T00:00:00")
    await _pending(db, AUTHOR_ID, "2026-07-14T00:00:00")

    same_day = await compute_selection_probabilities(
        db, GUILD_ID, datetime(2026, 7, 14, 21, 0)
    )
    days_later = await compute_selection_probabilities(
        db, GUILD_ID, datetime(2026, 7, 20, 0, 0)
    )

    assert days_later == pytest.approx(same_day)


# --- two-stage author fairness ---


@pytest.mark.asyncio
async def test_compute_selection_probabilities_volume_does_not_dominate_author_share(
    db, players
):
    """An author with 20 pending anecdotes gets the same aggregate share as one with a
    single anecdote, when neither has ever published (equal author weight)."""
    now = datetime(2026, 7, 15, 0, 0)
    prolific_ids = [
        (await _pending(db, PROLIFIC_AUTHOR_ID, "2026-07-01T00:00:00")).id
        for _ in range(20)
    ]
    single = await _pending(db, AUTHOR_ID, "2026-07-01T00:00:00")

    probabilities = await compute_selection_probabilities(db, GUILD_ID, now)

    prolific_share = sum(probabilities[aid] for aid in prolific_ids)
    single_share = probabilities[single.id]
    assert prolific_share == pytest.approx(single_share, rel=1e-6)
    assert prolific_share == pytest.approx(0.5, rel=1e-6)


@pytest.mark.asyncio
async def test_select_pending_anecdote_volume_does_not_dominate_author_share(
    db, players
):
    """Across many draws, a 20-anecdote author is picked about as often as a 1-anecdote
    author, not ~20x as often."""
    now = datetime(2026, 7, 15, 0, 0)
    prolific_ids = {
        (await _pending(db, PROLIFIC_AUTHOR_ID, "2026-07-01T00:00:00")).id
        for _ in range(20)
    }
    single = await _pending(db, AUTHOR_ID, "2026-07-01T00:00:00")
    rng = random.Random(123)

    picks = [
        await select_pending_anecdote(db, GUILD_ID, now, rng=rng) for _ in range(200)
    ]

    prolific_count = sum(1 for p in picks if p is not None and p.id in prolific_ids)
    single_count = sum(1 for p in picks if p is not None and p.id == single.id)
    assert prolific_count + single_count == 200
    # roughly balanced 50/50 rather than the ~20:1 a flat per-anecdote draw would give
    assert 70 <= prolific_count <= 130


@pytest.mark.asyncio
async def test_compute_selection_probabilities_still_favors_older_within_author(
    db, players
):
    """Within a single author's own queue, an older anecdote still gets a higher share."""
    older = await _pending(db, AUTHOR_ID, "2026-01-01T00:00:00")
    newer = await _pending(db, AUTHOR_ID, "2026-07-14T00:00:00")
    now = datetime(2026, 7, 15, 0, 0)

    probabilities = await compute_selection_probabilities(db, GUILD_ID, now)

    assert probabilities[older.id] > probabilities[newer.id]


@pytest.mark.asyncio
async def test_compute_selection_probabilities_multi_author_multi_anecdote_sums_to_one(
    db, players
):
    """Probabilities still sum to 1 with several authors each having several anecdotes."""
    await _pending(db, AUTHOR_ID, "2026-01-01T00:00:00")
    await _pending(db, AUTHOR_ID, "2026-02-01T00:00:00")
    await _pending(db, PROLIFIC_AUTHOR_ID, "2026-03-01T00:00:00")
    await _pending(db, PROLIFIC_AUTHOR_ID, "2026-04-01T00:00:00")
    await _revealed(db, PROLIFIC_AUTHOR_ID, "2026-07-14T00:00:00")
    now = datetime(2026, 7, 15, 0, 0)

    probabilities = await compute_selection_probabilities(db, GUILD_ID, now)

    assert len(probabilities) == 4
    assert sum(probabilities.values()) == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_compute_selection_probabilities_three_equal_authors_split_evenly(
    db, players
):
    """Three never-published authors, one anecdote each, same age -> ~1/3 each."""
    a = await _pending(db, AUTHOR_ID, "2026-07-01T00:00:00")
    b = await _pending(db, PROLIFIC_AUTHOR_ID, "2026-07-01T00:00:00")
    c = await _pending(db, THIRD_AUTHOR_ID, "2026-07-01T00:00:00")
    now = datetime(2026, 7, 15, 0, 0)

    probabilities = await compute_selection_probabilities(db, GUILD_ID, now)

    assert probabilities[a.id] == pytest.approx(1 / 3, rel=1e-6)
    assert probabilities[b.id] == pytest.approx(1 / 3, rel=1e-6)
    assert probabilities[c.id] == pytest.approx(1 / 3, rel=1e-6)


@pytest.mark.asyncio
async def test_compute_selection_probabilities_recent_publisher_penalized_despite_volume(
    db, players
):
    """A just-published author's aggregate share stays below a fresh author's, even while
    holding many more pending anecdotes."""
    fresh_id = (await _pending(db, AUTHOR_ID, "2026-07-01T00:00:00")).id
    prolific_ids = [
        (await _pending(db, PROLIFIC_AUTHOR_ID, "2026-07-01T00:00:00")).id
        for _ in range(10)
    ]
    await _revealed(db, PROLIFIC_AUTHOR_ID, "2026-07-14T00:00:00")
    await _revealed(db, PROLIFIC_AUTHOR_ID, "2026-07-15T00:00:00")
    now = datetime(2026, 7, 15, 0, 0)

    probabilities = await compute_selection_probabilities(db, GUILD_ID, now)

    prolific_share = sum(probabilities[aid] for aid in prolific_ids)
    assert probabilities[fresh_id] > prolific_share


@pytest.mark.asyncio
async def test_compute_selection_probabilities_extra_anecdote_redistributes_within_author_only(
    db, players
):
    """Adding another pending anecdote to author A only reshuffles probability within A's own
    group — author B's total share is unaffected."""
    a1 = await _pending(db, AUTHOR_ID, "2026-07-01T00:00:00")
    b = await _pending(db, PROLIFIC_AUTHOR_ID, "2026-07-01T00:00:00")
    now = datetime(2026, 7, 15, 0, 0)

    before = await compute_selection_probabilities(db, GUILD_ID, now)
    b_share_before = before[b.id]

    await _pending(db, AUTHOR_ID, "2026-07-02T00:00:00")

    after = await compute_selection_probabilities(db, GUILD_ID, now)
    b_share_after = after[b.id]

    assert b_share_after == pytest.approx(b_share_before, rel=1e-6)
    assert (
        after[a1.id] < before[a1.id]
    )  # a1 now shares its author's slice with a new sibling


@pytest.mark.asyncio
async def test_select_pending_anecdote_uniform_within_author_same_age(db, players):
    """With a single author and same-age anecdotes, the within-author draw is roughly uniform."""
    ids = {(await _pending(db, AUTHOR_ID, "2026-07-01T00:00:00")).id for _ in range(3)}
    now = datetime(2026, 7, 15, 0, 0)
    rng = random.Random(99)

    picks = [
        await select_pending_anecdote(db, GUILD_ID, now, rng=rng) for _ in range(300)
    ]

    counts = {
        aid: sum(1 for p in picks if p is not None and p.id == aid) for aid in ids
    }
    assert sum(counts.values()) == 300
    for count in counts.values():
        assert 70 <= count <= 130  # roughly 1/3 each, allowing for randomness
