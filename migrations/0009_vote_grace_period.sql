ALTER TABLE anecdote_quality_votes ADD COLUMN rating_at_reveal INTEGER;

ALTER TABLE guilds ADD COLUMN leaderboard_message_id BIGINT;

ALTER TABLE anecdotes ADD COLUMN revealed_at TEXT;

ALTER TABLE guilds ADD COLUMN rating_grace_period_minutes INTEGER NOT NULL DEFAULT 30;
