use rusqlite::{Connection, params};
use tempfile::TempDir;

use hippo_core::config::HippoConfig;

fn init_opencode_db(path: &std::path::Path) -> Connection {
    let conn = Connection::open(path).unwrap();
    conn.execute_batch(
        "CREATE TABLE session (
            id              TEXT PRIMARY KEY,
            slug            TEXT NOT NULL DEFAULT '',
            title           TEXT NOT NULL DEFAULT '',
            directory       TEXT NOT NULL,
            parent_id       TEXT,
            agent           TEXT,
            model           TEXT,
            time_created    INTEGER NOT NULL,
            time_updated    INTEGER NOT NULL,
            summary_additions INTEGER,
            summary_deletions INTEGER,
            summary_files     INTEGER,
            summary_diffs     TEXT
        );
        CREATE TABLE message (
            id           TEXT PRIMARY KEY,
            session_id   TEXT NOT NULL,
            data         TEXT NOT NULL,
            time_created INTEGER NOT NULL
        );
        CREATE TABLE part (
            id           TEXT PRIMARY KEY,
            session_id   TEXT NOT NULL,
            message_id   TEXT NOT NULL,
            data         TEXT NOT NULL,
            time_created INTEGER NOT NULL
        );",
    )
    .unwrap();
    conn
}

#[allow(clippy::too_many_arguments)]
fn insert_session(
    conn: &Connection,
    id: &str,
    slug: &str,
    title: &str,
    directory: &str,
    agent: Option<&str>,
    model: Option<&str>,
    time_created: i64,
    time_updated: i64,
    diff_stats: Option<(i64, i64, i64)>,
) {
    let (adds, dels, files) =
        diff_stats.map_or((None, None, None), |(a, d, f)| (Some(a), Some(d), Some(f)));
    conn.execute(
        "INSERT INTO session
           (id, slug, title, directory, agent, model,
            time_created, time_updated,
            summary_additions, summary_deletions, summary_files, summary_diffs)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, NULL)",
        params![
            id,
            slug,
            title,
            directory,
            agent,
            model,
            time_created,
            time_updated,
            adds,
            dels,
            files,
        ],
    )
    .unwrap();
}

