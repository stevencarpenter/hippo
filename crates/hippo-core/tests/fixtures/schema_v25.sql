-- Schema 25 from fead785.
CREATE TABLE IF NOT EXISTS sessions
(
    id INTEGER PRIMARY KEY,
    start_time INTEGER NOT NULL,
    end_time INTEGER,
    terminal TEXT,
    shell TEXT NOT NULL,
    hostname TEXT NOT NULL,
    username TEXT NOT NULL,
    summary TEXT,
    created_at INTEGER NOT NULL DEFAULT (unixepoch('now', 'subsec') * 1000)
);

CREATE TABLE IF NOT EXISTS env_snapshots
(
    id INTEGER PRIMARY KEY,
    content_hash TEXT NOT NULL UNIQUE,
    env_json TEXT NOT NULL,
    created_at INTEGER NOT NULL DEFAULT (unixepoch('now', 'subsec') * 1000)
);

CREATE TABLE IF NOT EXISTS events
(
    id INTEGER PRIMARY KEY,
    session_id INTEGER NOT NULL REFERENCES sessions (id),
    timestamp INTEGER NOT NULL,
    command TEXT NOT NULL,
    stdout TEXT,
    stderr TEXT,
    stdout_truncated INTEGER DEFAULT 0,
    stderr_truncated INTEGER DEFAULT 0,
    exit_code INTEGER,
    duration_ms INTEGER NOT NULL,
    cwd TEXT NOT NULL,
    hostname TEXT NOT NULL,
    shell TEXT NOT NULL,
    git_repo TEXT,
    git_branch TEXT,
    git_commit TEXT,
    git_dirty INTEGER,
    env_snapshot_id INTEGER REFERENCES env_snapshots (id),
    envelope_id TEXT,

    source_kind TEXT NOT NULL DEFAULT 'shell',

    tool_name TEXT,
    enriched INTEGER NOT NULL DEFAULT 0,
    redaction_count INTEGER NOT NULL DEFAULT 0,
    archived_at INTEGER,

    probe_tag TEXT,
    created_at INTEGER NOT NULL DEFAULT (unixepoch('now', 'subsec') * 1000)
);

CREATE TABLE IF NOT EXISTS entities
(
    id INTEGER PRIMARY KEY,
    type TEXT NOT NULL CHECK (type IN (
        'project', 'file', 'tool', 'service', 'repo', 'host', 'person',
        'concept', 'domain', 'env_var'
    )),
    name TEXT NOT NULL,
    canonical TEXT,
    metadata TEXT,
    first_seen INTEGER NOT NULL DEFAULT (unixepoch('now', 'subsec') * 1000),
    last_seen INTEGER NOT NULL DEFAULT (unixepoch('now', 'subsec') * 1000),
    created_at INTEGER NOT NULL DEFAULT (unixepoch('now', 'subsec') * 1000),
    UNIQUE (type, canonical)
);

CREATE TABLE IF NOT EXISTS relationships
(
    id INTEGER PRIMARY KEY,
    from_entity_id INTEGER NOT NULL REFERENCES entities (id),
    to_entity_id INTEGER NOT NULL REFERENCES entities (id),
    relationship TEXT NOT NULL,
    weight REAL NOT NULL DEFAULT 1.0,
    evidence_count INTEGER NOT NULL DEFAULT 1,
    first_seen INTEGER NOT NULL DEFAULT (unixepoch('now', 'subsec') * 1000),
    last_seen INTEGER NOT NULL DEFAULT (unixepoch('now', 'subsec') * 1000),
    UNIQUE (from_entity_id, to_entity_id, relationship)
);

CREATE TABLE IF NOT EXISTS event_entities
(
    id INTEGER PRIMARY KEY,
    event_id INTEGER NOT NULL REFERENCES events (id),
    entity_id INTEGER NOT NULL REFERENCES entities (id),
    role TEXT NOT NULL,
    created_at INTEGER NOT NULL DEFAULT (unixepoch('now', 'subsec') * 1000),
    UNIQUE (event_id, entity_id, role)
);

