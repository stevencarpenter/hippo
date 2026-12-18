"""Real loopback relay I/O with authored upstream responses and mocked native arms."""

import hashlib
import json
import os
from pathlib import Path
import stat
from types import SimpleNamespace
import tomllib

import httpx
import pytest

from hippo_brain.bench import agent_benefit_trial as trial
from hippo_brain.bench import agent_benefit_trial_relay as integration
from hippo_brain.bench.agent_benefit_transport import ResponsesRelay
from hippo_brain.bench.claim_packets import create_directory
from tests import test_trial_admission as admission
from tests import test_trial_transport_admission as transport_admission

frozen_trial = admission.frozen_trial


class Body(httpx.AsyncByteStream):
    def __init__(self, value):
        self.value = value

    async def __aiter__(self):
        yield self.value


def receipts(output):
    return [
        json.loads(path.read_text()) for path in sorted((output / "request-budget").glob("*.json"))
    ]


class Harness(SimpleNamespace):
    def __repr__(self):
        return "<authored transport harness>"


@pytest.fixture
def harness(frozen_trial, tmp_path, monkeypatch):
    spec, contract = frozen_trial
    transport_admission.configured_transport(spec)
    spec["checker"] = ["authored-checker"]
    output = tmp_path / "output"
    state = Harness(
        spec=spec,
        contract=contract,
        output=output,
        upstream=[],
        arms=[],
        homes=[],
        keys=[],
        responses=[],
        per_arm=1,
        missing_usage=False,
        wrong_key=False,
        mutate_config=False,
        native_failure=False,
    )

    def upstream(request):
        records = receipts(output)
        assert records[-1]["event"] == "request_reserved"
        assert records[-1]["request_hash"] == hashlib.sha256(request.content).hexdigest()
        state.upstream.append(request.content)
        response = {
            "id": f"fixture-{len(state.upstream)}",
            "status": "completed",
            "model": contract["model"],
        }
        if not state.missing_usage:
            response["usage"] = {"input_tokens": 8, "output_tokens": 2, "total_tokens": 10}
        wire = (
            "event: response.completed\ndata: "
            + json.dumps({"type": "response.completed", "response": response})
            + "\n\n"
        ).encode()
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Body(wire))

    def relay(*args, **kwargs):
        return ResponsesRelay(*args, **kwargs, transport=httpx.MockTransport(upstream))

    def native(spec, contract, arm, output, seconds, tokens, *, codex_home):
        assert seconds > 0
        assert receipts(state.output)[-1]["event"] == "run_reserved"
        state.arms.append(arm)
        home = Path(codex_home)
        state.homes.append(home)
        assert home.parent == Path(spec["arms"][arm]["root"]) / "request-transport"
        assert {path.name for path in home.iterdir()} == {"config.toml", "tmp"}
        for path, mode in ((home, 0o700), (home / "tmp", 0o700), (home / "config.toml", 0o600)):
            metadata = path.lstat()
            assert metadata.st_uid == os.getuid()
            assert stat.S_IMODE(metadata.st_mode) == mode
        config = tomllib.loads((home / "config.toml").read_text())
        template = tomllib.loads(
            (Path(spec["arms"][arm]["root"]) / "codex-home/config.toml").read_text()
        )
        assert config == {
            **template,
            "model_provider": config["model_provider"],
            "model_providers": config["model_providers"],
            "projects": {str(Path(spec["arms"][arm]["root"]) / "repo"): {"trust_level": "trusted"}},
        }
        provider = config["model_providers"][config["model_provider"]]
        headers = provider["http_headers"]
        state.keys.append(headers["x-hippo-request-key"])
        assert provider["requires_openai_auth"] is False
        assert provider["request_max_retries"] == provider["stream_max_retries"] == 0
        if state.wrong_key:
            headers = {"x-hippo-request-key": "authored-wrong-key"}
        with httpx.Client(trust_env=False, timeout=5) as client:
            for index in range(state.per_arm):
                response = client.post(
                    provider["base_url"] + "/responses",
                    headers=headers,
                    json={
                        "model": contract["model"],
                        "stream": True,
                        "store": False,
                        "input": [
                            {
                                "type": "message",
                                "role": "user",
                                "content": [{"type": "input_text", "text": f"{arm}-{index}"}],
                            }
                        ],
                    },
                )
                state.responses.append((response.status_code, response.content))
        if state.mutate_config:
            with (home / "config.toml").open("a") as handle:
                handle.write("\n# authored drift\n")
        if state.native_failure:
            raise RuntimeError("authored native exception")
        calls = []
        if arm == "treatment":
            calls.append(
                {
                    "server": "hippo",
                    "tool": "agent_query",
                    "arguments": trial.query_arguments(
                        (Path(spec["arms"][arm]["root"]) / "original-task.txt").read_text(),
                        spec["original_project"],
                    ),
                    "status": "completed",
                    "result": {"isError": False, "content": []},
                }
            )
        return {
            "arm": arm,
            "terminal": "completed",
            "turn_started": True,
            "usage": {"totalTokens": 10},
            "hippo_calls": calls,
            "cleanup_verified": True,
            "elapsed_seconds": 0,
        }

    monkeypatch.setattr(integration, "ResponsesRelay", relay, raising=False)
    monkeypatch.setattr(trial, "create_directory", create_directory)
    monkeypatch.setattr(trial, "run_arm", native)
    monkeypatch.setattr(
        trial.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout="authored", stderr=""),
    )
    return state


