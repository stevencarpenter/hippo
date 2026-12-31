use anyhow::{Context, Result};
use chrono::Utc;
use rusqlite::{Connection, OptionalExtension};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, HashMap};
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt, PermissionsExt};
use std::path::Path;

use crate::events::{BrowserEvent, ShellEvent};

const SCHEMA: &str = concat!(
    include_str!("schema.sql"),
    "\n",
    include_str!("schema/auto_memory.sql"),
    "\n",
    include_str!("schema/auto_memory_taxonomy.sql"),
    "\n",
    include_str!("schema/agentic_eval.sql"),
    "\n",
    include_str!("schema/agent_eval.sql")
);

/// Database schema version required by the daemon. It must match `EXPECTED_SCHEMA_VERSION` in the
/// Python brain and `user_version` in the fresh schema.
pub const EXPECTED_VERSION: i64 = 31;

const PROJECT_SCHEMA: &str = include_str!("schema/projects.sql");

const EVENT_PAYLOAD_SCHEMA: &str = include_str!("schema/event_payloads.sql");

/// Raw event outputs and environment snapshots expire 90 days after ingestion.
pub const EVENT_PAYLOAD_RETENTION_MS: i64 = 90 * 24 * 60 * 60 * 1000;

const CLASSIFICATION_SCHEMA: &str = include_str!("schema/classification.sql");

const AUTO_MEMORY_SCHEMA: &str = include_str!("schema/auto_memory.sql");

const AUTO_MEMORY_TAXONOMY_SCHEMA: &str = include_str!("schema/auto_memory_taxonomy.sql");

const AGENTIC_EVAL_SCHEMA: &str = include_str!("schema/agentic_eval.sql");

const AGENT_EVAL_SCHEMA: &str = include_str!("schema/agent_eval.sql");

const AGENTIC_EVAL_COLUMNS: [(&str, &str); 14] = [
    (
        "requested_model",
        "ALTER TABLE agentic_sessions ADD COLUMN requested_model TEXT;",
    ),
    (
        "effort",
        "ALTER TABLE agentic_sessions ADD COLUMN effort TEXT;",
    ),
    (
        "input_tokens",
        "ALTER TABLE agentic_sessions ADD COLUMN input_tokens INTEGER NOT NULL DEFAULT 0;",
    ),
    (
        "output_tokens",
        "ALTER TABLE agentic_sessions ADD COLUMN output_tokens INTEGER NOT NULL DEFAULT 0;",
    ),
    (
        "cache_read_tokens",
        "ALTER TABLE agentic_sessions ADD COLUMN cache_read_tokens INTEGER NOT NULL DEFAULT 0;",
    ),
    (
        "cache_creation_tokens",
        "ALTER TABLE agentic_sessions ADD COLUMN cache_creation_tokens INTEGER NOT NULL DEFAULT 0;",
    ),
    (
        "spawn_depth",
        "ALTER TABLE agentic_sessions ADD COLUMN spawn_depth INTEGER;",
    ),
    (
        "parent_tool_use_id",
        "ALTER TABLE agentic_sessions ADD COLUMN parent_tool_use_id TEXT;",
    ),
    (
        "subagent_finished",
        "ALTER TABLE agentic_sessions ADD COLUMN subagent_finished INTEGER;",
    ),
    (
        "hook_runs",
        "ALTER TABLE agentic_sessions ADD COLUMN hook_runs INTEGER NOT NULL DEFAULT 0;",
    ),
    (
        "hook_errors",
        "ALTER TABLE agentic_sessions ADD COLUMN hook_errors INTEGER NOT NULL DEFAULT 0;",
    ),
    (
        "prevented_continuations",
        "ALTER TABLE agentic_sessions ADD COLUMN prevented_continuations INTEGER NOT NULL DEFAULT 0;",
    ),
    (
        "hook_names_json",
        "ALTER TABLE agentic_sessions ADD COLUMN hook_names_json TEXT NOT NULL DEFAULT '[]';",
    ),
    (
        "permission_decisions_json",
        "ALTER TABLE agentic_sessions ADD COLUMN permission_decisions_json TEXT NOT NULL DEFAULT '{}';",
    ),
];

/// SQLite lacks `ADD COLUMN IF NOT EXISTS`. Check the schema before retrying an interrupted
/// migration.
fn add_column_if_missing(
    conn: &Connection,
    table: &str,
    column: &str,
    add_column_ddl: &str,
) -> Result<()> {
    let exists: bool = conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM pragma_table_info(?1) WHERE name = ?2)",
        rusqlite::params![table, column],
        |row| row.get(0),
    )?;
    if !exists {
        conn.execute_batch(add_column_ddl)?;
    }
    Ok(())
}

fn table_exists(conn: &Connection, table: &str) -> Result<bool> {
    Ok(conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name=?1)",
        [table],
        |row| row.get(0),
    )?)
}

/// SQLite returns one row per foreign-key violation. `execute_batch` discards those rows. Check
/// them before committing a rebuilt table.
fn enforce_no_fk_violations(conn: &Connection, context: &str) -> Result<()> {
    let violations: Vec<(String, Option<i64>, String, i64)> = conn
        .prepare("PRAGMA foreign_key_check")?
        .query_map([], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, Option<i64>>(1)?,
                row.get::<_, String>(2)?,
                row.get::<_, i64>(3)?,
            ))
        })?
        .collect::<rusqlite::Result<_>>()?;

    if !violations.is_empty() {
        anyhow::bail!(
            "Foreign-key violations detected after {} migration: {:?}",
            context,
            violations
        );
    }
    Ok(())
}

/// SQLite's unqualified foreign-key check includes pre-existing orphans in unrelated tables.
/// The PRAGMA embeds a table name in SQL. Pass only destination table names from migration literals.
fn enforce_no_fk_violations_for(conn: &Connection, context: &str, tables: &[&str]) -> Result<()> {
    for table in tables {
        let violations: Vec<(String, Option<i64>, String, i64)> = conn
            .prepare(&format!("PRAGMA foreign_key_check({table})"))?
            .query_map([], |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, Option<i64>>(1)?,
                    row.get::<_, String>(2)?,
                    row.get::<_, i64>(3)?,
                ))
            })?
            .collect::<rusqlite::Result<_>>()?;

        if !violations.is_empty() {
            anyhow::bail!(
                "Foreign-key violations detected after {} migration (table {}): {:?}",
                context,
                table,
                violations
            );
        }
    }
    Ok(())
}

fn normalize_agentic_sessions_schema(conn: &Connection) -> Result<()> {
    if !table_exists(conn, "agentic_sessions")? {
        return Ok(());
    }

    add_column_if_missing(
        conn,
        "agentic_sessions",
        "probe_tag",
        "ALTER TABLE agentic_sessions ADD COLUMN probe_tag TEXT",
    )
}

fn normalize_agentic_cursor_schema(conn: &Connection) -> Result<()> {
    if !table_exists(conn, "agentic_cursor")? {
        return Ok(());
    }

    add_column_if_missing(
        conn,
        "agentic_cursor",
        "last_seen_updated_at",
        "ALTER TABLE agentic_cursor ADD COLUMN last_seen_updated_at INTEGER NOT NULL DEFAULT 0",
    )?;

    let legacy_last_time_created_exists: bool = conn.query_row(
        "SELECT EXISTS(
            SELECT 1 FROM pragma_table_info('agentic_cursor')
            WHERE name = 'last_time_created'
        )",
        [],
        |row| row.get(0),
    )?;
    if legacy_last_time_created_exists {
        conn.execute(
            "UPDATE agentic_cursor
             SET last_seen_updated_at = last_time_created
             WHERE last_seen_updated_at = 0",
            [],
        )?;
    }

    Ok(())
}

#[derive(Debug, Clone)]
struct SourceHealthSnapshot {
    last_event_ts: Option<i64>,
    last_success_ts: Option<i64>,
    last_error_ts: Option<i64>,
    last_error_msg: Option<String>,
    consecutive_failures: i64,
    events_last_1h: i64,
    events_last_24h: i64,
    expected_min_per_hour: Option<i64>,
    probe_ok: Option<i64>,
    probe_lag_ms: Option<i64>,
    probe_last_run_ts: Option<i64>,
    last_heartbeat_ts: Option<i64>,
}

fn read_source_health_snapshot(
    conn: &Connection,
    source: &str,
) -> Result<Option<SourceHealthSnapshot>> {
    conn.query_row(
        "SELECT last_event_ts,
                last_success_ts,
                last_error_ts,
                last_error_msg,
                consecutive_failures,
                events_last_1h,
                events_last_24h,
                expected_min_per_hour,
                probe_ok,
                probe_lag_ms,
                probe_last_run_ts,
                last_heartbeat_ts
           FROM source_health
          WHERE source = ?1",
        [source],
        |row| {
            Ok(SourceHealthSnapshot {
                last_event_ts: row.get(0)?,
                last_success_ts: row.get(1)?,
                last_error_ts: row.get(2)?,
                last_error_msg: row.get(3)?,
                consecutive_failures: row.get(4)?,
                events_last_1h: row.get(5)?,
                events_last_24h: row.get(6)?,
                expected_min_per_hour: row.get(7)?,
                probe_ok: row.get(8)?,
                probe_lag_ms: row.get(9)?,
                probe_last_run_ts: row.get(10)?,
                last_heartbeat_ts: row.get(11)?,
            })
        },
    )
    .optional()
    .map_err(Into::into)
}

fn merge_probe_state(
    canonical: &SourceHealthSnapshot,
    legacy: &SourceHealthSnapshot,
) -> (Option<i64>, Option<i64>, Option<i64>) {
    let canonical_newer = match (canonical.probe_last_run_ts, legacy.probe_last_run_ts) {
        (Some(c), Some(l)) => c >= l,
        (None, Some(_)) => false,
        _ => true,
    };
    let chosen = if canonical_newer { canonical } else { legacy };
    (
        chosen.probe_ok,
        chosen.probe_lag_ms,
        chosen.probe_last_run_ts,
    )
}

fn max_opt_i64(a: Option<i64>, b: Option<i64>) -> Option<i64> {
    match (a, b) {
        (Some(a), Some(b)) => Some(a.max(b)),
        (Some(a), None) => Some(a),
        (None, Some(b)) => Some(b),
        (None, None) => None,
    }
}

fn merge_error_message(
    canonical: &SourceHealthSnapshot,
    legacy: &SourceHealthSnapshot,
) -> Option<String> {
    match (canonical.last_error_ts, legacy.last_error_ts) {
        (Some(canon_ts), Some(legacy_ts)) if legacy_ts > canon_ts => legacy
            .last_error_msg
            .clone()
            .or_else(|| canonical.last_error_msg.clone()),
        (Some(_), Some(_)) => canonical
            .last_error_msg
            .clone()
            .or_else(|| legacy.last_error_msg.clone()),
        _ => canonical
            .last_error_msg
            .clone()
            .or_else(|| legacy.last_error_msg.clone()),
    }
}

fn normalize_claude_session_source_health(conn: &mut Connection) -> Result<()> {
    if !table_exists(conn, "source_health")? {
        return Ok(());
    }

    // Check without the writer lock. Every hook, poll, and probe opens the database.
    let normalized: bool = conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM source_health WHERE source = 'agentic-session-claude')
            AND NOT EXISTS(SELECT 1 FROM source_health WHERE source = 'claude-session')",
        [],
        |row| row.get(0),
    )?;
    if normalized {
        return Ok(());
    }

    let now_ms = Utc::now().timestamp_millis();
    let tx = conn.transaction()?;
    tx.execute(
        "INSERT OR IGNORE INTO source_health (source, updated_at)
         VALUES ('agentic-session-claude', ?1)",
        [now_ms],
    )?;

    let Some(legacy) = read_source_health_snapshot(&tx, "claude-session")? else {
        tx.commit()?;
        return Ok(());
    };
    let canonical = read_source_health_snapshot(&tx, "agentic-session-claude")?
        .expect("agentic-session-claude row must exist after INSERT OR IGNORE");

    let (probe_ok, probe_lag_ms, probe_last_run_ts) = merge_probe_state(&canonical, &legacy);

    tx.execute(
        "UPDATE source_health
            SET last_event_ts         = ?1,
                last_success_ts       = ?2,
                last_error_ts         = ?3,
                last_error_msg        = ?4,
                consecutive_failures  = ?5,
                events_last_1h        = ?6,
                events_last_24h       = ?7,
                expected_min_per_hour = ?8,
                probe_ok              = ?9,
                probe_lag_ms          = ?10,
                probe_last_run_ts     = ?11,
                last_heartbeat_ts     = ?12,
                updated_at            = ?13
          WHERE source = 'agentic-session-claude'",
        rusqlite::params![
            max_opt_i64(canonical.last_event_ts, legacy.last_event_ts),
            max_opt_i64(canonical.last_success_ts, legacy.last_success_ts),
            max_opt_i64(canonical.last_error_ts, legacy.last_error_ts),
            merge_error_message(&canonical, &legacy),
            canonical
                .consecutive_failures
                .max(legacy.consecutive_failures),
            canonical.events_last_1h.max(legacy.events_last_1h),
            canonical.events_last_24h.max(legacy.events_last_24h),
            canonical
                .expected_min_per_hour
                .or(legacy.expected_min_per_hour),
            probe_ok,
            probe_lag_ms,
            probe_last_run_ts,
            max_opt_i64(canonical.last_heartbeat_ts, legacy.last_heartbeat_ts),
            now_ms,
        ],
    )?;
    tx.execute(
        "DELETE FROM source_health WHERE source = 'claude-session'",
        [],
    )?;
    tx.commit()?;
    Ok(())
}

/// Restrict an explicitly configured, Hippo-owned directory without changing ancestors.
pub fn ensure_private_dir(path: &Path) -> Result<()> {
    std::fs::DirBuilder::new()
        .recursive(true)
        .mode(0o700)
        .create(path)?;
    check_private_dir(path)?.set_permissions(std::fs::Permissions::from_mode(0o700))?;
    Ok(())
}

/// Read-only half of [`ensure_private_dir`]: the directory must be a real
/// directory owned by the current user and dedicated to Hippo.
pub fn check_private_dir(path: &Path) -> Result<std::fs::File> {
    let dir = std::fs::OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_DIRECTORY)
        .open(path)
        .with_context(|| {
            format!(
                "data directory must be a real directory, not a symlink: {}",
                path.display()
            )
        })?;
    let canonical = path.canonicalize()?;
    anyhow::ensure!(
        canonical.parent().is_some()
            && dirs::home_dir()
                .and_then(|home| home.canonicalize().ok())
                .is_none_or(|home| !home.starts_with(&canonical)),
        "data directory must be dedicated to Hippo: {}",
        path.display()
    );
    // SAFETY: geteuid takes no arguments and has no preconditions.
    anyhow::ensure!(
        dir.metadata()?.uid() == unsafe { libc::geteuid() },
        "data directory is not owned by the current user: {}",
        path.display()
    );
    Ok(dir)
}

/// Hook run once by `open_db` before the first migration statement.
pub type PreMigrationHook = fn(db: &Path, from: i64, to: i64) -> Result<()>;

static PRE_MIGRATION_HOOK: std::sync::OnceLock<PreMigrationHook> = std::sync::OnceLock::new();

/// Registers the pre-migration hook. The first registration wins; later ones are ignored.
pub fn set_pre_migration_hook(hook: PreMigrationHook) {
    let _ = PRE_MIGRATION_HOOK.set(hook);
}

/// Restores missing `source_health` rows. Takes the writer lock only when a row is missing.
fn seed_source_health(conn: &Connection) -> Result<()> {
    if !table_exists(conn, "source_health")? {
        return Ok(());
    }
    for source in SEEDED_SOURCES {
        let exists: bool = conn.query_row(
            "SELECT EXISTS(SELECT 1 FROM source_health WHERE source = ?1)",
            [source],
            |row| row.get(0),
        )?;
        if !exists {
            conn.execute(
                "INSERT OR IGNORE INTO source_health (source, last_event_ts, updated_at)
                 VALUES (?1, NULL, unixepoch('now') * 1000)",
                [source],
            )?;
        }
    }
    Ok(())
}

/// Rows that `open_db` restores when they are missing. `normalize_claude_session_source_health`
/// owns the `agentic-session-claude` row.
const SEEDED_SOURCES: [&str; 7] = [
    "agentic-session-opencode",
    "agentic-session-codex",
    "agentic-session-cursor",
    "agentic-session-pi",
    "brain-preflight",
    "claude-auto-memory",
    "auto-memory-watcher",
];

