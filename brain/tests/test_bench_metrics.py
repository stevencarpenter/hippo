from unittest.mock import MagicMock, patch

from hippo_brain.bench.metrics import MetricsSampler, Snapshot


def test_sampler_finds_inference_process():
    fake_proc = MagicMock()
    fake_proc.name.return_value = "LM Studio Helper"
    fake_proc.info = {"pid": 42, "name": "LM Studio Helper"}
    fake_proc.memory_info.return_value = MagicMock(rss=100 * 1024 * 1024)
    fake_proc.cpu_percent.return_value = 75.0

    with patch("psutil.process_iter", return_value=[fake_proc]):
        sampler = MetricsSampler(sample_interval_ms=10)
        pid = sampler._discover_inference_pid()
    assert pid == 42
    with patch("psutil.process_iter", return_value=[]):
        assert sampler._discover_inference_pid() is None


def test_sampler_latest_returns_most_recent():
    sampler = MetricsSampler(sample_interval_ms=1)
    sampler._samples = [
        Snapshot(1, 100.0, 50.0, 1.0, 2000.0),
        Snapshot(2, 200.0, 90.0, 1.5, 1800.0),
    ]
    latest = sampler.latest()
    assert latest.monotonic_ns == 2
    assert latest.inference_rss_mb == 200.0