CREATE TABLE IF NOT EXISTS knowledge_nodes
(
    id INTEGER PRIMARY KEY,
    uuid TEXT NOT NULL UNIQUE,
    content TEXT NOT NULL,
    embed_text TEXT NOT NULL,
    node_type TEXT NOT NULL DEFAULT 'observation',
    outcome TEXT,
    tags TEXT,
    enrichment_model TEXT,
    enrichment_version INTEGER NOT NULL DEFAULT 1,
    created_at INTEGER NOT NULL DEFAULT (unixepoch('now', 'subsec') * 1000),
    updated_at INTEGER NOT NULL DEFAULT (unixepoch('now', 'subsec') * 1000)
);

CREATE TABLE IF NOT EXISTS knowledge_node_entities
(
    knowledge_node_id INTEGER NOT NULL REFERENCES knowledge_nodes (id),
    entity_id INTEGER NOT NULL REFERENCES entities (id),
    PRIMARY KEY (knowledge_node_id, entity_id)
);

CREATE TABLE IF NOT EXISTS knowledge_node_events
(
    knowledge_node_id INTEGER NOT NULL REFERENCES knowledge_nodes (id),
    event_id INTEGER NOT NULL REFERENCES events (id),
    PRIMARY KEY (knowledge_node_id, event_id)
);

CREATE TABLE IF NOT EXISTS enrichment_queue
(
    id INTEGER PRIMARY KEY,
    event_id INTEGER NOT NULL UNIQUE REFERENCES events (id),
    status TEXT NOT NULL DEFAULT 'pending'
    CHECK (status IN ('pending', 'processing', 'done', 'failed', 'skipped')),
    priority INTEGER NOT NULL DEFAULT 5,
    retry_count INTEGER NOT NULL DEFAULT 0,
    max_retries INTEGER NOT NULL DEFAULT 5,
    error_message TEXT,
    locked_at INTEGER,
    locked_by TEXT,
    created_at INTEGER NOT NULL DEFAULT (unixepoch('now', 'subsec') * 1000),
    updated_at INTEGER NOT NULL DEFAULT (unixepoch('now', 'subsec') * 1000)
);

