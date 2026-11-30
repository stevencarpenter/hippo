#[cfg(feature = "otel")]
mod otel_tests {
    use hippo_daemon::telemetry;

    /// A Tokio runtime is required because the OTLP gRPC exporter (tonic) spawns
    /// background tasks that need a reactor.
    #[tokio::test]
    async fn test_telemetry_init_shutdown() {
        let guard = telemetry::init("test-service", "http://localhost:19999", std::io::stderr)
            .expect("telemetry init should succeed even without a collector");
        guard.shutdown();
    }
}
