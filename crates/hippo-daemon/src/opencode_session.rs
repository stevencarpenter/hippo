//! Opencode session poller — live ingestion from opencode's SQLite DB.
//!
//! Polls `~/.local/share/opencode/opencode.db` for new/updated sessions.
//! Writes session records into `agentic_sessions` and updates `source_health`
//! so the watchdog can evaluate freshness invariants. Each upsert is
//! transactional; it (re-)enqueues a row in `agentic_enrichment_queue` for the
//! brain to consume only when the session's enrichable content has genuinely
//! changed (the `decide_enqueue` content-hash gate shared with the codex/cursor
//! pollers), so re-reading an unchanged finished session never mints a
//! duplicate knowledge node.

use anyhow::{Context, Result};
use hippo_core::agentic::render_command;
use hippo_core::config::HippoConfig;
use hippo_core::redaction::RedactionEngine;
use rusqlite::{OptionalExtension, params};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::collections::{HashMap, HashSet};
use std::path::Path;
use tracing::{debug, error, info, warn};

/// Parsed opencode `session` row.
#[derive(Debug, Clone)]
struct OpencodeSession {
    id: String,
    slug: String,
    title: String,
    directory: String,
    parent_id: Option<String>,
    agent: Option<String>,
    model: Option<String>,
    time_created: i64,
    time_updated: i64,
    summary_additions: Option<i64>,
    summary_deletions: Option<i64>,
    summary_files: Option<i64>,
    summary_diffs: Option<String>,
    context: OpencodeContext,
}

#[derive(Debug, Clone, Default)]
struct OpencodeContext {
    user_prompts: Vec<String>,
    assistant_texts: Vec<String>,
    tool_calls: Vec<String>,
    files_touched: Vec<String>,
    message_count: i64,
    token_count: i64,
}

fn read_new_sessions(
    conn: &rusqlite::Connection,
    known_end_times: &HashMap<String, i64>,
) -> Result<Vec<OpencodeSession>> {
    let sql = "SELECT id, slug, title, directory, parent_id, agent, model,
                time_created, time_updated,
                summary_additions, summary_deletions, summary_files,
                summary_diffs
         FROM session
         ORDER BY time_updated ASC, id ASC";
    let mut stmt = conn.prepare(sql)?;
    let sessions = stmt
        .query_map([], |row| {
            Ok(OpencodeSession {
                id: row.get(0)?,
                slug: row.get(1)?,
                title: row.get(2)?,
                directory: row.get(3)?,
                parent_id: row.get(4)?,
                agent: row.get(5)?,
                model: row.get(6)?,
                time_created: row.get(7)?,
                time_updated: row.get(8)?,
                summary_additions: row.get(9)?,
                summary_deletions: row.get(10)?,
                summary_files: row.get(11)?,
                summary_diffs: row.get(12)?,
                context: OpencodeContext::default(),
            })
        })?
        .collect::<std::result::Result<Vec<_>, _>>()?;

    Ok(sessions
        .into_iter()
        .filter(|s| match known_end_times.get(&s.id) {
            None => true,
            Some(stored_end_time) => s.time_updated > *stored_end_time,
        })
        .collect())
}

/// Map of opencode `session_id` → the `end_time` (last successfully ingested
/// `time_updated`) Hippo has stored for it. This is the per-session watermark:
/// a known session is re-read only when the source's `time_updated` exceeds the
/// value already persisted, so a failed upsert (which leaves `end_time` behind)
/// is naturally retried and an unchanged session is never re-read.
fn read_known_opencode_session_end_times(
    conn: &rusqlite::Connection,
) -> Result<HashMap<String, i64>> {
    let mut stmt = conn
        .prepare("SELECT session_id, end_time FROM agentic_sessions WHERE harness = 'opencode'")?;
    stmt.query_map([], |row| {
        Ok((row.get::<_, String>(0)?, row.get::<_, i64>(1)?))
    })?
    .collect::<std::result::Result<HashMap<_, _>, _>>()
    .map_err(Into::into)
}