CREATE INDEX IF NOT EXISTS idx_events_session ON events (session_id);
CREATE INDEX IF NOT EXISTS idx_events_timestamp ON events (timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_events_git_repo ON events (git_repo)
WHERE git_repo IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_events_enriched ON events (enriched)
WHERE enriched = 0;
CREATE UNIQUE INDEX IF NOT EXISTS idx_events_envelope_id ON events (envelope_id)
WHERE envelope_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_events_source_kind ON events (source_kind)
WHERE source_kind != 'shell';
CREATE INDEX IF NOT EXISTS idx_entities_type_name ON entities (type, name);
CREATE INDEX IF NOT EXISTS idx_entities_canonical ON entities (canonical)
WHERE canonical IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_relationships_from ON relationships (from_entity_id, relationship);
CREATE INDEX IF NOT EXISTS idx_relationships_to ON relationships (to_entity_id, relationship);
CREATE INDEX IF NOT EXISTS idx_event_entities_entity ON event_entities (entity_id, event_id);
CREATE INDEX IF NOT EXISTS idx_kn_entities_entity ON knowledge_node_entities (entity_id);
CREATE INDEX IF NOT EXISTS idx_queue_pending ON enrichment_queue (status, priority)
WHERE status = 'pending';

CREATE TABLE IF NOT EXISTS browser_events
(
    id INTEGER PRIMARY KEY,
    `timestamp` INTEGER NOT NULL,
    url TEXT NOT NULL,
    title TEXT,
    `domain` TEXT NOT NULL,
    dwell_ms INTEGER NOT NULL,
    scroll_depth REAL,
    extracted_text TEXT,
    search_query TEXT,
    referrer TEXT,
    content_hash TEXT,
    envelope_id TEXT,
    enriched INTEGER NOT NULL DEFAULT 0,

    probe_tag TEXT,
    created_at INTEGER NOT NULL DEFAULT (unixepoch('now', 'subsec') * 1000)
);

CREATE TABLE IF NOT EXISTS browser_enrichment_queue
(
    id INTEGER PRIMARY KEY,
    browser_event_id INTEGER NOT NULL UNIQUE REFERENCES browser_events (id),
    status TEXT NOT NULL DEFAULT 'pending'
    CHECK (status IN ('pending', 'processing', 'done', 'failed', 'skipped')),
    priority INTEGER NOT NULL DEFAULT 5,
    retry_count INTEGER NOT NULL DEFAULT 0,
    max_retries INTEGER NOT NULL DEFAULT 5,
    error_message TEXT,
    locked_at INTEGER,
    locked_by TEXT,
    created_at INTEGER NOT NULL DEFAULT (unixepoch('now', 'subsec') * 1000),
    updated_at INTEGER NOT NULL DEFAULT (unixepoch('now', 'subsec') * 1000)
);

CREATE TABLE IF NOT EXISTS knowledge_node_browser_events
(
    knowledge_node_id INTEGER NOT NULL REFERENCES knowledge_nodes (id),
    browser_event_id INTEGER NOT NULL REFERENCES browser_events (id),
    PRIMARY KEY (knowledge_node_id, browser_event_id)
);

CREATE INDEX IF NOT EXISTS idx_browser_events_timestamp ON browser_events (timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_browser_events_domain ON browser_events (domain);
CREATE UNIQUE INDEX IF NOT EXISTS idx_browser_events_envelope_id ON browser_events (envelope_id)
WHERE envelope_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_browser_events_enriched ON browser_events (enriched)
WHERE enriched = 0;
CREATE INDEX IF NOT EXISTS idx_browser_queue_pending ON browser_enrichment_queue (status, priority)
WHERE status = 'pending';
CREATE INDEX IF NOT EXISTS idx_browser_events_ts_domain ON browser_events (timestamp, domain);

CREATE TABLE IF NOT EXISTS workflow_runs (
    id INTEGER PRIMARY KEY,
    repo TEXT NOT NULL,
    head_sha TEXT NOT NULL,
    head_branch TEXT,
    event TEXT NOT NULL,
    status TEXT NOT NULL,
    conclusion TEXT,
    started_at INTEGER,
    completed_at INTEGER,
    html_url TEXT NOT NULL,
    actor TEXT,
    raw_json TEXT NOT NULL,
    first_seen_at INTEGER NOT NULL,
    last_seen_at INTEGER NOT NULL,
    enriched INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_workflow_runs_sha ON workflow_runs (head_sha);
CREATE INDEX IF NOT EXISTS idx_workflow_runs_repo_started ON workflow_runs (repo, started_at);

CREATE TABLE IF NOT EXISTS workflow_jobs (
    id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES workflow_runs (id) ON DELETE CASCADE,
    `name` TEXT NOT NULL,
    status TEXT NOT NULL,
    conclusion TEXT,
    started_at INTEGER,
    completed_at INTEGER,
    runner_name TEXT,
    raw_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_workflow_jobs_run ON workflow_jobs (run_id);

CREATE TABLE IF NOT EXISTS workflow_annotations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES workflow_jobs (id) ON DELETE CASCADE,
    `level` TEXT NOT NULL,
    tool TEXT,
    rule_id TEXT,
    `path` TEXT,
    start_line INTEGER,
    message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_workflow_annotations_job ON workflow_annotations (job_id);
CREATE INDEX IF NOT EXISTS idx_workflow_annotations_tool_rule ON workflow_annotations (tool, rule_id);

CREATE TABLE IF NOT EXISTS workflow_log_excerpts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES workflow_jobs (id) ON DELETE CASCADE,
    step_name TEXT,
    excerpt TEXT NOT NULL,
    truncated INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_workflow_log_excerpts_job ON workflow_log_excerpts (job_id);

CREATE TABLE IF NOT EXISTS sha_watchlist (
    sha TEXT NOT NULL,
    repo TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    terminal_status TEXT,
    notified INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (sha, repo)
);
CREATE INDEX IF NOT EXISTS idx_sha_watchlist_expires ON sha_watchlist (expires_at);

CREATE TABLE IF NOT EXISTS workflow_enrichment_queue (
    run_id INTEGER PRIMARY KEY REFERENCES workflow_runs (id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'pending'
    CHECK (status IN ('pending', 'processing', 'done', 'failed', 'skipped')),
    priority INTEGER NOT NULL DEFAULT 5,
    retry_count INTEGER NOT NULL DEFAULT 0,
    max_retries INTEGER NOT NULL DEFAULT 5,
    error_message TEXT,
    locked_at INTEGER,
    locked_by TEXT,
    enqueued_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_workflow_queue_pending ON workflow_enrichment_queue (status, priority);

CREATE TABLE IF NOT EXISTS lessons (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo TEXT NOT NULL,
    tool TEXT NOT NULL DEFAULT '',
    rule_id TEXT NOT NULL DEFAULT '',
    path_prefix TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL,
    fix_hint TEXT,
    occurrences INTEGER NOT NULL DEFAULT 1,
    first_seen_at INTEGER NOT NULL,
    last_seen_at INTEGER NOT NULL,
    UNIQUE (repo, tool, rule_id, path_prefix)
);
CREATE INDEX IF NOT EXISTS idx_lessons_repo ON lessons (repo);

CREATE TABLE IF NOT EXISTS lesson_pending (
    repo TEXT NOT NULL,
    tool TEXT NOT NULL DEFAULT '',
    rule_id TEXT NOT NULL DEFAULT '',
    path_prefix TEXT NOT NULL DEFAULT '',
    count INTEGER NOT NULL DEFAULT 1,
    first_seen_at INTEGER NOT NULL,
    UNIQUE (repo, tool, rule_id, path_prefix)
);

CREATE TABLE IF NOT EXISTS knowledge_node_workflow_runs (
    knowledge_node_id INTEGER NOT NULL REFERENCES knowledge_nodes (id),
    run_id INTEGER NOT NULL REFERENCES workflow_runs (id) ON DELETE CASCADE,
    PRIMARY KEY (knowledge_node_id, run_id)
);

CREATE TABLE IF NOT EXISTS knowledge_node_lessons (
    knowledge_node_id INTEGER NOT NULL REFERENCES knowledge_nodes (id),
    lesson_id INTEGER NOT NULL REFERENCES lessons (id) ON DELETE CASCADE,
    PRIMARY KEY (knowledge_node_id, lesson_id)
);

CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_fts USING fts5(
    summary,
    embed_text,
    content,
    tokenize = 'porter unicode61 remove_diacritics 2'
);

CREATE TRIGGER IF NOT EXISTS knowledge_nodes_fts_ai
AFTER INSERT ON knowledge_nodes
BEGIN
    INSERT INTO knowledge_fts (rowid, summary, embed_text, content)
    VALUES (
        NEW.id,
        COALESCE(CASE WHEN json_valid(NEW.content) THEN json_extract(NEW.content, '$.summary') END, ''),
        NEW.embed_text,
        NEW.content
    );
END;

CREATE TRIGGER IF NOT EXISTS knowledge_nodes_fts_ad
AFTER DELETE ON knowledge_nodes
BEGIN
    DELETE FROM knowledge_fts WHERE rowid = OLD.id;
END;

CREATE TRIGGER IF NOT EXISTS knowledge_nodes_fts_au
AFTER UPDATE ON knowledge_nodes
BEGIN
    DELETE FROM knowledge_fts WHERE rowid = OLD.id;
    INSERT INTO knowledge_fts (rowid, summary, embed_text, content)
    VALUES (
        NEW.id,
        COALESCE(CASE WHEN json_valid(NEW.content) THEN json_extract(NEW.content, '$.summary') END, ''),
        NEW.embed_text,
        NEW.content
    );
END;

CREATE TABLE IF NOT EXISTS source_health (
    source                 TEXT PRIMARY KEY,
    last_event_ts          INTEGER,
    last_success_ts        INTEGER,
    last_error_ts          INTEGER,
    last_error_msg         TEXT,
    consecutive_failures   INTEGER NOT NULL DEFAULT 0,
    events_last_1h         INTEGER NOT NULL DEFAULT 0,
    events_last_24h        INTEGER NOT NULL DEFAULT 0,
    expected_min_per_hour  INTEGER,
    probe_ok               INTEGER,
    probe_lag_ms           INTEGER,
    probe_last_run_ts      INTEGER,
    last_heartbeat_ts      INTEGER,
    updated_at             INTEGER NOT NULL
);

INSERT OR IGNORE INTO source_health (source, last_event_ts, updated_at) VALUES
    ('shell',         (SELECT MAX(timestamp)  FROM events          WHERE source_kind = 'shell'),   unixepoch('now') * 1000),
    ('claude-tool',   (SELECT MAX(timestamp)  FROM events          WHERE source_kind = 'claude-tool'), unixepoch('now') * 1000),
    ('agentic-session-claude', NULL, unixepoch('now') * 1000),
    ('browser',       (SELECT MAX(timestamp)  FROM browser_events),                                unixepoch('now') * 1000);

CREATE TABLE IF NOT EXISTS capture_alarms (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    invariant_id TEXT    NOT NULL,
    raised_at    INTEGER NOT NULL,
    details_json TEXT    NOT NULL,
    acked_at     INTEGER,
    ack_note     TEXT,

    resolved_at  INTEGER,

    clean_ticks  INTEGER NOT NULL DEFAULT 0 CHECK (clean_ticks >= 0)
);

CREATE INDEX IF NOT EXISTS idx_capture_alarms_invariant_active
    ON capture_alarms (invariant_id, acked_at)
    WHERE acked_at IS NULL AND resolved_at IS NULL;

CREATE TABLE IF NOT EXISTS agentic_session_offsets (
    path              TEXT    PRIMARY KEY,
    session_id        TEXT,
    byte_offset       INTEGER NOT NULL DEFAULT 0,
    inode             INTEGER,
    device            INTEGER,
    size_at_last_read INTEGER NOT NULL DEFAULT 0,
    updated_at        INTEGER NOT NULL
) STRICT;

CREATE TABLE IF NOT EXISTS agentic_sessions (
    id                          INTEGER PRIMARY KEY,
    session_id                  TEXT    NOT NULL,
    harness                     TEXT    NOT NULL DEFAULT 'opencode'
                                    CHECK (harness IN ('claude-code', 'opencode', 'codex', 'cursor', 'pi')),
    segment_index               INTEGER NOT NULL DEFAULT 0,
    model                       TEXT    NOT NULL DEFAULT '',
    agent                       TEXT    DEFAULT '',
    project_dir                 TEXT    NOT NULL,
    cwd                         TEXT    NOT NULL,
    git_branch                  TEXT,
    slug                        TEXT    DEFAULT '',
    title                       TEXT    DEFAULT '',
    parent_session_id           TEXT,
    is_subagent                 INTEGER NOT NULL DEFAULT 0,
    summary_text                TEXT    NOT NULL,
    tool_calls_json             TEXT,
    user_prompts_json           TEXT,
    source_file                 TEXT    DEFAULT '',
    snapshot_diffs_json         TEXT    DEFAULT 'null',
    commit_messages_json        TEXT    DEFAULT '[]',
    message_count               INTEGER NOT NULL DEFAULT 0,
    token_count                 INTEGER NOT NULL DEFAULT 0,
    start_time                  INTEGER NOT NULL,
    end_time                    INTEGER NOT NULL,
    content_hash                TEXT,
    last_enriched_content_hash  TEXT,
    created_at                  INTEGER NOT NULL DEFAULT (unixepoch('now', 'subsec') * 1000),
    enriched                    INTEGER NOT NULL DEFAULT 0,

    probe_tag                   TEXT,
    UNIQUE (session_id, harness, segment_index)
);

CREATE INDEX IF NOT EXISTS idx_agentic_sessions_harness ON agentic_sessions (harness);
CREATE INDEX IF NOT EXISTS idx_agentic_sessions_cwd ON agentic_sessions (cwd);
CREATE INDEX IF NOT EXISTS idx_agentic_sessions_start_time ON agentic_sessions (start_time DESC);
CREATE INDEX IF NOT EXISTS idx_agentic_sessions_enriched ON agentic_sessions (enriched) WHERE enriched = 0;

CREATE TABLE IF NOT EXISTS knowledge_node_agentic_sessions (
    knowledge_node_id  INTEGER NOT NULL REFERENCES knowledge_nodes (id),
    agentic_session_id INTEGER NOT NULL REFERENCES agentic_sessions (id) ON DELETE CASCADE,
    PRIMARY KEY (knowledge_node_id, agentic_session_id)
);

CREATE TABLE IF NOT EXISTS agentic_enrichment_queue (
    id              INTEGER PRIMARY KEY,
    session_id      INTEGER NOT NULL UNIQUE REFERENCES agentic_sessions (id),
    status          TEXT    NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending', 'processing', 'done', 'failed', 'skipped')),
    priority        INTEGER NOT NULL DEFAULT 5,
    retry_count     INTEGER NOT NULL DEFAULT 0,
    max_retries     INTEGER NOT NULL DEFAULT 5,
    error_message   TEXT,
    locked_at       INTEGER,
    locked_by       TEXT,
    enqueued_at     INTEGER NOT NULL,
    updated_at      INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_agentic_queue_pending ON agentic_enrichment_queue (status, priority)
    WHERE status = 'pending';

CREATE TABLE IF NOT EXISTS agentic_cursor (
    source_key           TEXT    PRIMARY KEY,
    last_seen_updated_at INTEGER NOT NULL DEFAULT 0,
    last_id              TEXT    NOT NULL DEFAULT '',
    updated_at           INTEGER NOT NULL
);

INSERT OR IGNORE INTO source_health (source, last_event_ts, updated_at) VALUES
    ('agentic-session-claude',  (SELECT MAX(start_time) FROM agentic_sessions WHERE harness = 'claude-code'), unixepoch('now') * 1000),
    ('agentic-session-opencode', NULL, unixepoch('now') * 1000),
    ('agentic-session-codex',   NULL, unixepoch('now') * 1000),
    ('agentic-session-cursor',  NULL, unixepoch('now') * 1000),
    ('agentic-session-pi',      NULL, unixepoch('now') * 1000),

    ('brain-preflight',          NULL, unixepoch('now') * 1000),
    ('claude-auto-memory',       NULL, unixepoch('now') * 1000),
    ('auto-memory-watcher',      NULL, unixepoch('now') * 1000);

CREATE TABLE IF NOT EXISTS knowledge_node_classifications (
    node_id INTEGER PRIMARY KEY REFERENCES knowledge_nodes(id) ON DELETE CASCADE,
    node_uuid TEXT NOT NULL,
    requested_revision INTEGER NOT NULL CHECK (requested_revision > 0),
    desired_input_hash TEXT NOT NULL,
    recipe_hash TEXT NOT NULL,
    taxonomy_version TEXT NOT NULL,
    model_id TEXT NOT NULL,
    prompt_hash TEXT NOT NULL,
    threshold_hash TEXT NOT NULL,
    input_version TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'processing', 'ready', 'failed', 'skipped')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    next_attempt_at INTEGER NOT NULL DEFAULT 0,
    lease_token TEXT,
    lease_expires_at INTEGER,
    applied_revision INTEGER,
    applied_input_hash TEXT,
    applied_recipe_hash TEXT,
    accepted_topics_json TEXT NOT NULL DEFAULT '[]'
        CHECK (json_valid(accepted_topics_json) AND json_type(accepted_topics_json) = 'array'),
    probabilities_json TEXT NOT NULL DEFAULT '{}'
        CHECK (json_valid(probabilities_json) AND json_type(probabilities_json) = 'object'),
    returned_model_id TEXT,
    error TEXT,
    enqueued_at INTEGER NOT NULL,
    started_at INTEGER,
    applied_at INTEGER,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_classification_claim
    ON knowledge_node_classifications(status, next_attempt_at, lease_expires_at);
CREATE INDEX IF NOT EXISTS idx_classification_recipe
    ON knowledge_node_classifications(recipe_hash, status);

PRAGMA user_version = 25;

CREATE TABLE IF NOT EXISTS memory_documents (
    id INTEGER PRIMARY KEY,
    uuid TEXT NOT NULL UNIQUE,
    source_kind TEXT NOT NULL DEFAULT 'claude-auto-memory' CHECK (source_kind = 'claude-auto-memory'),
    repository TEXT NOT NULL,
    logical_path TEXT NOT NULL,
    source_path TEXT NOT NULL,
    current_revision_id INTEGER REFERENCES memory_revisions(id) ON DELETE SET NULL,
    active_revision_id INTEGER REFERENCES memory_revisions(id) ON DELETE SET NULL,
    state TEXT NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'tombstoned', 'unavailable')),
    projection_status TEXT NOT NULL DEFAULT 'pending' CHECK (projection_status IN ('pending', 'processing', 'ready', 'failed', 'stale')),
    last_error TEXT,
    observed_at INTEGER NOT NULL,
    tombstoned_at INTEGER,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    UNIQUE (source_kind, repository, logical_path)
) STRICT;

CREATE TABLE IF NOT EXISTS memory_revisions (
    id INTEGER PRIMARY KEY,
    document_id INTEGER NOT NULL REFERENCES memory_documents(id) ON DELETE CASCADE,
    revision_number INTEGER NOT NULL,
    content_hash TEXT NOT NULL,
    source_hash TEXT NOT NULL,
    redacted_content TEXT,
    source_mtime_ms INTEGER NOT NULL,
    source_size INTEGER NOT NULL,
    change_kind TEXT NOT NULL DEFAULT 'create' CHECK (change_kind IN ('create', 'update', 'rename', 'delete')),
    summary TEXT,
    diff_text TEXT,
    chunker_name TEXT NOT NULL,
    chunker_version INTEGER NOT NULL DEFAULT 1,
    chunker_config_json TEXT NOT NULL DEFAULT '{}',
    enrichment_model TEXT,
    enrichment_version INTEGER NOT NULL DEFAULT 1,
    enriched_at INTEGER,
    created_at INTEGER NOT NULL,
    UNIQUE (document_id, revision_number)
) STRICT;
CREATE INDEX IF NOT EXISTS idx_memory_revisions_document_created ON memory_revisions(document_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_memory_revisions_hash ON memory_revisions(document_id, content_hash);

CREATE TABLE IF NOT EXISTS memory_chunks (
    id INTEGER PRIMARY KEY,
    revision_id INTEGER NOT NULL REFERENCES memory_revisions(id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL,
    heading_path TEXT NOT NULL DEFAULT '',
    start_offset INTEGER NOT NULL DEFAULT 0,
    end_offset INTEGER NOT NULL DEFAULT 0,
    content TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    token_count INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    UNIQUE (revision_id, ordinal)
) STRICT;

CREATE TABLE IF NOT EXISTS memory_enrichment_queue (
    id INTEGER PRIMARY KEY,
    revision_id INTEGER NOT NULL UNIQUE REFERENCES memory_revisions(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'processing', 'done', 'failed', 'skipped')),
    priority INTEGER NOT NULL DEFAULT 5,
    retry_count INTEGER NOT NULL DEFAULT 0,
    max_retries INTEGER NOT NULL DEFAULT 5,
    error_message TEXT,
    locked_at INTEGER,
    locked_by TEXT,
    enqueued_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS idx_memory_queue_pending ON memory_enrichment_queue(status, priority, enqueued_at) WHERE status = 'pending';

CREATE TABLE IF NOT EXISTS knowledge_node_memory_chunks (
    knowledge_node_id INTEGER NOT NULL REFERENCES knowledge_nodes(id) ON DELETE CASCADE,
    memory_chunk_id INTEGER NOT NULL REFERENCES memory_chunks(id) ON DELETE CASCADE,
    PRIMARY KEY (knowledge_node_id, memory_chunk_id)
) STRICT;

CREATE TABLE IF NOT EXISTS memory_document_categories (
    id INTEGER PRIMARY KEY,
    document_id INTEGER NOT NULL REFERENCES memory_documents(id) ON DELETE CASCADE,
    category TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('filename', 'model')),
    confidence REAL,
    model TEXT,
    enrichment_version INTEGER,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    UNIQUE (document_id, category, source)
) STRICT;
CREATE INDEX IF NOT EXISTS idx_memory_document_categories_category
    ON memory_document_categories(category);
CREATE INDEX IF NOT EXISTS idx_memory_document_categories_document
    ON memory_document_categories(document_id);

CREATE TABLE IF NOT EXISTS memory_document_links (
    id INTEGER PRIMARY KEY,
    source_document_id INTEGER NOT NULL REFERENCES memory_documents(id) ON DELETE CASCADE,
    source_revision_id INTEGER NOT NULL REFERENCES memory_revisions(id) ON DELETE CASCADE,
    target_document_id INTEGER REFERENCES memory_documents(id) ON DELETE SET NULL,
    target_logical_path TEXT NOT NULL,
    anchor_text TEXT NOT NULL DEFAULT '',
    resolution TEXT NOT NULL CHECK (
        resolution IN ('resolved', 'unresolved', 'external', 'ambiguous', 'circular')
    ),
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    UNIQUE (source_document_id, source_revision_id, target_logical_path)
) STRICT;
CREATE INDEX IF NOT EXISTS idx_memory_document_links_target
    ON memory_document_links(target_logical_path, resolution);
CREATE INDEX IF NOT EXISTS idx_memory_document_links_source
    ON memory_document_links(source_document_id);
