//! Per-source OpenTelemetry gauges report capture lag in milliseconds, consecutive write failures,
//! and the most recent probe verdict. An event, heartbeat, or successful probe can advance capture liveness.

use crate::is_missing_source_health_table_error;
use opentelemetry::KeyValue;
use opentelemetry::global;
use rusqlite::{Connection, OpenFlags};
use std::path::PathBuf;
use std::time::Duration;
use tracing::debug;

fn open_conn(db_path: &std::path::Path) -> Option<Connection> {
    let conn = Connection::open_with_flags(
        db_path,
        OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )
    .ok()?;
    conn.busy_timeout(Duration::from_millis(5000)).ok()?;
    conn.execute_batch("PRAGMA secure_delete=ON;").ok()?;
    Some(conn)
}

struct Row {
    source: String,
    lag_ms: Option<u64>,
    consecutive_failures: u64,
    probe_ok: Option<u8>,
}

fn read_rows(db_path: &std::path::Path, now_ms: i64) -> Vec<Row> {
    let Some(conn) = open_conn(db_path) else {
        return Vec::new();
    };
    let mut stmt = match conn.prepare(
        "SELECT source, last_event_ts, last_heartbeat_ts, consecutive_failures, probe_ok, probe_last_run_ts
           FROM source_health",
    ) {
        Ok(s) => s,
        Err(e) if is_missing_source_health_table_error(&e) => return Vec::new(),
        Err(e) => {
            debug!(error = %e, "source_health_metric: prepare failed");
            return Vec::new();
        }
    };
    let rows = stmt.query_map([], |r| {
        let source: String = r.get(0)?;
        let last_event_ts: Option<i64> = r.get(1)?;
        let last_heartbeat_ts: Option<i64> = r.get(2)?;
        let consecutive_failures: i64 = r.get(3)?;
        let probe_ok: Option<i64> = r.get(4)?;
        let probe_last_run_ts: Option<i64> = r.get(5)?;

        let latest =
            crate::latest_capture_signal(&source, last_event_ts, probe_last_run_ts, probe_ok)
                .max(last_heartbeat_ts);
        let lag_ms = latest.map(|ts| (now_ms - ts).max(0) as u64);

        Ok(Row {
            source,
            lag_ms,
            consecutive_failures: consecutive_failures.max(0) as u64,
            probe_ok: probe_ok.map(|n| if n != 0 { 1u8 } else { 0u8 }),
        })
    });
    let rows = match rows {
        Ok(r) => r,
        Err(e) => {
            debug!(error = %e, "source_health_metric: query failed");
            return Vec::new();
        }
    };
    rows.filter_map(|r| r.ok()).collect()
}

/// Register the per-source observable gauges. Call once from `daemon::run`
/// after telemetry init, under `cfg(feature = "otel")`.
pub fn register(db_path: PathBuf) {
    let meter = global::meter("hippo-daemon");

    let dbp = db_path.clone();
    let _ = meter
        .u64_observable_gauge("hippo.daemon.source_health.lag")
        .with_description(
            "Per-source capture liveness: age of the latest event, heartbeat, \
             or successful ingest probe. Does not measure production activity.",
        )
        .with_unit("ms")
        .with_callback(move |g| {
            let now_ms = chrono::Utc::now().timestamp_millis();
            for row in read_rows(&dbp, now_ms) {
                if let Some(lag) = row.lag_ms {
                    g.observe(lag, &[KeyValue::new("source", row.source)]);
                }
            }
        })
        .build();

    let dbp = db_path.clone();
    let _ = meter
        .u64_observable_gauge("hippo.daemon.source_health.consecutive_failures")
        .with_description("Per-source consecutive_failures counter from source_health.")
        .with_callback(move |g| {
            let now_ms = chrono::Utc::now().timestamp_millis();
            for row in read_rows(&dbp, now_ms) {
                g.observe(
                    row.consecutive_failures,
                    &[KeyValue::new("source", row.source)],
                );
            }
        })
        .build();

    let dbp = db_path;
    let _ = meter
        .u64_observable_gauge("hippo.daemon.source_health.probe_ok")
        .with_description(
            "Per-source last probe verdict (0 = fail, 1 = ok). \
             Sources without probe coverage emit nothing.",
        )
        .with_callback(move |g| {
            let now_ms = chrono::Utc::now().timestamp_millis();
            for row in read_rows(&dbp, now_ms) {
                if let Some(ok) = row.probe_ok {
                    g.observe(ok.into(), &[KeyValue::new("source", row.source)]);
                }
            }
        })
        .build();
}

