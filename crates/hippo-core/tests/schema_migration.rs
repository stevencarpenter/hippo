use std::collections::BTreeSet;

use anyhow::{Context, Result};
use hippo_core::storage::{EXPECTED_VERSION, init_bench_schema, open_db};
use rusqlite::Connection;

const FIXTURES: [(i64, &str, &str); 6] = [
    (
        25,
        include_str!("fixtures/schema_v25.sql"),
        "INSERT INTO sessions(id, start_time, shell, hostname, username)
            VALUES (1, 1, 'zsh', 'host', 'user');
         INSERT INTO events(
            id, session_id, timestamp, command, stdout, duration_ms, cwd, hostname, shell, created_at)
            VALUES (2, 1, 10, 'cargo test', 'passed', 3, '/repo', 'host', 'zsh', 10);
         INSERT INTO knowledge_nodes(id, uuid, content, embed_text) VALUES (3, 'node', '{}', 'build');
         INSERT INTO knowledge_node_events VALUES (3, 2);
         INSERT INTO agentic_sessions(
            id, session_id, harness, project_dir, cwd, summary_text, start_time, end_time)
            VALUES (4, 'session', 'codex', 'repo', '/repo', 'migration review', 1, 5);
         INSERT INTO knowledge_node_agentic_sessions VALUES (3, 4);",
    ),
    (
        26,
        include_str!("fixtures/schema_v26.sql"),
        "UPDATE events SET payload_expiry=999 WHERE id=2;
         INSERT INTO deletion_receipts(content_hash, ts, reason, what)
            VALUES ('prior', 1, 'expiry', 'stdout');",
    ),
    (
        27,
        include_str!("fixtures/schema_v27.sql"),
        "INSERT INTO projects(id, canonical_name, first_seen, last_seen) VALUES (5, 'hippo', 1, 2);
         INSERT INTO project_aliases VALUES (5, 'alias');
         UPDATE knowledge_nodes SET project_id=5 WHERE id=3;",
    ),
    (
        28,
        include_str!("fixtures/schema_v28.sql"),
        "UPDATE agentic_sessions SET input_tokens=17, spawn_depth=2,
            hook_names_json='[\"lint\"]', permission_decisions_json='{\"allow\":1}' WHERE id=4;
         INSERT INTO agentic_session_facts(session_id, harness, duration_ms, updated_at)
            VALUES ('session', 'codex', 150, 1);",
    ),
    (29, include_str!("fixtures/schema_v29.sql"), "SELECT 1;"),
    (
        30,
        include_str!("fixtures/schema_v30.sql"),
        "UPDATE agentic_sessions SET capture_context_json='prior context' WHERE id=4;",
    ),
];

fn schema(db: &Connection) -> rusqlite::Result<BTreeSet<String>> {
    db.prepare(
        "SELECT json_array(type, name, tbl_name,
                     CASE WHEN type='trigger' AND tbl_name='eval_verdicts' THEN sql END)
           FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*'
         UNION ALL
         SELECT json_array('column', m.name, c.name, c.type, c.\"notnull\", c.dflt_value, c.pk,
                     CASE WHEN m.name GLOB 'eval_*' OR m.name IN ('agentic_sessions', 'agentic_session_facts')
                          THEN c.cid END)
           FROM sqlite_schema m, pragma_table_info(m.name) c WHERE m.type='table'
         UNION ALL
         SELECT json_array('fk', m.name, fk.\"from\", fk.\"table\", fk.\"to\", fk.on_delete)
           FROM sqlite_schema m, pragma_foreign_key_list(m.name) fk WHERE m.type='table'",
    )?
    .query_map([], |row| row.get(0))?
    .collect()
}

