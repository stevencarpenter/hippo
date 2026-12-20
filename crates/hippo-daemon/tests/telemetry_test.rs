#[cfg(feature = "otel")]
mod otel_tests {
    use hippo_daemon::telemetry;

    /// The tonic OTLP exporter spawns tasks on a Tokio runtime.
    #[tokio::test]
    async fn test_telemetry_init_shutdown() {
        let guard = telemetry::init("test-service", "http://localhost:19999", std::io::stderr)
            .expect("telemetry init should succeed even without a collector");
        tokio::task::spawn_blocking(move || guard.shutdown())
            .await
            .unwrap();
    }
}
