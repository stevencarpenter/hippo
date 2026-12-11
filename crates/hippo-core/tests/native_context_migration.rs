use hippo_core::storage::{EXPECTED_VERSION, init_bench_schema, open_db};
use rusqlite::Connection;

#[test]
fn native_context_upgrade_from_v29_is_idempotent_and_preserves_rows() {
    for column_already_present in [false, true] {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("test.db");
        let db = Connection::open(&path).unwrap();
        db.execute_batch(
            "PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON;
             PRAGMA busy_timeout=5000; PRAGMA secure_delete=ON;",
        )
        .unwrap();
        for sql in [
            include_str!("fixtures/schema_v25.sql"),
            include_str!("fixtures/schema_v26.sql"),
            include_str!("fixtures/schema_v27.sql"),
            include_str!("fixtures/schema_v28.sql"),
            include_str!("fixtures/schema_v29.sql"),
        ] {
            db.execute_batch(sql).unwrap();
        }
        db.execute_batch(
            "INSERT INTO agentic_sessions(id,session_id,harness,project_dir,cwd,summary_text,start_time,end_time)
             VALUES(1,'s','pi','example','/example','original excerpt',1,2);",
        ).unwrap();
        if column_already_present {
            db.execute_batch(
                "ALTER TABLE agentic_sessions ADD COLUMN capture_context_json TEXT;
                 UPDATE agentic_sessions SET capture_context_json='opaque prior context';",
            )
            .unwrap();
        }
        drop(db);
        for _ in 0..2 {
            let db = open_db(&path).unwrap();
            let version: i64 = db
                .pragma_query_value(None, "user_version", |row| row.get(0))
                .unwrap();
            assert_eq!(version, EXPECTED_VERSION);
            let row: (String, Option<String>) = db
                .query_row(
                    "SELECT summary_text,capture_context_json FROM agentic_sessions WHERE id=1",
                    [],
                    |row| Ok((row.get(0)?, row.get(1)?)),
                )
                .unwrap();
            assert_eq!(row.0, "original excerpt");
            assert_eq!(
                row.1,
                column_already_present.then(|| "opaque prior context".into())
            );
            let columns: i64 = db.query_row(
                "SELECT COUNT(*) FROM pragma_table_info('agentic_sessions') WHERE name='capture_context_json'", [],
                |row| row.get(0),
            ).unwrap();
            assert_eq!(columns, 1);
        }
    }
}

#[test]
fn native_context_bench_initialization_repairs_only_the_missing_column() {
    let dir = tempfile::tempdir().unwrap();
    let db = open_db(&dir.path().join("test.db")).unwrap();
    db.execute_batch("ALTER TABLE agentic_sessions DROP COLUMN capture_context_json;")
        .unwrap();
    init_bench_schema(&db).unwrap();
    init_bench_schema(&db).unwrap();
    let columns: i64 = db.query_row(
        "SELECT COUNT(*) FROM pragma_table_info('agentic_sessions') WHERE name='capture_context_json'", [],
        |row| row.get(0),
    ).unwrap();
    assert_eq!(columns, 1);
}
