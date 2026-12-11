"""Failure attribution checks for the authored transport harness."""

from hippo_brain.bench import agent_benefit_trial as trial
from tests import test_trial_admission as admission
from tests import test_trial_transport_runtime as runtime

frozen_trial = admission.frozen_trial
harness = runtime.harness
_DIRECT_RUN_ARM = trial.run_arm


def test_callback_exception_does_not_invent_a_pre_thread_outcome(harness):
    h = harness
    h.native_failure = True
    report = trial.run_pair(h.spec, h.contract, h.output)
    assert len(h.upstream) == 1
    row = report["rows"][0]
    assert row["terminal"] == "native_outcome_unknown"
    assert row["turn_started"] is None
    assert row["request_transport"]["native_call_attempted"] is True
    assert row["request_transport"]["settled_tokens"] == 10
    assert row["request_transport"]["runtime_path_removed"] is True


def test_finalization_preserves_the_first_budget_stop_reason(harness):
    h = harness
    h.contract["budgets"]["diagnostic"]["max_total_tokens"] = 100
    h.spec["contract_hash"] = trial.digest(h.contract)
    h.spec["study_id"] = trial.study_identity(h.contract, "guided", "diagnostic")
    h.per_arm = 2
    report = trial.run_pair(h.spec, h.contract, h.output)
    assert len(h.upstream) == 1
    assert report["request_transport"]["state"]["reason"] == "token_budget_not_available"
    assert report["rows"][0]["request_transport"]["budget_reason"] == "token_budget_not_available"
    assert report["unstarted_arms"] == ["treatment"]


def test_stopped_listener_prevents_another_run_reservation(harness, monkeypatch):
    h = harness
    created = []
    factory = trial.FixtureRelay
    publish = trial.write_artifact

    def capture(*args, **kwargs):
        manager = factory(*args, **kwargs)
        created.append(manager)
        return manager

    def stop_after_control(path, value):
        result = publish(path, value)
        if path.name == "control.result.json":
            manager = created[0]
            manager.server.should_exit = True
            manager.thread.join(timeout=3)
            assert not manager.thread.is_alive()
        return result

    monkeypatch.setattr(trial, "FixtureRelay", capture)
    monkeypatch.setattr(trial, "write_artifact", stop_after_control)
    report = trial.run_pair(h.spec, h.contract, h.output)
    assert len(h.upstream) == 1
    assert h.arms == ["control"]
    assert report["rows"][1]["terminal"] == "pre_thread_failure"
    assert report["request_transport"]["state"]["runs_reserved"] == 1


def test_artifact_failure_still_closes_owned_transport(harness, monkeypatch):
    import pytest

    h = harness
    created = []
    factory = trial.FixtureRelay
    publish = trial.write_artifact

    def capture(*args, **kwargs):
        manager = factory(*args, **kwargs)
        created.append(manager)
        return manager

    def fail_publication(path, value):
        if path.name == "control.result.json":
            raise OSError("authored artifact failure")
        return publish(path, value)

    monkeypatch.setattr(trial, "FixtureRelay", capture)
    monkeypatch.setattr(trial, "write_artifact", fail_publication)
    with pytest.raises(OSError, match="authored artifact failure"):
        trial.run_pair(h.spec, h.contract, h.output)
    assert h.arms == ["control"]
    assert len(h.upstream) == 1
    assert created[0].snapshot()["state"]["closed"] is True
    assert created[0].cleanup_verified is True
    assert all(not home.exists() for home in h.homes)


def test_relay_close_error_cannot_leave_a_success_stop_reason(harness, monkeypatch):
    h = harness
    factory = runtime.integration.ResponsesRelay

    def broken_close_factory(*args, **kwargs):
        relay = factory(*args, **kwargs)
        close = relay.close

        def fail_close():
            close()
            raise OSError("authored relay close failure")

        relay.close = fail_close
        return relay

    monkeypatch.setattr(runtime.integration, "ResponsesRelay", broken_close_factory)
    report = trial.run_pair(h.spec, h.contract, h.output)
    assert h.arms == ["control", "treatment"]
    assert len(h.upstream) == 2
    assert report["request_transport"]["listener_cleanup_verified"] is True
    assert report["request_transport"]["failure_type"] == "OSError"
    assert report["stop_reason"] == "request_transport_failed"


def test_late_budget_failure_is_visible_in_pair_report(harness, monkeypatch):
    import httpx

    h = harness
    created = []
    factory = trial.FixtureRelay
    publish = trial.write_artifact

    def capture(*args, **kwargs):
        manager = factory(*args, **kwargs)
        created.append(manager)
        return manager

    def late_request(path, value):
        result = publish(path, value)
        if path.name == "treatment.result.json":
            manager = created[0]
            port = manager.sock.getsockname()[1]
            with httpx.Client(trust_env=False, timeout=5) as client:
                response = client.post(
                    f"http://127.0.0.1:{port}/responses",
                    headers={"x-hippo-request-key": h.keys[-1]},
                    json={
                        "model": h.contract["model"],
                        "stream": True,
                        "store": False,
                        "input": [],
                    },
                )
                assert response.status_code == 502
        return result

    monkeypatch.setattr(trial, "FixtureRelay", capture)
    monkeypatch.setattr(trial, "write_artifact", late_request)
    report = trial.run_pair(h.spec, h.contract, h.output)
    assert len(h.upstream) == 2
    assert report["request_transport"]["state"]["reason"] == "request_without_active_run"
    assert report["stop_reason"] == "request_transport_failed"


def test_direct_native_call_cannot_ignore_a_declared_transport(frozen_trial, tmp_path, monkeypatch):
    import pytest

    spec, contract = frozen_trial
    runtime.transport_admission.configured_transport(spec)
    output = tmp_path / "direct-output"
    output.mkdir(mode=0o700)

    def forbidden_launch(*args, **kwargs):
        pytest.fail("native process must not launch without the private transport runtime")

    monkeypatch.setattr(trial.subprocess, "Popen", forbidden_launch)
    with pytest.raises(ValueError, match="request transport requires a private runtime"):
        _DIRECT_RUN_ARM(spec, contract, "control", output, 1, 100)
    assert not list(output.iterdir())
