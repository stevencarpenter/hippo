"""The test bed route of the Responses relay and the relay process helpers."""

import json
import os
import signal
import socket
import stat
import subprocess
import sys
import time

import httpx
import pytest

from hippo_brain.bench import agent_benefit_testbed_relay as served
from hippo_brain.bench import agent_benefit_transport as transport
from hippo_brain.bench.agent_benefit_budget import BudgetPolicy

UPSTREAM = "http://host.orb.internal:42069/v1/responses"


class Stream(httpx.AsyncByteStream):
    def __init__(self, body):
        self.body = body

    async def __aiter__(self):
        yield self.body


def completed_frame():
    response = {
        "id": "response-1",
        "model": "m",
        "status": "completed",
        "usage": {
            "input_tokens": 8,
            "output_tokens": 2,
            "total_tokens": 10,
            "input_tokens_details": {"cached_tokens": 0},
        },
    }
    value = {"type": "response.completed", "response": response}
    return b"data: " + json.dumps(value).encode() + b"\n\n"


def pi_payload():
    """The request shape that pi 1.10.0 sends: messages without a type."""
    return {
        "model": "m",
        "stream": True,
        "store": False,
        "input": [
            {"role": "developer", "content": "You are a coding agent."},
            {"role": "user", "content": [{"type": "input_text", "text": "Fix the bug."}]},
        ],
        "tools": [{"type": "function", "name": "bash"}],
    }


@pytest.fixture
def make(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    tmp_path.chmod(0o700)

    def build(mode="testbed", upstream=UPSTREAM):
        calls = []

        async def handler(request):
            calls.append(request)
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, stream=Stream(completed_frame())
            )

        policy = BudgetPolicy("a" * 64, "b" * 64, "m", 1, 100, 20, 60)
        relay = transport.ResponsesRelay(
            tmp_path / f"budget-{mode}",
            policy,
            upstream,
            mode=mode,
            transport=httpx.MockTransport(handler),
        )
        relay.start_run("run-1")
        return relay, calls

    return build


async def post(relay, value, headers=None, app=None):
    sent = {"content-type": "application/json", "x-hippo-request-key": relay.secret}
    sent.update(headers or {})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app or relay), base_url="http://relay"
    ) as client:
        return await client.post("/responses", content=json.dumps(value).encode(), headers=sent)


async def test_testbed_route_accepts_pi_messages_and_drops_the_bearer(make):
    relay, calls = make()
    response = await post(relay, pi_payload(), {"authorization": f"Bearer {relay.secret}"})
    assert response.status_code == 200
    assert "authorization" not in calls[0].headers
    assert "x-hippo-request-key" not in calls[0].headers
    assert relay.snapshot()["settled_tokens"] == 10
    relay.finish_run("run-1", terminal="completed")


async def test_testbed_route_refuses_another_bearer(make):
    relay, calls = make()
    response = await post(relay, pi_payload(), {"authorization": "Bearer sk-real-key"})
    assert response.status_code == 502
    assert response.json() == {"error": "unexpected_authorization"}
    assert calls == []


async def test_testbed_route_refuses_a_message_with_an_image(make):
    relay, calls = make()
    value = pi_payload()
    value["input"][1]["content"] = [{"type": "input_image", "image_url": "data:,"}]
    response = await post(relay, value)
    assert response.json() == {"error": "unsupported_input"}
    assert calls == []


async def test_fixture_route_still_refuses_messages_without_a_type(make):
    relay, calls = make(mode="fixture", upstream="http://127.0.0.1:1234/responses")
    response = await post(relay, pi_payload())
    assert response.json() == {"error": "unsupported_input"}
    assert calls == []


@pytest.mark.parametrize(
    "upstream",
    [
        "http://127.0.0.1:42069/v1/responses",
        "http://host.docker.internal:42069/v1/responses",
        "https://host.orb.internal:42069/v1/responses",
        "http://host.orb.internal:42069/v1/chat/completions",
        "http://host.orb.internal/v1/responses",
        "http://user@host.orb.internal:42069/v1/responses",
    ],
)
def test_testbed_route_takes_only_the_host_omlx_url(tmp_path, upstream):
    tmp_path.chmod(0o700)
    policy = BudgetPolicy("a" * 64, "b" * 64, "m", 1, 100, 20, 60)
    with pytest.raises(ValueError, match="testbed upstream"):
        transport.ResponsesRelay(tmp_path / "budget", policy, upstream, mode="testbed")


def test_terminal_defaults_to_failed(tmp_path):
    assert served.terminal(tmp_path) == "failed"
    (tmp_path / "terminal").write_text("completed\n")
    assert served.terminal(tmp_path) == "completed"
    (tmp_path / "terminal").write_text("passed")
    assert served.terminal(tmp_path) == "failed"


def test_write_private_writes_an_owner_only_file(tmp_path):
    served.write_private(tmp_path / "secret", "s")
    assert (tmp_path / "secret").read_text() == "s"
    assert stat.S_IMODE((tmp_path / "secret").stat().st_mode) == 0o600
    assert not (tmp_path / "secret.partial").exists()