fn check_upgrade(start: i64, fresh: &BTreeSet<String>) -> Result<()> {
    let tmp = tempfile::tempdir()?;
    let path = tmp.path().join("restored.db");
    let old = Connection::open(&path)?;
    old.execute_batch("PRAGMA foreign_keys=ON")?;
    for (_, ddl, seed) in FIXTURES
        .iter()
        .take_while(|(version, _, _)| *version <= start)
    {
        old.execute_batch(ddl)?;
        old.execute_batch(seed)?;
    }
    assert_eq!(
        old.pragma_query_value(None, "user_version", |r| r.get::<_, i64>(0))?,
        start
    );
    drop(old);

    for retry in [false, true] {
        let db = open_db(&path)?;
        assert_eq!(
            db.pragma_query_value(None, "user_version", |r| r.get::<_, i64>(0))?,
            EXPECTED_VERSION
        );
        let migrated = schema(&db)?;
        let differences: Vec<_> = fresh.symmetric_difference(&migrated).collect();
        assert!(
            differences.is_empty(),
            "v{start} schema differs from fresh: {differences:?}"
        );
        let event: (String, String, Option<i64>, String, Option<String>) = db.query_row(
            "SELECT e.command, e.stdout, e.payload_expiry, n.embed_text, p.alias
             FROM knowledge_nodes n
             JOIN knowledge_node_events ne ON ne.knowledge_node_id=n.id
             JOIN events e ON e.id=ne.event_id
             LEFT JOIN project_aliases p ON p.canonical_id=n.project_id
             WHERE n.uuid='node'",
            [],
            |row| row.try_into(),
        )?;
        assert_eq!(
            event,
            (
                "cargo test".into(),
                "passed".into(),
                (start >= 26).then_some(999),
                "build".into(),
                (start >= 27).then(|| "alias".to_string()),
            ),
            "v{start} event and project"
        );

        let segment: (String, i64, String, String, Option<i64>, Option<i64>) = db.query_row(
            "SELECT a.summary_text, a.input_tokens, a.hook_names_json, a.permission_decisions_json,
                    a.spawn_depth, f.duration_ms
             FROM knowledge_node_agentic_sessions links
             JOIN agentic_sessions a ON a.id=links.agentic_session_id
             LEFT JOIN agentic_session_facts f ON f.session_id=a.session_id AND f.harness=a.harness
             WHERE links.knowledge_node_id=3",
            [],
            |row| row.try_into(),
        )?;
        let expected_segment = if start >= 28 {
            (
                "migration review".into(),
                17,
                r#"["lint"]"#.into(),
                r#"{"allow":1}"#.into(),
                Some(2),
                Some(150),
            )
        } else {
            (
                "migration review".into(),
                0,
                "[]".into(),
                "{}".into(),
                None,
                None,
            )
        };
        assert_eq!(
            segment, expected_segment,
            "v{start} agentic session and facts"
        );
        let context: (Option<String>, Option<String>) = db.query_row(
            "SELECT capture_context_json, launcher FROM agentic_sessions WHERE id=4",
            [],
            |row| row.try_into(),
        )?;
        assert_eq!(
            context,
            ((start >= 30).then(|| "prior context".to_string()), None),
            "v{start} native context is kept and no launcher is invented"
        );
        let has_receipt = db
            .prepare("SELECT 1 FROM deletion_receipts WHERE content_hash='prior'")?
            .exists([])?;
        assert_eq!(has_receipt, start >= 26, "v{start} deletion receipt");
        let has_review = db
            .prepare("SELECT 1 FROM eval_review_runs WHERE run_id='review'")?
            .exists([])?;
        assert_eq!(has_review, retry, "v{start} review after retry");
        assert!(
            !db.prepare("PRAGMA foreign_key_check")?.exists([])?,
            "v{start} has broken references"
        );

        if !retry {
            db.execute_batch(
                "INSERT INTO eval_review_runs
                 (run_id, agent, mode, repo, base, base_sha, head_sha, input_sha256,
                  started_at, finished_at, ingested_at)
                 VALUES ('review', 'codex', 'review', 'repo', 'main', 'base', 'head', 'digest', 1, 2, 3);",
            )?;
            db.pragma_update(None, "user_version", start)?;
        }
    }
    Ok(())
}

#[test]
fn populated_supported_schemas_upgrade_to_current() -> Result<()> {
    let tmp = tempfile::tempdir()?;
    let fresh = schema(&open_db(&tmp.path().join("fresh.db"))?)?;
    for version in 25..EXPECTED_VERSION {
        check_upgrade(version, &fresh).with_context(|| format!("migrate from v{version}"))?;
    }
    Ok(())
}

#[test]
fn bench_initialization_restores_a_missing_launcher_column() -> Result<()> {
    let tmp = tempfile::tempdir()?;
    let db = open_db(&tmp.path().join("bench.db"))?;
    let fresh = schema(&db)?;
    db.execute_batch("ALTER TABLE agentic_sessions DROP COLUMN launcher;")?;
    for _ in 0..2 {
        init_bench_schema(&db)?;
        assert_eq!(schema(&db)?, fresh);
    }
    Ok(())
}
