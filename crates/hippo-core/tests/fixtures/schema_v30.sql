-- Frozen v30 additive migration from df2454cadd5063ed69435cdc9b19366db76b5f4b.
ALTER TABLE agentic_sessions ADD COLUMN capture_context_json TEXT;

PRAGMA user_version = 30;
