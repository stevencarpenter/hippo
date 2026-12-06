-- Schema changes from v27 to v28, from commit 96a83f1.
ALTER TABLE agentic_sessions ADD COLUMN requested_model TEXT;
ALTER TABLE agentic_sessions ADD COLUMN effort TEXT;
ALTER TABLE agentic_sessions ADD COLUMN input_tokens INTEGER NOT NULL DEFAULT 0;
ALTER TABLE agentic_sessions ADD COLUMN output_tokens INTEGER NOT NULL DEFAULT 0;
ALTER TABLE agentic_sessions ADD COLUMN cache_read_tokens INTEGER NOT NULL DEFAULT 0;
ALTER TABLE agentic_sessions ADD COLUMN cache_creation_tokens INTEGER NOT NULL DEFAULT 0;
ALTER TABLE agentic_sessions ADD COLUMN spawn_depth INTEGER;
ALTER TABLE agentic_sessions ADD COLUMN parent_tool_use_id TEXT;
ALTER TABLE agentic_sessions ADD COLUMN subagent_finished INTEGER;
ALTER TABLE agentic_sessions ADD COLUMN hook_runs INTEGER NOT NULL DEFAULT 0;
ALTER TABLE agentic_sessions ADD COLUMN hook_errors INTEGER NOT NULL DEFAULT 0;
ALTER TABLE agentic_sessions ADD COLUMN prevented_continuations INTEGER NOT NULL DEFAULT 0;
ALTER TABLE agentic_sessions ADD COLUMN hook_names_json TEXT NOT NULL DEFAULT '[]';
ALTER TABLE agentic_sessions ADD COLUMN permission_decisions_json TEXT NOT NULL DEFAULT '{}';

CREATE INDEX IF NOT EXISTS idx_agentic_sessions_agent ON agentic_sessions(agent) WHERE agent <> '';
CREATE INDEX IF NOT EXISTS idx_agentic_sessions_model ON agentic_sessions(model) WHERE model <> '';

CREATE TABLE IF NOT EXISTS agentic_session_facts (
    session_id     TEXT    NOT NULL,
    harness        TEXT    NOT NULL,
    cost_usd       REAL,
    duration_ms    INTEGER,
    tool_duration_ms INTEGER,
    lines_added    INTEGER,
    lines_removed  INTEGER,
    title          TEXT,
    cli_version    TEXT,
    pr_links_json  TEXT    NOT NULL DEFAULT '[]',
    updated_at     INTEGER NOT NULL,
    PRIMARY KEY (session_id, harness)
);

PRAGMA user_version = 28;
