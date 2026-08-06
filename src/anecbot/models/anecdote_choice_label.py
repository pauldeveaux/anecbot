from dataclasses import dataclass
from typing import ClassVar

from anecbot.models.base import Model


@dataclass
class AnecdoteChoiceLabel(Model):
    """Shared, interned MCQ choice label text for a guild (one row per distinct label text)."""

    _table: ClassVar[str] = "anecdote_choice_labels"
    _pk: ClassVar[tuple[str, ...]] = ("id",)

    id: int = 0
    guild_id: int = 0
    label: str = ""
