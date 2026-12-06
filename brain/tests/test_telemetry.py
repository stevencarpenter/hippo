import os
import sys
from contextlib import ExitStack
from unittest.mock import patch

import pytest


@pytest.fixture(autouse=True)
def _reset_telemetry_active_state():
    import hippo_brain.telemetry as telemetry_module

    telemetry_module._telemetry_active = False
    yield
    telemetry_module._telemetry_active = False


def test_telemetry_disabled_by_default():
    env = {k: v for k, v in os.environ.items() if k != "HIPPO_OTEL_ENABLED"}
    with patch.dict(os.environ, env, clear=True):
        from hippo_brain.telemetry import init_telemetry, is_telemetry_active

        result = init_telemetry("test-service")
        assert result is None
        assert is_telemetry_active() is False


def test_telemetry_initializations_have_distinct_shared_resource_identity(monkeypatch):
    from hippo_brain.telemetry import init_telemetry

    monkeypatch.setenv("HIPPO_OTEL_ENABLED", "1")
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "service.namespace=hippo-bench")
    with ExitStack() as stack:
        providers = [
            stack.enter_context(patch(path))
            for path in (
                "opentelemetry.sdk.trace.TracerProvider",
                "opentelemetry.sdk._logs.LoggerProvider",
                "opentelemetry.sdk.metrics.MeterProvider",
            )
        ]
        for path in (
            "opentelemetry.trace.set_tracer_provider",
            "opentelemetry.metrics.set_meter_provider",
            "opentelemetry.sdk.trace.export.BatchSpanProcessor",
            "opentelemetry.sdk._logs.export.BatchLogRecordProcessor",
            "opentelemetry.sdk.metrics.export.PeriodicExportingMetricReader",
            "logging.RootLogger.addHandler",
            "hippo_brain.telemetry._register_process_metrics",
        ):
            stack.enter_context(patch(path))
        for _ in range(2):
            shutdown = init_telemetry("hippo-mcp")
            shutdown()
        resources = [call.kwargs["resource"] for call in providers[0].call_args_list]
        assert resources[0].attributes["service.instance.id"]
        assert (
            resources[0].attributes["service.instance.id"]
            != resources[1].attributes["service.instance.id"]
        )
        for index, resource in enumerate(resources):
            assert resource.attributes["service.name"] == "hippo-mcp"
            assert resource.attributes["service.namespace"] == "hippo-bench"
            for provider in providers[1:]:
                assert provider.call_args_list[index].kwargs["resource"] is resource


def _hide_otel_modules():
    """A reimport creates a new module while existing importers retain the old one."""
    snapshot = {}
    for mod_name in list(sys.modules.keys()):
        if "opentelemetry" in mod_name or mod_name == "hippo_brain.telemetry":
            snapshot[mod_name] = sys.modules.pop(mod_name)
    return snapshot


def test_telemetry_missing_packages_raises_when_enabled():
    with patch.dict(os.environ, {"HIPPO_OTEL_ENABLED": "1"}):
        snapshot = _hide_otel_modules()
        try:
            with patch.dict(sys.modules, {"opentelemetry": None}):
                from hippo_brain.telemetry import (
                    TelemetryInitError,
                    init_telemetry,
                    is_telemetry_active,
                )

                with pytest.raises(TelemetryInitError) as excinfo:
                    init_telemetry("test-service")

                assert "HIPPO_OTEL_ENABLED=1" in str(excinfo.value)
                assert "uv sync" in str(excinfo.value)
                assert is_telemetry_active() is False
        finally:
            sys.modules.update(snapshot)


def test_telemetry_missing_packages_silent_when_disabled():
    env = {k: v for k, v in os.environ.items() if k != "HIPPO_OTEL_ENABLED"}
    with patch.dict(os.environ, env, clear=True):
        snapshot = _hide_otel_modules()
        try:
            with patch.dict(sys.modules, {"opentelemetry": None}):
                from hippo_brain.telemetry import init_telemetry, is_telemetry_active

                assert init_telemetry("test-service") is None
                assert is_telemetry_active() is False
        finally:
            sys.modules.update(snapshot)


def test_telemetry_enabled_creates_meter_provider():
    with patch.dict(os.environ, {"HIPPO_OTEL_ENABLED": "1"}):
        from hippo_brain.telemetry import init_telemetry, is_telemetry_active

        shutdown = init_telemetry("test-service", endpoint="http://localhost:4318")
        assert shutdown is not None, "OTel packages are installed; init should succeed"
        try:
            assert is_telemetry_active() is True
            from opentelemetry import metrics as otel_metrics

            meter = otel_metrics.get_meter("test")
            counter = meter.create_counter("test.counter")
            counter.add(1)
            otel_metrics.get_meter_provider().force_flush(timeout_millis=500)
        finally:
            shutdown()
            assert is_telemetry_active() is False


def test_get_meter_returns_none_when_disabled():
    from hippo_brain.telemetry import get_meter

    with patch.dict(os.environ, {}, clear=True):
        os.environ.pop("HIPPO_OTEL_ENABLED", None)
        result = get_meter()
        assert result is None


def test_process_metrics_missing_psutil_is_soft_failure(monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "psutil", None)
    original_telemetry = sys.modules.get("hippo_brain.telemetry")
    if "hippo_brain.telemetry" in sys.modules:
        del sys.modules["hippo_brain.telemetry"]
    try:
        from hippo_brain.telemetry import _register_process_metrics

        _register_process_metrics()
    finally:
        if original_telemetry is not None:
            sys.modules["hippo_brain.telemetry"] = original_telemetry