/// opencode `session_id`s whose enrichment-queue row is currently `processing`
/// — the brain has claimed them. A content update that arrives while a session
/// is being enriched must be deferred: `upsert_session`'s queue re-pend is
/// guarded by `WHERE status != 'processing'` and would no-op, so advancing the
/// per-session watermark (`end_time`) now would strand the new content (once the
/// brain sets the row to `done`, `time_updated == end_time` and it is never
/// re-selected). Deferring leaves the watermark behind so the next tick retries
/// the session after the brain releases the row. The deferral is bounded by the
/// brain's stale-lock reaper: if a worker crashes mid-enrichment the row stays
/// `processing`, but the reaper eventually flips an abandoned claim back to
/// `pending`/`failed`, after which the poller re-selects the session normally.
fn read_processing_opencode_session_ids(conn: &rusqlite::Connection) -> Result<HashSet<String>> {
    let mut stmt = conn.prepare(
        "SELECT s.session_id FROM agentic_enrichment_queue q
         JOIN agentic_sessions s ON q.session_id = s.id
         WHERE s.harness = 'opencode' AND q.status = 'processing'",
    )?;
    stmt.query_map([], |row| row.get::<_, String>(0))?
        .collect::<std::result::Result<HashSet<_>, _>>()
        .map_err(Into::into)
}

fn opencode_table_exists(conn: &rusqlite::Connection, table_name: &str) -> Result<bool> {
    Ok(conn.query_row(
        "SELECT EXISTS(
            SELECT 1 FROM sqlite_master
            WHERE type = 'table' AND name = ?1
        )",
        params![table_name],
        |row| row.get(0),
    )?)
}

fn trunc(s: &str, max_chars: usize) -> String {
    s.chars().take(max_chars).collect()
}

fn first_non_empty_str<'a>(value: &'a Value, keys: &[&str]) -> Option<&'a str> {
    keys.iter()
        .find_map(|key| value.get(*key).and_then(Value::as_str))
        .filter(|s| !s.trim().is_empty())
}

fn tokens_from_value(value: &Value) -> i64 {
    match value {
        Value::Number(n) => n.as_i64().unwrap_or(0),
        Value::Object(obj) => {
            if let Some(total) = obj.get("total").and_then(Value::as_i64) {
                return total;
            }
            obj.values().map(tokens_from_value).sum()
        }
        _ => 0,
    }
}

fn push_redacted(
    target: &mut Vec<String>,
    text: &str,
    max_chars: usize,
    redaction: &RedactionEngine,
) {
    let redacted = redaction.redact(&trunc(text.trim(), max_chars)).text;
    if !redacted.is_empty() && !target.contains(&redacted) {
        target.push(redacted);
    }
}

fn summarize_tool(tool: &str, part: &Value, redaction: &RedactionEngine) -> String {
    let input = part
        .pointer("/state/input")
        .or_else(|| part.get("input"))
        .unwrap_or(&Value::Null);
    let rendered = render_command(tool, input);
    let mut summary = if rendered == tool {
        first_non_empty_str(
            input,
            &[
                "command",
                "cmd",
                "filePath",
                "file_path",
                "path",
                "query",
                "pattern",
                "description",
            ],
        )
        .map(ToOwned::to_owned)
        .unwrap_or_else(|| tool.to_string())
    } else {
        rendered
    };

    if let Some(output) = part.pointer("/state/output").and_then(Value::as_str) {
        let first_line = output.lines().find(|line| !line.trim().is_empty());
        if let Some(first_line) = first_line {
            summary.push_str(" -> ");
            summary.push_str(&trunc(first_line, 120));
        }
    }

    redaction.redact(&trunc(&summary, 300)).text
}

fn extract_patch_files(part: &Value) -> Vec<String> {
    let Some(files) = part.get("files").and_then(Value::as_array) else {
        return Vec::new();
    };
    files
        .iter()
        .filter_map(|file| {
            file.as_str()
                .or_else(|| first_non_empty_str(file, &["path", "name"]))
        })
        .filter(|path| !path.trim().is_empty())
        .map(|path| trunc(path, 240))
        .collect()
}

