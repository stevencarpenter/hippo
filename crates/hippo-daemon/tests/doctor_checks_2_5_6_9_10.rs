mod doctor {
    mod checks_2_5_6_9_10 {
        use std::fs;
        use std::io::Write;
        use std::os::unix::fs::PermissionsExt;
        use std::time::{Duration, SystemTime};

        use hippo_daemon::commands::{
            check_claude_session_db, check_fallback_age, check_nm_manifest, check_schema_version,
            check_session_hook_log,
        };
        use tempfile::tempdir;

        fn open_test_db(dir: &std::path::Path) -> rusqlite::Connection {
            let db_path = dir.join("hippo.db");
            hippo_core::storage::open_db(&db_path).expect("open_db")
        }

        fn write_valid_manifest(nm_dir: &std::path::Path) -> std::path::PathBuf {
            fs::create_dir_all(nm_dir).unwrap();
            let wrapper = nm_dir.join("hippo-native-messaging");
            fs::write(&wrapper, "#!/bin/bash\nexec hippo native-messaging-host\n").unwrap();
            fs::set_permissions(&wrapper, fs::Permissions::from_mode(0o755)).unwrap();

            let manifest = nm_dir.join("hippo_daemon.json");
            let json = serde_json::json!({
                "name": "hippo_daemon",
                "description": "Hippo knowledge capture daemon",
                "path": wrapper.to_string_lossy(),
                "type": "stdio",
                "allowed_extensions": ["hippo-browser@local"],
            });
            fs::write(&manifest, serde_json::to_string_pretty(&json).unwrap()).unwrap();
            manifest
        }

        fn back_date_file(path: &std::path::Path, age: Duration) {
            let past = SystemTime::now().checked_sub(age).unwrap();
            let times = fs::FileTimes::new().set_modified(past);
            let file = fs::OpenOptions::new()
                .write(true)
                .open(path)
                .expect("open for back-dating");
            file.set_times(times).expect("set_times");
        }

        fn insert_session_row(conn: &rusqlite::Connection, session_id: &str) {
            conn.execute(
                "INSERT OR IGNORE INTO agentic_sessions \
                 (session_id, harness, segment_index, project_dir, cwd, start_time, end_time, \
                  summary_text, message_count, source_file, is_subagent, created_at) \
                 VALUES (?, 'claude-code', 0, '', '/', unixepoch('now')*1000, unixepoch('now')*1000, \
                         '', 0, '', 0, unixepoch('now')*1000)",
                rusqlite::params![session_id],
            )
            .unwrap();
        }

        fn insert_probe_session_row(conn: &rusqlite::Connection, session_id: &str) {
            conn.execute(
                "INSERT OR IGNORE INTO agentic_sessions \
                 (session_id, harness, segment_index, project_dir, cwd, start_time, end_time, \
                  summary_text, message_count, source_file, is_subagent, created_at, probe_tag) \
                 VALUES (?, 'claude-code', 0, '', '/', unixepoch('now')*1000, unixepoch('now')*1000, \
                         '', 0, '', 0, unixepoch('now')*1000, 'probe-test')",
                rusqlite::params![session_id],
            )
            .unwrap();
        }

        #[test]
        fn check_2_missing_manifest_fails() {
            let tmp = tempdir().unwrap();
            let manifest = tmp.path().join("hippo_daemon.json");
            let fail = check_nm_manifest(&manifest, false);
            assert_eq!(fail, 1, "missing manifest must fail");
        }

        #[test]
        fn check_2_valid_manifest_passes() {
            let tmp = tempdir().unwrap();
            let manifest = write_valid_manifest(tmp.path());
            let fail = check_nm_manifest(&manifest, false);
            assert_eq!(fail, 0, "valid manifest must pass");
        }

        #[test]
        fn check_2_invalid_json_fails() {
            let tmp = tempdir().unwrap();
            let manifest = tmp.path().join("hippo_daemon.json");
            fs::write(&manifest, "not valid json{{").unwrap();
            let fail = check_nm_manifest(&manifest, false);
            assert_eq!(fail, 1, "invalid JSON must fail");
        }

        #[test]
        fn check_2_non_executable_path_fails() {
            let tmp = tempdir().unwrap();
            let wrapper = tmp.path().join("hippo-nm");
            fs::write(&wrapper, "#!/bin/bash\n").unwrap();
            fs::set_permissions(&wrapper, fs::Permissions::from_mode(0o644)).unwrap();

            let manifest = tmp.path().join("hippo_daemon.json");
            let json = serde_json::json!({
                "name": "hippo_daemon",
                "path": wrapper.to_string_lossy(),
                "type": "stdio",
                "allowed_extensions": ["hippo-browser@local"],
            });
            fs::write(&manifest, serde_json::to_string_pretty(&json).unwrap()).unwrap();

            let fail = check_nm_manifest(&manifest, false);
            assert_eq!(fail, 1, "non-executable wrapper must fail");
        }

        #[test]
        fn check_2_missing_extension_id_fails() {
            let tmp = tempdir().unwrap();
            let wrapper = tmp.path().join("hippo-nm");
            fs::write(&wrapper, "#!/bin/bash\n").unwrap();
            fs::set_permissions(&wrapper, fs::Permissions::from_mode(0o755)).unwrap();

            let manifest = tmp.path().join("hippo_daemon.json");
            let json = serde_json::json!({
                "name": "hippo_daemon",
                "path": wrapper.to_string_lossy(),
                "type": "stdio",
                "allowed_extensions": [],
            });
            fs::write(&manifest, serde_json::to_string_pretty(&json).unwrap()).unwrap();

            let fail = check_nm_manifest(&manifest, false);
            assert_eq!(fail, 1, "empty allowed_extensions must fail");
        }

        #[test]
        fn check_2_explain_output_does_not_panic() {
            let tmp = tempdir().unwrap();
            let manifest = tmp.path().join("hippo_daemon.json");
            let _ = check_nm_manifest(&manifest, true);
        }

        #[test]
        fn check_2_directory_path_fails() {
            let tmp = tempdir().unwrap();
            let dir_path = tmp.path().join("some-dir");
            fs::create_dir_all(&dir_path).unwrap();

            let manifest = tmp.path().join("hippo_daemon.json");
            let json = serde_json::json!({
                "name": "hippo_daemon",
                "path": dir_path.to_string_lossy(),
                "type": "stdio",
                "allowed_extensions": ["hippo-browser@local"],
            });
            fs::write(&manifest, serde_json::to_string_pretty(&json).unwrap()).unwrap();

            let fail = check_nm_manifest(&manifest, false);
            assert_eq!(fail, 1, "directory as `path` must fail");
        }

        #[test]
        fn check_5_active_session_missing_from_db_fails() {
            let tmp = tempdir().unwrap();
            let conn = open_test_db(tmp.path());

            let projects = tmp.path().join("projects/abc");
            fs::create_dir_all(&projects).unwrap();
            let jsonl = projects.join("session-uuid-1234.jsonl");
            fs::write(&jsonl, "{}\n").unwrap();

            let fail =
                check_claude_session_db(&tmp.path().join("projects"), tmp.path(), &conn, false);
            assert_eq!(fail, 1, "active session absent from DB must yield fail=1");
        }

        #[test]
        fn check_5_active_session_present_in_db_passes() {
            let tmp = tempdir().unwrap();
            let conn = open_test_db(tmp.path());

            let projects = tmp.path().join("projects/abc");
            fs::create_dir_all(&projects).unwrap();
            let session_id = "session-uuid-5678";
            let jsonl = projects.join(format!("{session_id}.jsonl"));
            fs::write(&jsonl, "{}\n").unwrap();

            insert_session_row(&conn, session_id);

            let fail =
                check_claude_session_db(&tmp.path().join("projects"), tmp.path(), &conn, false);
            assert_eq!(fail, 0, "active session in DB must pass");
        }

        #[test]
        fn check_5_probe_session_row_does_not_satisfy_active_jsonl() {
            let tmp = tempdir().unwrap();
            let conn = open_test_db(tmp.path());

            let projects = tmp.path().join("projects/abc");
            fs::create_dir_all(&projects).unwrap();
            let session_id = "probe-only-session";
            let jsonl = projects.join(format!("{session_id}.jsonl"));
            fs::write(&jsonl, "{}\n").unwrap();

            insert_probe_session_row(&conn, session_id);

            let fail =
                check_claude_session_db(&tmp.path().join("projects"), tmp.path(), &conn, false);
            assert_eq!(
                fail, 1,
                "synthetic probe rows must not satisfy active JSONL reconciliation"
            );
        }

        #[test]
        fn check_5_no_active_sessions_is_not_data() {
            let tmp = tempdir().unwrap();
            let conn = open_test_db(tmp.path());

            let projects = tmp.path().join("projects/abc");
            fs::create_dir_all(&projects).unwrap();
            let jsonl = projects.join("old-session.jsonl");
            fs::write(&jsonl, "{}\n").unwrap();
            back_date_file(&jsonl, Duration::from_secs(600));

            let fail =
                check_claude_session_db(&tmp.path().join("projects"), tmp.path(), &conn, false);
            assert_eq!(fail, 0, "no active sessions → [--], not a failure");
        }

        #[test]
        fn check_5_workflow_journal_is_not_an_active_session() {
            let tmp = tempdir().unwrap();
            let conn = open_test_db(tmp.path());

            let workflow_dir = tmp
                .path()
                .join("projects/encoded-proj/parent-uuid/subagents/workflows/wf_abc");
            fs::create_dir_all(&workflow_dir).unwrap();
            fs::write(
                workflow_dir.join("journal.jsonl"),
                "{\"type\":\"started\",\"agentId\":\"agent-a123\"}\n",
            )
            .unwrap();

            let fail =
                check_claude_session_db(&tmp.path().join("projects"), tmp.path(), &conn, false);
            assert_eq!(
                fail, 0,
                "workflow journal JSONL files are orchestration metadata, not sessions"
            );
        }

        #[test]
        fn check_5_journal_with_unrelated_workflows_and_subagents_is_active() {
            let tmp = tempdir().unwrap();
            let conn = open_test_db(tmp.path());

            let unrelated_dir = tmp
                .path()
                .join("projects/encoded-proj/workflows/scratch/subagents/not-a-workflow");
            fs::create_dir_all(&unrelated_dir).unwrap();
            fs::write(unrelated_dir.join("journal.jsonl"), "{}\n").unwrap();

            let fail =
                check_claude_session_db(&tmp.path().join("projects"), tmp.path(), &conn, false);
            assert_eq!(
                fail, 1,
                "journal.jsonl is active unless it is under subagents/.../workflows"
            );
        }

        #[test]
        fn check_5_missing_sessions_capped_at_3() {
            let tmp = tempdir().unwrap();
            let conn = open_test_db(tmp.path());

            let projects = tmp.path().join("projects/abc");
            fs::create_dir_all(&projects).unwrap();

            for i in 0..5u32 {
                let jsonl = projects.join(format!("session-{i}.jsonl"));
                fs::write(&jsonl, "{}\n").unwrap();
            }

            let fail =
                check_claude_session_db(&tmp.path().join("projects"), tmp.path(), &conn, false);
            assert_eq!(
                fail, 3,
                "fail_count must be capped at 3 regardless of missing count"
            );
        }

        #[test]
        fn check_5_nonexistent_projects_dir_is_not_data() {
            let tmp = tempdir().unwrap();
            let conn = open_test_db(tmp.path());

            let fail =
                check_claude_session_db(&tmp.path().join("no-such-dir"), tmp.path(), &conn, false);
            assert_eq!(fail, 0, "non-existent projects dir → [--], not a failure");
        }

        #[test]
        fn check_5_subagent_jsonl_detected_recursively() {
            let tmp = tempdir().unwrap();
            let conn = open_test_db(tmp.path());

            let subagent_dir = tmp
                .path()
                .join("projects/encoded-proj/parent-uuid/subagents");
            fs::create_dir_all(&subagent_dir).unwrap();
            let session_id = "subagent-session-abc";
            let jsonl = subagent_dir.join(format!("{session_id}.jsonl"));
            fs::write(&jsonl, "{}\n").unwrap();

            let fail =
                check_claude_session_db(&tmp.path().join("projects"), tmp.path(), &conn, false);
            assert_eq!(fail, 1, "nested subagent JSONL absent from DB must fail");
        }

        #[test]
        fn check_5_subagent_jsonl_in_db_passes() {
            let tmp = tempdir().unwrap();
            let conn = open_test_db(tmp.path());

            let subagent_dir = tmp
                .path()
                .join("projects/encoded-proj/parent-uuid/subagents");
            fs::create_dir_all(&subagent_dir).unwrap();
            let session_id = "subagent-session-xyz";
            let jsonl = subagent_dir.join(format!("{session_id}.jsonl"));
            fs::write(&jsonl, "{}\n").unwrap();
            insert_session_row(&conn, session_id);

            let fail =
                check_claude_session_db(&tmp.path().join("projects"), tmp.path(), &conn, false);
            assert_eq!(fail, 0, "nested subagent JSONL present in DB must pass");
        }

        fn write_hook_log(log_path: &std::path::Path, age_secs_list: &[u64]) {
            let mut f = fs::File::create(log_path).unwrap();
            for &age_secs in age_secs_list {
                let ts = chrono::Utc::now() - chrono::TimeDelta::seconds(age_secs as i64);
                writeln!(
                    f,
                    "{} hook invoked, input={{}}",
                    ts.to_rfc3339_opts(chrono::SecondsFormat::Secs, true)
                )
                .unwrap();
            }
        }

        #[test]
        fn check_6_three_invocations_no_db_rows_fails() {
            let tmp = tempdir().unwrap();
            let conn = open_test_db(tmp.path());

            let log = tmp.path().join("session-hook-debug.log");
            write_hook_log(&log, &[10, 60, 120]);

            let fail = check_session_hook_log(&log, tmp.path(), &conn, false);
            assert_eq!(fail, 1, "≥3 invocations with 0 DB rows must fail");
        }

        #[test]
        fn check_6_two_invocations_no_db_rows_warns_not_fails() {
            let tmp = tempdir().unwrap();
            let conn = open_test_db(tmp.path());

            let log = tmp.path().join("session-hook-debug.log");
            write_hook_log(&log, &[10, 60]);

            let fail = check_session_hook_log(&log, tmp.path(), &conn, false);
            assert_eq!(fail, 0, "< 3 invocations with 0 DB rows is [WW], not [!!]");
        }

        #[test]
        fn check_6_no_log_file_is_no_data() {
            let tmp = tempdir().unwrap();
            let conn = open_test_db(tmp.path());

            let log = tmp.path().join("session-hook-debug.log");
            let fail = check_session_hook_log(&log, tmp.path(), &conn, false);
            assert_eq!(
                fail, 0,
                "missing log file → [--] no activity, not a failure"
            );
        }

        #[test]
        fn check_6_invocations_with_db_rows_passes() {
            let tmp = tempdir().unwrap();
            let conn = open_test_db(tmp.path());

            let log = tmp.path().join("session-hook-debug.log");
            write_hook_log(&log, &[30, 90, 150]);

            insert_session_row(&conn, "recent-session-abc");

            let fail = check_session_hook_log(&log, tmp.path(), &conn, false);
            assert_eq!(fail, 0, "invocations + DB rows → [OK]");
        }

        #[test]
        fn check_6_probe_session_rows_do_not_satisfy_hook_reconciliation() {
            let tmp = tempdir().unwrap();
            let conn = open_test_db(tmp.path());

            let log = tmp.path().join("session-hook-debug.log");
            write_hook_log(&log, &[10, 60, 120]);

            insert_probe_session_row(&conn, "probe-only-hook-row");

            let fail = check_session_hook_log(&log, tmp.path(), &conn, false);
            assert_eq!(
                fail, 1,
                "synthetic probe rows must not make hook reconciliation look healthy"
            );
        }

        #[test]
        fn check_6_old_log_lines_outside_1h_not_counted() {
            let tmp = tempdir().unwrap();
            let conn = open_test_db(tmp.path());

            let log = tmp.path().join("session-hook-debug.log");
            write_hook_log(&log, &[3700, 4000, 5000, 6000, 7200]);

            let fail = check_session_hook_log(&log, tmp.path(), &conn, false);
            assert_eq!(fail, 0, "invocations outside 1h window should not count");
        }

        #[test]
        fn check_9_no_fallback_files_passes() {
            let tmp = tempdir().unwrap();
            let fallback = tmp.path().join("fallback");
            fs::create_dir_all(&fallback).unwrap();

            let fail = check_fallback_age(&fallback, true, false);
            assert_eq!(fail, 0, "no fallback files → [OK]");
        }

        #[test]
        fn check_9_stale_file_daemon_up_fails() {
            let tmp = tempdir().unwrap();
            let fallback = tmp.path().join("fallback");
            fs::create_dir_all(&fallback).unwrap();

            let old_file = fallback.join("2026-04-01.jsonl");
            fs::write(&old_file, "{}\n").unwrap();
            back_date_file(&old_file, Duration::from_secs(25 * 3600));

            let fail = check_fallback_age(&fallback, true, false);
            assert_eq!(fail, 1, "stale file with daemon up must fail");
        }

        #[test]
        fn check_9_stale_file_daemon_down_warns_not_fails() {
            let tmp = tempdir().unwrap();
            let fallback = tmp.path().join("fallback");
            fs::create_dir_all(&fallback).unwrap();

            let old_file = fallback.join("2026-04-01.jsonl");
            fs::write(&old_file, "{}\n").unwrap();
            back_date_file(&old_file, Duration::from_secs(25 * 3600));

            let fail = check_fallback_age(&fallback, false, false);
            assert_eq!(fail, 0, "stale file with daemon down → [WW], not [!!]");
        }

        #[test]
        fn check_9_fresh_file_warns_not_fails() {
            let tmp = tempdir().unwrap();
            let fallback = tmp.path().join("fallback");
            fs::create_dir_all(&fallback).unwrap();

            let fresh = fallback.join("today.jsonl");
            fs::write(&fresh, "{}\n").unwrap();

            let fail = check_fallback_age(&fallback, true, false);
            assert_eq!(fail, 0, "fresh file → [WW] not [!!]");
        }

        #[test]
        fn check_9_explain_on_stale_does_not_panic() {
            let tmp = tempdir().unwrap();
            let fallback = tmp.path().join("fallback");
            fs::create_dir_all(&fallback).unwrap();

            let old = fallback.join("old.jsonl");
            fs::write(&old, "{}\n").unwrap();
            back_date_file(&old, Duration::from_secs(25 * 3600));

            let _ = check_fallback_age(&fallback, true, true);
        }

        #[test]
        fn check_10_version_match_passes() {
            let tmp = tempdir().unwrap();
            let conn = open_test_db(tmp.path());

            let current_version: i64 = conn
                .query_row("PRAGMA user_version", [], |r| r.get(0))
                .unwrap();

            let brain_json = serde_json::json!({
                "expected_schema_version": current_version,
                "accepted_read_versions": [],
            });

            let fail = check_schema_version(&conn, Some(&brain_json), false);
            assert_eq!(fail, 0, "matching versions must pass");
        }

        #[test]
        fn check_10_version_mismatch_fails() {
            let tmp = tempdir().unwrap();
            let conn = open_test_db(tmp.path());

            let brain_json = serde_json::json!({
                "expected_schema_version": 9999,
                "accepted_read_versions": [],
            });

            let fail = check_schema_version(&conn, Some(&brain_json), false);
            assert_eq!(fail, 1, "version mismatch must fail");
        }

        #[test]
        fn check_10_db_version_in_accepted_read_versions_passes() {
            let tmp = tempdir().unwrap();
            let conn = open_test_db(tmp.path());

            let current_version: i64 = conn
                .query_row("PRAGMA user_version", [], |r| r.get(0))
                .unwrap();

            let brain_json = serde_json::json!({
                "expected_schema_version": current_version + 1,
                "accepted_read_versions": [current_version],
            });

            let fail = check_schema_version(&conn, Some(&brain_json), false);
            assert_eq!(fail, 0, "version in accepted_read_versions must pass");
        }

        #[test]
        fn check_10_brain_unreachable_is_not_data() {
            let tmp = tempdir().unwrap();
            let conn = open_test_db(tmp.path());

            let fail = check_schema_version(&conn, None, false);
            assert_eq!(fail, 0, "brain unreachable → [--], not a failure");
        }

        #[test]
        fn check_10_brain_json_missing_field_is_not_data() {
            let tmp = tempdir().unwrap();
            let conn = open_test_db(tmp.path());

            let brain_json = serde_json::json!({ "status": "ok" });
            let fail = check_schema_version(&conn, Some(&brain_json), false);
            assert_eq!(fail, 0, "missing field → [--], not a failure");
        }

        #[test]
        fn doctor_perf_budget() {
            let tmp = tempdir().unwrap();
            let conn = open_test_db(tmp.path());

            for i in 0..10u32 {
                insert_session_row(&conn, &format!("perf-session-{i}"));
            }

            let nm_dir = tmp.path().join("nm_hosts");
            let manifest = write_valid_manifest(&nm_dir);

            let projects = tmp.path().join("projects/proj1");
            fs::create_dir_all(&projects).unwrap();
            let session_id = "perf-session-0";
            fs::write(projects.join(format!("{session_id}.jsonl")), "{}\n").unwrap();

            let log = tmp.path().join("session-hook-debug.log");
            {
                let mut f = fs::File::create(&log).unwrap();
                let ts = chrono::Utc::now();
                writeln!(
                    f,
                    "{} hook invoked, input={{}}",
                    ts.to_rfc3339_opts(chrono::SecondsFormat::Secs, true)
                )
                .unwrap();
            }

            let fallback = tmp.path().join("fallback");
            fs::create_dir_all(&fallback).unwrap();
            fs::write(fallback.join("today.jsonl"), "{}\n").unwrap();

            let db_ver: i64 = conn
                .query_row("PRAGMA user_version", [], |r| r.get(0))
                .unwrap();
            let brain_json = serde_json::json!({
                "expected_schema_version": db_ver,
                "accepted_read_versions": [],
            });

            let start = std::time::Instant::now();

            let _ = check_nm_manifest(&manifest, false);
            let _ = check_claude_session_db(&tmp.path().join("projects"), tmp.path(), &conn, false);
            let _ = check_session_hook_log(&log, tmp.path(), &conn, false);
            let _ = check_fallback_age(&fallback, true, false);
            let _ = check_schema_version(&conn, Some(&brain_json), false);

            let elapsed = start.elapsed();
            assert!(
                elapsed < Duration::from_secs(2),
                "all five checks combined took {:?}, must be < 2s",
                elapsed
            );
        }
    }
}