pub fn open_db(path: &Path) -> Result<Connection> {
    if let Some(parent) = path.parent().filter(|p| !p.as_os_str().is_empty()) {
        std::fs::DirBuilder::new()
            .recursive(true)
            .mode(0o700)
            .create(parent)?;
    }
    let file = std::fs::OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .mode(0o600)
        .custom_flags(libc::O_NOFOLLOW)
        .open(path)?;
    // SAFETY: geteuid takes no arguments and has no preconditions.
    anyhow::ensure!(
        file.metadata()?.uid() == unsafe { libc::geteuid() },
        "database is not owned by the current user: {}",
        path.display()
    );
    file.set_permissions(std::fs::Permissions::from_mode(0o600))?;
    // Resolve ancestor aliases such as macOS /var -> /private/var, while
    // leaving the final component subject to SQLite's NOFOLLOW check.
    let parent = path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or_else(|| Path::new("."));
    let filename = path
        .file_name()
        .ok_or_else(|| anyhow::anyhow!("database path has no filename: {}", path.display()))?;
    let sqlite_path = parent.canonicalize()?.join(filename);
    let mut conn = Connection::open_with_flags(
        sqlite_path,
        rusqlite::OpenFlags::default() | rusqlite::OpenFlags::SQLITE_OPEN_NOFOLLOW,
    )?;
    conn.execute_batch(
        "PRAGMA journal_mode=WAL;
         PRAGMA foreign_keys=ON;
         PRAGMA busy_timeout=5000;
         PRAGMA secure_delete=ON;",
    )?;
    // SQLite can reject a deferred read-to-write upgrade immediately with SQLITE_BUSY or
    // SQLITE_BUSY_SNAPSHOT. An immediate transaction waits for the writer lock at BEGIN.
    conn.set_transaction_behavior(rusqlite::TransactionBehavior::Immediate);
    let mut version: i64 = conn.query_row("PRAGMA user_version", [], |row| row.get(0))?;

    if (1..EXPECTED_VERSION).contains(&version)
        && let Some(hook) = PRE_MIGRATION_HOOK.get()
    {
        hook(path, version, EXPECTED_VERSION)
            .context("pre-migration checkpoint failed; migration not run")?;
        version = conn.query_row("PRAGMA user_version", [], |row| row.get(0))?;
    }

    if version == 1 {
        conn.execute_batch(
            "ALTER TABLE events ADD COLUMN envelope_id TEXT;
             CREATE UNIQUE INDEX IF NOT EXISTS idx_events_envelope_id
                 ON events (envelope_id) WHERE envelope_id IS NOT NULL;
             PRAGMA user_version = 2;",
        )?;
    }

    if version == 1 || version == 2 {
        conn.execute_batch(
            "CREATE TABLE IF NOT EXISTS claude_sessions (
                id INTEGER PRIMARY KEY,
                session_id TEXT NOT NULL,
                project_dir TEXT NOT NULL,
                cwd TEXT NOT NULL,
                git_branch TEXT,
                segment_index INTEGER NOT NULL,
                start_time INTEGER NOT NULL,
                end_time INTEGER NOT NULL,
                summary_text TEXT NOT NULL,
                tool_calls_json TEXT,
                user_prompts_json TEXT,
                message_count INTEGER NOT NULL,
                token_count INTEGER,
                source_file TEXT NOT NULL,
                is_subagent INTEGER NOT NULL DEFAULT 0,
                parent_session_id TEXT,
                enriched INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL DEFAULT (unixepoch('now', 'subsec') * 1000),
                UNIQUE (session_id, segment_index)
             );
             CREATE TABLE IF NOT EXISTS knowledge_node_claude_sessions (
                knowledge_node_id INTEGER NOT NULL REFERENCES knowledge_nodes (id),
                claude_session_id INTEGER NOT NULL REFERENCES claude_sessions (id),
                PRIMARY KEY (knowledge_node_id, claude_session_id)
             );
             CREATE TABLE IF NOT EXISTS claude_enrichment_queue (
                id INTEGER PRIMARY KEY,
                claude_session_id INTEGER NOT NULL UNIQUE REFERENCES claude_sessions (id),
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
             CREATE INDEX IF NOT EXISTS idx_claude_sessions_cwd ON claude_sessions (cwd);
             CREATE INDEX IF NOT EXISTS idx_claude_sessions_session ON claude_sessions (session_id);
             CREATE INDEX IF NOT EXISTS idx_claude_queue_pending ON claude_enrichment_queue (status, priority)
                 WHERE status = 'pending';
             PRAGMA user_version = 3;",
        )?;
    }

    if (1..=3).contains(&version) {
        conn.execute_batch(
            "CREATE TABLE IF NOT EXISTS browser_events (
                id              INTEGER PRIMARY KEY,
                timestamp       INTEGER NOT NULL,
                url             TEXT NOT NULL,
                title           TEXT,
                domain          TEXT NOT NULL,
                dwell_ms        INTEGER NOT NULL,
                scroll_depth    REAL,
                extracted_text  TEXT,
                search_query    TEXT,
                referrer        TEXT,
                content_hash    TEXT,
                envelope_id     TEXT,
                enriched        INTEGER NOT NULL DEFAULT 0,
                created_at      INTEGER NOT NULL DEFAULT (unixepoch('now', 'subsec') * 1000)
             );
             CREATE TABLE IF NOT EXISTS browser_enrichment_queue (
                id                  INTEGER PRIMARY KEY,
                browser_event_id    INTEGER NOT NULL UNIQUE REFERENCES browser_events(id),
                status              TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'processing', 'done', 'failed', 'skipped')),
                priority            INTEGER NOT NULL DEFAULT 5,
                retry_count         INTEGER NOT NULL DEFAULT 0,
                max_retries         INTEGER NOT NULL DEFAULT 5,
                error_message       TEXT,
                locked_at           INTEGER,
                locked_by           TEXT,
                created_at          INTEGER NOT NULL DEFAULT (unixepoch('now', 'subsec') * 1000),
                updated_at          INTEGER NOT NULL DEFAULT (unixepoch('now', 'subsec') * 1000)
             );
             CREATE TABLE IF NOT EXISTS knowledge_node_browser_events (
                knowledge_node_id   INTEGER NOT NULL REFERENCES knowledge_nodes(id),
                browser_event_id    INTEGER NOT NULL REFERENCES browser_events(id),
                PRIMARY KEY (knowledge_node_id, browser_event_id)
             );
             CREATE INDEX IF NOT EXISTS idx_browser_events_timestamp ON browser_events(timestamp DESC);
             CREATE INDEX IF NOT EXISTS idx_browser_events_domain ON browser_events(domain);
             CREATE UNIQUE INDEX IF NOT EXISTS idx_browser_events_envelope_id ON browser_events(envelope_id)
                 WHERE envelope_id IS NOT NULL;
             CREATE INDEX IF NOT EXISTS idx_browser_events_enriched ON browser_events(enriched)
                 WHERE enriched = 0;
             CREATE INDEX IF NOT EXISTS idx_browser_queue_pending ON browser_enrichment_queue(status, priority)
                 WHERE status = 'pending';
             CREATE INDEX IF NOT EXISTS idx_browser_events_ts_domain ON browser_events(timestamp, domain);
             PRAGMA user_version = 4;",
        )?;
    }

    if (1..=4).contains(&version) {
        conn.execute_batch(
            "CREATE TABLE IF NOT EXISTS workflow_runs (
                id              INTEGER PRIMARY KEY,
                repo            TEXT NOT NULL,
                head_sha        TEXT NOT NULL,
                head_branch     TEXT,
                event           TEXT NOT NULL,
                status          TEXT NOT NULL,
                conclusion      TEXT,
                started_at      INTEGER,
                completed_at    INTEGER,
                html_url        TEXT NOT NULL,
                actor           TEXT,
                raw_json        TEXT NOT NULL,
                first_seen_at   INTEGER NOT NULL,
                last_seen_at    INTEGER NOT NULL,
                enriched        INTEGER NOT NULL DEFAULT 0
             );
             CREATE INDEX IF NOT EXISTS idx_workflow_runs_sha ON workflow_runs(head_sha);
             CREATE INDEX IF NOT EXISTS idx_workflow_runs_repo_started ON workflow_runs(repo, started_at);
             CREATE TABLE IF NOT EXISTS workflow_jobs (
                id              INTEGER PRIMARY KEY,
                run_id          INTEGER NOT NULL REFERENCES workflow_runs(id) ON DELETE CASCADE,
                name            TEXT NOT NULL,
                status          TEXT NOT NULL,
                conclusion      TEXT,
                started_at      INTEGER,
                completed_at    INTEGER,
                runner_name     TEXT,
                raw_json        TEXT NOT NULL
             );
             CREATE INDEX IF NOT EXISTS idx_workflow_jobs_run ON workflow_jobs(run_id);
             CREATE TABLE IF NOT EXISTS workflow_annotations (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id          INTEGER NOT NULL REFERENCES workflow_jobs(id) ON DELETE CASCADE,
                level           TEXT NOT NULL,
                tool            TEXT,
                rule_id         TEXT,
                path            TEXT,
                start_line      INTEGER,
                message         TEXT NOT NULL
             );
             CREATE INDEX IF NOT EXISTS idx_workflow_annotations_job ON workflow_annotations(job_id);
             CREATE INDEX IF NOT EXISTS idx_workflow_annotations_tool_rule ON workflow_annotations(tool, rule_id);
             CREATE TABLE IF NOT EXISTS workflow_log_excerpts (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id          INTEGER NOT NULL REFERENCES workflow_jobs(id) ON DELETE CASCADE,
                step_name       TEXT,
                excerpt         TEXT NOT NULL,
                truncated       INTEGER NOT NULL DEFAULT 0
             );
             CREATE INDEX IF NOT EXISTS idx_workflow_log_excerpts_job ON workflow_log_excerpts(job_id);
             CREATE TABLE IF NOT EXISTS sha_watchlist (
                sha             TEXT NOT NULL,
                repo            TEXT NOT NULL,
                created_at      INTEGER NOT NULL,
                expires_at      INTEGER NOT NULL,
                terminal_status TEXT,
                notified        INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (sha, repo)
             );
             CREATE INDEX IF NOT EXISTS idx_sha_watchlist_expires ON sha_watchlist(expires_at);
             CREATE TABLE IF NOT EXISTS workflow_enrichment_queue (
                run_id          INTEGER PRIMARY KEY REFERENCES workflow_runs(id) ON DELETE CASCADE,
                status          TEXT NOT NULL DEFAULT 'pending'
                                    CHECK (status IN ('pending','processing','done','failed','skipped')),
                priority        INTEGER NOT NULL DEFAULT 5,
                retry_count     INTEGER NOT NULL DEFAULT 0,
                max_retries     INTEGER NOT NULL DEFAULT 5,
                error_message   TEXT,
                locked_at       INTEGER,
                locked_by       TEXT,
                enqueued_at     INTEGER NOT NULL,
                updated_at      INTEGER NOT NULL
             );
             CREATE INDEX IF NOT EXISTS idx_workflow_queue_pending ON workflow_enrichment_queue(status, priority);
             CREATE TABLE IF NOT EXISTS lessons (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                repo            TEXT NOT NULL,
                tool            TEXT NOT NULL DEFAULT '',
                rule_id         TEXT NOT NULL DEFAULT '',
                path_prefix     TEXT NOT NULL DEFAULT '',
                summary         TEXT NOT NULL,
                fix_hint        TEXT,
                occurrences     INTEGER NOT NULL DEFAULT 1,
                first_seen_at   INTEGER NOT NULL,
                last_seen_at    INTEGER NOT NULL,
                UNIQUE(repo, tool, rule_id, path_prefix)
             );
             CREATE INDEX IF NOT EXISTS idx_lessons_repo ON lessons(repo);
             CREATE TABLE IF NOT EXISTS lesson_pending (
                repo            TEXT NOT NULL,
                tool            TEXT NOT NULL DEFAULT '',
                rule_id         TEXT NOT NULL DEFAULT '',
                path_prefix     TEXT NOT NULL DEFAULT '',
                count           INTEGER NOT NULL DEFAULT 1,
                first_seen_at   INTEGER NOT NULL,
                UNIQUE(repo, tool, rule_id, path_prefix)
             );
             CREATE TABLE IF NOT EXISTS knowledge_node_workflow_runs (
                knowledge_node_id INTEGER NOT NULL REFERENCES knowledge_nodes(id),
                run_id            INTEGER NOT NULL REFERENCES workflow_runs(id) ON DELETE CASCADE,
                PRIMARY KEY (knowledge_node_id, run_id)
             );
             CREATE TABLE IF NOT EXISTS knowledge_node_lessons (
                knowledge_node_id INTEGER NOT NULL REFERENCES knowledge_nodes(id),
                lesson_id         INTEGER NOT NULL REFERENCES lessons(id) ON DELETE CASCADE,
                PRIMARY KEY (knowledge_node_id, lesson_id)
             );
             PRAGMA user_version = 5;",
        )?;
    }

    if (1..=5).contains(&version) {
        conn.execute_batch(
            "CREATE TABLE IF NOT EXISTS knowledge_nodes (
                id                   INTEGER PRIMARY KEY,
                uuid                 TEXT NOT NULL UNIQUE,
                content              TEXT NOT NULL,
                embed_text           TEXT NOT NULL,
                node_type            TEXT NOT NULL DEFAULT 'observation',
                outcome              TEXT,
                tags                 TEXT,
                enrichment_model     TEXT,
                enrichment_version   INTEGER NOT NULL DEFAULT 1,
                created_at           INTEGER NOT NULL DEFAULT (unixepoch('now','subsec') * 1000),
                updated_at           INTEGER NOT NULL DEFAULT (unixepoch('now','subsec') * 1000)
             );",
        )?;
        conn.execute_batch(
            "CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_fts USING fts5(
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
             END;",
        )?;
        let has_knowledge_nodes: i64 = conn.query_row(
            "SELECT count(*) FROM sqlite_master WHERE type='table' AND name='knowledge_nodes'",
            [],
            |r| r.get(0),
        )?;
        if has_knowledge_nodes > 0 {
            conn.execute_batch(
                "INSERT INTO knowledge_fts (rowid, summary, embed_text, content)
                 SELECT id,
                        COALESCE(CASE WHEN json_valid(content) THEN json_extract(content, '$.summary') END, ''),
                        embed_text,
                        content
                 FROM knowledge_nodes
                 WHERE id NOT IN (SELECT rowid FROM knowledge_fts);",
            )?;
        }
        conn.execute_batch("PRAGMA user_version = 6;")?;
    }

    if (1..=6).contains(&version) {
        conn.execute_batch(
            "ALTER TABLE events ADD COLUMN source_kind TEXT NOT NULL DEFAULT 'shell';
             ALTER TABLE events ADD COLUMN tool_name TEXT;
             CREATE INDEX IF NOT EXISTS idx_events_source_kind
                 ON events (source_kind) WHERE source_kind != 'shell';
             PRAGMA user_version = 7;",
        )?;
    }

    if (1..=7).contains(&version) {
        conn.execute_batch(
            "CREATE TABLE IF NOT EXISTS source_health (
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
                 ('agentic-session-claude',(SELECT MAX(start_time) FROM claude_sessions),                      unixepoch('now') * 1000),
                 ('browser',       (SELECT MAX(timestamp)  FROM browser_events),                                unixepoch('now') * 1000);",
        )?;
        for (table, column, ddl) in [
            (
                "events",
                "probe_tag",
                "ALTER TABLE events ADD COLUMN probe_tag TEXT",
            ),
            (
                "claude_sessions",
                "probe_tag",
                "ALTER TABLE claude_sessions ADD COLUMN probe_tag TEXT",
            ),
            (
                "browser_events",
                "probe_tag",
                "ALTER TABLE browser_events ADD COLUMN probe_tag TEXT",
            ),
        ] {
            add_column_if_missing(&conn, table, column, ddl)?;
        }
        conn.execute_batch("PRAGMA user_version = 8;")?;
    }

    if (1..=8).contains(&version) {
        conn.execute_batch(
            "CREATE TABLE IF NOT EXISTS capture_alarms (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                invariant_id TEXT    NOT NULL,
                raised_at    INTEGER NOT NULL,
                details_json TEXT    NOT NULL,
                acked_at     INTEGER,
                ack_note     TEXT
             );
             CREATE INDEX IF NOT EXISTS idx_capture_alarms_invariant_active
                 ON capture_alarms (invariant_id, acked_at)
                 WHERE acked_at IS NULL;
             CREATE INDEX IF NOT EXISTS idx_claude_sessions_start_time
                 ON claude_sessions (start_time DESC);
             PRAGMA user_version = 9;",
        )?;
    }

    if (1..=9).contains(&version) {
        conn.execute_batch(
            "CREATE TABLE IF NOT EXISTS claude_session_offsets (
                path              TEXT    PRIMARY KEY,
                session_id        TEXT,
                byte_offset       INTEGER NOT NULL DEFAULT 0,
                inode             INTEGER,
                device            INTEGER,
                size_at_last_read INTEGER NOT NULL DEFAULT 0,
                updated_at        INTEGER NOT NULL
             ) STRICT;
             CREATE TABLE IF NOT EXISTS claude_session_parity (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                path           TEXT    NOT NULL,
                tailer_count   INTEGER NOT NULL DEFAULT 0,
                watcher_count  INTEGER NOT NULL DEFAULT 0,
                mismatch_count INTEGER NOT NULL DEFAULT 0,
                window_start   INTEGER NOT NULL,
                window_end     INTEGER NOT NULL
             ) STRICT;
             CREATE INDEX IF NOT EXISTS idx_claude_session_parity_path_window
                 ON claude_session_parity (path, window_start);
             CREATE INDEX IF NOT EXISTS idx_claude_sessions_start_time
                 ON claude_sessions (start_time DESC);
             PRAGMA user_version = 10;",
        )?;
    }

    if (1..=10).contains(&version) {
        add_column_if_missing(
            &conn,
            "capture_alarms",
            "resolved_at",
            "ALTER TABLE capture_alarms ADD COLUMN resolved_at INTEGER",
        )?;
        add_column_if_missing(
            &conn,
            "capture_alarms",
            "clean_ticks",
            "ALTER TABLE capture_alarms ADD COLUMN clean_ticks INTEGER NOT NULL DEFAULT 0
                 CHECK (clean_ticks >= 0)",
        )?;
        conn.execute_batch(
            "DROP INDEX IF EXISTS idx_capture_alarms_invariant_active;
             CREATE INDEX IF NOT EXISTS idx_capture_alarms_invariant_active
                 ON capture_alarms (invariant_id, acked_at)
                 WHERE acked_at IS NULL AND resolved_at IS NULL;
             PRAGMA user_version = 11;",
        )?;
    }

    if (1..=11).contains(&version) {
        let table_exists: bool = conn.query_row(
            "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name='claude_sessions')",
            [],
            |row| row.get(0),
        )?;
        if table_exists {
            add_column_if_missing(
                &conn,
                "claude_sessions",
                "content_hash",
                "ALTER TABLE claude_sessions ADD COLUMN content_hash TEXT",
            )?;
            add_column_if_missing(
                &conn,
                "claude_sessions",
                "last_enriched_content_hash",
                "ALTER TABLE claude_sessions ADD COLUMN last_enriched_content_hash TEXT",
            )?;
        }
        conn.execute_batch("PRAGMA user_version = 12;")?;
    }

    if (1..=12).contains(&version) {
        let entities_exists: bool = conn.query_row(
            "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name='entities')",
            [],
            |row| row.get(0),
        )?;
        if entities_exists {
            conn.execute_batch(
                "PRAGMA foreign_keys = OFF;
                 BEGIN;
                 DROP TABLE IF EXISTS entities_new;
                 CREATE TABLE entities_new (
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
                 INSERT INTO entities_new
                     (id, type, name, canonical, metadata, first_seen, last_seen, created_at)
                     SELECT id, type, name, canonical, metadata, first_seen, last_seen, created_at
                     FROM entities;
                 DROP TABLE entities;
                 ALTER TABLE entities_new RENAME TO entities;
                 CREATE INDEX IF NOT EXISTS idx_entities_type_name ON entities (type, name);
                 CREATE INDEX IF NOT EXISTS idx_entities_canonical ON entities (canonical)
                     WHERE canonical IS NOT NULL;",
            )?;

            enforce_no_fk_violations(&conn, "v12→v13 entities rebuild")?;

            conn.execute_batch(
                "PRAGMA user_version = 13;
                 COMMIT;
                 PRAGMA foreign_keys = ON;",
            )?;
        } else {
            conn.execute_batch("PRAGMA user_version = 13;")?;
        }
    }

    if (1..14).contains(&version) {
        let has_source_health: bool = conn
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name='source_health')",
                [],
                |r| r.get(0),
            )
            .unwrap_or(false);

        conn.execute_batch(
            "CREATE TABLE IF NOT EXISTS agentic_sessions (
                id              INTEGER PRIMARY KEY,
                session_id      TEXT    NOT NULL,
                harness         TEXT    NOT NULL DEFAULT 'opencode'
                    CHECK (harness IN ('claude-code', 'opencode', 'codex')),
                model           TEXT    NOT NULL DEFAULT '',
                agent           TEXT    DEFAULT '',
                project_dir     TEXT    NOT NULL,
                cwd             TEXT    NOT NULL,
                slug            TEXT    DEFAULT '',
                title           TEXT    DEFAULT '',
                parent_session_id TEXT,
                summary_text    TEXT    NOT NULL,
                source_file     TEXT    DEFAULT '',
                snapshot_diffs_json TEXT DEFAULT 'null',
                commit_messages_json TEXT DEFAULT '[]',
                message_count   INTEGER NOT NULL DEFAULT 0,
                token_count     INTEGER NOT NULL DEFAULT 0,
                start_time      INTEGER NOT NULL,
                end_time        INTEGER NOT NULL,
                created_at      INTEGER NOT NULL DEFAULT (unixepoch('now', 'subsec') * 1000),
                enriched        INTEGER NOT NULL DEFAULT 0,
                probe_tag       TEXT,
                UNIQUE (session_id, harness)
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
            PRAGMA user_version = 14;",
        )?;

        if has_source_health {
            conn.execute_batch(
                "INSERT OR IGNORE INTO source_health (source, last_event_ts, updated_at) VALUES
                    ('agentic-session-claude',  (SELECT MAX(start_time) FROM agentic_sessions WHERE harness = 'claude-code'), unixepoch('now') * 1000),
                    ('agentic-session-opencode', NULL, unixepoch('now') * 1000);",
            )?;
        }
    }

    if (1..15).contains(&version) {
        let has_source_health: bool = conn
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name='source_health')",
                [],
                |r| r.get(0),
            )
            .unwrap_or(false);
        if has_source_health {
            conn.execute_batch(
                "INSERT OR IGNORE INTO source_health (source, last_event_ts, updated_at) VALUES
                    ('agentic-session-codex', NULL, unixepoch('now') * 1000);",
            )?;
        }
        conn.execute_batch("PRAGMA user_version = 15;")?;
    }

    if (1..16).contains(&version) {
        let has_source_health: bool = conn
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name='source_health')",
                [],
                |r| r.get(0),
            )
            .unwrap_or(false);
        if has_source_health {
            conn.execute_batch(
                "INSERT OR IGNORE INTO source_health (source, last_event_ts, updated_at) VALUES
                    ('agentic-session-cursor', NULL, unixepoch('now') * 1000);",
            )?;
        }
        conn.execute_batch("PRAGMA user_version = 16;")?;
    }

    if (1..=16).contains(&version) {
        let agentic_sessions_exists: bool = conn.query_row(
            "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name='agentic_sessions')",
            [],
            |row| row.get(0),
        )?;
        if agentic_sessions_exists {
            normalize_agentic_sessions_schema(&conn)?;

            conn.execute_batch(
                "PRAGMA foreign_keys = OFF;
                 BEGIN;
                 DROP TABLE IF EXISTS agentic_sessions_new;
                 CREATE TABLE agentic_sessions_new (
                     id                          INTEGER PRIMARY KEY,
                     session_id                  TEXT    NOT NULL,
                     harness                     TEXT    NOT NULL DEFAULT 'opencode'
                                                     CHECK (harness IN ('claude-code', 'opencode', 'codex', 'cursor')),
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
                     -- AP-6: synthetic probe rows carry a non-NULL sentinel;
                     -- every user-facing query must add `AND probe_tag IS NULL`.
                     probe_tag                   TEXT,
                     UNIQUE (session_id, harness, segment_index)
                 );
                 INSERT INTO agentic_sessions_new
                    (id, session_id, harness, segment_index, model, agent,
                     project_dir, cwd, slug, title, parent_session_id,
                     summary_text, source_file, snapshot_diffs_json,
                     commit_messages_json, message_count, token_count,
                     start_time, end_time, created_at, enriched, probe_tag)
                 SELECT
                    id, session_id, harness, 0 AS segment_index, model, agent,
                    project_dir, cwd, slug, title, parent_session_id,
                    summary_text, source_file, snapshot_diffs_json,
                    commit_messages_json, message_count, token_count,
                    start_time, end_time, created_at, enriched, probe_tag
                 FROM agentic_sessions;
                 DROP TABLE agentic_sessions;
                 ALTER TABLE agentic_sessions_new RENAME TO agentic_sessions;
                 CREATE INDEX IF NOT EXISTS idx_agentic_sessions_harness
                     ON agentic_sessions (harness);
                 CREATE INDEX IF NOT EXISTS idx_agentic_sessions_cwd
                     ON agentic_sessions (cwd);
                 CREATE INDEX IF NOT EXISTS idx_agentic_sessions_start_time
                     ON agentic_sessions (start_time DESC);
                 CREATE INDEX IF NOT EXISTS idx_agentic_sessions_enriched
                     ON agentic_sessions (enriched) WHERE enriched = 0;",
            )?;

            enforce_no_fk_violations(&conn, "v16→v17 agentic_sessions rebuild")?;

            conn.execute_batch(
                "PRAGMA user_version = 17;
                 COMMIT;
                 PRAGMA foreign_keys = ON;",
            )?;
        } else {
            conn.execute_batch("PRAGMA user_version = 17;")?;
        }
    }

    if (1..18).contains(&version) {
        let legacy_family_present = table_exists(&conn, "claude_sessions")?
            && table_exists(&conn, "knowledge_node_claude_sessions")?
            && table_exists(&conn, "claude_enrichment_queue")?;
        let agentic_targets_present = table_exists(&conn, "agentic_sessions")?
            && table_exists(&conn, "knowledge_node_agentic_sessions")?
            && table_exists(&conn, "agentic_enrichment_queue")?
            && table_exists(&conn, "knowledge_nodes")?;

        if legacy_family_present && agentic_targets_present {
            conn.execute_batch(
                "PRAGMA foreign_keys = OFF;
                 BEGIN;

                 INSERT OR IGNORE INTO agentic_sessions
                     (session_id, harness, segment_index, model, agent,
                      project_dir, cwd, git_branch, slug, title,
                      parent_session_id, is_subagent, summary_text,
                      tool_calls_json, user_prompts_json, source_file,
                      snapshot_diffs_json, commit_messages_json,
                      message_count, token_count, start_time, end_time,
                      content_hash, last_enriched_content_hash, created_at,
                      enriched, probe_tag)
                 SELECT
                      c.session_id,
                      CASE
                        WHEN c.source_file LIKE '%/.codex/%'
                          OR c.source_file LIKE '%/CodingAssistant/codex/%' THEN 'codex'
                        WHEN c.source_file LIKE '%/.cursor/%' THEN 'cursor'
                        ELSE 'claude-code'
                      END AS harness,
                      c.segment_index,
                      '' AS model,
                      '' AS agent,
                      c.project_dir,
                      c.cwd,
                      c.git_branch,
                      '' AS slug,
                      '' AS title,
                      c.parent_session_id,
                      c.is_subagent,
                      c.summary_text,
                      c.tool_calls_json,
                      c.user_prompts_json,
                      c.source_file,
                      'null' AS snapshot_diffs_json,
                      '[]' AS commit_messages_json,
                      c.message_count,
                      COALESCE(c.token_count, 0) AS token_count,
                      c.start_time,
                      c.end_time,
                      c.content_hash,
                      c.last_enriched_content_hash,
                      c.created_at,
                      c.enriched,
                      c.probe_tag
                 FROM claude_sessions c;

                 INSERT OR IGNORE INTO knowledge_node_agentic_sessions
                     (knowledge_node_id, agentic_session_id)
                 SELECT kncs.knowledge_node_id, a.id
                 FROM knowledge_node_claude_sessions kncs
                 JOIN claude_sessions c
                   ON c.id = kncs.claude_session_id
                 JOIN knowledge_nodes kn
                   ON kn.id = kncs.knowledge_node_id
                 JOIN agentic_sessions a
                   ON a.session_id    = c.session_id
                  AND a.segment_index = c.segment_index
                  AND a.harness =
                      CASE
                        WHEN c.source_file LIKE '%/.codex/%'
                          OR c.source_file LIKE '%/CodingAssistant/codex/%' THEN 'codex'
                        WHEN c.source_file LIKE '%/.cursor/%' THEN 'cursor'
                        ELSE 'claude-code'
                      END;

                 INSERT OR IGNORE INTO agentic_enrichment_queue
                     (session_id, status, priority, retry_count, max_retries,
                      error_message, locked_at, locked_by, enqueued_at, updated_at)
                 SELECT
                      a.id,
                      CASE WHEN ceq.status = 'processing' THEN 'pending' ELSE ceq.status END,
                      ceq.priority,
                      ceq.retry_count,
                      ceq.max_retries,
                      ceq.error_message,
                      NULL,
                      NULL,
                      ceq.created_at,
                      ceq.updated_at
                 FROM claude_enrichment_queue ceq
                 JOIN claude_sessions c
                   ON c.id = ceq.claude_session_id
                 JOIN agentic_sessions a
                   ON a.session_id    = c.session_id
                  AND a.segment_index = c.segment_index
                  AND a.harness =
                      CASE
                        WHEN c.source_file LIKE '%/.codex/%'
                          OR c.source_file LIKE '%/CodingAssistant/codex/%' THEN 'codex'
                        WHEN c.source_file LIKE '%/.cursor/%' THEN 'cursor'
                        ELSE 'claude-code'
                      END
                 WHERE ceq.status IN ('pending', 'processing', 'failed')
                   AND a.enriched = 0;",
            )?;

            enforce_no_fk_violations_for(
                &conn,
                "v17→v18 claude_sessions backfill",
                &[
                    "agentic_sessions",
                    "knowledge_node_agentic_sessions",
                    "agentic_enrichment_queue",
                ],
            )?;

            conn.execute_batch(
                "PRAGMA user_version = 18;
                 COMMIT;
                 PRAGMA foreign_keys = ON;",
            )?;
        } else if legacy_family_present {
            anyhow::bail!(
                "v17→v18: claude_sessions data is present but the agentic target tables \
                 (agentic_sessions / knowledge_node_agentic_sessions / agentic_enrichment_queue / \
                 knowledge_nodes) are incomplete; cannot backfill. Repair the agentic schema \
                 and re-open."
            );
        } else {
            conn.execute_batch("PRAGMA user_version = 18;")?;
        }
    }

    if (1..19).contains(&version) {
        conn.execute_batch(AUTO_MEMORY_SCHEMA)?;
        if table_exists(&conn, "source_health")? {
            conn.execute_batch(
                "INSERT OR IGNORE INTO source_health
                    (source, last_event_ts, updated_at)
                 VALUES ('claude-auto-memory', NULL, unixepoch('now') * 1000);",
            )?;
        }
        conn.execute_batch("PRAGMA user_version = 19;")?;
    }

    if (1..20).contains(&version) {
        conn.execute_batch(AUTO_MEMORY_TAXONOMY_SCHEMA)?;
        conn.execute_batch("PRAGMA user_version = 20;")?;
    }

    if (1..21).contains(&version) {
        if table_exists(&conn, "source_health")? {
            conn.execute_batch(
                "INSERT OR IGNORE INTO source_health (source, last_event_ts, updated_at)
                 VALUES ('auto-memory-watcher', NULL, unixepoch('now') * 1000);",
            )?;
        }
        conn.execute_batch("PRAGMA user_version = 21;")?;
    }

    if (1..22).contains(&version) {
        conn.execute_batch(
            "CREATE TABLE IF NOT EXISTS agentic_session_offsets (
                path              TEXT    PRIMARY KEY,
                session_id        TEXT,
                byte_offset       INTEGER NOT NULL DEFAULT 0,
                inode             INTEGER,
                device            INTEGER,
                size_at_last_read INTEGER NOT NULL DEFAULT 0,
                updated_at        INTEGER NOT NULL
             ) STRICT;",
        )?;
        if table_exists(&conn, "claude_session_offsets")? {
            conn.execute_batch(
                "INSERT OR IGNORE INTO agentic_session_offsets
                    (path, session_id, byte_offset, inode, device, size_at_last_read, updated_at)
                 SELECT path, session_id, byte_offset, inode, device, size_at_last_read, updated_at
                 FROM claude_session_offsets;",
            )?;
        }
        conn.execute_batch("PRAGMA user_version = 22;")?;
    }

    if (1..23).contains(&version) {
        if table_exists(&conn, "claude_sessions")? {
            let legacy_count: i64 =
                conn.query_row("SELECT COUNT(*) FROM claude_sessions", [], |row| row.get(0))?;
            let full_legacy_family = table_exists(&conn, "knowledge_node_claude_sessions")?
                && table_exists(&conn, "claude_enrichment_queue")?;
            if legacy_count > 0 && full_legacy_family && table_exists(&conn, "agentic_sessions")? {
                let agentic_count: i64 = conn.query_row(
                    "SELECT COUNT(*) FROM agentic_sessions
                     WHERE harness IN ('claude-code', 'codex', 'cursor', 'opencode', 'pi')",
                    [],
                    |row| row.get(0),
                )?;
                if agentic_count < legacy_count {
                    anyhow::bail!(
                        "v22→v23: refusing to drop legacy claude_sessions ({legacy_count} rows) \
                         because agentic_sessions has only {agentic_count} harness rows. \
                         Verify v17→v18 backfill and restore from backup before retrying."
                    );
                }
            }
        }
        conn.execute_batch(
            "PRAGMA foreign_keys = OFF;
             DROP TABLE IF EXISTS knowledge_node_claude_sessions;
             DROP TABLE IF EXISTS claude_enrichment_queue;
             DROP TABLE IF EXISTS claude_sessions;
             DROP TABLE IF EXISTS claude_session_parity;
             DROP TABLE IF EXISTS claude_session_offsets;
             PRAGMA foreign_keys = ON;
             PRAGMA user_version = 23;",
        )?;
    }

    if (1..24).contains(&version) {
        if table_exists(&conn, "agentic_sessions")? {
            normalize_agentic_sessions_schema(&conn)?;

            conn.execute_batch(
                "PRAGMA foreign_keys = OFF;
                 BEGIN;
                 DROP TABLE IF EXISTS agentic_sessions_new;
                 CREATE TABLE agentic_sessions_new (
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
                 INSERT INTO agentic_sessions_new
                    (id, session_id, harness, segment_index, model, agent,
                     project_dir, cwd, git_branch, slug, title, parent_session_id,
                     is_subagent, summary_text, tool_calls_json, user_prompts_json,
                     source_file, snapshot_diffs_json, commit_messages_json,
                     message_count, token_count, start_time, end_time,
                     content_hash, last_enriched_content_hash, created_at,
                     enriched, probe_tag)
                 SELECT
                    id, session_id, harness, segment_index, model, agent,
                    project_dir, cwd, git_branch, slug, title, parent_session_id,
                    is_subagent, summary_text, tool_calls_json, user_prompts_json,
                    source_file, snapshot_diffs_json, commit_messages_json,
                    message_count, token_count, start_time, end_time,
                    content_hash, last_enriched_content_hash, created_at,
                    enriched, probe_tag
                 FROM agentic_sessions;
                 DROP TABLE agentic_sessions;
                 ALTER TABLE agentic_sessions_new RENAME TO agentic_sessions;
                 CREATE INDEX IF NOT EXISTS idx_agentic_sessions_harness
                     ON agentic_sessions (harness);
                 CREATE INDEX IF NOT EXISTS idx_agentic_sessions_cwd
                     ON agentic_sessions (cwd);
                 CREATE INDEX IF NOT EXISTS idx_agentic_sessions_start_time
                     ON agentic_sessions (start_time DESC);
                 CREATE INDEX IF NOT EXISTS idx_agentic_sessions_enriched
                     ON agentic_sessions (enriched) WHERE enriched = 0;",
            )?;

            enforce_no_fk_violations(&conn, "v23→v24 agentic_sessions rebuild")?;

            conn.execute_batch(
                "PRAGMA user_version = 24;
                 COMMIT;
                 PRAGMA foreign_keys = ON;",
            )?;
        } else {
            conn.execute_batch("PRAGMA user_version = 24;")?;
        }
        if table_exists(&conn, "source_health")? {
            conn.execute_batch(
                "INSERT OR IGNORE INTO source_health (source, last_event_ts, updated_at) VALUES
                    ('agentic-session-pi', NULL, unixepoch('now') * 1000);",
            )?;
        }
    }

    if (1..25).contains(&version) {
        let tx = conn.transaction()?;
        tx.execute_batch(CLASSIFICATION_SCHEMA)?;
        tx.execute_batch("PRAGMA user_version = 25;")?;
        tx.commit()?;
    }

    if (1..26).contains(&version) {
        let tx = conn.transaction()?;
        if table_exists(&tx, "events")? {
            add_column_if_missing(
                &tx,
                "events",
                "payload_expiry",
                "ALTER TABLE events ADD COLUMN payload_expiry INTEGER;",
            )?;
            tx.execute_batch(EVENT_PAYLOAD_SCHEMA)?;
        }
        tx.execute_batch("PRAGMA user_version = 26;")?;
        tx.commit()?;
    }

    if (1..27).contains(&version) {
        let tx = conn.transaction()?;
        tx.execute_batch(PROJECT_SCHEMA)?;
        if table_exists(&tx, "knowledge_nodes")? {
            add_column_if_missing(
                &tx,
                "knowledge_nodes",
                "project_id",
                "ALTER TABLE knowledge_nodes ADD COLUMN project_id INTEGER REFERENCES projects(id);",
            )?;
            tx.execute_batch(
                "CREATE INDEX IF NOT EXISTS idx_knowledge_nodes_project ON knowledge_nodes(project_id);",
            )?;
        }
        tx.execute_batch("PRAGMA user_version = 27;")?;
        tx.commit()?;
    }

    if (1..28).contains(&version) {
        let tx = conn.transaction()?;
        if table_exists(&tx, "agentic_sessions")? {
            for (column, ddl) in AGENTIC_EVAL_COLUMNS {
                add_column_if_missing(&tx, "agentic_sessions", column, ddl)?;
            }
            tx.execute_batch(AGENTIC_EVAL_SCHEMA)?;
        }
        tx.execute_batch("PRAGMA user_version = 28;")?;
        tx.commit()?;
    }

    if (1..29).contains(&version) {
        let tx = conn.transaction()?;
        tx.execute_batch(AGENT_EVAL_SCHEMA)?;
        tx.execute_batch("PRAGMA user_version = 29;")?;
        tx.commit()?;
    }

    if (1..30).contains(&version) {
        let tx = conn.transaction()?;
        if table_exists(&tx, "agentic_sessions")? {
            add_column_if_missing(
                &tx,
                "agentic_sessions",
                "capture_context_json",
                "ALTER TABLE agentic_sessions ADD COLUMN capture_context_json TEXT;",
            )?;
        }
        tx.execute_batch("PRAGMA user_version = 30;")?;
        tx.commit()?;
    }

    if (1..31).contains(&version) {
        let tx = conn.transaction()?;
        if table_exists(&tx, "agentic_sessions")? {
            add_column_if_missing(
                &tx,
                "agentic_sessions",
                "launcher",
                "ALTER TABLE agentic_sessions ADD COLUMN launcher TEXT;",
            )?;
        }
        tx.execute_batch("PRAGMA user_version = 31;")?;
        tx.commit()?;
    } else if version != 0 && version != EXPECTED_VERSION {
        anyhow::bail!(
            "DB schema version mismatch: expected {}, found {}. \
             Please run migrations or delete the database.",
            EXPECTED_VERSION,
            version
        );
    }

    if version == 0 {
        conn.execute_batch(SCHEMA)?;
    }

    normalize_agentic_sessions_schema(&conn)?;
    normalize_agentic_cursor_schema(&conn)?;
    normalize_claude_session_source_health(&mut conn)?;

    if version == EXPECTED_VERSION {
        seed_source_health(&conn)?;
    }
    Ok(conn)
}

