//! OpenTelemetry process CPU utilization, CPU time, and resident and virtual memory.

use opentelemetry::global;
use std::process;
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};
use sysinfo::{Pid, ProcessRefreshKind, ProcessesToUpdate, System};
use tokio::time::{self, Duration};

const REFRESH_INTERVAL_SECS: u64 = 10;

struct Samples {
    cpu_ratio_x10k: AtomicU64,
    rss_bytes: AtomicU64,
    vms_bytes: AtomicU64,
    accumulated_cpu_ms: AtomicU64,
}

impl Samples {
    const fn new() -> Self {
        Self {
            cpu_ratio_x10k: AtomicU64::new(0),
            rss_bytes: AtomicU64::new(0),
            vms_bytes: AtomicU64::new(0),
            accumulated_cpu_ms: AtomicU64::new(0),
        }
    }
}

/// Register process.* observable gauges + spawn the refresh task. Call once,
/// from `daemon::run` after telemetry init, under `cfg(feature = "otel")`.
///
/// Gauges stay alive because the SDK retains them via the registered callback;
/// we drop the builder return values to avoid holding handles we don't need.
pub fn register() {
    let samples = Arc::new(Samples::new());
    spawn_refresh_task(Arc::clone(&samples));

    let meter = global::meter("hippo-daemon");

    let s_cpu = Arc::clone(&samples);
    let _ = meter
        .f64_observable_gauge("process.cpu.utilization")
        .with_description("Difference in process.cpu.time since last observation, divided by interval time (1.0 = one full CPU).")
        .with_unit("1")
        .with_callback(move |g| {
            let raw = s_cpu.cpu_ratio_x10k.load(Ordering::Relaxed);
            g.observe(raw as f64 / 10_000.0, &[]);
        })
        .build();

    let s_rss = Arc::clone(&samples);
    let _ = meter
        .u64_observable_gauge("process.memory.usage")
        .with_description("Resident set size of the process.")
        .with_unit("By")
        .with_callback(move |g| {
            g.observe(s_rss.rss_bytes.load(Ordering::Relaxed), &[]);
        })
        .build();

    let s_vms = Arc::clone(&samples);
    let _ = meter
        .u64_observable_gauge("process.memory.virtual")
        .with_description("Virtual memory size of the process.")
        .with_unit("By")
        .with_callback(move |g| {
            g.observe(s_vms.vms_bytes.load(Ordering::Relaxed), &[]);
        })
        .build();

    let s_cpu_time = Arc::clone(&samples);
    let _ = meter
        .u64_observable_counter("process.cpu.time")
        .with_description("Total CPU time consumed by the process.")
        .with_unit("ms")
        .with_callback(move |c| {
            c.observe(s_cpu_time.accumulated_cpu_ms.load(Ordering::Relaxed), &[]);
        })
        .build();
}

fn spawn_refresh_task(samples: Arc<Samples>) {
    tokio::spawn(async move {
        let self_pid = Pid::from_u32(process::id());
        let mut sys = match System::new() {
            Ok(sys) => sys,
            Err(e) => {
                tracing::warn!("process metrics disabled, sysinfo init failed: {e:?}");
                return;
            }
        };
        let mut interval = time::interval(Duration::from_secs(REFRESH_INTERVAL_SECS));
        // First tick returns immediately; second tick is REFRESH_INTERVAL_SECS
        // away. The first refresh seeds the CPU delta baseline (cpu_usage()
        // returns 0.0 on first call), so the first meaningful CPU sample lands
        // at t = 2 * REFRESH_INTERVAL_SECS after startup.
        loop {
            interval.tick().await;
            sys.refresh_processes_specifics(
                ProcessesToUpdate::Some(&[self_pid]),
                true,
                ProcessRefreshKind::nothing().with_cpu().with_memory(),
            );
            if let Some(proc) = sys.process(self_pid) {
                // cpu_usage() returns percent-of-one-core (0..100*N on N cores).
                // OTel process.cpu.utilization is "fraction of one CPU" per
                // semconv, matching this semantics. Store ×10_000 for 4-decimal
                // precision without floats in atomics.
                let cpu_x10k = (proc.cpu_usage() * 100.0) as u64;
                samples.cpu_ratio_x10k.store(cpu_x10k, Ordering::Relaxed);
                samples.rss_bytes.store(proc.memory(), Ordering::Relaxed);
                samples
                    .vms_bytes
                    .store(proc.virtual_memory(), Ordering::Relaxed);
                samples
                    .accumulated_cpu_ms
                    .store(proc.accumulated_cpu_time(), Ordering::Relaxed);
            }
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn refresh_task_populates_memory_sample() {
        let samples = Arc::new(Samples::new());
        assert_eq!(samples.cpu_ratio_x10k.load(Ordering::Relaxed), 0);
        assert_eq!(samples.rss_bytes.load(Ordering::Relaxed), 0);
        assert_eq!(samples.vms_bytes.load(Ordering::Relaxed), 0);
        assert_eq!(samples.accumulated_cpu_ms.load(Ordering::Relaxed), 0);
        spawn_refresh_task(Arc::clone(&samples));
        tokio::time::sleep(Duration::from_millis(250)).await;
        assert!(samples.rss_bytes.load(Ordering::Relaxed) > 0);
        assert!(samples.vms_bytes.load(Ordering::Relaxed) > 0);
    }
}
