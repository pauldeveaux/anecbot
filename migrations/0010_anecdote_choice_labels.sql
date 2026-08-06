CREATE TABLE anecdote_choice_labels (
    id       INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    guild_id BIGINT  NOT NULL REFERENCES guilds(guild_id) ON DELETE CASCADE,
    label    TEXT    NOT NULL,
    UNIQUE (guild_id, label)
);

CREATE INDEX idx_anecdote_choice_labels_guild ON anecdote_choice_labels(guild_id);

-- Intern the label text: one shared row per distinct (guild, label) already in use across every
-- anecdote_choices row, regardless of the parent anecdote's state (PENDING/PUBLISHED/REVEALING/
-- REVEALED all migrate the same way). Only how the text is stored changes here — the text itself
-- and which choice is correct are untouched.
INSERT INTO anecdote_choice_labels (guild_id, label)
SELECT DISTINCT a.guild_id, c.label
FROM anecdote_choices c
JOIN anecdotes a ON a.id = c.anecdote_id;

ALTER TABLE anecdote_choices ADD COLUMN label_id INTEGER;

UPDATE anecdote_choices c
SET label_id = l.id
FROM anecdotes a, anecdote_choice_labels l
WHERE a.id = c.anecdote_id
  AND l.guild_id = a.guild_id
  AND l.label = c.label;

ALTER TABLE anecdote_choices ALTER COLUMN label_id SET NOT NULL;

ALTER TABLE anecdote_choices
    ADD CONSTRAINT anecdote_choices_label_id_fkey FOREIGN KEY (label_id) REFERENCES anecdote_choice_labels(id);

ALTER TABLE anecdote_choices DROP COLUMN label;