/// Idempotently completes the schema of a bench database seeded at the current version.
/// For production databases, use [`open_db`].
pub fn init_bench_schema(conn: &Connection) -> Result<()> {
    ensure_schema(conn)
}

fn ensure_schema(conn: &Connection) -> Result<()> {
    if table_exists(conn, "agentic_sessions")? {
        add_column_if_missing(
            conn,
            "agentic_sessions",
            "capture_context_json",
            "ALTER TABLE agentic_sessions ADD COLUMN capture_context_json TEXT;",
        )?;
        add_column_if_missing(
            conn,
            "agentic_sessions",
            "launcher",
            "ALTER TABLE agentic_sessions ADD COLUMN launcher TEXT;",
        )?;
    }
    if table_exists(conn, "events")? {
        add_column_if_missing(
            conn,
            "events",
            "payload_expiry",
            "ALTER TABLE events ADD COLUMN payload_expiry INTEGER;",
        )?;
    }
    conn.execute_batch(SCHEMA)?;
    Ok(())
}

pub fn upsert_session(
    conn: &Connection,
    session_uuid: &str,
    hostname: &str,
    shell: &str,
    username: &str,
) -> Result<i64> {
    if let Some(existing) = conn
        .query_row(
            "SELECT id FROM sessions WHERE terminal = ?1 ORDER BY start_time DESC LIMIT 1",
            [session_uuid],
            |row| row.get(0),
        )
        .optional()?
    {
        return Ok(existing);
    }

    let now = Utc::now().timestamp_millis();
    conn.execute(
        "INSERT INTO sessions (start_time, terminal, shell, hostname, username)
         VALUES (?1, ?2, ?3, ?4, ?5)",
        rusqlite::params![now, session_uuid, shell, hostname, username],
    )?;
    Ok(conn.last_insert_rowid())
}