#[cfg(test)]
mod tests {
    use super::*;
    use rusqlite::Connection as RConn;

    struct FixtureRow {
        source: &'static str,
        last_event_ts: Option<i64>,
        last_heartbeat_ts: Option<i64>,
        consecutive_failures: i64,
        probe_ok: Option<i64>,
    }

    fn fixture(rows: &[FixtureRow]) -> tempfile::NamedTempFile {
        let tmp = tempfile::NamedTempFile::new().unwrap();
        let conn = RConn::open(tmp.path()).unwrap();
        conn.execute_batch(
            "CREATE TABLE source_health (
                 source TEXT PRIMARY KEY,
                 last_event_ts INTEGER,
                 last_heartbeat_ts INTEGER,
                 consecutive_failures INTEGER NOT NULL DEFAULT 0,
                 probe_ok INTEGER,
                 probe_last_run_ts INTEGER
             );",
        )
        .unwrap();
        for r in rows {
            conn.execute(
                "INSERT INTO source_health \
                 (source, last_event_ts, last_heartbeat_ts, consecutive_failures, probe_ok) \
                 VALUES (?1, ?2, ?3, ?4, ?5)",
                rusqlite::params![
                    r.source,
                    r.last_event_ts,
                    r.last_heartbeat_ts,
                    r.consecutive_failures,
                    r.probe_ok,
                ],
            )
            .unwrap();
        }
        tmp
    }

    #[test]
    fn lag_uses_more_recent_of_event_and_heartbeat() {
        let now = 10_000i64;
        let db = fixture(&[
            FixtureRow {
                source: "shell",
                last_event_ts: Some(9_000),
                last_heartbeat_ts: Some(8_000),
                consecutive_failures: 0,
                probe_ok: Some(1),
            },
            FixtureRow {
                source: "browser",
                last_event_ts: Some(7_000),
                last_heartbeat_ts: Some(9_500),
                consecutive_failures: 1,
                probe_ok: Some(1),
            },
            FixtureRow {
                source: "cursor",
                last_event_ts: None,
                last_heartbeat_ts: Some(9_900),
                consecutive_failures: 0,
                probe_ok: None,
            },
        ]);
        let mut got: Vec<_> = read_rows(db.path(), now)
            .into_iter()
            .map(|r| (r.source, r.lag_ms))
            .collect();
        got.sort();
        assert_eq!(
            got,
            vec![
                ("browser".into(), Some(500)),
                ("cursor".into(), Some(100)),
                ("shell".into(), Some(1_000)),
            ]
        );
    }

    #[test]
    fn null_event_and_heartbeat_emit_no_lag() {
        let db = fixture(&[FixtureRow {
            source: "never-seen",
            last_event_ts: None,
            last_heartbeat_ts: None,
            consecutive_failures: 0,
            probe_ok: None,
        }]);
        let rows = read_rows(db.path(), 1_000);
        assert_eq!(rows.len(), 1);
        assert!(rows[0].lag_ms.is_none());
    }

    #[test]
    fn capture_lag_accepts_successful_ingest_probe_but_not_failed_probe() {
        let db = fixture(&[FixtureRow {
            source: "shell",
            last_event_ts: Some(1_000),
            last_heartbeat_ts: None,
            consecutive_failures: 0,
            probe_ok: Some(1),
        }]);
        let conn = RConn::open(db.path()).unwrap();
        conn.execute("UPDATE source_health SET probe_last_run_ts=9500", [])
            .unwrap();
        assert_eq!(read_rows(db.path(), 10_000)[0].lag_ms, Some(500));
        conn.execute("UPDATE source_health SET probe_ok=0", [])
            .unwrap();
        assert_eq!(read_rows(db.path(), 10_000)[0].lag_ms, Some(9_000));
    }

    #[test]
    fn missing_db_yields_empty_rows() {
        let rows = read_rows(std::path::Path::new("/nonexistent/db"), 0);
        assert!(rows.is_empty());
    }

    #[test]
    fn consecutive_failures_and_probe_ok_pass_through() {
        let db = fixture(&[FixtureRow {
            source: "codex",
            last_event_ts: Some(100),
            last_heartbeat_ts: None,
            consecutive_failures: 7,
            probe_ok: Some(0),
        }]);
        let rows = read_rows(db.path(), 200);
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].consecutive_failures, 7);
        assert_eq!(rows[0].probe_ok, Some(0));
    }
}
