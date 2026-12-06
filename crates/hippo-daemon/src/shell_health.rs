//! Real shell events and successful probes both establish delivery liveness. System sleep interrupts
//! both sources. The watchdog uses recent shell events without a probe tag to detect user activity.

use rusqlite::Connection;

/// Window in which a production shell event counts as recent user activity for I-1 and I-8.
pub const SHELL_IDLE_WINDOW_MS: i64 = 600_000;

/// Maximum age for suppressing a stale shell delivery or probe during user inactivity.
pub const SHELL_IDLE_SUPPRESSION_BACKSTOP_MS: i64 = 86_400_000;

/// True when a real (non-probe) `shell` event has landed within `window_ms`
/// of `now_ms`. Returns `Ok(false)` (not an error) when no such event exists
/// yet, e.g. a fresh install that has only seen probe traffic so far: that
/// is correctly "idle", not "broken".
pub fn shell_real_activity_recent(
    conn: &Connection,
    now_ms: i64,
    window_ms: i64,
) -> rusqlite::Result<bool> {
    let last_real_ts: Option<i64> = conn.query_row(
        "SELECT MAX(timestamp) FROM events WHERE source_kind = 'shell' AND probe_tag IS NULL",
        [],
        |row| row.get(0),
    )?;
    Ok(last_real_ts.is_some_and(|ts| now_ms - ts <= window_ms))
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::TempDir;

    fn open_test_conn(dir: &TempDir) -> Connection {
        let path = dir.path().join("shell_health_test.db");
        hippo_core::storage::open_db(&path).unwrap()
    }

    fn insert_event(conn: &Connection, timestamp: i64, source_kind: &str, probe_tag: Option<&str>) {
        conn.execute(
            "INSERT OR IGNORE INTO sessions (id, start_time, shell, hostname, username) \
             VALUES (1, 0, 'zsh', 'test-host', 'test-user')",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO events (session_id, timestamp, command, duration_ms, cwd, hostname, shell, source_kind, probe_tag) \
             VALUES (1, ?1, 'echo hi', 0, '/tmp', 'test-host', 'zsh', ?2, ?3)",
            rusqlite::params![timestamp, source_kind, probe_tag],
        )
        .unwrap();
    }

    const NOW: i64 = 1_700_000_000_000i64;

    #[test]
    fn recent_probe_only_event_is_not_activity() {
        let dir = TempDir::new().unwrap();
        let conn = open_test_conn(&dir);
        insert_event(&conn, NOW - 60_000, "shell", Some("probe-uuid-1"));
        assert!(!shell_real_activity_recent(&conn, NOW, SHELL_IDLE_WINDOW_MS).unwrap());
    }

    #[test]
    fn recent_real_event_wins_over_older_probe_noise() {
        let dir = TempDir::new().unwrap();
        let conn = open_test_conn(&dir);
        insert_event(&conn, NOW - 500_000, "shell", Some("probe-uuid-1"));
        insert_event(&conn, NOW - 30_000, "shell", None);
        assert!(shell_real_activity_recent(&conn, NOW, SHELL_IDLE_WINDOW_MS).unwrap());
    }

    #[test]
    fn claude_tool_events_do_not_count_as_shell_activity() {
        let dir = TempDir::new().unwrap();
        let conn = open_test_conn(&dir);
        insert_event(&conn, NOW - 60_000, "claude-tool", None);
        assert!(!shell_real_activity_recent(&conn, NOW, SHELL_IDLE_WINDOW_MS).unwrap());
    }

    #[test]
    fn no_events_at_all_is_not_activity() {
        let dir = TempDir::new().unwrap();
        let conn = open_test_conn(&dir);
        assert!(!shell_real_activity_recent(&conn, NOW, SHELL_IDLE_WINDOW_MS).unwrap());
    }

    #[test]
    fn event_exactly_at_window_edge_is_activity() {
        let dir = TempDir::new().unwrap();
        let conn = open_test_conn(&dir);
        insert_event(&conn, NOW - SHELL_IDLE_WINDOW_MS, "shell", None);
        assert!(shell_real_activity_recent(&conn, NOW, SHELL_IDLE_WINDOW_MS).unwrap());
    }

    #[test]
    fn event_one_ms_past_window_edge_is_not_activity() {
        let dir = TempDir::new().unwrap();
        let conn = open_test_conn(&dir);
        insert_event(&conn, NOW - SHELL_IDLE_WINDOW_MS - 1, "shell", None);
        assert!(!shell_real_activity_recent(&conn, NOW, SHELL_IDLE_WINDOW_MS).unwrap());
    }

    #[test]
    fn query_error_surfaces_as_err_not_a_false_positive_ok() {
        let dir = TempDir::new().unwrap();
        let conn = open_test_conn(&dir);
        conn.execute("DROP TABLE events", []).unwrap();
        assert!(shell_real_activity_recent(&conn, NOW, SHELL_IDLE_WINDOW_MS).is_err());
    }
}