pub fn get_or_create_session(
    conn: &Connection,
    session_uuid: &str,
    hostname: &str,
    shell: &str,
    username: &str,
    session_map: &mut HashMap<String, i64>,
) -> Result<i64> {
    if let Some(&id) = session_map.get(session_uuid) {
        return Ok(id);
    }
    let id = upsert_session(conn, session_uuid, hostname, shell, username)?;
    session_map.insert(session_uuid.to_string(), id);
    Ok(id)
}

fn stable_env_json(env: &HashMap<String, String>) -> Result<String> {
    let ordered: BTreeMap<&str, &str> = env.iter().map(|(k, v)| (k.as_str(), v.as_str())).collect();
    Ok(serde_json::to_string(&ordered)?)
}

pub fn upsert_env_snapshot(
    conn: &Connection,
    env: &HashMap<String, String>,
) -> Result<Option<i64>> {
    if env.is_empty() {
        return Ok(None);
    }
    let env_json = stable_env_json(env)?;
    let mut hasher = Sha256::new();
    hasher.update(env_json.as_bytes());
    let content_hash: String = hasher
        .finalize()
        .iter()
        .map(|b| format!("{:02x}", b))
        .collect();

    conn.execute(
        "INSERT INTO env_snapshots (content_hash, env_json) VALUES (?1, ?2)
         ON CONFLICT(content_hash) DO UPDATE SET env_json=excluded.env_json
         WHERE env_snapshots.env_json = ''",
        rusqlite::params![content_hash, env_json],
    )?;
    let id: i64 = conn.query_row(
        "SELECT id FROM env_snapshots WHERE content_hash = ?1",
        [&content_hash],
        |row| row.get(0),
    )?;
    Ok(Some(id))
}

pub fn insert_event(
    conn: &Connection,
    session_id: i64,
    event: &ShellEvent,
    redaction_count: u32,
    env_snapshot_id: Option<i64>,
) -> Result<i64> {
    insert_event_at(
        conn,
        session_id,
        event,
        Utc::now().timestamp_millis(),
        redaction_count,
        env_snapshot_id,
        None,
        None,
    )
}

/// Stored `source_kind` for a shell event.
pub fn source_kind_of(event: &ShellEvent) -> &'static str {
    if event.tool_name.is_some() {
        "claude-tool"
    } else {
        "shell"
    }
}

#[allow(clippy::too_many_arguments)]
pub fn insert_event_at(
    conn: &Connection,
    session_id: i64,
    event: &ShellEvent,
    timestamp: i64,
    redaction_count: u32,
    env_snapshot_id: Option<i64>,
    envelope_id: Option<&str>,
    probe_tag: Option<&str>,
) -> Result<i64> {
    let shell_str = event.shell.as_db_str();
    let (git_repo, git_branch, git_commit, git_dirty) = match &event.git_state {
        Some(gs) => (
            gs.repo.as_deref(),
            gs.branch.as_deref(),
            gs.commit.as_deref(),
            Some(gs.is_dirty as i32),
        ),
        None => (None, None, None, None),
    };
    let (stdout, stdout_truncated) = match &event.stdout {
        Some(o) => (Some(o.content.as_str()), Some(o.truncated as i32)),
        None => (None, None),
    };
    let (stderr, stderr_truncated) = match &event.stderr {
        Some(o) => (Some(o.content.as_str()), Some(o.truncated as i32)),
        None => (None, None),
    };

    let source_kind = source_kind_of(event);

    let tx = rusqlite::Transaction::new_unchecked(conn, rusqlite::TransactionBehavior::Immediate)?;
    let env_snapshot_id = if event.env_snapshot.is_empty() {
        env_snapshot_id
    } else {
        upsert_env_snapshot(&tx, &event.env_snapshot)?
    };

    let rows = tx.execute(
        "INSERT OR IGNORE INTO events (session_id, timestamp, command, stdout, stderr, stdout_truncated, stderr_truncated,
         exit_code, duration_ms, cwd, hostname, shell, git_repo, git_branch, git_commit, git_dirty,
         env_snapshot_id, redaction_count, envelope_id, source_kind, tool_name, probe_tag)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14, ?15, ?16, ?17, ?18, ?19, ?20, ?21, ?22)",
        rusqlite::params![
            session_id,
            timestamp,
            event.command,
            stdout,
            stderr,
            stdout_truncated,
            stderr_truncated,
            event.exit_code,
            event.duration_ms as i64,
            event.cwd.to_string_lossy(),
            event.hostname,
            shell_str,
            git_repo,
            git_branch,
            git_commit,
            git_dirty,
            env_snapshot_id,
            redaction_count,
            envelope_id,
            source_kind,
            event.tool_name.as_deref(),
            probe_tag,
        ],
    )?;
    if rows == 0 {
        tx.rollback()?;
        return Ok(-1);
    }
    let event_id = tx.last_insert_rowid();

    if probe_tag.is_none() {
        tx.execute(
            "INSERT INTO enrichment_queue (event_id) VALUES (?1)",
            [event_id],
        )?;
    }

    tx.commit()?;
    Ok(event_id)
}

/// Checkpoint results describe this WAL only, never all copies of a payload.
#[derive(Debug, PartialEq, Eq)]
pub enum PayloadCheckpoint {
    Truncated,
    Busy,
    NotWal,
    Failed(String),
}

#[derive(Debug)]
pub struct PayloadGcReport {
    pub events_cleared: usize,
    /// `eval_findings` rows whose `line_text` and `claim` were cleared.
    pub eval_findings_cleared: usize,
    /// `eval_verdicts` rows whose `note` was cleared.
    pub eval_verdicts_cleared: usize,
    pub checkpoint: PayloadCheckpoint,
}

fn payload_checkpoint(conn: &Connection) -> PayloadCheckpoint {
    match conn.query_row("PRAGMA wal_checkpoint(TRUNCATE)", [], |row| {
        Ok((row.get::<_, i64>(0)?, row.get::<_, i64>(1)?))
    }) {
        Ok((0, n)) if n >= 0 => PayloadCheckpoint::Truncated,
        Ok((0, _)) => PayloadCheckpoint::NotWal,
        Ok(_) => PayloadCheckpoint::Busy,
        Err(err) => PayloadCheckpoint::Failed(err.to_string()),
    }
}

// These are the published citation prefixes from evidence_packets.parse_ref.
// Unknown representations must stop destruction, not silently lose a pin.
fn event_pin_from_ref(kind: &str, id: &str) -> Result<Option<i64>> {
    anyhow::ensure!(
        !id.is_empty() && id.bytes().all(|b| b.is_ascii_digit()),
        "incompatible evidence reference: expected a decimal row id"
    );
    let id: i64 = id.parse().context("evidence row id exceeds i64")?;
    match kind {
        "shell" => Ok(Some(id)),
        "claude" | "codex" | "cursor" | "opencode" | "pi" | "browser" | "workflow" | "memory" => {
            Ok(None)
        }
        _ => anyhow::bail!("incompatible evidence reference type: {kind}"),
    }
}

fn event_payload_pins(conn: &Connection) -> Result<std::collections::HashSet<i64>> {
    let mut pins = std::collections::HashSet::new();
    if table_exists(conn, "node_evidence")? {
        let mut stmt = conn
            .prepare("SELECT ref_type, CAST(ref_id AS TEXT) FROM node_evidence")
            .context("incompatible node_evidence: expected ref_type and ref_id")?;
        for row in stmt.query_map([], |row| {
            Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?))
        })? {
            let (kind, id) = row?;
            if let Some(id) = event_pin_from_ref(&kind, &id)? {
                pins.insert(id);
            }
        }
    }
    if table_exists(conn, "epitaphs")? {
        let mut stmt = conn
            .prepare("SELECT evidence_refs FROM epitaphs")
            .context("incompatible epitaphs: missing evidence_refs citation array")?;
        for row in stmt.query_map([], |row| row.get::<_, Option<String>>(0))? {
            if let Some(refs) = row? {
                let refs: Vec<String> = serde_json::from_str(&refs).context(
                    "incompatible epitaphs.evidence_refs: expected JSON citation strings",
                )?;
                for reference in refs {
                    let (kind, id) = reference
                        .trim()
                        .split_once('-')
                        .ok_or_else(|| anyhow::anyhow!("incompatible epitaph evidence citation"))?;
                    if let Some(id) = event_pin_from_ref(kind, id)? {
                        pins.insert(id);
                    }
                }
            }
        }
    }
    Ok(pins)
}

fn eval_payload_pins(conn: &Connection) -> Result<std::collections::HashSet<String>> {
    let mut stmt = conn.prepare(
        "SELECT finding_id FROM (
             SELECT finding_id, verdict, ROW_NUMBER() OVER (
                 PARTITION BY finding_id
                 ORDER BY (auto = 0) DESC, decided_at DESC, verdict_id DESC
             ) AS rn
             FROM eval_verdicts
         )
         WHERE rn = 1 AND verdict = 'accepted'",
    )?;
    let pins = stmt
        .query_map([], |row| row.get(0))?
        .collect::<rusqlite::Result<_>>()?;
    Ok(pins)
}

fn gc_eval_payload_table(
    conn: &Connection,
    now_ms: i64,
    table: &str,
    key: &str,
    fields: &[&str],
) -> Result<usize> {
    let select = format!(
        "SELECT {key}, finding_id, {} FROM {table}
         WHERE (?1 IS NULL OR {key} > ?1) AND payload_expiry <= ?2 AND ({})
         ORDER BY {key} LIMIT 100",
        fields.join(", "),
        fields
            .iter()
            .map(|f| format!("{f} IS NOT NULL"))
            .collect::<Vec<_>>()
            .join(" OR ")
    );
    let update = format!(
        "UPDATE {table} SET {} WHERE {key} = ?1",
        fields
            .iter()
            .map(|f| format!("{f} = NULL"))
            .collect::<Vec<_>>()
            .join(", ")
    );
    let mut cursor: Option<String> = None;
    let mut cleared = 0;
    loop {
        let batch = (|| -> Result<(Option<String>, usize, usize)> {
            let tx = rusqlite::Transaction::new_unchecked(
                conn,
                rusqlite::TransactionBehavior::Immediate,
            )?;
            let pins = eval_payload_pins(&tx)?;
            let rows = tx
                .prepare(&select)?
                .query_map(rusqlite::params![cursor, now_ms], |row| {
                    let texts = (0..fields.len())
                        .map(|i| row.get::<_, Option<String>>(i + 2))
                        .collect::<rusqlite::Result<Vec<_>>>()?;
                    Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?, texts))
                })?
                .collect::<rusqlite::Result<Vec<_>>>()?;
            let count = rows.len();
            let mut last = cursor.clone();
            let mut changed = 0;
            for (id, finding_id, texts) in rows {
                last = Some(id.clone());
                if pins.contains(&finding_id) {
                    continue;
                }
                for (field, text) in fields.iter().zip(texts) {
                    if let Some(text) = text {
                        payload_receipt(&tx, &text, now_ms, &format!("{table}/{id}/{field}"))?;
                    }
                }
                tx.execute(&update, [&id])?;
                changed += 1;
            }
            tx.commit()?;
            Ok((last, count, changed))
        })()
        .with_context(|| {
            format!(
                "payload GC stopped after {cleared} committed {table} clears; current batch rolled back"
            )
        })?;
        cleared += batch.2;
        if batch.1 < 100 {
            break;
        }
        cursor = batch.0;
    }
    Ok(cleared)
}

fn payload_receipt(conn: &Connection, content: &str, now_ms: i64, what: &str) -> Result<()> {
    let hash: String = Sha256::digest(content.as_bytes())
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect();
    conn.execute(
        "INSERT INTO deletion_receipts(content_hash, ts, reason, what)
         VALUES (?1, ?2, 'payload_expired', ?3)",
        rusqlite::params![hash, now_ms, what],
    )?;
    Ok(())
}

/// Clears expired event payloads, finding text and claims, and verdict notes on explicit request.
/// Each batch commits up to 100 cleared rows with their deletion receipts. Errors report partial
/// progress. Events without an explicit expiry use 90 days after creation.
///
/// Event ledger rows, metadata, source joins, FTS entries, and vectors survive. Cited events
/// retain their payloads. Accepted findings retain their text and all verdict notes. The latest
/// human verdict takes precedence over automatic verdicts.
pub fn gc_event_payloads(conn: &Connection, now_ms: i64) -> Result<PayloadGcReport> {
    anyhow::ensure!(
        conn.is_autocommit(),
        "payload GC requires its own connection transaction"
    );
    conn.execute_batch("PRAGMA secure_delete=ON;")?;
    let ceiling: i64 =
        conn.query_row("SELECT COALESCE(MAX(id), 0) FROM events", [], |r| r.get(0))?;
    let mut cursor = i64::MIN;
    let mut cleared = 0;
    loop {
        let batch = (|| -> Result<(i64, usize, usize)> {
            let tx = rusqlite::Transaction::new_unchecked(conn, rusqlite::TransactionBehavior::Immediate)?;
            let pins = event_payload_pins(&tx)?;
            let rows = tx.prepare(
                "SELECT id, stdout, stderr, env_snapshot_id FROM events
                 WHERE id >= ?1 AND id <= ?3 AND COALESCE(payload_expiry, created_at + 7776000000) <= ?2
                   AND (stdout IS NOT NULL OR stderr IS NOT NULL OR env_snapshot_id IS NOT NULL)
                 ORDER BY id LIMIT 100",
            )?.query_map(rusqlite::params![cursor, now_ms, ceiling], |row| {
                Ok((row.get::<_, i64>(0)?, row.get::<_, Option<String>>(1)?,
                    row.get::<_, Option<String>>(2)?, row.get::<_, Option<i64>>(3)?))
            })?.collect::<rusqlite::Result<Vec<_>>>()?;
            let count = rows.len();
            let mut last_id = cursor;
            let mut changed = 0;
            for (id, stdout, stderr, env_id) in rows {
                last_id = id;
                if pins.contains(&id) {
                    continue;
                }
                for (field, content) in [("stdout", stdout), ("stderr", stderr)] {
                    if let Some(content) = content {
                        payload_receipt(&tx, &content, now_ms, &format!("events/{id}/{field}"))?;
                    }
                }
                if let Some(env_id) = env_id {
                    payload_receipt(&tx, &env_id.to_string(), now_ms, &format!("events/{id}/env_snapshot_id"))?;
                }
                tx.execute(
                    "UPDATE events SET stdout=NULL, stderr=NULL, env_snapshot_id=NULL,
                     payload_expiry=COALESCE(payload_expiry, created_at + 7776000000) WHERE id=?1",
                    [id],
                )?;
                if let Some(env_id) = env_id {
                    let env: Option<String> = tx.query_row(
                        "SELECT env_json FROM env_snapshots WHERE id=?1 AND env_json != ''
                         AND NOT EXISTS(SELECT 1 FROM events WHERE env_snapshot_id=?1)",
                        [env_id], |row| row.get(0),
                    ).optional()?;
                    if let Some(env) = env {
                        payload_receipt(&tx, &env, now_ms, &format!("env_snapshots/{env_id}/env_json"))?;
                        tx.execute("UPDATE env_snapshots SET env_json='' WHERE id=?1", [env_id])?;
                    }
                }
                changed += 1;
            }
            tx.commit()?;
            Ok((last_id, count, changed))
        })().with_context(|| format!("payload GC stopped after {cleared} committed event clears; current batch rolled back"))?;
        cleared += batch.2;
        if batch.1 < 100 {
            break;
        }
        let Some(next) = batch.0.checked_add(1) else {
            break;
        };
        cursor = next;
    }
    let eval_findings_cleared = gc_eval_payload_table(
        conn,
        now_ms,
        "eval_findings",
        "finding_id",
        &["line_text", "claim"],
    )?;
    let eval_verdicts_cleared =
        gc_eval_payload_table(conn, now_ms, "eval_verdicts", "verdict_id", &["note"])?;
    Ok(PayloadGcReport {
        events_cleared: cleared,
        eval_findings_cleared,
        eval_verdicts_cleared,
        checkpoint: payload_checkpoint(conn),
    })
}

pub fn insert_browser_event(
    conn: &Connection,
    event: &BrowserEvent,
    timestamp_ms: i64,
    envelope_id: Option<&str>,
    probe_tag: Option<&str>,
) -> Result<i64> {
    let content_hash = event.extracted_text.as_ref().map(|text| {
        let mut hasher = Sha256::new();
        hasher.update(text.as_bytes());
        hasher
            .finalize()
            .iter()
            .map(|b| format!("{:02x}", b))
            .collect::<String>()
    });

    let tx = conn.unchecked_transaction()?;

    let rows = tx.execute(
        "INSERT OR IGNORE INTO browser_events
         (timestamp, url, title, domain, dwell_ms, scroll_depth,
          extracted_text, search_query, referrer, content_hash, envelope_id, probe_tag)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12)",
        rusqlite::params![
            timestamp_ms,
            event.url,
            event.title,
            event.domain,
            event.dwell_ms as i64,
            event.scroll_depth as f64,
            event.extracted_text,
            event.search_query,
            event.referrer,
            content_hash,
            envelope_id,
            probe_tag,
        ],
    )?;

    if rows == 0 {
        tx.commit()?;
        return Ok(-1);
    }

    let event_id = tx.last_insert_rowid();

    if probe_tag.is_none() {
        tx.execute(
            "INSERT INTO browser_enrichment_queue (browser_event_id) VALUES (?1)",
            [event_id],
        )?;
    }

    tx.commit()?;
    Ok(event_id)
}

