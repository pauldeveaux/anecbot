from dataclasses import dataclass


@dataclass
class AnecdoteChoice:
    """Resolved MCQ option (the target or one of its wrong choices) for an anecdote.

    Not a Model — the physical anecdote_choices row stores a label_id (see
    anecbot.features.anecdote.repository), this is the read-shape with the label text resolved
    via anecdote_choice_labels.
    """

    id: int = 0
    anecdote_id: int = 0
    label: str = ""
    is_correct: int = 0
