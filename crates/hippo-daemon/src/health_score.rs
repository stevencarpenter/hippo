//! `hippo.daemon.health.grade` reports the health score from 0 to 100.
//! `hippo.daemon.health.active_alarms` reports the active alarm count.

use opentelemetry::global;
use rusqlite::Connection;
use std::path::PathBuf;
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};
use tokio::time::{self, Duration};
use tracing::debug;

const REFRESH_INTERVAL_SECS: u64 = 10;

struct State {
    grade: AtomicU64,
    active_alarms: AtomicU64,
}

impl State {
    const fn new() -> Self {
        Self {
            grade: AtomicU64::new(100),
            active_alarms: AtomicU64::new(0),
        }
    }
}

/// Register the health-grade observable gauge + spawn the refresh task.
/// Call once from `daemon::run` after telemetry init, under
/// `cfg(feature = "otel")`. The `db_path` points at the operator's
/// `~/.local/share/hippo/hippo.db`.
pub fn register(db_path: PathBuf) {
    let state = Arc::new(State::new());
    spawn_refresh_task(Arc::clone(&state), db_path);

    let meter = global::meter("hippo-daemon");

    let s_grade = Arc::clone(&state);
    let _ = meter
        .u64_observable_gauge("hippo.daemon.health.grade")
        .with_description(
            "Stack-wide health grade 0–100. 100 = no active capture alarms; \
             subtracts 10 per unresolved/unacked capture_alarms row. \
             Floored at 0. Dashboard threshold: <70 red, 70-90 yellow, ≥90 green.",
        )
        .with_callback(move |g| {
            g.observe(s_grade.grade.load(Ordering::Relaxed), &[]);
        })
        .build();

    let s_count = Arc::clone(&state);
    let _ = meter
        .u64_observable_gauge("hippo.daemon.health.active_alarms")
        .with_description("Number of currently unresolved + unacked capture_alarms rows.")
        .with_callback(move |g| {
            g.observe(s_count.active_alarms.load(Ordering::Relaxed), &[]);
        })
        .build();
}

fn spawn_refresh_task(state: Arc<State>, db_path: PathBuf) {
    tokio::spawn(async move {
        let mut interval = time::interval(Duration::from_secs(REFRESH_INTERVAL_SECS));
        loop {
            interval.tick().await;
            match read_alarm_count(&db_path) {
                Ok(count) => {
                    let grade = compute_grade(count);
                    state.active_alarms.store(count, Ordering::Relaxed);
                    state.grade.store(grade, Ordering::Relaxed);
                }
                Err(e) => {
                    debug!(error = %e, "health_score: capture_alarms read failed");
                }
            }
        }
    });
}

fn read_alarm_count(db_path: &std::path::Path) -> rusqlite::Result<u64> {
    let conn = Connection::open(db_path)?;
    conn.execute_batch("PRAGMA secure_delete=ON;")?;
    conn.busy_timeout(Duration::from_millis(5000))?;
    conn.query_row(
        "SELECT COUNT(*) FROM capture_alarms \
         WHERE acked_at IS NULL AND resolved_at IS NULL",
        [],
        |r| r.get::<_, i64>(0),
    )
    .map(|n| n.max(0) as u64)
}

/// Each active alarm subtracts ten points from 100, down to a minimum of zero.
pub fn compute_grade(active_alarms: u64) -> u64 {
    100u64.saturating_sub(active_alarms.saturating_mul(10))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn grade_drops_10_per_alarm() {
        assert_eq!(compute_grade(0), 100);
        assert_eq!(compute_grade(1), 90);
        assert_eq!(compute_grade(3), 70);
        assert_eq!(compute_grade(9), 10);
    }

    #[test]
    fn grade_floors_at_zero() {
        assert_eq!(compute_grade(10), 0);
        assert_eq!(compute_grade(100), 0);
        assert_eq!(compute_grade(u64::MAX), 0);
    }

    #[test]
    fn read_alarm_count_excludes_acked_and_resolved() {
        use rusqlite::Connection as RConn;
        let tmp = tempfile::NamedTempFile::new().unwrap();
        let path = tmp.path();
        let conn = RConn::open(path).unwrap();
        conn.execute_batch(
            "CREATE TABLE capture_alarms (
                 id INTEGER PRIMARY KEY,
                 invariant_id TEXT,
                 source TEXT,
                 raised_at INTEGER,
                 acked_at INTEGER,
                 resolved_at INTEGER
             );
             INSERT INTO capture_alarms (invariant_id, source, raised_at, acked_at, resolved_at) VALUES
                 ('I-1',  'shell',          1, NULL, NULL),   -- active
                 ('I-4',  'browser',        2, NULL, NULL),   -- active
                 ('I-11', 'agentic',        3, 1234, NULL),   -- acked → excluded
                 ('I-12', 'brain-preflight', 4, NULL, 5678);  -- resolved → excluded",
        )
        .unwrap();
        let n = read_alarm_count(path).unwrap();
        assert_eq!(n, 2, "only the two un-acked + un-resolved rows count");
        conn.execute("DELETE FROM capture_alarms", []).unwrap();
        assert_eq!(read_alarm_count(path).unwrap(), 0);
    }
}