pub fn get_sessions(
    conn: &Connection,
    since_ms: Option<i64>,
    limit: usize,
) -> Result<Vec<crate::protocol::SessionInfo>> {
    let mut sql = String::from(
        "SELECT s.id, s.start_time, s.end_time, s.hostname, s.shell,
                (SELECT COUNT(*) FROM events e WHERE e.session_id = s.id AND e.probe_tag IS NULL) as event_count,
                s.summary
         FROM sessions s",
    );
    let mut params: Vec<Box<dyn rusqlite::types::ToSql>> = Vec::new();
    if let Some(since) = since_ms {
        sql.push_str(" WHERE s.start_time >= ?1");
        params.push(Box::new(since));
    }
    sql.push_str(" ORDER BY s.start_time DESC");
    sql.push_str(&format!(" LIMIT {}", limit));

    let mut stmt = conn.prepare(&sql)?;
    let rows = stmt.query_map(rusqlite::params_from_iter(params.iter()), |row| {
        Ok(crate::protocol::SessionInfo {
            id: row.get(0)?,
            start_time: row.get(1)?,
            end_time: row.get(2)?,
            hostname: row.get(3)?,
            shell: row.get(4)?,
            event_count: row.get::<_, i64>(5)? as u64,
            summary: row.get(6)?,
        })
    })?;
    Ok(rows.collect::<Result<Vec<_>, _>>()?)
}

pub fn get_events(
    conn: &Connection,
    session_id: Option<i64>,
    since_ms: Option<i64>,
    project: Option<&str>,
    limit: usize,
) -> Result<Vec<crate::protocol::EventInfo>> {
    let mut sql = String::from(
        "SELECT id, session_id, timestamp, command, exit_code, duration_ms, cwd, git_branch, enriched
         FROM events WHERE probe_tag IS NULL",
    );
    let mut params: Vec<Box<dyn rusqlite::types::ToSql>> = Vec::new();
    let mut idx = 1;

    if let Some(sid) = session_id {
        sql.push_str(&format!(" AND session_id = ?{}", idx));
        params.push(Box::new(sid));
        idx += 1;
    }
    if let Some(since) = since_ms {
        sql.push_str(&format!(" AND timestamp >= ?{}", idx));
        params.push(Box::new(since));
        idx += 1;
    }
    if let Some(proj) = project {
        sql.push_str(&format!(" AND cwd LIKE ?{}", idx));
        params.push(Box::new(format!("%{}%", proj)));
    }
    sql.push_str(" ORDER BY timestamp DESC");
    sql.push_str(&format!(" LIMIT {}", limit));

    let mut stmt = conn.prepare(&sql)?;
    let rows = stmt.query_map(rusqlite::params_from_iter(params.iter()), |row| {
        Ok(crate::protocol::EventInfo {
            id: row.get(0)?,
            session_id: row.get(1)?,
            timestamp: row.get(2)?,
            command: row.get(3)?,
            exit_code: row.get(4)?,
            duration_ms: row.get::<_, i64>(5)? as u64,
            cwd: row.get(6)?,
            git_branch: row.get(7)?,
            enriched: row.get::<_, i32>(8)? != 0,
        })
    })?;
    Ok(rows.collect::<Result<Vec<_>, _>>()?)
}

pub fn get_entities(
    conn: &Connection,
    entity_type: Option<&str>,
) -> Result<Vec<crate::protocol::EntityInfo>> {
    let mut sql =
        String::from("SELECT id, type, name, canonical, first_seen, last_seen FROM entities");
    let mut params: Vec<Box<dyn rusqlite::types::ToSql>> = Vec::new();
    if let Some(et) = entity_type {
        sql.push_str(" WHERE type = ?1");
        params.push(Box::new(et.to_string()));
    }
    sql.push_str(" ORDER BY last_seen DESC");

    let mut stmt = conn.prepare(&sql)?;
    let rows = stmt.query_map(rusqlite::params_from_iter(params.iter()), |row| {
        Ok(crate::protocol::EntityInfo {
            id: row.get(0)?,
            entity_type: row.get(1)?,
            name: row.get(2)?,
            canonical: row.get(3)?,
            first_seen: row.get(4)?,
            last_seen: row.get(5)?,
        })
    })?;
    Ok(rows.collect::<Result<Vec<_>, _>>()?)
}

pub fn raw_query(conn: &Connection, text: &str) -> Result<Vec<crate::protocol::QueryHit>> {
    let pattern = format!("%{}%", text);
    let mut stmt = conn.prepare(
        "SELECT id, command, cwd, timestamp FROM events WHERE command LIKE ?1 AND probe_tag IS NULL
         ORDER BY timestamp DESC LIMIT 20",
    )?;
    let rows = stmt.query_map([&pattern], |row| {
        Ok(crate::protocol::QueryHit {
            event_id: row.get(0)?,
            command: row.get(1)?,
            cwd: row.get(2)?,
            timestamp: row.get(3)?,
            relevance: "keyword".to_string(),
        })
    })?;
    Ok(rows.collect::<Result<Vec<_>, _>>()?)
}

pub fn get_status(conn: &Connection) -> Result<crate::protocol::StatusInfo> {
    let today_start = {
        let now = Utc::now();
        now.date_naive()
            .and_hms_opt(0, 0, 0)
            .unwrap()
            .and_utc()
            .timestamp_millis()
    };

    let events_today: u64 = conn.query_row(
        "SELECT COUNT(*) FROM events WHERE timestamp >= ?1 AND probe_tag IS NULL",
        [today_start],
        |row| row.get::<_, i64>(0).map(|v| v as u64),
    )?;

    let sessions_today: u64 = conn.query_row(
        "SELECT COUNT(*) FROM sessions WHERE start_time >= ?1",
        [today_start],
        |row| row.get::<_, i64>(0).map(|v| v as u64),
    )?;

    let queue_depth: u64 = conn.query_row(
        "SELECT COUNT(*) FROM enrichment_queue WHERE status = 'pending'",
        [],
        |row| row.get::<_, i64>(0).map(|v| v as u64),
    )?;

    let queue_failed: u64 = conn.query_row(
        "SELECT COUNT(*) FROM enrichment_queue WHERE status = 'failed'",
        [],
        |row| row.get::<_, i64>(0).map(|v| v as u64),
    )?;

    Ok(crate::protocol::StatusInfo {
        version: String::new(),
        uptime_secs: 0,
        events_today,
        sessions_today,
        queue_depth,
        queue_failed,
        drop_count: 0,
        inference_reachable: false,
        brain_reachable: false,
        db_size_bytes: 0,
        fallback_files_pending: 0,
    })
}

fn lock_fallback(fallback_dir: &Path, name: &str) -> Result<std::fs::File> {
    ensure_private_dir(fallback_dir)?;
    let lock = std::fs::OpenOptions::new()
        .create(true)
        .truncate(false)
        .write(true)
        .mode(0o600)
        .custom_flags(libc::O_NOFOLLOW)
        .open(fallback_dir.join(name))?;
    lock.lock()?;
    Ok(lock)
}

pub fn write_fallback_jsonl(
    fallback_dir: &Path,
    envelope: &crate::events::EventEnvelope,
) -> Result<()> {
    use std::io::Write;
    let _append_lock = lock_fallback(fallback_dir, ".append.lock")?;
    let date = Utc::now().format("%Y-%m-%d");
    let path = fallback_dir.join(format!("{}.jsonl", date));
    let mut file = std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .mode(0o600)
        .custom_flags(libc::O_NOFOLLOW)
        .open(path)?;
    file.set_permissions(std::fs::Permissions::from_mode(0o600))?;
    let json = serde_json::to_string(envelope)?;
    writeln!(file, "{}", json)?;
    Ok(())
}

pub fn list_fallback_files(fallback_dir: &Path) -> Result<Vec<std::path::PathBuf>> {
    if !fallback_dir.exists() {
        return Ok(Vec::new());
    }
    // fallback_dir is hippo's own XDG data dir, not user input.
    // nosemgrep: rust.actix.path-traversal.tainted-path.tainted-path
    let mut files: Vec<std::path::PathBuf> = std::fs::read_dir(fallback_dir)?
        .filter_map(|e| e.ok())
        .map(|e| e.path())
        .filter(|p| {
            matches!(
                p.extension().and_then(|e| e.to_str()),
                Some("jsonl" | "recovering")
            )
        })
        .collect();
    files.sort();
    Ok(files)
}

pub fn recover_fallback_files(
    conn: &Connection,
    fallback_dir: &Path,
    session_map: &mut HashMap<String, i64>,
) -> Result<(usize, usize)> {
    if !fallback_dir.exists() {
        return Ok((0, 0));
    }
    let _recovery_lock = lock_fallback(fallback_dir, ".recovery.lock")?;
    let files = {
        let _append_lock = lock_fallback(fallback_dir, ".append.lock")?;
        let mut claimed = Vec::new();
        for path in list_fallback_files(fallback_dir)? {
            if path.extension().is_some_and(|ext| ext == "recovering") {
                claimed.push(path);
            } else {
                let target =
                    path.with_extension(format!("{}.jsonl.recovering", uuid::Uuid::new_v4()));
                std::fs::rename(&path, &target)?;
                claimed.push(target);
            }
        }
        claimed
    };
    let mut recovered = 0usize;
    let mut errors = 0usize;

    for file_path in &files {
        // file_path comes from list_fallback_files, which reads hippo's own XDG data dir.
        // nosemgrep: rust.actix.path-traversal.tainted-path.tainted-path
        let content = std::fs::read_to_string(file_path)?;
        let mut file_errors = 0usize;
        for line in content.lines() {
            if line.trim().is_empty() {
                continue;
            }
            match serde_json::from_str::<crate::events::EventEnvelope>(line) {
                Ok(envelope) => match &envelope.payload {
                    crate::events::EventPayload::Shell(shell_event) => {
                        let username =
                            std::env::var("USER").unwrap_or_else(|_| "unknown".to_string());
                        let session_id = get_or_create_session(
                            conn,
                            &shell_event.session_id.to_string(),
                            &shell_event.hostname,
                            shell_event.shell.as_db_str(),
                            &username,
                            session_map,
                        )?;
                        let eid = envelope.envelope_id.to_string();
                        match insert_event_at(
                            conn,
                            session_id,
                            shell_event,
                            envelope.timestamp.timestamp_millis(),
                            shell_event.redaction_count,
                            None,
                            Some(&eid),
                            envelope.probe_tag.as_deref(),
                        ) {
                            Ok(_) => recovered += 1,
                            Err(_) => file_errors += 1,
                        }
                    }
                    crate::events::EventPayload::Browser(browser_event) => {
                        let eid = envelope.envelope_id.to_string();
                        match insert_browser_event(
                            conn,
                            browser_event,
                            envelope.timestamp.timestamp_millis(),
                            Some(&eid),
                            envelope.probe_tag.as_deref(),
                        ) {
                            Ok(_) => recovered += 1,
                            Err(_) => file_errors += 1,
                        }
                    }
                    _ => {
                        file_errors += 1;
                    }
                },
                Err(_) => file_errors += 1,
            }
        }
        errors += file_errors;

        if file_errors == 0 {
            let done_path = file_path.with_extension("done");
            std::fs::rename(file_path, done_path)?;
        } else {
            let partial_path = file_path.with_extension("partial");
            std::fs::rename(file_path, partial_path)?;
        }
    }

    Ok((recovered, errors))
}