fn read_session_context(
    conn: &rusqlite::Connection,
    session_id: &str,
    redaction: &RedactionEngine,
) -> Result<OpencodeContext> {
    let mut context = OpencodeContext::default();

    if opencode_table_exists(conn, "message")? {
        let mut stmt = conn.prepare(
            "SELECT data
             FROM message
             WHERE session_id = ?1
             ORDER BY time_created ASC, id ASC",
        )?;
        let rows = stmt.query_map(params![session_id], |row| row.get::<_, String>(0))?;
        for row in rows {
            let data = row?;
            let Ok(value) = serde_json::from_str::<Value>(&data) else {
                continue;
            };
            context.message_count += 1;
            if let Some(tokens) = value.get("tokens") {
                context.token_count += tokens_from_value(tokens);
            }
        }
    }

    if !opencode_table_exists(conn, "part")? {
        return Ok(context);
    }
    let count_step_finish_tokens = context.token_count == 0;

    let has_message_table = opencode_table_exists(conn, "message")?;
    let sql = if has_message_table {
        "SELECT COALESCE(m.data, '{}'), p.data
         FROM part p
         LEFT JOIN message m ON m.id = p.message_id
         WHERE p.session_id = ?1
         ORDER BY p.time_created ASC, p.id ASC"
    } else {
        "SELECT '{}', p.data
         FROM part p
         WHERE p.session_id = ?1
         ORDER BY p.time_created ASC, p.id ASC"
    };
    let mut stmt = conn.prepare(sql)?;
    let rows = stmt.query_map(params![session_id], |row| {
        Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?))
    })?;

    for row in rows {
        let (message_data, part_data) = row?;
        let message_value = serde_json::from_str::<Value>(&message_data).unwrap_or(Value::Null);
        let part_value = serde_json::from_str::<Value>(&part_data).unwrap_or(Value::Null);
        let role = message_value
            .get("role")
            .and_then(Value::as_str)
            .unwrap_or("");
        let part_type = part_value.get("type").and_then(Value::as_str).unwrap_or("");

        match part_type {
            "text" => {
                if let Some(text) = part_value.get("text").and_then(Value::as_str) {
                    if role == "user" {
                        push_redacted(&mut context.user_prompts, text, 500, redaction);
                    } else if role == "assistant" {
                        push_redacted(&mut context.assistant_texts, text, 300, redaction);
                    }
                }
            }
            "tool" => {
                let tool = part_value
                    .get("tool")
                    .and_then(Value::as_str)
                    .unwrap_or("tool");
                let summary = summarize_tool(tool, &part_value, redaction);
                if !summary.is_empty() {
                    let line = format!("{tool}: {summary}");
                    if !context.tool_calls.contains(&line) {
                        context.tool_calls.push(line);
                    }
                }
            }
            "patch" => {
                for file in extract_patch_files(&part_value) {
                    if !context.files_touched.contains(&file) {
                        context.files_touched.push(file);
                    }
                }
            }
            "file" => {
                if let Some(path) = first_non_empty_str(&part_value, &["path", "filename", "name"])
                    && !context.files_touched.iter().any(|file| file == path)
                {
                    context.files_touched.push(trunc(path, 240));
                }
            }
            "step-finish" => {
                if count_step_finish_tokens && let Some(tokens) = part_value.get("tokens") {
                    context.token_count += tokens_from_value(tokens);
                }
            }
            _ => {}
        }
    }

    Ok(context)
}

/// Build the prompt text that lands in `agentic_sessions.summary_text` and is
/// later passed verbatim to the LLM by the brain's enrichment loop. Mirrors
/// the brain's `build_opencode_enrichment_prompt` shape so the prompt has
/// real content the model can reason about (not the cwd path).
fn build_summary_text(s: &OpencodeSession) -> String {
    let mut lines = Vec::new();
    lines.push(format!(
        "Opencode session (project: {}, slug: {})",
        s.directory, s.slug
    ));
    if !s.title.is_empty() {
        lines.push(format!("Title: {}", s.title));
    }
    if let Some(agent) = s.agent.as_deref().filter(|a| !a.is_empty()) {
        lines.push(format!("Agent: {}", agent));
    }
    if let Some(model) = s.model.as_deref().filter(|m| !m.is_empty()) {
        lines.push(format!("Model: {}", model));
    }
    let adds = s.summary_additions.unwrap_or(0);
    let dels = s.summary_deletions.unwrap_or(0);
    let files = s.summary_files.unwrap_or(0);
    if adds > 0 || dels > 0 || files > 0 {
        lines.push(format!(
            "Snapshot diffs: +{}/-{} lines, {} files",
            adds, dels, files
        ));
    }
    if !s.context.user_prompts.is_empty() {
        lines.push("User requests:".to_string());
        for (idx, prompt) in s.context.user_prompts.iter().take(20).enumerate() {
            lines.push(format!("  {}. \"{}\"", idx + 1, prompt));
        }
    }
    if !s.context.tool_calls.is_empty() {
        lines.push("Work performed:".to_string());
        for tool in s.context.tool_calls.iter().take(40) {
            lines.push(format!("  - {tool}"));
        }
    }
    if !s.context.files_touched.is_empty() {
        lines.push("Files touched:".to_string());
        for path in s.context.files_touched.iter().take(40) {
            lines.push(format!("  - {path}"));
        }
    }
    if !s.context.assistant_texts.is_empty() {
        lines.push("Assistant excerpts:".to_string());
        for text in s.context.assistant_texts.iter().take(10) {
            lines.push(format!("  - \"{text}\""));
        }
    }
    lines.join("\n")
}