def test_policy_allows_one_run():
    value = {
        "authorization_hash": "a" * 64,
        "bound_evidence_hash": "b" * 64,
        "model": "m",
        "max_tokens": 100,
        "max_seconds": 20,
        "request_token_bound": 60,
    }
    assert served.policy(value).max_runs == 1


EMBEDDINGS = "http://host.orb.internal:42069/v1/embeddings"


def embeddings_route(status=200, limit=served.EMBEDDING_REQUESTS, usage=None):
    calls = []

    async def handler(request):
        calls.append(json.loads(request.content))
        body = {"data": [{"embedding": [0.5]}], "usage": usage or {"prompt_tokens": 7}}
        return httpx.Response(status, json=body)

    route = served.Embeddings(EMBEDDINGS, "embed-m", httpx.MockTransport(handler), limit)
    return route, calls


async def embed(app, value, headers=None):
    sent = {"content-type": "application/json"} | (headers or {})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://relay"
    ) as client:
        return await client.post("/embeddings", content=json.dumps(value).encode(), headers=sent)


async def test_embeddings_forward_only_the_model_and_input_and_count_tokens():
    route, calls = embeddings_route()
    response = await embed(route, {"model": "embed-m", "input": ["fix add"]})
    assert response.status_code == 200
    assert response.json()["data"] == [{"embedding": [0.5]}]
    assert calls == [{"model": "embed-m", "input": ["fix add"]}]
    assert route.snapshot() == {
        "model": "embed-m",
        "requests": 1,
        "refused": 0,
        "input_tokens": 7,
    }


@pytest.mark.parametrize(
    "value",
    [
        {"model": "other", "input": ["x"]},
        {"model": "embed-m", "input": []},
        {"model": "embed-m", "input": [1]},
        {"model": "embed-m", "input": ["x"], "dimensions": 8},
        {"model": "embed-m", "input": ["x"] * (served.EMBEDDING_INPUTS + 1)},
    ],
)
async def test_embeddings_refuse_another_model_or_shape(value):
    route, calls = embeddings_route()
    response = await embed(route, value)
    assert response.status_code == 400
    assert calls == []
    assert route.snapshot()["refused"] == 1


async def test_embeddings_stop_at_the_request_limit():
    route, calls = embeddings_route(limit=1)
    assert (await embed(route, {"model": "embed-m", "input": "a"})).status_code == 200
    refused = await embed(route, {"model": "embed-m", "input": "b"})
    assert refused.status_code == 429
    assert refused.json() == {"error": "embedding_limit"}
    assert len(calls) == 1


async def test_embeddings_report_an_upstream_failure():
    route, _ = embeddings_route(status=500)
    response = await embed(route, {"model": "embed-m", "input": "a"})
    assert response.status_code == 502
    assert route.snapshot()["refused"] == 1


def test_embeddings_upstream_must_be_host_omlx():
    with pytest.raises(ValueError):
        served.Embeddings("https://api.openai.com/v1/embeddings", "m")
    with pytest.raises(ValueError):
        served.Embeddings(EMBEDDINGS, "")


async def test_router_sends_other_paths_to_the_relay(make):
    relay, calls = make()
    route, embedded = embeddings_route()
    app = served.router(relay, route)
    assert (await embed(app, {"model": "embed-m", "input": "a"})).status_code == 200
    response = await post(relay, pi_payload(), app=app)
    assert response.status_code == 200
    assert len(calls) == 1 and len(embedded) == 1
    relay.finish_run("run-1", terminal="completed")
    assert served.router(relay, None) is relay


@pytest.mark.parametrize("usage", [["x"], {"prompt_tokens": "7"}, {"prompt_tokens": -1}])
async def test_embeddings_count_no_tokens_from_an_unexpected_usage_shape(usage):
    route, _ = embeddings_route(usage=usage)
    response = await embed(route, {"model": "embed-m", "input": "a"})
    assert response.status_code == 200
    assert route.snapshot()["input_tokens"] == 0


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def test_sigterm_finishes_the_run_and_writes_the_snapshot(tmp_path):
    control = tmp_path / "control"
    control.mkdir(mode=0o700)
    (control / "policy.json").write_text(
        json.dumps(
            {
                "authorization_hash": "a" * 64,
                "bound_evidence_hash": "b" * 64,
                "model": "m",
                "max_tokens": 100,
                "max_seconds": 60,
                "request_token_bound": 10,
                "run_id": "run-1",
                "upstream": "http://host.orb.internal:42069/v1/responses",
            }
        )
    )
    (control / "terminal").write_text("completed")
    env = os.environ | {"HOME": str(tmp_path / "home")}
    command = [sys.executable, "-m", served.__name__, "--control", str(control)]
    command += ["--budget", str(tmp_path / "budget"), "--port", str(free_port())]
    # The relay is not PID 1 here, so a re-raised SIGTERM would end it before the snapshot.
    process = subprocess.Popen(command, env=env)
    try:
        deadline = time.monotonic() + 30
        while not (control / "secret").exists():
            assert process.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=20) == 0
    finally:
        process.kill()
        process.wait()
    snapshot = json.loads((control / "snapshot.json").read_text())
    assert snapshot["closed"] is True
    assert snapshot["reason"] == "closed"