#[cfg(test)]
pub fn open_memory() -> Result<Connection> {
    let conn = Connection::open_in_memory()?;
    conn.execute_batch(
        "PRAGMA journal_mode=WAL;
         PRAGMA foreign_keys=ON;
         PRAGMA busy_timeout=5000;
         PRAGMA secure_delete=ON;",
    )?;
    conn.execute_batch(SCHEMA)?;
    Ok(conn)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn canonical_projects_migration_is_additive_and_rerunnable() {
        let dir = tempfile::tempdir().unwrap();
        let db = dir.path().join("projects-v26.db");
        let conn = Connection::open(&db).unwrap();
        conn.execute_batch(SCHEMA).unwrap();
        conn.execute_batch(
            "DROP INDEX idx_knowledge_nodes_project;
             ALTER TABLE knowledge_nodes DROP COLUMN project_id;
             DROP TABLE project_aliases;
             DROP TABLE projects;
             INSERT INTO knowledge_nodes(uuid,content,embed_text)
             VALUES ('preserved-node','{}','source text');
             INSERT INTO deletion_receipts(content_hash,ts,reason,what)
             VALUES ('hash',1,'expiry','stdout');
             PRAGMA user_version=26;",
        )
        .unwrap();
        drop(conn);
        let conn = open_db(&db).unwrap();
        conn.execute_batch(
            "INSERT INTO projects(id,canonical_name,first_seen,last_seen) VALUES(7,'dotfiles',1,2);
             INSERT INTO project_aliases VALUES(7,'.dotfiles');
             UPDATE knowledge_nodes SET project_id=7;
             PRAGMA user_version=26;",
        )
        .unwrap();
        drop(conn);
        for _ in 0..2 {
            let conn = open_db(&db).unwrap();
            assert_eq!(
                conn.query_row("PRAGMA user_version", [], |r| r.get::<_, i64>(0))
                    .unwrap(),
                EXPECTED_VERSION
            );
            assert_eq!(
                conn.query_row(
                    "SELECT project_id,embed_text FROM knowledge_nodes",
                    [],
                    |r| Ok((r.get::<_, i64>(0)?, r.get::<_, String>(1)?))
                )
                .unwrap(),
                (7, "source text".into())
            );
            assert_eq!(
                conn.query_row("SELECT count(*) FROM deletion_receipts", [], |r| r
                    .get::<_, i64>(0))
                    .unwrap(),
                1
            );
            assert_eq!(
                conn.query_row(
                    "SELECT canonical_id FROM project_aliases WHERE alias='.dotfiles'",
                    [],
                    |r| r.get::<_, i64>(0)
                )
                .unwrap(),
                7
            );
            assert_eq!(
                conn.query_row("SELECT count(*) FROM pragma_foreign_key_check", [], |r| r
                    .get::<_, i64>(
                    0
                ))
                .unwrap(),
                0
            );
        }
    }

    #[test]
    fn payload_checkpoint_failure_is_not_reported_as_erasure() {
        let dir = tempfile::tempdir().unwrap();
        let conn = open_db(&dir.path().join("checkpoint.db")).unwrap();
        conn.execute_batch("BEGIN IMMEDIATE; CREATE TABLE synthetic_lock(value TEXT);")
            .unwrap();
        assert!(matches!(
            payload_checkpoint(&conn),
            PayloadCheckpoint::Failed(_)
        ));
        assert!(gc_event_payloads(&conn, 0).is_err());
        conn.execute_batch("ROLLBACK;").unwrap();
        assert_eq!(payload_checkpoint(&conn), PayloadCheckpoint::Truncated);
    }

    #[test]
    fn classification_rejects_invalid_values_and_cascades_on_node_deletion() {
        let dir = tempfile::tempdir().unwrap();
        let db = dir.path().join("classification.db");
        let conn = open_db(&db).unwrap();
        conn.execute_batch(
            "INSERT INTO knowledge_nodes(id, uuid, content, embed_text)
             VALUES (1, 'source-node', '{}', 'source');
             INSERT INTO knowledge_node_classifications
             (node_id,node_uuid,requested_revision,desired_input_hash,recipe_hash,
              taxonomy_version,model_id,prompt_hash,threshold_hash,input_version,
              status,enqueued_at,updated_at)
             VALUES (1,'source-node',1,'input','recipe','taxonomy','1.13.0','prompt',
                     'threshold','input-v1','pending',1,1);",
        )
        .unwrap();
        assert!(
            conn.execute(
                "UPDATE knowledge_node_classifications SET accepted_topics_json='invalid'",
                []
            )
            .is_err()
        );
        assert!(
            conn.execute(
                "UPDATE knowledge_node_classifications SET status='unknown'",
                []
            )
            .is_err()
        );
        drop(conn);
        let conn = open_db(&db).unwrap();
        let status: String = conn
            .query_row(
                "SELECT status FROM knowledge_node_classifications WHERE node_id=1",
                [],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(status, "pending");
        conn.execute("DELETE FROM knowledge_nodes WHERE id=1", [])
            .unwrap();
        assert_eq!(
            conn.query_row(
                "SELECT count(*) FROM knowledge_node_classifications",
                [],
                |row| row.get::<_, i64>(0)
            )
            .unwrap(),
            0
        );
    }

    use crate::events::{EventEnvelope, GitState, ShellEvent, ShellKind};
    use std::path::PathBuf;

    fn sample_shell_event() -> ShellEvent {
        ShellEvent {
            session_id: uuid::Uuid::new_v4(),
            command: "cargo build".to_string(),
            exit_code: 0,
            duration_ms: 1234,
            cwd: PathBuf::from("/home/user/project"),
            hostname: "laptop".to_string(),
            shell: ShellKind::Zsh,
            stdout: None,
            stderr: None,
            env_snapshot: HashMap::new(),
            git_state: Some(GitState {
                repo: Some("myrepo".to_string()),
                branch: Some("main".to_string()),
                commit: Some("abc1234".to_string()),
                is_dirty: false,
            }),
            redaction_count: 0,
            tool_name: None,
        }
    }

    #[test]
    fn test_open_memory_creates_tables() {
        let conn = open_memory().unwrap();
        let expected_tables = [
            "sessions",
            "env_snapshots",
            "events",
            "entities",
            "relationships",
            "event_entities",
            "knowledge_nodes",
            "knowledge_node_entities",
            "knowledge_node_events",
            "enrichment_queue",
        ];
        for table in &expected_tables {
            let exists: bool = conn
                .query_row(
                    "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name=?1)",
                    [table],
                    |row| row.get(0),
                )
                .unwrap();
            assert!(exists, "table '{}' should exist", table);
        }
    }

    #[test]
    fn test_open_file_db() {
        let dir = tempfile::tempdir().unwrap();
        let db_path = dir.path().join("test.db");
        let conn = open_db(&db_path).unwrap();
        let mode: String = conn
            .query_row("PRAGMA journal_mode", [], |row| row.get(0))
            .unwrap();
        assert_eq!(mode, "wal");
    }

    #[test]
    fn test_private_storage_repairs_permissions_without_changing_ancestors() {
        let root = tempfile::tempdir().unwrap();
        std::fs::set_permissions(root.path(), std::fs::Permissions::from_mode(0o755)).unwrap();
        let data_dir = root.path().join("hippo");
        let db_path = data_dir.join("hippo.db");
        let mode = |path: &Path| std::fs::metadata(path).unwrap().permissions().mode() & 0o777;

        let conn = open_db(&db_path).unwrap();
        assert_eq!(mode(&data_dir), 0o700);
        for name in ["hippo.db", "hippo.db-wal", "hippo.db-shm"] {
            assert_eq!(mode(&data_dir.join(name)), 0o600, "{name}");
        }
        drop(conn);
        std::fs::set_permissions(&data_dir, std::fs::Permissions::from_mode(0o755)).unwrap();
        std::fs::set_permissions(&db_path, std::fs::Permissions::from_mode(0o644)).unwrap();
        ensure_private_dir(&data_dir).unwrap();
        let _conn = open_db(&db_path).unwrap();
        assert_eq!(mode(&data_dir), 0o700);
        assert_eq!(mode(&db_path), 0o600);
        assert_eq!(mode(root.path()), 0o755);

        let _snapshot = open_db(&root.path().join("snapshot.db")).unwrap();
        assert_eq!(mode(root.path()), 0o755);

        let db_link = root.path().join("linked.db");
        std::os::unix::fs::symlink(&db_path, &db_link).unwrap();
        assert!(open_db(&db_link).is_err());
        let dir_link = root.path().join("linked-dir");
        std::os::unix::fs::symlink(&data_dir, &dir_link).unwrap();
        assert!(ensure_private_dir(&dir_link).is_err());
    }

    #[test]
    fn test_insert_event_and_queue() {
        let conn = open_memory().unwrap();
        let session_id = upsert_session(&conn, "sess-1", "laptop", "zsh", "user").unwrap();
        let event = sample_shell_event();
        let event_id = insert_event(&conn, session_id, &event, 0, None).unwrap();
        assert!(event_id > 0);

        let cmd: String = conn
            .query_row(
                "SELECT command FROM events WHERE id = ?1",
                [event_id],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(cmd, "cargo build");

        let queue_event_id: i64 = conn
            .query_row(
                "SELECT event_id FROM enrichment_queue WHERE event_id = ?1",
                [event_id],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(queue_event_id, event_id);
    }

    #[test]
    fn test_env_snapshot_dedup_with_different_insertion_order() {
        let conn = open_memory().unwrap();

        let env_a: HashMap<String, String> = HashMap::from([
            ("HOME".to_string(), "/home/user".to_string()),
            ("PATH".to_string(), "/usr/bin".to_string()),
        ]);
        let env_b: HashMap<String, String> = HashMap::from([
            ("PATH".to_string(), "/usr/bin".to_string()),
            ("HOME".to_string(), "/home/user".to_string()),
        ]);

        let id_a = upsert_env_snapshot(&conn, &env_a).unwrap().unwrap();
        let id_b = upsert_env_snapshot(&conn, &env_b).unwrap().unwrap();

        assert_eq!(id_a, id_b);
        assert!(
            upsert_env_snapshot(&conn, &HashMap::new())
                .unwrap()
                .is_none()
        );
    }

    #[test]
    fn test_session_map() {
        let conn = open_memory().unwrap();
        let mut map = HashMap::new();

        let id1 =
            get_or_create_session(&conn, "uuid-a", "laptop", "zsh", "user", &mut map).unwrap();
        let id1b =
            get_or_create_session(&conn, "uuid-a", "laptop", "zsh", "user", &mut map).unwrap();
        assert_eq!(id1, id1b);

        let id2 =
            get_or_create_session(&conn, "uuid-b", "laptop", "zsh", "user", &mut map).unwrap();
        assert_ne!(id1, id2);
    }

    #[test]
    fn test_upsert_session_reuses_existing_terminal_session() {
        let conn = open_memory().unwrap();

        let first = upsert_session(&conn, "sess-1", "laptop", "zsh", "user").unwrap();
        let second = upsert_session(&conn, "sess-1", "laptop", "zsh", "user").unwrap();

        assert_eq!(first, second);

        let count: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM sessions WHERE terminal = 'sess-1'",
                [],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(count, 1);
    }

    #[test]
    fn test_get_events_with_filter() {
        let conn = open_memory().unwrap();
        let sid = upsert_session(&conn, "s1", "laptop", "zsh", "user").unwrap();
        let event = sample_shell_event();
        insert_event(&conn, sid, &event, 0, None).unwrap();

        let mut event2 = sample_shell_event();
        event2.command = "npm test".to_string();
        event2.cwd = PathBuf::from("/home/user/other");
        insert_event(&conn, sid, &event2, 0, None).unwrap();

        let all = get_events(&conn, None, None, None, 100).unwrap();
        assert_eq!(all.len(), 2);

        let filtered = get_events(&conn, None, None, Some("project"), 100).unwrap();
        assert_eq!(filtered.len(), 1);
        assert_eq!(filtered[0].command, "cargo build");
    }

    #[test]
    fn test_raw_query() {
        let conn = open_memory().unwrap();
        let sid = upsert_session(&conn, "s1", "laptop", "zsh", "user").unwrap();
        let event = sample_shell_event();
        insert_event(&conn, sid, &event, 0, None).unwrap();

        let hits = raw_query(&conn, "cargo").unwrap();
        assert_eq!(hits.len(), 1);
        assert_eq!(hits[0].command, "cargo build");

        let empty = raw_query(&conn, "nonexistent").unwrap();
        assert!(empty.is_empty());
    }

    #[test]
    fn test_get_status() {
        let conn = open_memory().unwrap();
        let sid = upsert_session(&conn, "s1", "laptop", "zsh", "user").unwrap();
        let event = sample_shell_event();
        insert_event(&conn, sid, &event, 0, None).unwrap();

        let status = get_status(&conn).unwrap();
        assert_eq!(status.events_today, 1);
        assert_eq!(status.sessions_today, 1);
        assert_eq!(status.queue_depth, 1);
        assert_eq!(status.queue_failed, 0);
    }

    #[test]
    fn test_write_and_recover_fallback() {
        use crate::events::EventEnvelope;

        let dir = tempfile::tempdir().unwrap();
        let fallback_dir = dir.path().join("fallback");

        let event1 = EventEnvelope::shell(sample_shell_event());
        let mut event2_shell = sample_shell_event();
        event2_shell.command = "npm test".to_string();
        let event2 = EventEnvelope::shell(event2_shell);

        write_fallback_jsonl(&fallback_dir, &event1).unwrap();
        write_fallback_jsonl(&fallback_dir, &event2).unwrap();

        assert_eq!(
            std::fs::metadata(&fallback_dir)
                .unwrap()
                .permissions()
                .mode()
                & 0o777,
            0o700
        );
        for path in list_fallback_files(&fallback_dir).unwrap() {
            assert_eq!(
                std::fs::metadata(path).unwrap().permissions().mode() & 0o777,
                0o600
            );
        }

        let files = list_fallback_files(&fallback_dir).unwrap();
        assert_eq!(files.len(), 1);

        let conn = open_memory().unwrap();
        let mut session_map = HashMap::new();
        let (recovered, errors) =
            recover_fallback_files(&conn, &fallback_dir, &mut session_map).unwrap();
        assert_eq!(recovered, 2);
        assert_eq!(errors, 0);

        let count: i64 = conn
            .query_row("SELECT COUNT(*) FROM events", [], |row| row.get(0))
            .unwrap();
        assert_eq!(count, 2);

        let remaining = list_fallback_files(&fallback_dir).unwrap();
        assert!(remaining.is_empty());

        let done_files: Vec<_> = std::fs::read_dir(&fallback_dir)
            .unwrap()
            .filter_map(|e| e.ok())
            .filter(|e| e.path().to_string_lossy().ends_with(".done"))
            .collect();
        assert_eq!(done_files.len(), 1);
    }

    #[test]
    fn fallback_append_during_recovery_remains_pending() {
        use crate::events::EventEnvelope;
        use std::time::{Duration, Instant};

        let dir = tempfile::tempdir().unwrap();
        let fallback_dir = dir.path().join("fallback");
        let db_path = dir.path().join("hippo.db");
        let recovery_conn = open_db(&db_path).unwrap();
        let blocker = open_db(&db_path).unwrap();
        write_fallback_jsonl(&fallback_dir, &EventEnvelope::shell(sample_shell_event())).unwrap();
        blocker.execute_batch("BEGIN IMMEDIATE").unwrap();
        let recovery_dir = fallback_dir.clone();
        let recovery = std::thread::spawn(move || {
            recover_fallback_files(&recovery_conn, &recovery_dir, &mut HashMap::new()).unwrap()
        });
        let deadline = Instant::now() + Duration::from_secs(3);
        while !list_fallback_files(&fallback_dir)
            .unwrap()
            .iter()
            .any(|p| p.extension().is_some_and(|ext| ext == "recovering"))
        {
            assert!(
                Instant::now() < deadline,
                "recovery never claimed the input"
            );
            std::thread::sleep(Duration::from_millis(5));
        }
        let mut second = sample_shell_event();
        second.command = "second event".into();
        write_fallback_jsonl(&fallback_dir, &EventEnvelope::shell(second)).unwrap();
        blocker.execute_batch("ROLLBACK").unwrap();
        assert_eq!(recovery.join().unwrap(), (1, 0));
        assert_eq!(list_fallback_files(&fallback_dir).unwrap().len(), 1);
        assert_eq!(
            recover_fallback_files(&blocker, &fallback_dir, &mut HashMap::new()).unwrap(),
            (1, 0)
        );
        let count: i64 = blocker
            .query_row("SELECT COUNT(*) FROM events", [], |r| r.get(0))
            .unwrap();
        assert_eq!(count, 2);
    }

    #[test]
    fn fallback_recovery_resumes_a_claimed_file_after_restart() {
        let dir = tempfile::tempdir().unwrap();
        write_fallback_jsonl(
            dir.path(),
            &crate::events::EventEnvelope::shell(sample_shell_event()),
        )
        .unwrap();
        let path = list_fallback_files(dir.path()).unwrap().remove(0);
        std::fs::rename(&path, path.with_extension("jsonl.recovering")).unwrap();
        let conn = open_memory().unwrap();
        assert_eq!(
            recover_fallback_files(&conn, dir.path(), &mut HashMap::new()).unwrap(),
            (1, 0)
        );
        assert!(list_fallback_files(dir.path()).unwrap().is_empty());
    }

    #[test]
    fn test_recover_fallback_preserves_envelope_timestamp() {
        let dir = tempfile::tempdir().unwrap();
        let fallback_dir = dir.path().join("fallback");
        let conn = open_memory().unwrap();
        let mut session_map = HashMap::new();

        let mut envelope = EventEnvelope::shell(sample_shell_event());
        envelope.timestamp = chrono::DateTime::from_timestamp_millis(1_700_000_000_123).unwrap();
        write_fallback_jsonl(&fallback_dir, &envelope).unwrap();

        let (recovered, errors) =
            recover_fallback_files(&conn, &fallback_dir, &mut session_map).unwrap();
        assert_eq!((recovered, errors), (1, 0));

        let stored_timestamp: i64 = conn
            .query_row("SELECT timestamp FROM events LIMIT 1", [], |row| row.get(0))
            .unwrap();
        assert_eq!(stored_timestamp, envelope.timestamp.timestamp_millis());
    }

    #[test]
    fn test_insert_event_no_git_no_output() {
        let conn = open_memory().unwrap();
        let sid = upsert_session(&conn, "sess-no-git", "laptop", "zsh", "user").unwrap();
        let event = ShellEvent {
            session_id: uuid::Uuid::new_v4(),
            command: "echo hello".to_string(),
            exit_code: 0,
            duration_ms: 10,
            cwd: PathBuf::from("/tmp"),
            hostname: "laptop".to_string(),
            shell: ShellKind::Bash,
            stdout: None,
            stderr: None,
            env_snapshot: HashMap::new(),
            git_state: None,
            redaction_count: 0,
            tool_name: None,
        };
        let eid = insert_event(&conn, sid, &event, 0, None).unwrap();
        assert!(eid > 0);

        let (git_repo, stdout): (Option<String>, Option<String>) = conn
            .query_row(
                "SELECT git_repo, stdout FROM events WHERE id = ?1",
                [eid],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .unwrap();
        assert!(git_repo.is_none());
        assert!(stdout.is_none());
    }

    #[test]
    fn test_insert_event_with_output() {
        use crate::events::CapturedOutput;
        let conn = open_memory().unwrap();
        let sid = upsert_session(&conn, "sess-output", "laptop", "zsh", "user").unwrap();
        let event = ShellEvent {
            session_id: uuid::Uuid::new_v4(),
            command: "ls -la".to_string(),
            exit_code: 0,
            duration_ms: 5,
            cwd: PathBuf::from("/tmp"),
            hostname: "laptop".to_string(),
            shell: ShellKind::Zsh,
            stdout: Some(CapturedOutput {
                content: "file1\nfile2".to_string(),
                truncated: false,
                original_bytes: 11,
            }),
            stderr: Some(CapturedOutput {
                content: "warning: something".to_string(),
                truncated: true,
                original_bytes: 500,
            }),
            env_snapshot: HashMap::new(),
            git_state: Some(GitState {
                repo: Some("myrepo".to_string()),
                branch: Some("main".to_string()),
                commit: Some("abc1234".to_string()),
                is_dirty: true,
            }),
            redaction_count: 2,
            tool_name: None,
        };
        let eid = insert_event(&conn, sid, &event, 2, None).unwrap();
        let (stdout_val, stderr_val, stdout_trunc, stderr_trunc, redact): (
            String,
            String,
            i32,
            i32,
            u32,
        ) = conn
            .query_row(
                "SELECT stdout, stderr, stdout_truncated, stderr_truncated, redaction_count FROM events WHERE id = ?1",
                [eid],
                |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?, row.get(4)?)),
            )
            .unwrap();
        assert_eq!(stdout_val, "file1\nfile2");
        assert_eq!(stderr_val, "warning: something");
        assert_eq!(stdout_trunc, 0);
        assert_eq!(stderr_trunc, 1);
        assert_eq!(redact, 2);
    }

    #[test]
    fn test_get_sessions_with_since_filter() {
        let conn = open_memory().unwrap();
        upsert_session(&conn, "s1", "laptop", "zsh", "user").unwrap();

        upsert_session(&conn, "s2", "laptop", "bash", "user").unwrap();
        assert_eq!(get_sessions(&conn, None, 100).unwrap().len(), 2);

        let future_ms = Utc::now().timestamp_millis() + 100_000;
        let sessions = get_sessions(&conn, Some(future_ms), 100).unwrap();
        assert!(sessions.is_empty());

        let all = get_sessions(&conn, Some(0), 100).unwrap();
        assert_eq!(all.len(), 2);
    }

    #[test]
    fn test_get_events_with_session_filter() {
        let conn = open_memory().unwrap();
        let sid1 = upsert_session(&conn, "s1", "laptop", "zsh", "user").unwrap();
        let sid2 = upsert_session(&conn, "s2", "laptop", "bash", "user").unwrap();

        let event1 = sample_shell_event();
        insert_event(&conn, sid1, &event1, 0, None).unwrap();

        let mut event2 = sample_shell_event();
        event2.command = "npm test".to_string();
        insert_event(&conn, sid2, &event2, 0, None).unwrap();

        let filtered = get_events(&conn, Some(sid1), None, None, 100).unwrap();
        assert_eq!(filtered.len(), 1);
        assert_eq!(filtered[0].command, "cargo build");

        let filtered2 = get_events(&conn, Some(sid2), None, None, 100).unwrap();
        assert_eq!(filtered2.len(), 1);
        assert_eq!(filtered2[0].command, "npm test");
    }

    #[test]
    fn test_get_events_with_since_filter() {
        let conn = open_memory().unwrap();
        let sid = upsert_session(&conn, "s1", "laptop", "zsh", "user").unwrap();
        let event = sample_shell_event();
        insert_event(&conn, sid, &event, 0, None).unwrap();

        let future_ms = Utc::now().timestamp_millis() + 100_000;
        let empty = get_events(&conn, None, Some(future_ms), None, 100).unwrap();
        assert!(empty.is_empty());

        let past = get_events(&conn, None, Some(0), None, 100).unwrap();
        assert_eq!(past.len(), 1);
    }

    #[test]
    fn test_get_events_combined_filters() {
        let conn = open_memory().unwrap();
        let sid = upsert_session(&conn, "s1", "laptop", "zsh", "user").unwrap();
        let event = sample_shell_event();
        insert_event(&conn, sid, &event, 0, None).unwrap();

        let result = get_events(&conn, Some(sid), Some(0), Some("project"), 100).unwrap();
        assert_eq!(result.len(), 1);

        let result = get_events(&conn, Some(sid + 999), Some(0), Some("project"), 100).unwrap();
        assert!(result.is_empty());
    }

    #[test]
    fn test_get_entities_with_type_filter() {
        let conn = open_memory().unwrap();
        conn.execute(
            "INSERT INTO entities (type, name, canonical, first_seen, last_seen) VALUES (?1, ?2, ?3, ?4, ?5)",
            rusqlite::params!["tool", "cargo", "cargo", 1000, 2000],
        )
            .unwrap();
        conn.execute(
            "INSERT INTO entities (type, name, canonical, first_seen, last_seen) VALUES (?1, ?2, ?3, ?4, ?5)",
            rusqlite::params!["project", "hippo", "hippo", 1000, 2000],
        )
            .unwrap();

        assert_eq!(get_entities(&conn, None).unwrap().len(), 2);

        let tools = get_entities(&conn, Some("tool")).unwrap();
        assert_eq!(tools.len(), 1);
        assert_eq!(tools[0].name, "cargo");
        assert_eq!(tools[0].entity_type, "tool");

        let projects = get_entities(&conn, Some("project")).unwrap();
        assert_eq!(projects.len(), 1);
        assert_eq!(projects[0].name, "hippo");

        let empty = get_entities(&conn, Some("nonexistent")).unwrap();
        assert!(empty.is_empty());
    }

    #[test]
    fn test_list_fallback_files_nonexistent_dir() {
        let dir = tempfile::tempdir().unwrap();
        let nonexistent = dir.path().join("does_not_exist");
        let files = list_fallback_files(&nonexistent).unwrap();
        assert!(files.is_empty());
    }

    #[test]
    fn test_insert_event_with_env_snapshot() {
        let conn = open_memory().unwrap();
        let sid = upsert_session(&conn, "sess-env", "laptop", "zsh", "user").unwrap();

        let env: HashMap<String, String> =
            HashMap::from([("HOME".to_string(), "/home/test".to_string())]);
        let env_id = upsert_env_snapshot(&conn, &env).unwrap();

        let event = sample_shell_event();
        let eid = insert_event(&conn, sid, &event, 0, env_id).unwrap();

        let stored_env_id: Option<i64> = conn
            .query_row(
                "SELECT env_snapshot_id FROM events WHERE id = ?1",
                [eid],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(stored_env_id, env_id);
    }

    #[test]
    fn test_insert_event_at_is_atomic_under_queue_failure() {
        let conn = open_memory().unwrap();
        conn.execute_batch(
            "CREATE TRIGGER fail_queue_insert BEFORE INSERT ON enrichment_queue
             BEGIN SELECT RAISE(ABORT, 'injected failure'); END;",
        )
        .unwrap();

        let sid = upsert_session(&conn, "s1", "host", "zsh", "user").unwrap();
        let result = insert_event(&conn, sid, &sample_shell_event(), 0, None);

        assert!(result.is_err());
        let count: i64 = conn
            .query_row("SELECT COUNT(*) FROM events", [], |r| r.get(0))
            .unwrap();
        assert_eq!(
            count, 0,
            "event row must not survive when queue insert fails"
        );
    }

    #[test]
    fn test_partial_fallback_recovery_preserves_failed_lines() {
        use std::io::Write;

        let dir = tempfile::tempdir().unwrap();
        let fallback_dir = dir.path().join("fallback");
        std::fs::create_dir_all(&fallback_dir).unwrap();

        let date = Utc::now().format("%Y-%m-%d");
        let file_path = fallback_dir.join(format!("{}.jsonl", date));
        let mut file = std::fs::File::create(&file_path).unwrap();

        let event1 = EventEnvelope::shell(sample_shell_event());
        let valid1 = serde_json::to_string(&event1).unwrap();
        writeln!(file, "{}", valid1).unwrap();

        writeln!(file, "NOT VALID JSON").unwrap();
        writeln!(file).unwrap();
        writeln!(file, "also bad").unwrap();

        let mut shell2 = sample_shell_event();
        shell2.command = "ls -la".to_string();
        let event2 = EventEnvelope::shell(shell2);
        let valid2 = serde_json::to_string(&event2).unwrap();
        writeln!(file, "{}", valid2).unwrap();

        drop(file);

        let conn = open_memory().unwrap();
        let mut session_map = HashMap::new();
        let (recovered, errors) =
            recover_fallback_files(&conn, &fallback_dir, &mut session_map).unwrap();

        assert_eq!(recovered, 2);
        assert_eq!(errors, 2);

        let count: i64 = conn
            .query_row("SELECT COUNT(*) FROM events", [], |r| r.get(0))
            .unwrap();
        assert_eq!(count, 2);

        assert!(!file_path.exists(), ".jsonl file should have been renamed");

        let partial_exists = std::fs::read_dir(&fallback_dir).unwrap().any(|e| {
            e.unwrap()
                .path()
                .extension()
                .is_some_and(|ext| ext == "partial")
        });
        assert!(
            partial_exists,
            "file should be renamed to .partial when some lines fail"
        );

        let pending = list_fallback_files(&fallback_dir).unwrap();
        assert!(
            pending.is_empty(),
            ".partial files must not be collected for re-recovery"
        );
    }

    /// SQLite requires a table rebuild to change a CHECK constraint.
    #[test]
    fn reopening_repairs_session_probe_tags_and_preserves_the_cursor() {
        let dir = tempfile::tempdir().unwrap();
        let db = dir.path().join("hippo.db");
        let conn = open_db(&db).unwrap();
        conn.execute_batch(
            "ALTER TABLE agentic_sessions DROP COLUMN probe_tag;
             INSERT INTO agentic_sessions(session_id, harness, project_dir, cwd, summary_text, start_time, end_time)
                 VALUES ('s', 'opencode', '/p', '/p', 'session summary', 1, 2);
             ALTER TABLE agentic_cursor RENAME COLUMN last_seen_updated_at TO last_time_created;
             INSERT INTO agentic_cursor(source_key, last_time_created, last_id, updated_at)
                 VALUES ('opencode', 123, 's', 456);",
        ).unwrap();
        drop(conn);

        let conn = open_db(&db).unwrap();
        let tag: Option<String> = conn
            .query_row(
                "SELECT probe_tag FROM agentic_sessions WHERE session_id = 's'",
                [],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(tag, None);
        let position: i64 = conn
            .query_row(
                "SELECT last_seen_updated_at FROM agentic_cursor WHERE source_key = 'opencode'",
                [],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(position, 123);
    }

    #[test]
    fn test_open_db_rejects_wrong_version() {
        let dir = tempfile::tempdir().unwrap();
        let db_path = dir.path().join("test.db");
        {
            let conn = rusqlite::Connection::open(&db_path).unwrap();
            conn.execute_batch("PRAGMA user_version = 99").unwrap();
        }
        assert!(open_db(&db_path).is_err());
    }

    #[test]
    fn test_duplicate_envelope_id_is_ignored() {
        let conn = open_memory().unwrap();
        let sid = upsert_session(&conn, "dedup-test", "host", "zsh", "user").unwrap();

        let eid1 = insert_event_at(
            &conn,
            sid,
            &sample_shell_event(),
            1000,
            0,
            None,
            Some("same-envelope"),
            None,
        )
        .unwrap();
        assert!(eid1 > 0);

        let eid2 = insert_event_at(
            &conn,
            sid,
            &sample_shell_event(),
            2000,
            0,
            None,
            Some("same-envelope"),
            None,
        )
        .unwrap();
        assert_eq!(eid2, -1, "duplicate should return -1");

        let count: i64 = conn
            .query_row("SELECT COUNT(*) FROM events", [], |r| r.get(0))
            .unwrap();
        assert_eq!(count, 1);

        let q_count: i64 = conn
            .query_row("SELECT COUNT(*) FROM enrichment_queue", [], |r| r.get(0))
            .unwrap();
        assert_eq!(q_count, 1);
    }

    #[test]
    fn test_browser_events_table_exists_after_open() {
        let dir = tempfile::tempdir().unwrap();
        let conn = open_db(&dir.path().join("test.db")).unwrap();

        let browser_tables = [
            "browser_events",
            "browser_enrichment_queue",
            "knowledge_node_browser_events",
        ];
        for table in &browser_tables {
            let exists: bool = conn
                .query_row(
                    "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name=?1)",
                    [table],
                    |row| row.get(0),
                )
                .unwrap();
            assert!(exists, "table '{}' should exist after fresh open_db", table);
        }

        let v: i64 = conn
            .query_row("PRAGMA user_version", [], |r| r.get(0))
            .unwrap();
        assert_eq!(v, EXPECTED_VERSION);
    }

    fn sample_browser_event() -> BrowserEvent {
        BrowserEvent {
            url: "https://docs.rs/serde/latest/serde/".to_string(),
            title: "serde - Rust".to_string(),
            domain: "docs.rs".to_string(),
            dwell_ms: 45000,
            scroll_depth: 0.75,
            extracted_text: Some("Serde is a framework for serializing...".to_string()),
            search_query: Some("rust serde tutorial".to_string()),
            referrer: Some("https://www.google.com/".to_string()),
            content_hash: None,
        }
    }

    #[test]
    fn test_insert_browser_event() {
        let dir = tempfile::tempdir().unwrap();
        let conn = open_db(&dir.path().join("test.db")).unwrap();

        let event = sample_browser_event();
        let timestamp_ms = chrono::Utc::now().timestamp_millis();
        let event_id =
            insert_browser_event(&conn, &event, timestamp_ms, Some("browser-env-1"), None).unwrap();
        assert!(event_id > 0);

        let mut stmt = conn
            .prepare(
                "SELECT url, title, domain, dwell_ms, scroll_depth, extracted_text,
                        search_query, referrer, content_hash, envelope_id
                 FROM browser_events WHERE id = ?1",
            )
            .unwrap();
        let mut rows = stmt.query([event_id]).unwrap();
        let row = rows.next().unwrap().expect("should have one row");

        assert_eq!(
            row.get::<_, String>(0).unwrap(),
            "https://docs.rs/serde/latest/serde/"
        );
        assert_eq!(row.get::<_, String>(1).unwrap(), "serde - Rust");
        assert_eq!(row.get::<_, String>(2).unwrap(), "docs.rs");
        assert_eq!(row.get::<_, i64>(3).unwrap(), 45000);
        assert!((row.get::<_, f64>(4).unwrap() - 0.75).abs() < f64::EPSILON);
        assert_eq!(
            row.get::<_, Option<String>>(5).unwrap().as_deref(),
            Some("Serde is a framework for serializing...")
        );
        assert_eq!(
            row.get::<_, Option<String>>(6).unwrap().as_deref(),
            Some("rust serde tutorial")
        );
        assert_eq!(
            row.get::<_, Option<String>>(7).unwrap().as_deref(),
            Some("https://www.google.com/")
        );
        assert_eq!(
            row.get::<_, Option<String>>(9).unwrap().as_deref(),
            Some("browser-env-1")
        );

        let expected_hash = {
            let mut hasher = Sha256::new();
            hasher.update(b"Serde is a framework for serializing...");
            hasher
                .finalize()
                .iter()
                .map(|b| format!("{:02x}", b))
                .collect::<String>()
        };
        let content_hash = row.get::<_, Option<String>>(8).unwrap();
        assert_eq!(content_hash.as_deref(), Some(expected_hash.as_str()));

        let (queue_event_id, status): (i64, String) = conn
            .query_row(
                "SELECT browser_event_id, status FROM browser_enrichment_queue
                 WHERE browser_event_id = ?1",
                [event_id],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .unwrap();
        assert_eq!(queue_event_id, event_id);
        assert_eq!(status, "pending");
    }

    #[test]
    fn test_insert_browser_event_no_extracted_text() {
        let dir = tempfile::tempdir().unwrap();
        let db_path = dir.path().join("test.db");
        let conn = open_db(&db_path).unwrap();

        let event = BrowserEvent {
            url: "https://github.com/test".to_string(),
            title: "Test".to_string(),
            domain: "github.com".to_string(),
            dwell_ms: 5000,
            scroll_depth: 0.5,
            extracted_text: None,
            search_query: None,
            referrer: None,
            content_hash: None,
        };

        for envelope_id in [Some("no-text-1"), None] {
            let id = insert_browser_event(&conn, &event, 1711900000000, envelope_id, None).unwrap();
            assert!(id > 0);

            let hash: Option<String> = conn
                .query_row(
                    "SELECT content_hash FROM browser_events WHERE id = ?",
                    [id],
                    |row| row.get(0),
                )
                .unwrap();
            assert!(
                hash.is_none(),
                "content_hash should be None when extracted_text is None"
            );
        }
    }

    #[test]
    fn test_insert_browser_event_dedup() {
        let dir = tempfile::tempdir().unwrap();
        let conn = open_db(&dir.path().join("test.db")).unwrap();

        let event = sample_browser_event();
        let timestamp_ms = chrono::Utc::now().timestamp_millis();

        let eid1 = insert_browser_event(&conn, &event, timestamp_ms, Some("dup-browser-env"), None)
            .unwrap();
        assert!(eid1 > 0);

        let eid2 = insert_browser_event(
            &conn,
            &event,
            timestamp_ms + 1000,
            Some("dup-browser-env"),
            None,
        )
        .unwrap();
        assert_eq!(eid2, -1, "duplicate envelope_id should return -1");

        let count: i64 = conn
            .query_row("SELECT COUNT(*) FROM browser_events", [], |r| r.get(0))
            .unwrap();
        assert_eq!(count, 1);

        let q_count: i64 = conn
            .query_row("SELECT COUNT(*) FROM browser_enrichment_queue", [], |r| {
                r.get(0)
            })
            .unwrap();
        assert_eq!(q_count, 1);
    }

    #[test]
    fn test_source_health_table_exists() {
        let dir = tempfile::tempdir().unwrap();
        let db_path = dir.path().join("test.db");
        let conn = open_db(&db_path).unwrap();

        for expected_source in &[
            "agentic-session-claude",
            "agentic-session-codex",
            "agentic-session-opencode",
            "brain-preflight",
            "browser",
            "claude-tool",
            "shell",
        ] {
            let exists: i64 = conn
                .query_row(
                    "SELECT COUNT(*) FROM source_health WHERE source = ?1",
                    [expected_source],
                    |r| r.get(0),
                )
                .unwrap();
            assert_eq!(
                exists, 1,
                "source_health missing pre-seeded row for '{expected_source}'"
            );
        }

        let legacy_claude_exists: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM source_health WHERE source = 'claude-session'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(
            legacy_claude_exists, 0,
            "fresh DB must not seed the legacy claude-session source_health row"
        );

        let mut stmt = conn
            .prepare("SELECT name FROM pragma_table_info('source_health')")
            .unwrap();
        let col_names: Vec<String> = stmt
            .query_map([], |row| row.get(0))
            .unwrap()
            .filter_map(|r| r.ok())
            .collect();

        for expected_col in &[
            "source",
            "last_event_ts",
            "consecutive_failures",
            "updated_at",
        ] {
            assert!(
                col_names.iter().any(|c| c == expected_col),
                "column '{}' should exist in source_health; found: {:?}",
                expected_col,
                col_names
            );
        }
    }

    #[test]
    fn test_fresh_db_has_auto_memory_schema() {
        let dir = tempfile::tempdir().unwrap();
        let db = dir.path().join("auto-memory-fresh.db");
        let conn = open_db(&db).unwrap();

        for table in [
            "memory_documents",
            "memory_revisions",
            "memory_chunks",
            "memory_enrichment_queue",
            "knowledge_node_memory_chunks",
        ] {
            let exists: bool = conn
                .query_row(
                    "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name=?1)",
                    [table],
                    |row| row.get(0),
                )
                .unwrap();
            assert!(exists, "fresh DB missing {table}");
        }

        let source_seeded: bool = conn
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM source_health WHERE source='claude-auto-memory')",
                [],
                |row| row.get(0),
            )
            .unwrap();
        assert!(
            source_seeded,
            "fresh DB must seed claude-auto-memory health"
        );
    }

    #[test]
    fn test_fresh_install_has_agentic_session_offsets_not_legacy() {
        let dir = tempfile::tempdir().unwrap();
        let db = dir.path().join("fresh.db");
        let conn = open_db(&db).unwrap();
        let agentic: bool = conn
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name='agentic_session_offsets')",
                [],
                |row| row.get(0),
            )
            .unwrap();
        let legacy: bool = conn
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name='claude_session_offsets')",
                [],
                |row| row.get(0),
            )
            .unwrap();
        assert!(agentic);
        assert!(!legacy);

        for table in [
            "claude_sessions",
            "claude_enrichment_queue",
            "knowledge_node_claude_sessions",
            "claude_session_parity",
        ] {
            let exists: bool = conn
                .query_row(
                    "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name=?1)",
                    [table],
                    |row| row.get(0),
                )
                .unwrap();
            assert!(
                !exists,
                "fresh install must not create legacy table {table}"
            );
        }
        drop(conn);
    }

    #[test]
    fn test_ensure_schema_backfills_missing_tables_at_expected_version() {
        let dir = tempfile::tempdir().unwrap();
        let db = dir.path().join("partial.db");
        let conn = Connection::open(&db).unwrap();
        conn.execute_batch(
            "PRAGMA journal_mode=WAL;
             PRAGMA foreign_keys=ON;
             CREATE TABLE sessions (
                 id INTEGER PRIMARY KEY,
                 start_time INTEGER NOT NULL,
                 end_time INTEGER,
                 terminal TEXT,
                 shell TEXT NOT NULL,
                 hostname TEXT NOT NULL,
                 username TEXT NOT NULL,
                 summary TEXT,
                 created_at INTEGER NOT NULL DEFAULT 0
             );
             CREATE TABLE env_snapshots (
                 id INTEGER PRIMARY KEY,
                 content_hash TEXT NOT NULL UNIQUE,
                 env_json TEXT NOT NULL,
                 created_at INTEGER NOT NULL DEFAULT 0
             );
             CREATE TABLE events (
                 id INTEGER PRIMARY KEY,
                 session_id INTEGER NOT NULL REFERENCES sessions(id),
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
                 env_snapshot_id INTEGER REFERENCES env_snapshots(id),
                 envelope_id TEXT,
                 source_kind TEXT NOT NULL DEFAULT 'shell',
                 tool_name TEXT,
                 enriched INTEGER NOT NULL DEFAULT 0,
                 redaction_count INTEGER NOT NULL DEFAULT 0,
                 archived_at INTEGER,
                 probe_tag TEXT,
                 created_at INTEGER NOT NULL DEFAULT 0
             );
             INSERT INTO sessions (id, start_time, shell, hostname, username)
                 VALUES (1, 1000, 'zsh', 'h', 'u');
             INSERT INTO events
                 (id, session_id, timestamp, command, duration_ms, cwd, hostname, shell)
                 VALUES (1, 1, 2000, 'echo hi', 5, '/tmp', 'h', 'zsh');",
        )
        .unwrap();
        conn.execute_batch(&format!("PRAGMA user_version = {};", EXPECTED_VERSION))
            .unwrap();

        drop(conn);
        let conn = open_db(&db).unwrap();
        let v: i64 = conn
            .query_row("PRAGMA user_version", [], |r| r.get(0))
            .unwrap();
        assert_eq!(v, EXPECTED_VERSION);

        let kn_exists: bool = conn
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge_nodes')",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert!(
            !kn_exists,
            "test setup: knowledge_nodes should be absent before ensure_schema"
        );

        ensure_schema(&conn).unwrap();

        for table in [
            "knowledge_nodes",
            "entities",
            "knowledge_node_events",
            "knowledge_node_agentic_sessions",
            "knowledge_node_workflow_runs",
            "workflow_annotations",
            "lessons",
        ] {
            let exists: bool = conn
                .query_row(
                    "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name=?1)",
                    [table],
                    |r| r.get(0),
                )
                .unwrap();
            assert!(
                exists,
                "ensure_schema should have created table '{}'",
                table
            );
        }

        let event_count: i64 = conn
            .query_row("SELECT COUNT(*) FROM events", [], |r| r.get(0))
            .unwrap();
        assert_eq!(event_count, 1, "ensure_schema must not touch existing rows");

        for index in [
            "idx_events_envelope_id",
            "idx_events_timestamp",
            "idx_events_session",
            "idx_events_source_kind",
            "idx_entities_type_name",
        ] {
            let exists: bool = conn
                .query_row(
                    "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='index' AND name=?1)",
                    [index],
                    |r| r.get(0),
                )
                .unwrap();
            assert!(
                exists,
                "ensure_schema should have created index '{}'",
                index
            );
        }

        ensure_schema(&conn).unwrap();
        let event_count_after: i64 = conn
            .query_row("SELECT COUNT(*) FROM events", [], |r| r.get(0))
            .unwrap();
        assert_eq!(event_count_after, 1);
    }

    #[test]
    fn test_enforce_no_fk_violations_bails_on_orphan() {
        let conn = Connection::open_in_memory().unwrap();
        conn.execute_batch(
            "PRAGMA foreign_keys = OFF;
             CREATE TABLE parent (id INTEGER PRIMARY KEY);
             CREATE TABLE child (id INTEGER PRIMARY KEY, parent_id INTEGER REFERENCES parent(id));
             INSERT INTO child VALUES (1, 999);",
        )
        .unwrap();
        let err = enforce_no_fk_violations(&conn, "v99→v100 test rebuild")
            .expect_err("orphaned FK must trigger bail");
        let msg = err.to_string();
        assert!(
            msg.contains("Foreign-key violations"),
            "error must name the failure mode: {msg}"
        );
        assert!(
            msg.contains("v99→v100 test rebuild"),
            "error must include the migration context label: {msg}"
        );
        assert!(
            msg.contains("child"),
            "error must include the offending child table: {msg}"
        );
    }

    /// This test is the golden migration test for #155 (unification 1/6).
    #[test]
    fn test_eval_verdicts_triggers_enforce_append_only() {
        let dir = tempfile::tempdir().unwrap();
        let conn = open_db(&dir.path().join("verdicts.db")).unwrap();
        conn.execute_batch(
            "INSERT INTO eval_review_runs (run_id, agent, mode, repo, base, base_sha,
                head_sha, input_sha256, started_at, finished_at, ingested_at)
             VALUES ('r1', 'a', 'm', '/r', 'main', 's', 's', 'h', 1, 2, 3);
             INSERT INTO eval_findings (finding_id, run_id, repo, path, side, line,
                severity, confidence, logged_at, ingested_at, payload_expiry)
             VALUES ('f1', 'r1', '/r', 'p', '+', 1, 'high', 'low', 1, 2, 3);
             INSERT INTO eval_verdicts (verdict_id, finding_id, verdict, note, auto,
                decided_at, ingested_at, payload_expiry)
             VALUES ('v1', 'f1', 'accepted', 'why', 0, 1, 2, 3);",
        )
        .unwrap();
        for sql in [
            "DELETE FROM eval_verdicts WHERE verdict_id = 'v1'",
            "UPDATE eval_verdicts SET verdict = 'duplicate' WHERE verdict_id = 'v1'",
            "UPDATE eval_verdicts SET note = 'edited' WHERE verdict_id = 'v1'",
            "INSERT OR REPLACE INTO eval_verdicts (verdict_id, finding_id, verdict, auto,
                decided_at, ingested_at, payload_expiry)
             VALUES ('v1', 'f1', 'duplicate', 1, 9, 9, 9)",
            "INSERT INTO eval_verdicts (verdict_id, finding_id, verdict, auto,
                decided_at, ingested_at, payload_expiry)
             VALUES ('v1', 'f1', 'duplicate', 1, 9, 9, 9) ON CONFLICT DO NOTHING",
        ] {
            let err = conn.execute(sql, []).unwrap_err().to_string();
            assert!(err.contains("eval_verdicts"), "{sql}: {err}");
        }
        conn.execute(
            "UPDATE eval_verdicts SET note = NULL WHERE verdict_id = 'v1'",
            [],
        )
        .unwrap();
        let row: (String, Option<String>) = conn
            .query_row(
                "SELECT verdict, note FROM eval_verdicts WHERE verdict_id = 'v1'",
                [],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .unwrap();
        assert_eq!(row, ("accepted".into(), None));
    }

    #[test]
    fn test_normalize_legacy_claude_session_source_health_merges_history() {
        #[derive(Debug, PartialEq, Eq)]
        struct MergedClaudeHealthRow {
            last_event_ts: Option<i64>,
            last_success_ts: Option<i64>,
            last_error_ts: Option<i64>,
            last_error_msg: Option<String>,
            consecutive_failures: i64,
            events_last_1h: i64,
            events_last_24h: i64,
            expected_min_per_hour: Option<i64>,
            probe_ok: Option<i64>,
            probe_lag_ms: Option<i64>,
            probe_last_run_ts: Option<i64>,
            last_heartbeat_ts: Option<i64>,
        }

        let dir = tempfile::tempdir().unwrap();
        let db_path = dir.path().join("test.db");
        {
            let conn = open_db(&db_path).unwrap();
            conn.execute_batch(
                "INSERT OR REPLACE INTO source_health
                    (source, last_event_ts, last_success_ts, last_error_ts, last_error_msg,
                     consecutive_failures, events_last_1h, events_last_24h, expected_min_per_hour,
                     probe_ok, probe_lag_ms, probe_last_run_ts, last_heartbeat_ts, updated_at)
                VALUES
                    ('claude-session', 1234, 1200, 1100, 'legacy error', 4, 9, 11, 6, 1, 42, 1250, 1280, 1300),
                    ('agentic-session-claude', NULL, NULL, NULL, NULL, 0, 0, 0, NULL, NULL, NULL, NULL, NULL, 1000);",
            )
            .unwrap();
        }

        let conn = open_db(&db_path).unwrap();

        let merged: MergedClaudeHealthRow = conn
            .query_row(
                "SELECT last_event_ts, last_success_ts, last_error_ts, last_error_msg,
                        consecutive_failures, events_last_1h, events_last_24h, expected_min_per_hour,
                        probe_ok, probe_lag_ms, probe_last_run_ts, last_heartbeat_ts
                   FROM source_health
                  WHERE source = 'agentic-session-claude'",
                [],
                |row| {
                    Ok(MergedClaudeHealthRow {
                        last_event_ts: row.get(0)?,
                        last_success_ts: row.get(1)?,
                        last_error_ts: row.get(2)?,
                        last_error_msg: row.get(3)?,
                        consecutive_failures: row.get(4)?,
                        events_last_1h: row.get(5)?,
                        events_last_24h: row.get(6)?,
                        expected_min_per_hour: row.get(7)?,
                        probe_ok: row.get(8)?,
                        probe_lag_ms: row.get(9)?,
                        probe_last_run_ts: row.get(10)?,
                        last_heartbeat_ts: row.get(11)?,
                    })
                },
            )
            .unwrap();
        assert_eq!(
            merged,
            MergedClaudeHealthRow {
                last_event_ts: Some(1234),
                last_success_ts: Some(1200),
                last_error_ts: Some(1100),
                last_error_msg: Some("legacy error".to_string()),
                consecutive_failures: 4,
                events_last_1h: 9,
                events_last_24h: 11,
                expected_min_per_hour: Some(6),
                probe_ok: Some(1),
                probe_lag_ms: Some(42),
                probe_last_run_ts: Some(1250),
                last_heartbeat_ts: Some(1280),
            },
            "legacy claude-session history must be preserved on the canonical row"
        );

        let legacy_exists: bool = conn
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM source_health WHERE source = 'claude-session')",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert!(
            !legacy_exists,
            "legacy claude-session row must be removed after normalization"
        );
    }

    #[test]
    fn test_normalize_claude_session_health_keeps_latest_probe_triple() {
        let dir = tempfile::tempdir().unwrap();
        let db_path = dir.path().join("test.db");
        {
            let conn = open_db(&db_path).unwrap();
            conn.execute_batch(
                "INSERT OR REPLACE INTO source_health
                    (source, expected_min_per_hour, probe_ok, probe_lag_ms, probe_last_run_ts, updated_at)
                VALUES
                    ('claude-session', NULL, 1, 10, 1000, 1000),
                    ('agentic-session-claude', NULL, 0, 99, 2000, 1500);",
            )
            .unwrap();
        }

        let conn = open_db(&db_path).unwrap();

        let triple: (Option<i64>, Option<i64>, Option<i64>) = conn
            .query_row(
                "SELECT probe_ok, probe_lag_ms, probe_last_run_ts
                   FROM source_health
                  WHERE source = 'agentic-session-claude'",
                [],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
            )
            .unwrap();
        assert_eq!(
            triple,
            (Some(0), Some(99), Some(2000)),
            "probe triple must be taken from the row with the latest probe_last_run_ts, not per-field max"
        );
    }

    #[test]
    fn test_open_db_reseeds_agentic_cursor_row_when_deleted() {
        let dir = tempfile::tempdir().unwrap();
        let db_path = dir.path().join("test.db");

        {
            let conn = open_db(&db_path).unwrap();
            let exists: bool = conn
                .query_row(
                    "SELECT EXISTS(SELECT 1 FROM source_health WHERE source = 'agentic-session-cursor')",
                    [],
                    |r| r.get(0),
                )
                .unwrap();
            assert!(exists, "first open must seed agentic-session-cursor");

            conn.execute(
                "DELETE FROM source_health WHERE source = 'agentic-session-cursor'",
                [],
            )
            .unwrap();
        }

        let conn = open_db(&db_path).unwrap();
        let exists: bool = conn
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM source_health WHERE source = 'agentic-session-cursor')",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert!(
            exists,
            "open_db must re-seed agentic-session-cursor row after deletion"
        );
    }

    #[test]
    fn test_open_db_does_not_wait_for_the_writer_lock_when_current() {
        let dir = tempfile::tempdir().unwrap();
        let db_path = dir.path().join("test.db");
        let writer = open_db(&db_path).unwrap();
        writer.execute_batch("BEGIN IMMEDIATE").unwrap();

        let start = std::time::Instant::now();
        let opened = open_db(&db_path);

        assert!(opened.is_ok(), "open_db failed: {:?}", opened.err());
        assert!(
            start.elapsed() < std::time::Duration::from_secs(2),
            "open_db waited {:?} for the writer lock",
            start.elapsed()
        );
    }

    #[test]
    fn test_open_db_reseeds_every_missing_source_health_row() {
        let dir = tempfile::tempdir().unwrap();
        let db_path = dir.path().join("test.db");
        open_db(&db_path)
            .unwrap()
            .execute("DELETE FROM source_health", [])
            .unwrap();

        let conn = open_db(&db_path).unwrap();
        for source in SEEDED_SOURCES.iter().chain(&["agentic-session-claude"]) {
            let exists: bool = conn
                .query_row(
                    "SELECT EXISTS(SELECT 1 FROM source_health WHERE source = ?1)",
                    [source],
                    |r| r.get(0),
                )
                .unwrap();
            assert!(exists, "open_db must re-seed {source}");
        }
    }
}