def test_pair_uses_one_durable_request_budget_and_removes_private_configs(harness):
    h = harness
    before = {
        arm: (Path(definition["root"]) / "codex-home/config.toml").read_bytes()
        for arm, definition in h.spec["arms"].items()
    }
    report = trial.run_pair(h.spec, h.contract, h.output)
    assert h.arms == ["control", "treatment"]
    assert len(h.upstream) == 2
    accounting = report["request_transport"]
    assert accounting["state"]["runs_reserved"] == 2
    assert accounting["state"]["requests_reserved"] == 2
    assert accounting["state"]["settled_tokens"] == 20
    assert accounting["state"]["unsettled_reserved_tokens"] == 0
    assert accounting["listener_cleanup_verified"] is True
    assert accounting["all_inference_accounted"] is False
    assert accounting["provider_bound_qualified"] is False
    assert accounting["native_recipe_qualified"] is False
    assert accounting["model_thread_isolation_qualified"] is False
    assert "backend_sink_requests" not in accounting
    assert all(
        row["request_transport"]["configuration_scope"] == "provider_route_only"
        for row in report["rows"]
    )
    assert report["model_thread_path_verified"] is False
    assert report["expansion_allowed"] is False
    assert report["stop_reason"] is None
    assert all(row["request_transport_completed"] for row in report["rows"])
    assert all(not home.exists() for home in h.homes)
    for arm, definition in h.spec["arms"].items():
        assert (Path(definition["root"]) / "codex-home/config.toml").read_bytes() == before[arm]
    leaked = any(
        key.encode() in path.read_bytes()
        for path in h.output.rglob("*")
        if path.is_file()
        for key in h.keys
    )
    assert not leaked, "runtime guard value must not appear in controller artifacts"
    another_output = h.output.parent / "another-output"
    with pytest.raises(FileExistsError):
        trial.run_pair(h.spec, h.contract, another_output)
    assert not another_output.exists()
    assert h.arms == ["control", "treatment"]
    assert len(h.upstream) == 2


def test_next_request_cannot_exceed_remaining_pair_allowance(harness):
    h = harness
    h.contract["budgets"]["diagnostic"]["max_total_tokens"] = 100
    h.spec["contract_hash"] = trial.digest(h.contract)
    h.spec["study_id"] = trial.study_identity(h.contract, "guided", "diagnostic")
    h.per_arm = 2
    report = trial.run_pair(h.spec, h.contract, h.output)
    assert h.arms == ["control"]
    assert len(h.upstream) == 1
    assert [status for status, _ in h.responses] == [200, 502]
    assert report["rows"][0]["terminal"] == "completed"
    assert report["rows"][0]["request_transport_completed"] is False
    assert report["request_transport"]["state"]["settled_tokens"] == 10
    assert report["stop_reason"] == "request_transport_failed"
    assert report["unstarted_arms"] == ["treatment"]


def test_missing_usage_retains_reservation_and_blocks_next_arm(harness):
    h = harness
    h.missing_usage = True
    report = trial.run_pair(h.spec, h.contract, h.output)
    assert h.arms == ["control"]
    assert len(h.upstream) == 1
    assert b"response.completed" not in h.responses[0][1]
    state = report["request_transport"]["state"]
    assert state["settled_tokens"] == 0
    assert state["unsettled_reserved_tokens"] == 100
    assert report["stop_reason"] == "request_transport_failed"


def test_native_completion_without_an_admitted_request_does_not_pass(harness):
    h = harness
    h.wrong_key = True
    report = trial.run_pair(h.spec, h.contract, h.output)
    assert not h.upstream
    assert h.responses[0][0] == 401
    assert h.arms == ["control"]
    assert report["rows"][0]["terminal"] == "completed"
    assert report["rows"][0]["request_transport_completed"] is False
    assert report["stop_reason"] == "request_transport_failed"


def test_runtime_config_drift_blocks_next_arm_and_preserves_native_terminal(harness):
    h = harness
    h.mutate_config = True
    report = trial.run_pair(h.spec, h.contract, h.output)
    assert h.arms == ["control"]
    assert len(h.upstream) == 1
    assert report["rows"][0]["request_transport"]["configuration_unchanged"] is False
    assert report["rows"][0]["terminal"] == "completed"
    assert report["rows"][0]["request_transport_completed"] is False
    assert all(not home.exists() for home in h.homes)
    assert report["stop_reason"] == "request_transport_failed"


def test_native_exception_keeps_consumption_and_cleans_transport(harness):
    h = harness
    h.native_failure = True
    report = trial.run_pair(h.spec, h.contract, h.output)
    assert h.arms == ["control"]
    assert report["rows"][0]["terminal"] == "native_outcome_unknown"
    assert report["rows"][0]["turn_started"] is None
    assert (
        report["rows"][0]["failure_reason"] == "fixture invocation did not produce a native result"
    )
    assert report["request_transport"]["state"]["settled_tokens"] == 10
    assert report["request_transport"]["listener_cleanup_verified"] is True
    assert all(not home.exists() for home in h.homes)