/// SHA256 (lowercase hex) of enrichment-relevant content. Like
/// `codex_session::compute_content_hash` / `cursor_session::compute_content_hash`
/// it covers tool_calls | user_prompts | assistant_texts — but opencode's
/// enrichment prompt (`build_opencode_enrichment_prompt`) ALSO renders the diff
/// stats, diff text, and files touched, so those must be in the hash too.
/// Otherwise a file-only/diff-only change advances `time_updated` (and is stored)
/// without changing the hash, and `decide_enqueue` would wrongly skip re-enriching
/// it — a coverage miss. `summary_text` is intentionally NOT part of the hash.
fn compute_content_hash(s: &OpencodeSession) -> String {
    let tool_calls_json =
        serde_json::to_string(&s.context.tool_calls).unwrap_or_else(|_| "[]".into());
    let user_prompts_json =
        serde_json::to_string(&s.context.user_prompts).unwrap_or_else(|_| "[]".into());
    let assistant_text = s.context.assistant_texts.join("\n");
    let files_json =
        serde_json::to_string(&s.context.files_touched).unwrap_or_else(|_| "[]".into());
    let mut hasher = Sha256::new();
    hasher.update(tool_calls_json.as_bytes());
    hasher.update(b"|");
    hasher.update(user_prompts_json.as_bytes());
    hasher.update(b"|");
    hasher.update(assistant_text.as_bytes());
    hasher.update(b"|");
    hasher.update(s.summary_additions.unwrap_or(0).to_le_bytes());
    hasher.update(s.summary_deletions.unwrap_or(0).to_le_bytes());
    hasher.update(s.summary_files.unwrap_or(0).to_le_bytes());
    hasher.update(b"|");
    hasher.update(s.summary_diffs.as_deref().unwrap_or("").as_bytes());
    hasher.update(b"|");
    hasher.update(files_json.as_bytes());
    hasher
        .finalize()
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect()
}

/// Decide whether a just-upserted session should be (re-)enqueued for
/// enrichment. Direct port of `codex_session::decide_enqueue` — opencode shares
/// `agentic_enrichment_queue` with the other agentic sources, so it must share
/// the same content-hash re-enrichment gate. Without it, any tick that
/// re-upserts a session whose `time_updated` advanced (even with byte-identical
/// enrichable content — e.g. a `step-finish`-only change, or the per-session
/// watermark re-reading the same content) would re-pend a `done` row and the
/// brain would mint a duplicate knowledge node.
fn decide_enqueue(
    was_insert: bool,
    current_hash: &str,
    prior_last_enriched_hash: Option<&str>,
    prior_queue_status: Option<&str>,
) -> bool {
    if was_insert {
        return true;
    }
    if prior_queue_status == Some("processing") {
        return false;
    }
    if prior_last_enriched_hash == Some(current_hash) {
        return false;
    }
    true
}

fn redact_session_metadata(session: &mut OpencodeSession, redaction: &RedactionEngine) {
    fn redact_json(value: &mut Value, redaction: &RedactionEngine) {
        match value {
            Value::String(text) => *text = redaction.redact(text).text,
            Value::Array(values) => values.iter_mut().for_each(|v| redact_json(v, redaction)),
            Value::Object(values) => values.values_mut().for_each(|v| redact_json(v, redaction)),
            _ => {}
        }
    }
    session.title = redaction.redact(&session.title).text;
    session.slug = redaction.redact(&session.slug).text;
    if let Some(raw) = &session.summary_diffs {
        let mut value = serde_json::from_str(raw).unwrap_or_else(|_| Value::String(raw.clone()));
        redact_json(&mut value, redaction);
        session.summary_diffs = Some(value.to_string());
    }
}