pub mod watchlist {
    use anyhow::Result;
    use rusqlite::{Connection, params};

    #[derive(Debug, Clone, PartialEq, Eq)]
    pub struct WatchEntry {
        pub sha: String,
        pub repo: String,
        pub created_at: i64,
        pub expires_at: i64,
        pub terminal_status: Option<String>,
        pub notified: bool,
    }

    fn from_row(r: &rusqlite::Row<'_>) -> rusqlite::Result<WatchEntry> {
        Ok(WatchEntry {
            sha: r.get(0)?,
            repo: r.get(1)?,
            created_at: r.get(2)?,
            expires_at: r.get(3)?,
            terminal_status: r.get(4)?,
            notified: r.get::<_, i32>(5)? != 0,
        })
    }

    pub fn upsert(
        conn: &Connection,
        sha: &str,
        repo: &str,
        created_at: i64,
        expires_at: i64,
    ) -> Result<()> {
        conn.execute(
            "INSERT INTO sha_watchlist (sha, repo, created_at, expires_at)
             VALUES (?1, ?2, ?3, ?4)
             ON CONFLICT(sha, repo) DO UPDATE SET expires_at = excluded.expires_at",
            params![sha, repo, created_at, expires_at],
        )?;
        Ok(())
    }

    pub fn list_active(conn: &Connection, now_ms: i64) -> Result<Vec<WatchEntry>> {
        let mut stmt = conn.prepare(
            "SELECT sha, repo, created_at, expires_at, terminal_status, notified
             FROM sha_watchlist
             WHERE expires_at > ?1 AND terminal_status IS NULL
             ORDER BY created_at DESC",
        )?;
        let rows = stmt
            .query_map([now_ms], from_row)?
            .collect::<Result<Vec<_>, _>>()?;
        Ok(rows)
    }

