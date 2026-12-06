use hippo_core::storage::open_db;
use hippo_daemon::gh_api::GhApi;
use hippo_daemon::gh_poll::{PollConfig, run_once};
use serde_json::json;
use tempfile::TempDir;
use wiremock::matchers::{method, path};
use wiremock::{Mock, MockServer, ResponseTemplate};

#[tokio::test]
async fn gh_poll_writes_workflow_tables() {
    let server = MockServer::start().await;

    Mock::given(method("GET"))
        .and(path("/repos/me/repo/actions/runs"))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({
            "total_count": 1,
            "workflow_runs": [{
                "id": 5001,
                "head_sha": "cafebabe",
                "head_branch": "audit-branch",
                "status": "completed",
                "conclusion": "failure",
                "event": "push",
                "html_url": "https://github.com/me/repo/actions/runs/5001",
                "run_started_at": "2026-04-22T10:00:00Z",
                "updated_at": "2026-04-22T10:05:00Z",
                "actor": {"login": "audit-bot"}
            }]
        })))
        .mount(&server)
        .await;

    Mock::given(method("GET"))
        .and(path("/repos/me/repo/actions/runs/5001/jobs"))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({
            "total_count": 1,
            "jobs": [{
                "id": 6001, "name": "lint",
                "status": "completed", "conclusion": "failure",
                "started_at": "2026-04-22T10:00:00Z",
                "completed_at": "2026-04-22T10:04:00Z",
                "runner_name": "ubuntu-latest",
                "check_run_url": format!("{}/repos/me/repo/check-runs/6001", server.uri()),
            }]
        })))
        .mount(&server)
        .await;

    Mock::given(method("GET"))
        .and(path("/repos/me/repo/check-runs/6001/annotations"))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!([{
            "annotation_level": "failure",
            "message": "F401 unused import",
            "path": "brain/example.py",
            "start_line": 42
        }])))
        .mount(&server)
        .await;

    Mock::given(method("GET"))
        .and(path("/repos/me/repo/actions/jobs/6001/logs"))
        .respond_with(ResponseTemplate::new(200).set_body_string("audit log"))
        .mount(&server)
        .await;

    let tmp = TempDir::new().unwrap();
    let db_path = tmp.path().join("hippo.db");
    open_db(&db_path).unwrap();

    let api = GhApi::new(server.uri(), "fake-token".into());
    let cfg = PollConfig {
        watched_repos: vec!["me/repo".into()],
        log_excerpt_max_bytes: 1024,
        redact_config_path: None,
    };

    run_once(&api, &db_path, &cfg).await.unwrap();

    let conn = rusqlite::Connection::open(&db_path).unwrap();

    for table in [
        "workflow_runs",
        "workflow_jobs",
        "workflow_annotations",
        "workflow_log_excerpts",
    ] {
        let count: i64 = conn
            .query_row(&format!("SELECT COUNT(*) FROM {table}"), [], |r| r.get(0))
            .unwrap();
        assert_eq!(count, 1, "{table}");
    }
    let (tool, rule): (String, String) = conn
        .query_row(
            "SELECT tool, rule_id FROM workflow_annotations",
            [],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .unwrap();
    assert_eq!((tool.as_str(), rule.as_str()), ("ruff", "F401"));
    let queued: i64 = conn
        .query_row(
            "SELECT COUNT(*) FROM workflow_enrichment_queue WHERE status = 'pending'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(queued, 1);
}