fn upsert_session(conn: &rusqlite::Connection, s: &OpencodeSession) -> Result<()> {
    let now = chrono::Utc::now().timestamp_millis();
    let diff_text = s.summary_diffs.as_deref().unwrap_or("null").to_string();
    let commit_json = "[]".to_string();
    let summary_text = build_summary_text(s);
    let content_hash = compute_content_hash(s);

    let tx = conn.unchecked_transaction()?;

    #[allow(clippy::type_complexity)]
    let prior: Option<(i64, Option<String>, Option<String>)> = tx
        .query_row(
            "SELECT s.id, s.last_enriched_content_hash, q.status
             FROM agentic_sessions s
             LEFT JOIN agentic_enrichment_queue q ON q.session_id = s.id
             WHERE s.session_id = ?1
               AND s.harness = 'opencode'
               AND s.segment_index = 0",
            params![&s.id],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
        )
        .optional()?;
    let was_insert = prior.is_none();
    let prior_last_enriched_hash = prior.as_ref().and_then(|(_, h, _)| h.as_deref());
    let prior_queue_status = prior.as_ref().and_then(|(_, _, s)| s.as_deref());

    tx.execute(
        "INSERT INTO agentic_sessions
            (session_id, harness, segment_index, model, agent, project_dir, cwd, slug, title,
             parent_session_id, summary_text, source_file, snapshot_diffs_json,
             commit_messages_json, message_count, token_count, start_time, end_time,
             content_hash, created_at)
         VALUES (?1, 'opencode', 0, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, '', ?10, ?11, ?12, ?13, ?14, ?15, ?16, ?17)
         ON CONFLICT(session_id, harness, segment_index) DO UPDATE SET
            model              = excluded.model,
            agent              = excluded.agent,
            title              = excluded.title,
            slug               = excluded.slug,
            summary_text       = excluded.summary_text,
            snapshot_diffs_json = excluded.snapshot_diffs_json,
            commit_messages_json = excluded.commit_messages_json,
            message_count      = excluded.message_count,
            token_count        = excluded.token_count,
            end_time           = excluded.end_time,
            content_hash       = excluded.content_hash",
        params![
            &s.id,
            s.model.as_deref().unwrap_or(""),
            s.agent.as_deref().unwrap_or(""),
            &s.directory,
            &s.directory,
            &s.slug,
            &s.title,
            s.parent_id.as_deref(),
            summary_text,
            diff_text,
            commit_json,
            s.context.message_count,
            s.context.token_count,
            s.time_created,
            s.time_updated,
            content_hash,
            now,
        ],
    )?;

    let agentic_session_id: i64 = match prior.as_ref() {
        Some((id, _, _)) => *id,
        None => tx.query_row(
            "SELECT id FROM agentic_sessions
             WHERE session_id = ?1 AND harness = 'opencode' AND segment_index = 0",
            params![&s.id],
            |r| r.get(0),
        )?,
    };

    if decide_enqueue(
        was_insert,
        &content_hash,
        prior_last_enriched_hash,
        prior_queue_status,
    ) {
        tx.execute(
            "INSERT INTO agentic_enrichment_queue
                 (session_id, status, retry_count, error_message, enqueued_at, updated_at)
             VALUES (?1, 'pending', 0, NULL, ?2, ?2)
             ON CONFLICT(session_id) DO UPDATE SET
                 status        = 'pending',
                 retry_count   = 0,
                 error_message = NULL,
                 updated_at    = excluded.updated_at
             WHERE agentic_enrichment_queue.status != 'processing'",
            params![agentic_session_id, now],
        )?;
    }

    tx.execute(
        "UPDATE source_health
         SET last_event_ts        = MAX(COALESCE(last_event_ts, 0), ?1),
             last_success_ts      = ?2,
             consecutive_failures = 0,
             updated_at           = ?2
         WHERE source = 'agentic-session-opencode'",
        params![s.time_updated, now],
    )?;

    tx.commit()?;
    Ok(())
}

