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
