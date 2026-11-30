mod common;

use common::{test_config, wait_for_daemon};
use hippo_core::protocol::{DaemonRequest, DaemonResponse};

#[tokio::test]
async fn source_health_heartbeat_updated_on_nm_request() {
    let config = test_config();
    let socket_path = config.socket_path();
    let db_path = config.db_path();

    let run_config = config.clone();
    let daemon_handle = tokio::spawn(async move { hippo_daemon::daemon::run(run_config).await });
    wait_for_daemon(&socket_path).await;

    let ts = chrono::Utc::now().timestamp_millis();

    let resp = hippo_daemon::commands::send_request(
        &socket_path,
        &DaemonRequest::UpdateSourceHealthHeartbeat {
            source: "browser".to_string(),
            ts,
            last_error_msg: None,
        },
    )
    .await
    .expect("send_request failed");

    assert!(
        matches!(resp, DaemonResponse::Ack),
        "expected Ack, got {resp:?}"
    );

    tokio::time::sleep(std::time::Duration::from_millis(50)).await;

    let conn = hippo_core::storage::open_db(&db_path).unwrap();
    let saved_ts: Option<i64> = conn
        .query_row(
            "SELECT last_heartbeat_ts FROM source_health WHERE source = 'browser'",
            [],
            |row| row.get(0),
        )
        .expect("source_health.browser row not found");

    assert_eq!(
        saved_ts,
        Some(ts),
        "last_heartbeat_ts should equal the ts we sent"
    );

    let _ = hippo_daemon::commands::send_request(&socket_path, &DaemonRequest::Shutdown).await;
    let _ = daemon_handle.await;
}

#[tokio::test]
async fn source_health_heartbeat_second_call_overwrites_first() {
    let config = test_config();
    let socket_path = config.socket_path();
    let db_path = config.db_path();

    let run_config = config.clone();
    let daemon_handle = tokio::spawn(async move { hippo_daemon::daemon::run(run_config).await });
    wait_for_daemon(&socket_path).await;

    let ts1 = chrono::Utc::now().timestamp_millis() - 60_000;
    let ts2 = chrono::Utc::now().timestamp_millis();

    for ts in [ts1, ts2] {
        let resp = hippo_daemon::commands::send_request(
            &socket_path,
            &DaemonRequest::UpdateSourceHealthHeartbeat {
                source: "browser".to_string(),
                ts,
                last_error_msg: None,
            },
        )
        .await
        .unwrap();
        assert!(matches!(resp, DaemonResponse::Ack));
    }

    tokio::time::sleep(std::time::Duration::from_millis(50)).await;

    let conn = hippo_core::storage::open_db(&db_path).unwrap();
    let saved_ts: Option<i64> = conn
        .query_row(
            "SELECT last_heartbeat_ts FROM source_health WHERE source = 'browser'",
            [],
            |row| row.get(0),
        )
        .unwrap();

    assert_eq!(
        saved_ts,
        Some(ts2),
        "last_heartbeat_ts should hold the most recent ts"
    );

    let _ = hippo_daemon::commands::send_request(&socket_path, &DaemonRequest::Shutdown).await;
    let _ = daemon_handle.await;
}

#[tokio::test]
async fn source_health_heartbeat_responds_within_500ms() {
    let config = test_config();
    let socket_path = config.socket_path();

    let run_config = config.clone();
    let daemon_handle = tokio::spawn(async move { hippo_daemon::daemon::run(run_config).await });
    wait_for_daemon(&socket_path).await;

    let ts = chrono::Utc::now().timestamp_millis();
    let start = std::time::Instant::now();

    let resp = hippo_daemon::commands::send_request(
        &socket_path,
        &DaemonRequest::UpdateSourceHealthHeartbeat {
            source: "browser".to_string(),
            ts,
            last_error_msg: None,
        },
    )
    .await
    .unwrap();

    let elapsed = start.elapsed();
    assert!(matches!(resp, DaemonResponse::Ack));
    assert!(
        elapsed < std::time::Duration::from_millis(500),
        "heartbeat round-trip took {elapsed:?} (> 500ms)"
    );

    let _ = hippo_daemon::commands::send_request(&socket_path, &DaemonRequest::Shutdown).await;
    let _ = daemon_handle.await;
}

#[tokio::test]
async fn source_health_heartbeat_persists_and_clears_extension_error() {
    let config = test_config();
    let socket_path = config.socket_path();
    let db_path = config.db_path();

    let run_config = config.clone();
    let daemon_handle = tokio::spawn(async move { hippo_daemon::daemon::run(run_config).await });
    wait_for_daemon(&socket_path).await;

    let ts = chrono::Utc::now().timestamp_millis();
    let err = "Error: Native host not found";

    let resp = hippo_daemon::commands::send_request(
        &socket_path,
        &DaemonRequest::UpdateSourceHealthHeartbeat {
            source: "browser".to_string(),
            ts,
            last_error_msg: Some(err.to_string()),
        },
    )
    .await
    .expect("send_request failed");
    assert!(matches!(resp, DaemonResponse::Ack));

    tokio::time::sleep(std::time::Duration::from_millis(50)).await;

    let conn = hippo_core::storage::open_db(&db_path).unwrap();
    let saved_err: Option<String> = conn
        .query_row(
            "SELECT last_error_msg FROM source_health WHERE source = 'browser'",
            [],
            |row| row.get(0),
        )
        .unwrap();
    assert_eq!(saved_err.as_deref(), Some(err));

    let clear = hippo_daemon::commands::send_request(
        &socket_path,
        &DaemonRequest::UpdateSourceHealthHeartbeat {
            source: "browser".to_string(),
            ts: ts + 1,
            last_error_msg: None,
        },
    )
    .await
    .unwrap();
    assert!(matches!(clear, DaemonResponse::Ack));

    tokio::time::sleep(std::time::Duration::from_millis(50)).await;

    let cleared: Option<String> = conn
        .query_row(
            "SELECT last_error_msg FROM source_health WHERE source = 'browser'",
            [],
            |row| row.get(0),
        )
        .unwrap();
    assert!(cleared.is_none(), "error should clear on healthy heartbeat");

    let _ = hippo_daemon::commands::send_request(&socket_path, &DaemonRequest::Shutdown).await;
    let _ = daemon_handle.await;
}

#[tokio::test]
async fn source_health_heartbeat_truncates_long_extension_error() {
    let config = test_config();
    let socket_path = config.socket_path();
    let db_path = config.db_path();

    let run_config = config.clone();
    let daemon_handle = tokio::spawn(async move { hippo_daemon::daemon::run(run_config).await });
    wait_for_daemon(&socket_path).await;

    let long_err = "e".repeat(600);
    let resp = hippo_daemon::commands::send_request(
        &socket_path,
        &DaemonRequest::UpdateSourceHealthHeartbeat {
            source: "browser".to_string(),
            ts: chrono::Utc::now().timestamp_millis(),
            last_error_msg: Some(long_err.clone()),
        },
    )
    .await
    .unwrap();
    assert!(matches!(resp, DaemonResponse::Ack));

    tokio::time::sleep(std::time::Duration::from_millis(50)).await;

    let conn = hippo_core::storage::open_db(&db_path).unwrap();
    let saved: String = conn
        .query_row(
            "SELECT last_error_msg FROM source_health WHERE source = 'browser'",
            [],
            |row| row.get(0),
        )
        .unwrap();
    assert_eq!(saved.len(), 512);

    let _ = hippo_daemon::commands::send_request(&socket_path, &DaemonRequest::Shutdown).await;
    let _ = daemon_handle.await;
}