/// Record a failed upsert for the watchdog. Mirrors `daemon.rs::flush_events`
/// error path so I-11 (`consecutive_failures > 3` against
/// `agentic-session-opencode`) can actually fire when the poller is broken.
fn record_upsert_error(conn: &rusqlite::Connection, err: &anyhow::Error) {
    let now = chrono::Utc::now().timestamp_millis();
    let err_msg = format!("{err:#}");
    if let Err(e) = conn.execute(
        "UPDATE source_health
         SET last_error_ts        = ?1,
             last_error_msg       = ?2,
             consecutive_failures = consecutive_failures + 1,
             updated_at           = ?1
         WHERE source = 'agentic-session-opencode'",
        params![now, err_msg],
    ) {
        warn!("source_health error update failed: {e}");
    }
}

/// Sessions whose `time_updated` falls in `[min_updated, max_updated]`.
pub(crate) fn sessions_in_probe_window(
    db_path: &Path,
    min_updated: i64,
    max_updated: i64,
) -> Result<Vec<(String, i64)>> {
    let conn = open_opencode_db(db_path)?;
    let mut stmt = conn.prepare(
        "SELECT id, time_updated FROM session
         WHERE time_updated >= ?1 AND time_updated <= ?2
         ORDER BY time_updated ASC",
    )?;
    let rows = stmt.query_map(rusqlite::params![min_updated, max_updated], |row| {
        Ok((row.get::<_, String>(0)?, row.get::<_, i64>(1)?))
    })?;
    rows.collect::<Result<Vec<_>, _>>().map_err(Into::into)
}

fn open_opencode_db(db_path: &Path) -> Result<rusqlite::Connection> {
    // Read-only open of opencode's own DB. Do NOT set journal_mode here —
    // the WAL pragma requires write access to the DB header and would fail
    // with SQLITE_READONLY. opencode manages its own journaling; we are only
    // a reader.
    let conn = rusqlite::Connection::open_with_flags(
        db_path,
        rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY | rusqlite::OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )
    .with_context(|| format!("failed to open opencode DB at {}", db_path.display()))?;

    conn.pragma_update(None, "busy_timeout", "5000")
        .context("failed to set busy_timeout=5000")?;
    conn.pragma_update(None, "foreign_keys", "ON")
        .context("failed to set foreign_keys=ON")?;

    Ok(conn)
}