fn insert_message(
    conn: &Connection,
    id: &str,
    session_id: &str,
    role: &str,
    time_created: i64,
    tokens_total: Option<i64>,
) {
    let data = match tokens_total {
        Some(total) => format!(r#"{{"role":"{role}","tokens":{{"total":{total}}}}}"#),
        None => format!(r#"{{"role":"{role}"}}"#),
    };
    conn.execute(
        "INSERT INTO message (id, session_id, data, time_created) VALUES (?1, ?2, ?3, ?4)",
        params![id, session_id, data, time_created],
    )
    .unwrap();
}

fn insert_part(
    conn: &Connection,
    id: &str,
    session_id: &str,
    message_id: &str,
    data: &str,
    time_created: i64,
) {
    conn.execute(
        "INSERT INTO part (id, session_id, message_id, data, time_created)
         VALUES (?1, ?2, ?3, ?4, ?5)",
        params![id, session_id, message_id, data, time_created],
    )
    .unwrap();
}

fn test_config(tmp: &TempDir, opencode_db: &std::path::Path) -> HippoConfig {
    let mut config = HippoConfig::default();
    config.storage.data_dir = tmp.path().join("data");
    config.storage.config_dir = tmp.path().join("config");
    config.opencode.db_path = opencode_db.to_path_buf();
    config.opencode.enabled = true;
    config
}

fn opencode_source_key(path: &std::path::Path) -> String {
    use std::os::unix::fs::MetadataExt;
    format!("opencode-{}", std::fs::metadata(path).unwrap().ino())
}

#[test]
fn poll_tick_writes_session_queue_health_in_one_call() {
    let tmp = TempDir::new().unwrap();
    let opencode_db_path = tmp.path().join("opencode.db");
    let oc = init_opencode_db(&opencode_db_path);
    insert_session(
        &oc,
        "sess-1",
        "fix-the-bug",
        "Fix the Bug",
        "/Users/me/proj",
        Some("plan"),
        Some("claude-3.5"),
        1_700_000_000_000,
        1_700_000_001_000,
        Some((12, 4, 3)),
    );
    drop(oc);

    let config = test_config(&tmp, &opencode_db_path);
    let _ = hippo_core::storage::open_db(&config.db_path()).unwrap();

    let events = hippo_daemon::opencode_session::poll_tick(&config)
        .expect("poll_tick should succeed against a healthy opencode DB");
    assert_eq!(events, 1, "exactly one session should land");

    let conn = hippo_core::storage::open_db(&config.db_path()).unwrap();

    let (sid, harness, title, model, summary, start, end): (
        String,
        String,
        String,
        String,
        String,
        i64,
        i64,
    ) = conn
        .query_row(
            "SELECT session_id, harness, title, model, summary_text, start_time, end_time
             FROM agentic_sessions WHERE harness = 'opencode'",
            [],
            |r| {
                Ok((
                    r.get(0)?,
                    r.get(1)?,
                    r.get(2)?,
                    r.get(3)?,
                    r.get(4)?,
                    r.get(5)?,
                    r.get(6)?,
                ))
            },
        )
        .unwrap();
    assert_eq!(sid, "sess-1");
    assert_eq!(harness, "opencode");
    assert_eq!(title, "Fix the Bug");
    assert_eq!(model, "claude-3.5");
    assert_eq!(start, 1_700_000_000_000);
    assert_eq!(end, 1_700_000_001_000);
    assert!(
        summary.contains("Fix the Bug") || summary.contains("fix-the-bug"),
        "summary_text should contain the session title or slug, got: {summary:?}",
    );
    assert!(
        summary.contains("Snapshot diffs"),
        "summary_text should include diff stats when present, got: {summary:?}",
    );

    let probe_tag: Option<String> = conn
        .query_row(
            "SELECT probe_tag FROM agentic_sessions WHERE session_id = 'sess-1'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert!(
        probe_tag.is_none(),
        "real session must have probe_tag IS NULL"
    );

    let (queued_status, queued_count): (String, i64) = conn
        .query_row(
            "SELECT q.status, COUNT(*) FROM agentic_enrichment_queue q
             JOIN agentic_sessions s ON q.session_id = s.id
             WHERE s.harness = 'opencode' GROUP BY q.status",
            [],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .unwrap();
    assert_eq!(queued_status, "pending");
    assert_eq!(queued_count, 1);

    let (last_event_ts, _updated_at): (Option<i64>, i64) = conn
        .query_row(
            "SELECT last_event_ts, updated_at FROM source_health
             WHERE source = 'agentic-session-opencode'",
            [],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .unwrap();
    assert_eq!(
        last_event_ts,
        Some(1_700_000_001_000),
        "source_health.last_event_ts should mirror the session's time_updated"
    );

    let opencode_cursor_rows: i64 = conn
        .query_row(
            "SELECT COUNT(*) FROM agentic_cursor WHERE source_key LIKE 'opencode-%'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(
        opencode_cursor_rows, 0,
        "opencode poller must not write to agentic_cursor"
    );
}

#[test]
fn poll_tick_is_idempotent_when_no_new_writes() {
    let tmp = TempDir::new().unwrap();
    let opencode_db_path = tmp.path().join("opencode.db");
    let oc = init_opencode_db(&opencode_db_path);
    insert_session(
        &oc,
        "sess-1",
        "slug",
        "Title",
        "/proj",
        None,
        None,
        1_700_000_000_000,
        1_700_000_001_000,
        None,
    );
    drop(oc);

    let config = test_config(&tmp, &opencode_db_path);
    let _ = hippo_core::storage::open_db(&config.db_path()).unwrap();

    assert_eq!(
        hippo_daemon::opencode_session::poll_tick(&config).unwrap(),
        1
    );
    assert_eq!(
        hippo_daemon::opencode_session::poll_tick(&config).unwrap(),
        0,
        "an unchanged session must not be re-read on a second poll"
    );

    let conn = hippo_core::storage::open_db(&config.db_path()).unwrap();
    let count: i64 = conn
        .query_row("SELECT COUNT(*) FROM agentic_sessions", [], |r| r.get(0))
        .unwrap();
    assert_eq!(count, 1, "no duplicate row should land on a second poll");
}

#[test]
fn poll_tick_does_not_repend_done_session() {
    let tmp = TempDir::new().unwrap();
    let opencode_db_path = tmp.path().join("opencode.db");
    let oc = init_opencode_db(&opencode_db_path);
    insert_session(
        &oc,
        "sess-1",
        "slug",
        "Title",
        "/proj",
        None,
        None,
        1_700_000_000_000,
        1_700_000_001_000,
        None,
    );
    drop(oc);

    let config = test_config(&tmp, &opencode_db_path);
    let _ = hippo_core::storage::open_db(&config.db_path()).unwrap();

    assert_eq!(
        hippo_daemon::opencode_session::poll_tick(&config).unwrap(),
        1
    );

    let conn = hippo_core::storage::open_db(&config.db_path()).unwrap();
    conn.execute(
        "UPDATE agentic_enrichment_queue SET status = 'done'
         WHERE session_id IN (SELECT id FROM agentic_sessions WHERE session_id = 'sess-1')",
        [],
    )
    .unwrap();
    drop(conn);

    assert_eq!(
        hippo_daemon::opencode_session::poll_tick(&config).unwrap(),
        0,
        "an unchanged finished session must not be re-polled"
    );

    let conn = hippo_core::storage::open_db(&config.db_path()).unwrap();
    let status: String = conn
        .query_row(
            "SELECT q.status FROM agentic_enrichment_queue q
             JOIN agentic_sessions s ON q.session_id = s.id
             WHERE s.session_id = 'sess-1'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(
        status, "done",
        "re-pending a done session re-enriches it into a duplicate node"
    );
}

#[test]
fn poll_tick_re_polls_session_on_time_updated_advance() {
    let tmp = TempDir::new().unwrap();
    let opencode_db_path = tmp.path().join("opencode.db");
    let oc = init_opencode_db(&opencode_db_path);
    insert_session(
        &oc,
        "sess-1",
        "slug",
        "Original title",
        "/proj",
        None,
        None,
        1_700_000_000_000,
        1_700_000_001_000,
        None,
    );
    drop(oc);

    let config = test_config(&tmp, &opencode_db_path);
    let _ = hippo_core::storage::open_db(&config.db_path()).unwrap();

    assert_eq!(
        hippo_daemon::opencode_session::poll_tick(&config).unwrap(),
        1
    );

    let oc = Connection::open(&opencode_db_path).unwrap();
    oc.execute(
        "UPDATE session SET title = 'Updated title', time_updated = ?1 WHERE id = 'sess-1'",
        params![1_700_000_005_000_i64],
    )
    .unwrap();
    drop(oc);

    assert_eq!(
        hippo_daemon::opencode_session::poll_tick(&config).unwrap(),
        1,
        "update with advancing time_updated must re-poll"
    );

    let conn = hippo_core::storage::open_db(&config.db_path()).unwrap();
    let (title, end): (String, i64) = conn
        .query_row(
            "SELECT title, end_time FROM agentic_sessions WHERE session_id = 'sess-1'",
            [],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .unwrap();
    assert_eq!(
        title, "Updated title",
        "ON CONFLICT DO UPDATE must refresh title"
    );
    assert_eq!(end, 1_700_000_005_000);

    let (status, retries): (String, i64) = conn
        .query_row(
            "SELECT q.status, q.retry_count FROM agentic_enrichment_queue q
             JOIN agentic_sessions s ON q.session_id = s.id
             WHERE s.session_id = 'sess-1'",
            [],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .unwrap();
    assert_eq!(status, "pending");
    assert_eq!(retries, 0);
}

#[test]
fn poll_tick_backfills_hippo_missing_sessions() {
    let tmp = TempDir::new().unwrap();
    let opencode_db_path = tmp.path().join("opencode.db");
    let oc = init_opencode_db(&opencode_db_path);
    insert_session(
        &oc,
        "newer",
        "newer",
        "Newer",
        "/proj",
        None,
        None,
        1_700_000_000_000,
        1_700_000_002_000,
        None,
    );
    drop(oc);

    let config = test_config(&tmp, &opencode_db_path);
    let _ = hippo_core::storage::open_db(&config.db_path()).unwrap();
    assert_eq!(
        hippo_daemon::opencode_session::poll_tick(&config).unwrap(),
        1
    );

    let oc = Connection::open(&opencode_db_path).unwrap();
    insert_session(
        &oc,
        "older-missing",
        "older-missing",
        "Older Missing",
        "/proj",
        None,
        None,
        1_700_000_000_000,
        1_700_000_001_000,
        None,
    );
    drop(oc);

    hippo_daemon::opencode_session::poll_tick(&config).unwrap();

    let conn = hippo_core::storage::open_db(&config.db_path()).unwrap();
    let landed: i64 = conn
        .query_row(
            "SELECT COUNT(*) FROM agentic_sessions WHERE harness = 'opencode'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(
        landed, 2,
        "opencode poll must backfill sessions missing from Hippo even when their time_updated is older than an already-ingested session",
    );
    let queued_missing: i64 = conn
        .query_row(
            "SELECT COUNT(*) FROM agentic_enrichment_queue q
             JOIN agentic_sessions s ON q.session_id = s.id
             WHERE s.session_id = 'older-missing' AND q.status = 'pending'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(queued_missing, 1);
}

#[test]
fn poll_tick_extracts_opencode_message_parts_into_enrichment_summary() {
    let tmp = TempDir::new().unwrap();
    let opencode_db_path = tmp.path().join("opencode.db");
    let oc = init_opencode_db(&opencode_db_path);
    insert_session(
        &oc,
        "sess-context",
        "capture-context",
        "Capture useful opencode context",
        "/Users/me/hippo",
        Some("build"),
        Some("gpt-5"),
        1_700_000_000_000,
        1_700_000_010_000,
        None,
    );
    insert_message(
        &oc,
        "msg-user",
        "sess-context",
        "user",
        1_700_000_000_100,
        None,
    );
    insert_part(
        &oc,
        "part-user",
        "sess-context",
        "msg-user",
        r#"{"type":"text","text":"Make Hippo capture useful opencode context from message parts."}"#,
        1_700_000_000_100,
    );
    insert_message(
        &oc,
        "msg-assistant",
        "sess-context",
        "assistant",
        1_700_000_000_200,
        Some(42),
    );
    insert_part(
        &oc,
        "part-tool",
        "sess-context",
        "msg-assistant",
        r#"{"type":"tool","tool":"bash","state":{"status":"completed","input":{"command":"rg opencode brain/src/hippo_brain"},"output":"brain/src/hippo_brain/server.py\n"}}"#,
        1_700_000_000_210,
    );
    insert_part(
        &oc,
        "part-secret-tool",
        "sess-context",
        "msg-assistant",
        r#"{"type":"tool","tool":"bash","state":{"status":"completed","input":{"command":"export API_KEY=sk-1234567890abcdef"},"output":"ok"}}"#,
        1_700_000_000_220,
    );
    insert_part(
        &oc,
        "part-assistant",
        "sess-context",
        "msg-assistant",
        r#"{"type":"text","text":"Updated brain/src/hippo_brain/server.py and the opencode poller."}"#,
        1_700_000_000_230,
    );
    insert_part(
        &oc,
        "part-patch",
        "sess-context",
        "msg-assistant",
        r#"{"type":"patch","files":[{"path":"brain/src/hippo_brain/server.py"},{"path":"crates/hippo-daemon/src/opencode_session.rs"}]}"#,
        1_700_000_000_240,
    );
    drop(oc);

    let config = test_config(&tmp, &opencode_db_path);
    let _ = hippo_core::storage::open_db(&config.db_path()).unwrap();

    let events = hippo_daemon::opencode_session::poll_tick(&config).unwrap();
    assert_eq!(events, 1);

    let conn = hippo_core::storage::open_db(&config.db_path()).unwrap();
    let (summary, message_count, token_count): (String, i64, i64) = conn
        .query_row(
            "SELECT summary_text, message_count, token_count
             FROM agentic_sessions WHERE session_id = 'sess-context'",
            [],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
        )
        .unwrap();

    assert!(
        summary.contains("Make Hippo capture useful opencode context"),
        "user text parts should land in summary_text, got: {summary}",
    );
    assert!(
        summary.contains("bash: rg opencode brain/src/hippo_brain"),
        "tool calls should land in summary_text, got: {summary}",
    );
    assert!(
        summary.contains("brain/src/hippo_brain/server.py"),
        "patch/file context should land in summary_text, got: {summary}",
    );
    assert!(
        summary.contains("[REDACTED]"),
        "tool inputs must be redacted before storage, got: {summary}",
    );
    assert!(
        !summary.contains("sk-1234567890abcdef"),
        "raw secrets must not be stored in opencode summaries",
    );
    assert_eq!(message_count, 2);
    assert_eq!(token_count, 42);
}

#[test]
fn poll_tick_no_op_when_disabled() {
    let tmp = TempDir::new().unwrap();
    let opencode_db_path = tmp.path().join("opencode.db");
    let oc = init_opencode_db(&opencode_db_path);
    insert_session(
        &oc,
        "sess-1",
        "slug",
        "Title",
        "/proj",
        None,
        None,
        1_700_000_000_000,
        1_700_000_001_000,
        None,
    );
    drop(oc);

    let mut config = test_config(&tmp, &opencode_db_path);
    config.opencode.enabled = false;
    let _ = hippo_core::storage::open_db(&config.db_path()).unwrap();

    assert_eq!(
        hippo_daemon::opencode_session::poll_tick(&config).unwrap(),
        0
    );

    let conn = hippo_core::storage::open_db(&config.db_path()).unwrap();
    let count: i64 = conn
        .query_row("SELECT COUNT(*) FROM agentic_sessions", [], |r| r.get(0))
        .unwrap();
    assert_eq!(count, 0, "disabled config must not write anything");
}

#[test]
fn poll_tick_no_op_when_opencode_db_missing() {
    let tmp = TempDir::new().unwrap();
    let missing = tmp.path().join("does-not-exist.db");

    let config = test_config(&tmp, &missing);
    let _ = hippo_core::storage::open_db(&config.db_path()).unwrap();

    assert_eq!(
        hippo_daemon::opencode_session::poll_tick(&config).unwrap(),
        0
    );
}

#[test]
fn poll_tick_backfill_does_not_reenqueue_known_sessions() {
    let tmp = TempDir::new().unwrap();
    let opencode_db_path = tmp.path().join("opencode.db");
    let oc = init_opencode_db(&opencode_db_path);
    insert_session(
        &oc,
        "newer",
        "newer",
        "Newer",
        "/proj",
        None,
        None,
        1_700_000_000_000,
        1_700_000_002_000,
        None,
    );
    drop(oc);

    let config = test_config(&tmp, &opencode_db_path);
    let _ = hippo_core::storage::open_db(&config.db_path()).unwrap();
    assert_eq!(
        hippo_daemon::opencode_session::poll_tick(&config).unwrap(),
        1
    );

    let conn = hippo_core::storage::open_db(&config.db_path()).unwrap();
    conn.execute(
        "UPDATE agentic_enrichment_queue SET status = 'done'
         WHERE session_id IN (SELECT id FROM agentic_sessions WHERE session_id = 'newer')",
        [],
    )
    .unwrap();
    drop(conn);

    let oc = Connection::open(&opencode_db_path).unwrap();
    insert_session(
        &oc,
        "older-missing",
        "older-missing",
        "Older Missing",
        "/proj",
        None,
        None,
        1_700_000_000_000,
        1_700_000_001_000,
        None,
    );
    drop(oc);

    assert_eq!(
        hippo_daemon::opencode_session::poll_tick(&config).unwrap(),
        1,
        "backfill must ingest the missing older session"
    );

    let conn = hippo_core::storage::open_db(&config.db_path()).unwrap();
    conn.execute(
        "UPDATE agentic_enrichment_queue SET status = 'done'
         WHERE session_id IN (SELECT id FROM agentic_sessions WHERE session_id = 'older-missing')",
        [],
    )
    .unwrap();
    drop(conn);

    assert_eq!(
        hippo_daemon::opencode_session::poll_tick(&config).unwrap(),
        0,
        "after backfill, an unchanged corpus must not re-read any session"
    );
    let conn = hippo_core::storage::open_db(&config.db_path()).unwrap();
    let statuses: Vec<(String, String)> = conn
        .prepare(
            "SELECT s.session_id, q.status FROM agentic_enrichment_queue q
             JOIN agentic_sessions s ON q.session_id = s.id
             WHERE s.harness = 'opencode' ORDER BY s.session_id",
        )
        .unwrap()
        .query_map([], |r| Ok((r.get(0)?, r.get(1)?)))
        .unwrap()
        .collect::<std::result::Result<_, _>>()
        .unwrap();
    assert_eq!(
        statuses,
        vec![
            ("newer".to_string(), "done".to_string()),
            ("older-missing".to_string(), "done".to_string()),
        ],
        "no known session may be re-enqueued by a backfill",
    );
}

#[test]
fn poll_tick_retries_known_session_with_stale_end_time() {
    let tmp = TempDir::new().unwrap();
    let opencode_db_path = tmp.path().join("opencode.db");
    let oc = init_opencode_db(&opencode_db_path);
    insert_session(
        &oc,
        "aaa",
        "a",
        "A",
        "/proj",
        None,
        None,
        1_700_000_000_000,
        1_700_000_002_000,
        None,
    );
    insert_session(
        &oc,
        "zzz",
        "z",
        "Z",
        "/proj",
        None,
        None,
        1_700_000_000_000,
        1_700_000_002_000,
        None,
    );
    drop(oc);

    let config = test_config(&tmp, &opencode_db_path);
    let conn = hippo_core::storage::open_db(&config.db_path()).unwrap();

    for (sid, end_time) in [
        ("aaa", 1_700_000_001_000_i64),
        ("zzz", 1_700_000_002_000_i64),
    ] {
        conn.execute(
            "INSERT INTO agentic_sessions
                (session_id, harness, project_dir, cwd, summary_text, start_time, end_time)
             VALUES (?1, 'opencode', '/proj', '/proj', 'seed', 1700000000000, ?2)",
            params![sid, end_time],
        )
        .unwrap();
        let aid: i64 = conn
            .query_row(
                "SELECT id FROM agentic_sessions WHERE session_id = ?1 AND harness = 'opencode'",
                params![sid],
                |r| r.get(0),
            )
            .unwrap();
        conn.execute(
            "INSERT INTO agentic_enrichment_queue
                (session_id, status, retry_count, error_message, enqueued_at, updated_at)
             VALUES (?1, 'done', 0, NULL, 1700000000500, 1700000000500)",
            params![aid],
        )
        .unwrap();
    }
    conn.execute(
        "INSERT INTO agentic_cursor (source_key, last_seen_updated_at, last_id, updated_at)
         VALUES (?1, 1700000002000, 'zzz', 1700000000500)",
        params![opencode_source_key(&opencode_db_path)],
    )
    .unwrap();
    drop(conn);

    assert_eq!(
        hippo_daemon::opencode_session::poll_tick(&config).unwrap(),
        1,
        "a known session whose stored end_time is behind the source must be retried"
    );

    let conn = hippo_core::storage::open_db(&config.db_path()).unwrap();
    let (aaa_status, aaa_end): (String, i64) = conn
        .query_row(
            "SELECT q.status, s.end_time FROM agentic_enrichment_queue q
             JOIN agentic_sessions s ON q.session_id = s.id
             WHERE s.session_id = 'aaa'",
            [],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .unwrap();
    assert_eq!(
        aaa_status, "pending",
        "the retried session must be re-enqueued"
    );
    assert_eq!(
        aaa_end, 1_700_000_002_000,
        "the retried session's end_time must catch up to the source"
    );
    let zzz_status: String = conn
        .query_row(
            "SELECT q.status FROM agentic_enrichment_queue q
             JOIN agentic_sessions s ON q.session_id = s.id
             WHERE s.session_id = 'zzz'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(
        zzz_status, "done",
        "an unchanged sibling must NOT be re-enqueued"
    );
}

#[test]
fn poll_tick_skips_session_being_enriched_then_retries() {
    let tmp = TempDir::new().unwrap();
    let opencode_db_path = tmp.path().join("opencode.db");
    let oc = init_opencode_db(&opencode_db_path);
    insert_session(
        &oc,
        "sess",
        "slug",
        "Title",
        "/proj",
        None,
        None,
        1_700_000_000_000,
        1_700_000_001_000,
        None,
    );
    drop(oc);

    let config = test_config(&tmp, &opencode_db_path);
    let _ = hippo_core::storage::open_db(&config.db_path()).unwrap();
    assert_eq!(
        hippo_daemon::opencode_session::poll_tick(&config).unwrap(),
        1
    );

    let conn = hippo_core::storage::open_db(&config.db_path()).unwrap();
    conn.execute(
        "UPDATE agentic_enrichment_queue SET status = 'processing'
         WHERE session_id IN (SELECT id FROM agentic_sessions WHERE session_id = 'sess')",
        [],
    )
    .unwrap();
    drop(conn);

    let oc = Connection::open(&opencode_db_path).unwrap();
    insert_message(&oc, "m-grow", "sess", "user", 1_700_000_001_500, None);
    insert_part(
        &oc,
        "p-grow",
        "sess",
        "m-grow",
        r#"{"type":"text","text":"please also handle the edge case"}"#,
        1_700_000_001_500,
    );
    oc.execute(
        "UPDATE session SET time_updated = ?1 WHERE id = 'sess'",
        params![1_700_000_002_000_i64],
    )
    .unwrap();
    drop(oc);

    assert_eq!(
        hippo_daemon::opencode_session::poll_tick(&config).unwrap(),
        0,
        "a session under active enrichment must be deferred, not re-upserted"
    );
    let conn = hippo_core::storage::open_db(&config.db_path()).unwrap();
    let (status, end): (String, i64) = conn
        .query_row(
            "SELECT q.status, s.end_time FROM agentic_enrichment_queue q
             JOIN agentic_sessions s ON q.session_id = s.id
             WHERE s.session_id = 'sess'",
            [],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .unwrap();
    assert_eq!(
        status, "processing",
        "the brain's claim must not be disturbed"
    );
    assert_eq!(
        end, 1_700_000_001_000,
        "watermark must not advance past content that could not be re-enqueued"
    );
    drop(conn);

    let conn = hippo_core::storage::open_db(&config.db_path()).unwrap();
    let stale_updated_at = chrono::Utc::now().timestamp_millis() - 600_000;
    conn.execute(
        "UPDATE agentic_enrichment_queue SET status = 'done', updated_at = ?1
         WHERE session_id IN (SELECT id FROM agentic_sessions WHERE session_id = 'sess')",
        params![stale_updated_at],
    )
    .unwrap();
    drop(conn);

    assert_eq!(
        hippo_daemon::opencode_session::poll_tick(&config).unwrap(),
        1,
        "the grown content must be retried once enrichment is no longer in progress"
    );
    let conn = hippo_core::storage::open_db(&config.db_path()).unwrap();
    let (status, end): (String, i64) = conn
        .query_row(
            "SELECT q.status, s.end_time FROM agentic_enrichment_queue q
             JOIN agentic_sessions s ON q.session_id = s.id
             WHERE s.session_id = 'sess'",
            [],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .unwrap();
    assert_eq!(
        status, "pending",
        "the grown content must be re-enqueued for enrichment"
    );
    assert_eq!(
        end, 1_700_000_002_000,
        "watermark advances only once the update is enqueued"
    );
}