    pub fn mark_terminal(conn: &Connection, sha: &str, repo: &str, status: &str) -> Result<bool> {
        let n = conn.execute(
            "UPDATE sha_watchlist SET terminal_status = ?1
             WHERE sha = ?2 AND repo = ?3",
            params![status, sha, repo],
        )?;
        Ok(n > 0)
    }

    pub fn pending_notifications(conn: &Connection, now_ms: i64) -> Result<Vec<WatchEntry>> {
        let mut stmt = conn.prepare(
            "SELECT sha, repo, created_at, expires_at, terminal_status, notified
             FROM sha_watchlist
             WHERE terminal_status IN ('failure', 'cancelled')
               AND notified = 0
               AND expires_at > ?1",
        )?;
        let rows = stmt
            .query_map([now_ms], from_row)?
            .collect::<Result<Vec<_>, _>>()?;
        Ok(rows)
    }

    pub fn mark_notified(conn: &Connection, sha: &str, repo: &str) -> Result<()> {
        conn.execute(
            "UPDATE sha_watchlist SET notified = 1 WHERE sha = ?1 AND repo = ?2",
            params![sha, repo],
        )?;
        Ok(())
    }

    /// Delete watchlist rows that are expired, terminal, and already notified.
    pub fn cleanup_expired(conn: &Connection, now_ms: i64) -> Result<usize> {
        let n = conn.execute(
            "DELETE FROM sha_watchlist
             WHERE expires_at < ?1 AND terminal_status IS NOT NULL AND notified = 1",
            [now_ms],
        )?;
        Ok(n)
    }

    #[cfg(test)]
    mod tests {
        use super::*;

        fn open_test_db() -> rusqlite::Connection {
            super::super::open_memory().unwrap()
        }

        #[test]
        fn upsert_updates_expires_at_on_conflict() {
            let conn = open_test_db();
            let now = 1_000_000i64;
            upsert(&conn, "abc123", "me/repo", now, now + 600_000).unwrap();
            upsert(&conn, "abc123", "me/repo", now, now + 1_200_000).unwrap();
            let expires: i64 = conn
                .query_row(
                    "SELECT expires_at FROM sha_watchlist WHERE sha='abc123'",
                    [],
                    |r| r.get(0),
                )
                .unwrap();
            assert_eq!(
                expires,
                now + 1_200_000,
                "expires_at should be updated on conflict"
            );
            let count: i64 = conn
                .query_row("SELECT count(*) FROM sha_watchlist", [], |r| r.get(0))
                .unwrap();
            assert_eq!(count, 1, "should remain one row");
        }

        #[test]
        fn list_active_returns_non_expired_non_terminal_entries() {
            let conn = open_test_db();
            let now = 1_000_000i64;
            let future = now + 3_600_000;
            let past = now - 1;
            upsert(&conn, "sha_live", "me/repo", now, future).unwrap();
            upsert(&conn, "sha_expired", "me/repo", now, past).unwrap();
            upsert(&conn, "sha_done", "me/repo", now, future).unwrap();
            mark_terminal(&conn, "sha_done", "me/repo", "success").unwrap();

            let active = list_active(&conn, now).unwrap();
            assert_eq!(active.len(), 1);
            assert_eq!(active[0].sha, "sha_live");
            assert_eq!(active[0].repo, "me/repo");
            assert_eq!(active[0].terminal_status, None);
            assert!(!active[0].notified);
        }

        #[test]
        fn mark_terminal_returns_true_when_row_exists() {
            let conn = open_test_db();
            let now = 1_000_000i64;
            upsert(&conn, "sha_x", "me/repo", now, now + 9999).unwrap();
            let updated = mark_terminal(&conn, "sha_x", "me/repo", "success").unwrap();
            assert!(updated, "should return true when a row is updated");
            let status: Option<String> = conn
                .query_row(
                    "SELECT terminal_status FROM sha_watchlist WHERE sha='sha_x'",
                    [],
                    |r| r.get(0),
                )
                .unwrap();
            assert_eq!(status.as_deref(), Some("success"));
        }

        #[test]
        fn pending_notifications_returns_unnotified_failures_and_cancellations() {
            let conn = open_test_db();
            let now = 1_000_000i64;
            let ttl = now + 9999;
            upsert(&conn, "sha_fail", "me/repo", now, ttl).unwrap();
            upsert(&conn, "sha_cancel", "me/repo", now, ttl).unwrap();
            upsert(&conn, "sha_success", "me/repo", now, ttl).unwrap();
            upsert(&conn, "sha_pending", "me/repo", now, ttl).unwrap();
            mark_terminal(&conn, "sha_fail", "me/repo", "failure").unwrap();
            mark_terminal(&conn, "sha_cancel", "me/repo", "cancelled").unwrap();
            mark_terminal(&conn, "sha_success", "me/repo", "success").unwrap();
            let pending = pending_notifications(&conn, now + 1).unwrap();
            assert_eq!(pending.len(), 2);
            let shas: Vec<&str> = pending.iter().map(|e| e.sha.as_str()).collect();
            assert!(shas.contains(&"sha_fail"));
            assert!(shas.contains(&"sha_cancel"));
            assert!(pending_notifications(&conn, ttl + 1).unwrap().is_empty());
        }

        #[test]
        fn pending_notifications_excludes_already_notified() {
            let conn = open_test_db();
            let now = 1_000_000i64;
            let ttl = now + 9999;
            upsert(&conn, "sha_a", "me/repo", now, ttl).unwrap();
            upsert(&conn, "sha_b", "me/repo", now, ttl).unwrap();
            mark_terminal(&conn, "sha_a", "me/repo", "failure").unwrap();
            mark_terminal(&conn, "sha_b", "me/repo", "failure").unwrap();
            mark_notified(&conn, "sha_a", "me/repo").unwrap();
            assert_eq!(
                conn.query_row(
                    "SELECT notified FROM sha_watchlist WHERE sha='sha_a'",
                    [],
                    |r| r.get::<_, i32>(0)
                )
                .unwrap(),
                1
            );
            let pending = pending_notifications(&conn, now + 1).unwrap();
            assert_eq!(pending.len(), 1);
            assert_eq!(pending[0].sha, "sha_b");
        }
    }
}

pub mod workflow_store {
    use anyhow::Result;
    use rusqlite::{Connection, params};

    use crate::gh_annotations::parse as parse_annotation;

    /// Workflow run fields used for storage upserts.
    pub struct RunRow<'a> {
        pub id: i64,
        pub repo: &'a str,
        pub head_sha: &'a str,
        pub head_branch: Option<&'a str>,
        pub event: &'a str,
        pub status: &'a str,
        pub conclusion: Option<&'a str>,
        pub started_at: Option<i64>,
        pub completed_at: Option<i64>,
        pub html_url: &'a str,
        pub actor: Option<&'a str>,
        pub raw_json: &'a str,
    }

    pub fn upsert_run(conn: &Connection, run: &RunRow<'_>, now_ms: i64) -> Result<()> {
        conn.execute(
            "INSERT INTO workflow_runs
                (id, repo, head_sha, head_branch, event, status, conclusion,
                 started_at, completed_at, html_url, actor, raw_json,
                 first_seen_at, last_seen_at)
             VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11,?12,?13,?13)
             ON CONFLICT(id) DO UPDATE SET
                status=excluded.status, conclusion=excluded.conclusion,
                completed_at=excluded.completed_at, last_seen_at=excluded.last_seen_at,
                raw_json=excluded.raw_json",
            params![
                run.id,
                run.repo,
                run.head_sha,
                run.head_branch,
                run.event,
                run.status,
                run.conclusion,
                run.started_at,
                run.completed_at,
                run.html_url,
                run.actor,
                run.raw_json,
                now_ms,
            ],
        )?;
        Ok(())
    }

    /// Workflow job fields used for storage upserts.
    pub struct JobRow<'a> {
        pub id: i64,
        pub run_id: i64,
        pub name: &'a str,
        pub status: &'a str,
        pub conclusion: Option<&'a str>,
        pub started_at: Option<i64>,
        pub completed_at: Option<i64>,
        pub runner_name: Option<&'a str>,
        pub raw_json: &'a str,
    }

    pub fn upsert_job(conn: &Connection, job: &JobRow<'_>) -> Result<()> {
        conn.execute(
            "INSERT INTO workflow_jobs
                (id, run_id, name, status, conclusion, started_at, completed_at,
                 runner_name, raw_json)
             VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9)
             ON CONFLICT(id) DO UPDATE SET
                status=excluded.status, conclusion=excluded.conclusion,
                completed_at=excluded.completed_at, raw_json=excluded.raw_json",
            params![
                job.id,
                job.run_id,
                job.name,
                job.status,
                job.conclusion,
                job.started_at,
                job.completed_at,
                job.runner_name,
                job.raw_json,
            ],
        )?;
        Ok(())
    }

    pub fn insert_annotation(
        conn: &Connection,
        job_id: i64,
        job_name: &str,
        level: &str,
        message: &str,
        path: Option<&str>,
        start_line: Option<i64>,
    ) -> Result<()> {
        let parsed = parse_annotation(job_name, message);
        conn.execute(
            "INSERT INTO workflow_annotations
                (job_id, level, tool, rule_id, path, start_line, message)
             VALUES (?1,?2,?3,?4,?5,?6,?7)",
            params![
                job_id,
                level,
                parsed.tool,
                parsed.rule_id,
                path,
                start_line,
                message,
            ],
        )?;
        Ok(())
    }

    pub fn insert_log_excerpt(
        conn: &Connection,
        job_id: i64,
        step_name: Option<&str>,
        excerpt: &str,
        truncated: bool,
    ) -> Result<()> {
        conn.execute(
            "INSERT INTO workflow_log_excerpts (job_id, step_name, excerpt, truncated)
             VALUES (?1,?2,?3,?4)",
            params![job_id, step_name, excerpt, truncated as i32],
        )?;
        Ok(())
    }

    pub fn enqueue_enrichment(conn: &Connection, run_id: i64, now_ms: i64) -> Result<()> {
        conn.execute(
            "INSERT INTO workflow_enrichment_queue (run_id, enqueued_at, updated_at)
             VALUES (?1, ?2, ?2)
             ON CONFLICT(run_id) DO NOTHING",
            params![run_id, now_ms],
        )?;
        Ok(())
    }
}