/// Poll one tick of opencode data. The caller (a launchd-scheduled oneshot)
/// owns scheduling; this function is a single read+upsert cycle.
pub fn poll_tick(config: &HippoConfig) -> Result<usize> {
    if !config.opencode.enabled {
        debug!("opencode poll disabled by config");
        return Ok(0);
    }

    let db_path = &config.opencode.db_path;
    if !db_path.exists() {
        debug!("opencode DB not found at {}", db_path.display());
        return Ok(0);
    }

    let oc_conn = match open_opencode_db(db_path) {
        Ok(c) => c,
        Err(e) => {
            warn!("Failed to open opencode DB: {e:#}");
            return Ok(0);
        }
    };

    let hippo_db_path = config.db_path();
    let hippo_conn = match hippo_core::storage::open_db(&hippo_db_path) {
        Ok(c) => c,
        Err(e) => {
            warn!("Failed to open Hippo DB: {e:#}");
            return Ok(0);
        }
    };

    let known_end_times = read_known_opencode_session_end_times(&hippo_conn)?;
    let processing_ids = read_processing_opencode_session_ids(&hippo_conn)?;

    let mut new_sessions = read_new_sessions(&oc_conn, &known_end_times)?;
    let before = new_sessions.len();
    new_sessions.retain(|s| !processing_ids.contains(&s.id));
    let deferred = before - new_sessions.len();
    if deferred > 0 {
        debug!(
            deferred,
            "deferred opencode sessions under active enrichment"
        );
    }
    if new_sessions.is_empty() {
        return Ok(0);
    }
    let redaction = crate::load_redaction_engine(config);
    for session in &mut new_sessions {
        redact_session_metadata(session, &redaction);
        match read_session_context(&oc_conn, &session.id, &redaction) {
            Ok(context) => session.context = context,
            Err(e) => warn!(id = %session.id, "opencode context read failed: {e:#}"),
        }
    }

    let mut events_sent = 0usize;
    let mut errors_sent = 0usize;

    for session in &new_sessions {
        debug!(id = %session.id, slug = %session.slug, "processing opencode session");

        match upsert_session(&hippo_conn, session) {
            Ok(()) => events_sent += 1,
            Err(e) => {
                error!(%e, id = %session.id, "Failed to write session to Hippo DB");
                errors_sent += 1;
                record_upsert_error(&hippo_conn, &e);
            }
        }
    }

    info!(events_sent, errors_sent, "opencode tick: completed");

    Ok(events_sent)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sample_session() -> OpencodeSession {
        OpencodeSession {
            id: "s1".into(),
            slug: "proj".into(),
            title: "Fix the bug".into(),
            directory: "/work/proj".into(),
            parent_id: None,
            agent: Some("build".into()),
            model: Some("qwen".into()),
            time_created: 1_775_634_000_000,
            time_updated: 1_775_634_500_000,
            summary_additions: Some(1),
            summary_deletions: Some(0),
            summary_files: Some(1),
            summary_diffs: None,
            context: OpencodeContext {
                user_prompts: vec!["fix the bug".into()],
                assistant_texts: vec!["done".into()],
                tool_calls: vec!["shell: cargo test".into()],
                files_touched: vec!["src/main.rs".into()],
                message_count: 3,
                token_count: 42,
            },
        }
    }

    #[test]
    fn redacted_metadata_and_changed_content_are_persisted_and_enqueued() {
        let tmp = tempfile::tempdir().unwrap();
        let conn = hippo_core::storage::open_db(&tmp.path().join("hippo.db")).unwrap();
        let mut session = sample_session();
        let secret = format!("ghp_{}", "A".repeat(36));
        session.title = format!("fix {secret}");
        session.slug = secret.clone();
        session.summary_diffs = Some(
            serde_json::json!([{
                "before": secret, "after": ["safe", secret], "additions": 2
            }])
            .to_string(),
        );
        redact_session_metadata(&mut session, &RedactionEngine::builtin());
        upsert_session(&conn, &session).unwrap();
        let (title, slug, summary, diffs): (String, String, String, String) = conn
            .query_row(
                "SELECT title, slug, summary_text, snapshot_diffs_json FROM agentic_sessions",
                [],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
            )
            .unwrap();
        for text in [title, slug, summary, diffs.clone()] {
            assert!(!text.contains(&secret));
        }
        let parsed: Value = serde_json::from_str(&diffs).unwrap();
        assert_eq!(parsed[0]["additions"], 2);
        assert_eq!(parsed[0]["after"][0], "safe");
        assert_eq!(parsed[0]["after"][1], "[REDACTED]");
        conn.execute_batch(
            "UPDATE agentic_sessions SET last_enriched_content_hash=content_hash, enriched=1;
            UPDATE agentic_enrichment_queue SET status='done';",
        )
        .unwrap();
        session
            .context
            .user_prompts
            .push("new final request".into());
        session.time_updated += 1;
        upsert_session(&conn, &session).unwrap();
        let status: String = conn
            .query_row("SELECT status FROM agentic_enrichment_queue", [], |r| {
                r.get(0)
            })
            .unwrap();
        assert_eq!(status, "pending");
    }

    #[test]
    fn content_hash_is_stable_and_changes_with_content() {
        let a = compute_content_hash(&sample_session());
        let b = compute_content_hash(&sample_session());
        assert_eq!(a, b);
        let mut changed = sample_session();
        changed.context.user_prompts = vec!["different".into()];
        assert_ne!(a, compute_content_hash(&changed));
        assert_eq!(a.len(), 64);

        let mut metadata_only = sample_session();
        metadata_only.title = "totally different title".into();
        metadata_only.model = Some("other-model".into());
        assert_eq!(
            a,
            compute_content_hash(&metadata_only),
            "metadata fields (title/model) must not perturb the content hash"
        );

        let mut diff_changed = sample_session();
        diff_changed.summary_additions = Some(999);
        assert_ne!(
            a,
            compute_content_hash(&diff_changed),
            "diff stats must perturb the content hash"
        );
        let mut files_changed = sample_session();
        files_changed.context.files_touched = vec!["src/new_file.rs".into()];
        assert_ne!(
            a,
            compute_content_hash(&files_changed),
            "files touched must perturb the content hash"
        );
    }

    #[test]
    fn decide_enqueue_gates_on_content_change() {
        assert!(decide_enqueue(true, "h1", None, None));
        assert!(!decide_enqueue(false, "h1", None, Some("processing")));
        assert!(!decide_enqueue(false, "h1", Some("h1"), Some("done")));
        assert!(decide_enqueue(false, "h2", Some("h1"), Some("done")));
        assert!(decide_enqueue(false, "h2", Some("h1"), None));
    }
}
