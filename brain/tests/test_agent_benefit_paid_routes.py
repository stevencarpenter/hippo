"""The paid test bed routes: prices, usage parsers, USD settlement and the provider key.

No test sends a network request or reads the keychain. The upstream is an httpx mock, the
docker client is fake_docker and the keychain is fake_security. The request and stream
shapes follow what pi 1.10.0 sent to a capture server and the provider docs.
"""

import json
import os
from pathlib import Path

import httpx
import pytest

from hippo_brain.bench import agent_benefit_routes as routes
from hippo_brain.bench import agent_benefit_testbed as testbed
from hippo_brain.bench import agent_benefit_spend as spend
from hippo_brain.bench import agent_benefit_testbed_relay as served
from hippo_brain.bench import agent_benefit_transport as transport
from hippo_brain.bench.agent_benefit_budget import BudgetError, BudgetPolicy, RequestBudget

PRICES, TABLE = routes.load_prices()


@pytest.fixture(autouse=True)
def _no_real_credential_tools(fake_ant, fake_security, tmp_path, monkeypatch):
    """Every test here finds a fake ant CLI and a fake security client first on PATH, so
    none can read the real keychain or the real Anthropic login. The bench data root, which
    holds the default spend ledger, is private to each test."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(testbed, "KEY_ROOT", tmp_path / "keys", raising=False)


OPENROUTER, ANTHROPIC = routes.ROUTES["openrouter"], routes.ROUTES["anthropic"]
KEY = "sk-or-v1-0123456789abcdef0123456789abcdef"


class Stream(httpx.AsyncByteStream):
    def __init__(self, body):
        self.body = body

    async def __aiter__(self):
        yield self.body


def sse(*values, done=False):
    out = b": OPENROUTER PROCESSING\n\n"
    for value in values:
        out += b"data: " + json.dumps(value).encode() + b"\n\n"
    return out + (b"data: [DONE]\n\n" if done else b"")


def events(*pairs):
    return b"".join(
        f"event: {kind}\ndata: {json.dumps(value | {'type': kind})}\n\n".encode()
        for kind, value in pairs
    )


CHAT_USAGE = {
    "prompt_tokens": 1000,
    "completion_tokens": 200,
    "total_tokens": 1200,
    "cost": 0.000237,
    "cost_details": {"upstream_inference_cost": 0.000237},
    "prompt_tokens_details": {"cached_tokens": 400, "cache_write_tokens": 100},
    "completion_tokens_details": {"reasoning_tokens": 50},
}


def chat_stream(usage=CHAT_USAGE, done=True, model=OPENROUTER.model):
    base = {"id": "gen-1", "object": "chat.completion.chunk", "model": model}
    first = {"index": 0, "delta": {"role": "assistant", "content": "ok"}, "finish_reason": None}
    last = {"index": 0, "delta": {"content": ""}, "finish_reason": "stop"}
    # OpenRouter sends usage once, in the last chunk before [DONE], with a non-empty choices.
    tail = base | {"choices": [{"index": 0, "delta": {}, "finish_reason": None}], "usage": usage}
    return sse(base | {"choices": [first]}, base | {"choices": [last]}, tail, done=done)


MESSAGE_START = {
    "message": {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-opus-5-5",
        "content": [],
        "usage": {
            "input_tokens": 300,
            "cache_creation_input_tokens": 1000,
            "cache_read_input_tokens": 2000,
            "cache_creation": {"ephemeral_5m_input_tokens": 1000, "ephemeral_1h_input_tokens": 0},
            "output_tokens": 1,
            "inference_geo": "global",
            "service_tier": "standard",
        },
    }
}


def message_stream(start=MESSAGE_START, stop=True, delta_usage=None):
    pairs = [
        ("message_start", start),
        ("content_block_start", {"index": 0, "content_block": {"type": "text", "text": ""}}),
        ("ping", {}),
        ("content_block_delta", {"index": 0, "delta": {"type": "text_delta", "text": "ok"}}),
        ("content_block_stop", {"index": 0}),
        ("message_delta", {"delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 40}}),
        (
            "message_delta",
            {"delta": {"stop_reason": "end_turn"}, "usage": delta_usage or {"output_tokens": 90}},
        ),
    ]
    return events(*pairs, *([("message_stop", {})] if stop else []))


def chat_request(**changes):
    """The shape of pi's request to the OpenRouter route, from a capture of pi 1.10.0."""
    value = {
        "model": OPENROUTER.model,
        "messages": [
            {"role": "system", "content": "You are a coding assistant running inside pi."},
            {"role": "user", "content": [{"type": "text", "text": "Reply with the word ok."}]},
        ],
        "stream": True,
        "stream_options": {"include_usage": True},
        "store": False,
        "max_completion_tokens": 32768,
        "tools": [{"type": "function", "function": {"name": "bash", "parameters": {}}}],
        "reasoning": {"effort": "low"},
        "provider": {"order": ["coreweave"], "allow_fallbacks": False},
    } | changes
    return {key: item for key, item in value.items() if item is not None}


def messages_request(**changes):
    """The shape of pi's request to the Anthropic route, from a capture of pi 1.10.0."""
    text = {
        "type": "text",
        "text": "Reply with the word ok.",
        "cache_control": {"type": "ephemeral"},
    }
    value = {
        "model": "claude-opus-5-5",
        "messages": [{"role": "user", "content": [text]}],
        "max_tokens": 32000,
        "stream": True,
        "system": [{"type": "text", "text": "You are pi.", "cache_control": {"type": "ephemeral"}}],
        "tools": [{"name": "bash", "description": "Run", "input_schema": {}}],
        "thinking": {"type": "adaptive", "display": "summarized"},
        "output_config": {"effort": "low"},
    } | changes
    return {key: item for key, item in value.items() if item is not None}


@pytest.fixture
def paid(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    tmp_path.chmod(0o700)

    def build(
        route=OPENROUTER,
        body=None,
        per_run=10**9,
        total=10**10,
        prior=0,
        requests=None,
        auth=None,
        status=200,
    ):
        calls = []
        stream = (
            body
            if body is not None
            else (chat_stream() if route is OPENROUTER else message_stream())
        )

        async def handler(request):
            calls.append(request)
            return httpx.Response(
                status, headers={"content-type": "text/event-stream"}, stream=Stream(stream)
            )

        policy = BudgetPolicy(
            "a" * 64,
            "b" * 64,
            route.model,
            1,
            10**7,
            60,
            1_048_576,
            response_models=route.response_models,
            max_run_requests=requests,
            per_run_usd_nanos=per_run,
            max_total_usd_nanos=total,
            prior_usd_nanos=prior,
            price_table_sha256=TABLE,
        )
        relay = transport.ResponsesRelay(
            tmp_path / f"budget-{route.name}-{len(list(tmp_path.iterdir()))}",
            policy,
            route.upstream,
            mode="testbed",
            transport=httpx.MockTransport(handler),
            route=route.name,
            credential=KEY,
            price=PRICES[route.name],
            credential_auth=auth,
        )
        relay.start_run("run-1")
        return relay, calls

    return build


async def post(relay, route, value, headers=None, path=None):
    sent = {"content-type": "application/json", "x-hippo-request-key": relay.secret}
    sent.update(headers or {})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=relay), base_url="http://relay"
    ) as client:
        return await client.post(
            path or route.path, content=json.dumps(value).encode(), headers=sent
        )


def journal(relay):
    root = relay._budget._root
    return [json.loads(path.read_text()) for path in sorted(root.glob("*.json"))]


# The price table and the route registry.


def test_the_price_table_pins_the_owner_checked_prices():
    assert PRICES["openrouter"] == routes.Price(150, 600, 3, 150, 150)
    assert PRICES["anthropic"] == routes.Price(4000, 20000, 200, 5000, 8000)
    assert len(TABLE) == 64


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"input": 0.0001}, "whole number of nano-USD"),
        ({"input": -1}, "not negative"),
        ({"model": "other"}, "another route or model"),
    ],
)
def test_the_price_table_refuses_an_unusable_entry(tmp_path, change, message):
    table = json.loads(routes.PRICES.read_text())
    table["routes"]["openrouter"] |= change
    path = tmp_path / "prices.json"
    path.write_text(json.dumps(table))
    with pytest.raises(ValueError, match=message):
        routes.load_prices(path)


def test_the_price_table_must_price_every_paid_route(tmp_path):
    table = json.loads(routes.PRICES.read_text())
    del table["routes"]["anthropic"]
    path = tmp_path / "prices.json"
    path.write_text(json.dumps(table))
    with pytest.raises(ValueError, match="every paid route"):
        routes.load_prices(path)


def test_each_paid_route_names_one_exact_upstream_and_its_credential_header():
    assert OPENROUTER.upstream == "https://openrouter.ai/api/v1/chat/completions"
    assert ANTHROPIC.upstream == "https://api.anthropic.com/v1/messages"
    assert OPENROUTER.upstream_headers("k", "bearer") == {"authorization": "Bearer k"}
    version = {"anthropic-version": "2023-06-01"}
    assert ANTHROPIC.upstream_headers("k", "x-api-key") == {"x-api-key": "k"} | version
    assert ANTHROPIC.upstream_headers("k", "bearer") == {"authorization": "Bearer k"} | version
    with pytest.raises(ValueError):
        OPENROUTER.upstream_headers("k", "x-api-key")
    assert OPENROUTER.routing_object() == {"order": ["coreweave"], "allow_fallbacks": False}
    with pytest.raises(ValueError):
        routes.ROUTES["local"].upstream_headers("k", "bearer")


def test_pi_models_point_each_paid_route_at_the_relay_with_the_table_prices():
    models = json.loads((testbed.TESTBED / "pi-agent" / "models.json").read_text())
    for route, api in ((OPENROUTER, "openai-completions"), (ANTHROPIC, "anthropic-messages")):
        provider = models["providers"][route.pi_provider]
        assert provider["api"] == api
        (model,) = provider["models"]
        assert model["id"] == route.model
        assert model["maxTokens"] == route.max_output_tokens
        price = PRICES[route.name]
        assert model["cost"] == {
            "input": price.input / 1000,
            "output": price.output / 1000,
            "cacheRead": price.cache_read / 1000,
            "cacheWrite": price.cache_write_5m / 1000,
        }
    compat = models["providers"]["hippo-openrouter"]["models"][0]["compat"]
    assert compat["openRouterRouting"] == OPENROUTER.routing_object()


def test_pi_compacts_a_paid_route_before_a_request_reaches_the_relay_byte_limit():
    """pi compacts when its context passes contextWindow less its reserve, so a request
    holds at most contextWindow tokens. At 8 bytes for each token, twice the 4 characters
    that pi counts for each token, that request still fits the relay byte limit."""
    models = json.loads((testbed.TESTBED / "pi-agent" / "models.json").read_text())
    cohorts = json.loads(testbed.COHORTS.read_text())["cohorts"]
    for route in (OPENROUTER, ANTHROPIC):
        (model,) = models["providers"][route.pi_provider]["models"]
        assert model["contextWindow"] * 8 <= transport.MAX_REQUEST_BYTES
        # A request at the byte limit fits the per-run cap of a run that has spent nothing.
        most = routes.reservation(
            PRICES[route.name], transport.MAX_REQUEST_BYTES, model["maxTokens"]
        )
        assert most <= routes.usd_nanos(cohorts[f"aa_calibration_{route.name}"]["per_run_usd"])


def test_the_reservation_takes_every_input_token_at_the_highest_input_rate():
    price = PRICES["anthropic"]
    assert routes.reservation(price, 1000, 32000) == (1000 + 4096) * 8000 + 32000 * 20000


# Usage parsers. Each one gives the Responses usage shape that the budget reads.


def test_a_complete_chat_completion_gives_its_usage_and_reported_cost():
    body = {"id": "gen-1", "model": OPENROUTER.model, "usage": CHAT_USAGE, "choices": []}
    model, response_id, used = transport.chat_receipt(body, require_cost=True)
    assert (model, response_id) == (OPENROUTER.model, "gen-1")
    assert used.receipt() == {
        "input_tokens": 1000,
        "output_tokens": 200,
        "total_tokens": 1200,
        "input_tokens_details": {"cached_tokens": 400},
        "output_tokens_details": {"reasoning_tokens": 50},
    }
    assert used.reported_nanos == 237_000
    # 500 uncached and 100 written at 150, 400 read at 3, 200 out at 600 nano-USD a token.
    assert used.cost(PRICES["openrouter"]) == 600 * 150 + 400 * 3 + 200 * 600


@pytest.mark.parametrize(
    "usage",
    [
        CHAT_USAGE | {"total_tokens": 1199},
        CHAT_USAGE | {"cost": None},
        CHAT_USAGE | {"cost": -1},
        CHAT_USAGE | {"prompt_tokens_details": {"cached_tokens": 2000}},
        CHAT_USAGE | {"completion_tokens_details": {"reasoning_tokens": 201}},
        None,
    ],
)
def test_chat_usage_refuses_inconsistent_counts_or_a_missing_cost(usage):
    with pytest.raises(transport.TransportError, match="usage_unavailable_or_invalid"):
        transport.chat_usage(usage, require_cost=True)


def test_a_complete_message_gives_its_usage_with_cache_reads_inside_the_input():
    body = {"id": "msg_1", "model": "claude-opus-5-5"} | {
        "usage": MESSAGE_START["message"]["usage"] | {"output_tokens": 90}
    }
    model, response_id, used = transport.messages_receipt(body)
    assert (model, response_id) == ("claude-opus-5-5", "msg_1")
    assert used.receipt()["input_tokens"] == 3300
    assert used.receipt()["input_tokens_details"] == {"cached_tokens": 2000}
    assert used.total == 3390
    assert used.cost(PRICES["anthropic"]) == 300 * 4000 + 1000 * 5000 + 2000 * 200 + 90 * 20000


def test_message_cache_writes_without_a_split_cost_the_one_hour_rate():
    usage = {"input_tokens": 10, "cache_creation_input_tokens": 100, "output_tokens": 1}
    used = transport.messages_usage(usage)
    assert (used.cache_write_5m, used.cache_write_1h) == (0, 100)
    bad = usage | {"cache_creation": {"ephemeral_5m_input_tokens": 99}}
    with pytest.raises(transport.TransportError):
        transport.messages_usage(bad)


# The OpenRouter route through the relay.


async def test_openrouter_settles_the_reported_cost_and_records_the_table_cost(paid):
    relay, calls = paid()
    response = await post(relay, OPENROUTER, chat_request())
    assert response.status_code == 200
    assert response.content == chat_stream()
    (call,) = calls
    assert str(call.url) == OPENROUTER.upstream
    assert call.headers["authorization"] == f"Bearer {KEY}"
    assert "x-hippo-request-key" not in call.headers
    (settled,) = [e for e in journal(relay) if e["event"] == "request_settled"]
    table = 600 * 150 + 400 * 3 + 200 * 600
    assert settled["cost"] == {
        "usd_nanos": 237_000,
        "table_usd_nanos": table,
        "reported_usd_nanos": 237_000,
    }
    assert settled["usage"]["total_tokens"] == 1200
    snapshot = relay.snapshot()
    assert snapshot["settled_usd_nanos"] == 237_000 and snapshot["settled_tokens"] == 1200
    assert snapshot["route"] == "openrouter"


async def test_openrouter_accepts_the_canonical_model_name_in_the_response(paid):
    relay, _ = paid(body=chat_stream(model="deepseek/deepseek-v4.1-flash-20261214"))
    assert (await post(relay, OPENROUTER, chat_request())).status_code == 200
    assert relay.snapshot()["transport_failure"] is None


@pytest.mark.parametrize(
    "body",
    [
        chat_stream(done=False),
        chat_stream(usage=CHAT_USAGE | {"cost": None}),
        chat_stream(model="deepseek/other"),
        sse({"error": {"code": 502, "message": "provider failed"}}),
        sse(
            {
                "id": "gen-1",
                "model": OPENROUTER.model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "error"}],
            },
            done=True,
        ),
    ],
)
async def test_openrouter_stops_on_a_stream_without_a_valid_receipt(paid, body):
    relay, _ = paid(body=body)
    await post(relay, OPENROUTER, chat_request())
    snapshot = relay.snapshot()
    assert snapshot["closed"] is True
    assert snapshot["settled_usd_nanos"] == 0


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"provider": {"order": ["deepseek"], "allow_fallbacks": False}}, "provider_routing"),
        ({"provider": None}, "provider_routing"),
        ({"models": ["a", "b"]}, "unsupported_request_field"),
        ({"plugins": [{"id": "web"}]}, "unsupported_request_field"),
        ({"model": "deepseek/deepseek-v4.1-flash"}, "request_recipe_changed"),
        ({"max_completion_tokens": None}, "output_limit_required"),
        ({"max_completion_tokens": 32769}, "output_limit_required"),
        ({"tools": [{"type": "web_search"}]}, "server_side_tool_forbidden"),
        (
            {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {}}]}]},
            "text_only_input_required",
        ),
    ],
)
async def test_openrouter_refuses_a_changed_recipe_before_the_network(paid, changes, code):
    relay, calls = paid()
    response = await post(relay, OPENROUTER, chat_request(**changes))
    assert response.status_code == 502
    assert response.json()["error"].startswith(code)
    assert calls == []


# The Anthropic route through the relay.


async def test_anthropic_settles_the_table_cost_of_the_cumulative_usage(paid):
    relay, calls = paid(ANTHROPIC)
    response = await post(
        relay,
        ANTHROPIC,
        messages_request(),
        {"x-api-key": relay.secret, "anthropic-version": "2023-06-01"},
        path="/v1/messages?beta=true",
    )
    assert response.status_code == 200
    assert response.content == message_stream()
    (call,) = calls
    assert str(call.url) == ANTHROPIC.upstream
    assert call.headers["x-api-key"] == KEY
    assert call.headers["anthropic-version"] == "2023-06-01"
    assert "authorization" not in call.headers
    (settled,) = [e for e in journal(relay) if e["event"] == "request_settled"]
    table = 300 * 4000 + 1000 * 5000 + 2000 * 200 + 90 * 20000
    assert settled["cost"] == {
        "usd_nanos": table,
        "table_usd_nanos": table,
        "reported_usd_nanos": None,
    }
    assert settled["usage"]["total_tokens"] == 3390
    assert settled["spend_above_reservation"] is False


@pytest.mark.parametrize(
    "body",
    [
        message_stream(stop=False),
        events(("message_start", MESSAGE_START), ("error", {"error": {"type": "overloaded"}})),
        events(("message_start", MESSAGE_START), ("message_stop", {})),
        b"data: " + json.dumps({"type": "message_start"} | MESSAGE_START).encode() + b"\n\n",
    ],
)
async def test_anthropic_stops_on_a_stream_without_a_valid_receipt(paid, body):
    relay, _ = paid(ANTHROPIC, body=body)
    await post(relay, ANTHROPIC, messages_request())
    assert relay.snapshot()["settled_usd_nanos"] == 0
    assert relay.snapshot()["closed"] is True


@pytest.mark.parametrize(
    ("changes", "headers", "code"),
    [
        ({"tools": [{"type": "web_search_20250305", "name": "web"}]}, {}, "server_side_tool"),
        ({"mcp_servers": [{"url": "x"}]}, {}, "unsupported_request_field"),
        ({"service_tier": "priority"}, {}, "unsupported_request_field"),
        ({"output_config": {"effort": "low", "format": {}}}, {}, "unsupported_request_field"),
        ({"max_tokens": None}, {}, "output_limit_required"),
        (
            {"messages": [{"role": "user", "content": [{"type": "image", "source": {}}]}]},
            {},
            "text_only_input_required",
        ),
        ({}, {"anthropic-beta": "mcp-client-2025-04-04"}, "beta_header_forbidden"),
        ({}, {"anthropic-version": "2099-01-01"}, "unexpected_api_version"),
        ({}, {"x-api-key": "sk-ant-other-key"}, "unexpected_authorization"),
    ],
)
async def test_anthropic_refuses_a_changed_recipe_before_the_network(paid, changes, headers, code):
    relay, calls = paid(ANTHROPIC)
    response = await post(relay, ANTHROPIC, messages_request(**changes), headers)
    assert response.status_code == 502
    assert response.json()["error"].startswith(code)
    assert calls == []


async def test_a_paid_route_refuses_another_query_or_path(paid):
    for path in ("/v1/messages", "/chat/completions?beta=true", "/responses"):
        relay, calls = paid(OPENROUTER)
        assert (await post(relay, OPENROUTER, chat_request(), path=path)).status_code == 502
        assert calls == []


@pytest.mark.parametrize(
    ("field", "value", "code"),
    [
        ("inference_geo", "us", "unpriced_inference_geo"),
        ("service_tier", "priority", "unpriced_service_tier"),
        ("service_tier", "batch", "unpriced_service_tier"),
        ("speed", "fast", "unpriced_speed"),
    ],
)
async def test_anthropic_refuses_usage_that_the_price_table_does_not_price(
    paid, field, value, code
):
    message = MESSAGE_START["message"]
    start = {"message": message | {"usage": message["usage"] | {field: value}}}
    relay, calls = paid(ANTHROPIC, body=message_stream(start=start))
    raw = json.dumps(messages_request()).encode()
    response = await post(relay, ANTHROPIC, messages_request())
    assert len(calls) == 1
    assert b"message_stop" not in response.content
    snapshot = relay.snapshot()
    assert snapshot["transport_failure"] == code
    assert snapshot["settled_usd_nanos"] == 0
    reserved = routes.reservation(PRICES["anthropic"], len(raw), 32000)
    assert snapshot["unsettled_reserved_usd_nanos"] == reserved
    assert spend.spent(journal(relay)) == reserved
    assert not testbed.relay_clean({"relay": snapshot, "agent_inspect": {"key_absent": True}})


# Spend caps.


@pytest.mark.parametrize(
    ("caps", "reason"),
    [
        ({"per_run": 10**6}, "run_spend_not_available"),
        ({"per_run": 10**10, "prior": 10**10 - 10**6}, "spend_not_available"),
    ],
)
async def test_a_request_whose_reservation_passes_a_cap_is_refused(paid, caps, reason):
    relay, calls = paid(ANTHROPIC, **caps)
    response = await post(relay, ANTHROPIC, messages_request())
    assert response.status_code == 502
    assert calls == []
    assert relay.snapshot()["reason"] == reason
    assert journal(relay)[-1] == journal(relay)[-1] | {"event": "stopped", "reason": reason}


async def test_the_reservation_of_a_request_is_in_the_journal(paid):
    relay, _ = paid(ANTHROPIC)
    raw = json.dumps(messages_request()).encode()
    await post(relay, ANTHROPIC, messages_request())
    (reserved,) = [e for e in journal(relay) if e["event"] == "request_reserved"]
    assert reserved["reserved_usd_nanos"] == routes.reservation(
        PRICES["anthropic"], len(raw), 32000
    )


async def test_a_second_request_passes_the_request_limit_of_a_probe(paid):
    relay, calls = paid(OPENROUTER, requests=1)
    assert (await post(relay, OPENROUTER, chat_request())).status_code == 200
    second = await post(
        relay, OPENROUTER, chat_request(messages=[{"role": "user", "content": "x"}])
    )
    assert second.status_code == 502
    assert len(calls) == 1
    assert relay.snapshot()["reason"] == "run_request_limit_reached"


def priced_budget(tmp_path, **changes):
    tmp_path.chmod(0o700)
    policy = BudgetPolicy(
        "a" * 64,
        "b" * 64,
        "m",
        1,
        1000,
        60,
        100,
        per_run_usd_nanos=1000,
        max_total_usd_nanos=5000,
        price_table_sha256=TABLE,
        **changes,
    )
    budget = RequestBudget(tmp_path / "budget", policy)
    budget.start_run("run-1")
    return budget


USAGE = {"input_tokens": 8, "output_tokens": 2, "total_tokens": 10}


def test_a_settlement_above_its_reservation_is_an_infrastructure_fault(tmp_path):
    budget = priced_budget(tmp_path)
    number = budget.reserve("run-1", "c" * 64, 400)
    cost = {"usd_nanos": 401, "table_usd_nanos": 401, "reported_usd_nanos": None}
    with pytest.raises(BudgetError, match="spend_above_reservation"):
        budget.settle(number, model="m", response_id="r1", usage=USAGE, cost=cost)
    snapshot = budget.snapshot()
    assert snapshot["spend_above_reservation"] is True
    assert snapshot["settled_usd_nanos"] == 401
    assert snapshot["reason"] == "spend_above_reservation"


def test_a_priced_budget_needs_a_reservation_and_a_cost(tmp_path):
    budget = priced_budget(tmp_path)
    with pytest.raises(BudgetError, match="spend_reservation_mismatch"):
        budget.reserve("run-1", "c" * 64)
    (tmp_path / "other").mkdir()
    budget = priced_budget(tmp_path / "other")
    number = budget.reserve("run-1", "c" * 64, 10)
    with pytest.raises(BudgetError, match="cost_unavailable_or_invalid"):
        budget.settle(number, model="m", response_id="r1", usage=USAGE)


def test_settled_spend_counts_against_the_per_run_cap(tmp_path):
    budget = priced_budget(tmp_path)
    cost = {"usd_nanos": 700, "table_usd_nanos": 700, "reported_usd_nanos": None}
    budget.settle(
        budget.reserve("run-1", "c" * 64, 900), model="m", response_id="r1", usage=USAGE, cost=cost
    )
    with pytest.raises(BudgetError, match="run_spend_not_available"):
        budget.reserve("run-1", "d" * 64, 301)


@pytest.mark.parametrize(
    "changes",
    [
        {"per_run_usd_nanos": None},
        {"per_run_usd_nanos": 6000},
        {"price_table_sha256": None},
        {"prior_usd_nanos": -1},
    ],
)
def test_a_spend_cap_needs_both_limits_and_a_price_table(tmp_path, changes):
    fields = {
        "per_run_usd_nanos": 1000,
        "max_total_usd_nanos": 5000,
        "price_table_sha256": TABLE,
    } | changes
    with pytest.raises(ValueError):
        BudgetPolicy("a" * 64, "b" * 64, "m", 1, 1000, 60, 100, **fields)


def test_an_unpriced_budget_opens_with_the_same_record_as_before(tmp_path):
    tmp_path.chmod(0o700)
    policy = BudgetPolicy("a" * 64, "b" * 64, "m", 1, 1000, 60, 100)
    RequestBudget(tmp_path / "budget", policy)
    opened = json.loads((tmp_path / "budget" / "000000.json").read_text())
    assert set(opened["policy"]) == {
        "authorization_hash",
        "bound_evidence_hash",
        "model",
        "max_runs",
        "max_tokens",
        "max_seconds",
        "request_token_bound",
    }


# The provider key.


@pytest.mark.parametrize(
    ("route", "auth", "upstream"),
    [
        (OPENROUTER, None, {"authorization": [f"Bearer {KEY}"], "x-api-key": []}),
        (ANTHROPIC, None, {"authorization": [], "x-api-key": [KEY]}),
        (ANTHROPIC, "bearer", {"authorization": [f"Bearer {KEY}"], "x-api-key": []}),
    ],
)
async def test_the_relay_strips_inbound_credentials_and_keeps_the_key_out_of_its_records(
    paid, route, auth, upstream
):
    relay, calls = paid(route, auth=auth)
    body = chat_request() if route is OPENROUTER else messages_request()
    # pi sends the run secret in both credential headers that a provider reads.
    inbound = {"authorization": f"Bearer {relay.secret}", "x-api-key": relay.secret}
    response = await post(relay, route, body, inbound)
    assert response.status_code == 200
    (call,) = calls
    assert {name: call.headers.get_list(name) for name in upstream} == upstream
    assert relay.secret not in str(call.headers)
    relay.finish_run("run-1", terminal="completed")
    relay.close()
    for path in relay._budget._root.glob("*.json"):
        assert KEY not in path.read_text()
    assert KEY not in json.dumps(relay.snapshot())


@pytest.mark.parametrize(
    ("upstream", "credential"),
    [
        ("https://openrouter.ai/api/v1/chat/completions/", KEY),
        ("https://evil.example/api/v1/chat/completions", KEY),
        ("https://openrouter.ai/api/v1/chat/completions", None),
        ("https://openrouter.ai/api/v1/chat/completions", "short"),
        ("https://openrouter.ai/api/v1/chat/completions", "has space in it 0123456789"),
    ],
)
def test_a_paid_relay_takes_only_its_upstream_and_a_provider_key(tmp_path, upstream, credential):
    tmp_path.chmod(0o700)
    policy = BudgetPolicy(
        "a" * 64,
        "b" * 64,
        OPENROUTER.model,
        1,
        1000,
        60,
        100,
        per_run_usd_nanos=1000,
        max_total_usd_nanos=5000,
        price_table_sha256=TABLE,
    )
    with pytest.raises(ValueError):
        transport.ResponsesRelay(
            tmp_path / "b",
            policy,
            upstream,
            mode="testbed",
            route="openrouter",
            credential=credential,
            price=PRICES["openrouter"],
        )


def test_the_local_route_takes_no_key_price_or_cap(tmp_path):
    tmp_path.chmod(0o700)
    policy = BudgetPolicy("a" * 64, "b" * 64, "m", 1, 1000, 60, 100)
    with pytest.raises(ValueError, match="no credential"):
        transport.ResponsesRelay(
            tmp_path / "b",
            policy,
            testbed.UPSTREAM,
            mode="testbed",
            credential=KEY,
        )


@pytest.mark.parametrize("text", [KEY + "\n", "not a key"])
def test_the_relay_deletes_the_key_file_whether_or_not_it_takes_the_key(tmp_path, text):
    path = tmp_path / "credential"
    path.write_text(text)
    if text == "not a key":
        with pytest.raises(ValueError) as error:
            served.take_credential(path)
        assert text not in str(error.value)
    else:
        assert served.take_credential(path) == KEY
    assert not path.exists()


def test_read_key_asks_the_keychain_for_the_route_item(fake_security, fake_ant):
    credential, key = testbed.read_credential(OPENROUTER)
    assert (credential.source, key) == ("keychain", os.environ["FAKE_SECURITY_KEY"])
    assert not (fake_ant / "calls.jsonl").exists()
    (call,) = [
        json.loads(line) for line in (fake_security / "calls.jsonl").read_text().splitlines()
    ]
    assert call == ["find-generic-password", "-s", "hippo-testbed-openrouter", "-w"]


def test_read_key_refuses_a_missing_item_without_its_value(fake_security, monkeypatch):
    monkeypatch.setenv("FAKE_SECURITY_MISSING", "1")
    with pytest.raises(RuntimeError, match="keychain item hippo-testbed-openrouter") as error:
        testbed.read_credential(OPENROUTER)
    assert "ant" not in str(error.value)


def test_the_anthropic_route_prefers_the_keychain_item_over_the_ant_login(fake_ant):
    credential, key = testbed.read_credential(ANTHROPIC)
    assert (credential.source, credential.auth) == ("keychain", "x-api-key")
    assert key == os.environ["FAKE_SECURITY_KEY"]
    assert not (fake_ant / "calls.jsonl").exists()


def test_without_the_keychain_item_the_anthropic_route_takes_the_ant_access_token(
    fake_ant, monkeypatch
):
    monkeypatch.setenv("FAKE_SECURITY_MISSING", "1")
    credential, key = testbed.read_credential(ANTHROPIC)
    assert (credential.source, credential.auth) == ("ant_cli", "bearer")
    assert key == os.environ["FAKE_ANT_TOKEN"]
    (call,) = [json.loads(line) for line in (fake_ant / "calls.jsonl").read_text().splitlines()]
    assert call == ["auth", "print-credentials", "--access-token"]


def test_without_any_credential_the_anthropic_route_names_both_sources(monkeypatch):
    monkeypatch.setenv("FAKE_SECURITY_MISSING", "1")
    monkeypatch.setenv("FAKE_ANT_MISSING", "1")
    with pytest.raises(RuntimeError, match="hippo-testbed-anthropic, the ant CLI login"):
        testbed.read_credential(ANTHROPIC)


async def test_an_ant_access_token_goes_upstream_as_a_bearer_with_the_api_version(paid):
    relay, calls = paid(ANTHROPIC, auth="bearer")
    response = await post(relay, ANTHROPIC, messages_request(), {"x-api-key": relay.secret})
    assert response.status_code == 200
    (call,) = calls
    assert call.headers.get_list("authorization") == [f"Bearer {KEY}"]
    assert call.headers["anthropic-version"] == "2023-06-01"
    assert "x-api-key" not in call.headers


async def test_a_401_mid_run_is_a_transport_failure(paid):
    relay, _ = paid(ANTHROPIC, auth="bearer", status=401)
    response = await post(relay, ANTHROPIC, messages_request())
    assert response.status_code == 502
    assert relay.snapshot()["transport_failure"] == "upstream_http_failure"


def test_a_run_without_the_keychain_item_records_the_ant_source_not_its_value(
    tmp_path, fake_docker, fake_ant, monkeypatch
):
    monkeypatch.setenv("FAKE_SECURITY_MISSING", "1")
    record = paid_run(tmp_path, "anthropic")
    token = os.environ["FAKE_ANT_TOKEN"]
    assert record["passed"] and record["credential_source"] == "ant_cli"
    assert record["key_checks"]["key_absent_from_files"] is True
    policy = json.loads((tmp_path / "run" / "relay" / "control" / "policy.json").read_text())
    assert policy["credential_auth"] == "bearer"
    assert token not in json.dumps(record)
    assert not any(token in arg for call in docker_calls(fake_docker) for arg in call)


# The controller with a fake docker client and a fake keychain.


def docker_calls(state):
    return [json.loads(line) for line in (state / "calls.jsonl").read_text().splitlines()]


def mounts(command):
    return [command[i + 1] for i, arg in enumerate(command) if arg == "-v"]


def paid_run(tmp_path, route="openrouter", out="run", ledger=None):
    if ledger is not None:
        Path(ledger).mkdir(exist_ok=True)
    return testbed.run(
        "canary",
        tmp_path / out,
        image="img",
        seconds=30,
        check_seconds=30,
        route=route,
        spend=testbed.Spend(1.11, 20, ledger),
    )


def prior(tmp_path, out="run"):
    policy = json.loads((tmp_path / out / "relay" / "control" / "policy.json").read_text())
    return policy["spend"]["prior_usd_nanos"]


# The spend ledger of a paid route.


def test_probes_and_runs_of_a_route_count_each_other_in_one_spend_ledger(
    tmp_path, fake_docker, fake_security, monkeypatch
):
    ledger = tmp_path / "ledger"
    ledger.mkdir()
    monkeypatch.setenv("FAKE_DOCKER_USD", "5000")
    testbed.probe_route("openrouter", tmp_path / "probe", image="img", ledger=ledger)
    monkeypatch.setenv("FAKE_DOCKER_USD", "7000")
    paid_run(tmp_path, ledger=ledger)
    assert prior(tmp_path) == 5000
    paid_run(tmp_path, out="second", ledger=ledger)
    assert prior(tmp_path, "second") == 12000
    assert spend.SpendLedger(ledger).total() == 19000


def test_a_run_with_no_settlement_counts_its_whole_reservation(
    tmp_path, fake_docker, fake_security
):
    ledger = spend.SpendLedger(tmp_path / "ledger")
    ledger.reserve("killed", tmp_path / "missing", 1_110_000_000)
    # A run whose journal settled more than its reservation counts the journal.
    over = tmp_path / "over"
    over.mkdir()
    cost = {"usd_nanos": 2_000_000_000}
    (over / "000001.json").write_text(
        json.dumps({"event": "request_settled", "request": 1, "cost": cost})
    )
    ledger.reserve("overrun", over, 1_110_000_000)
    paid_run(tmp_path, ledger=ledger.root)
    assert prior(tmp_path) == 3_110_000_000


def test_a_paid_run_that_raises_settles_the_spend_of_its_journal(
    tmp_path, fake_docker, fake_security, monkeypatch
):
    monkeypatch.setenv("FAKE_DOCKER_SCENARIO", "key_kept")
    with pytest.raises(RuntimeError, match="key handling failed"):
        paid_run(tmp_path, ledger=tmp_path / "ledger")
    # The fake relay journal settles 5,000 nano-USD, not the 1.11 USD per-run cap.
    assert spend.SpendLedger(tmp_path / "ledger").total() == 5000


def test_a_spend_ledger_path_that_does_not_exist_is_refused(tmp_path, fake_docker, fake_security):
    with pytest.raises(ValueError, match="does not exist"):
        testbed.run(
            "canary",
            tmp_path / "run",
            image="img",
            seconds=30,
            check_seconds=30,
            route="openrouter",
            spend=testbed.Spend(1.11, 20, tmp_path / "typo"),
        )
    assert not (tmp_path / "typo").exists()


def test_a_run_whose_relay_was_not_removed_stays_unsettled(
    tmp_path, fake_docker, fake_security, monkeypatch
):
    monkeypatch.setenv("FAKE_DOCKER_SCENARIO", "relay_rm_fails")
    paid_run(tmp_path, ledger=tmp_path / "ledger")
    # The relay may still spend, so the run counts its whole 1.11 USD cap.
    assert spend.SpendLedger(tmp_path / "ledger").total() == 1_110_000_000


def test_the_default_spend_ledger_is_under_the_bench_data_root(
    tmp_path, fake_docker, fake_security
):
    record = paid_run(tmp_path)
    expected = tmp_path / "xdg" / "hippo-bench" / "agent-benefit" / "spend" / "openrouter"
    assert record["spend_ledger"] == str(expected)
    assert spend.SpendLedger(expected).total() == 5000


@pytest.mark.parametrize("route", ["openrouter", "anthropic"])
def test_a_paid_run_gives_the_key_only_to_the_relay_and_keeps_it_out_of_the_files(
    tmp_path, fake_docker, fake_security, route
):
    record = paid_run(tmp_path, route)
    key = os.environ["FAKE_SECURITY_KEY"]
    assert record["passed"] and record["relay_clean"]
    assert record["key_checks"] == {
        "key_file_deleted": True,
        "run_secret_is_not_key": True,
        "key_absent_from_files": True,
    }
    assert record["agent_inspect"] == {
        "inspected": True,
        "env": ["HIPPO_RUN_KEY", "PATH"],
        "mounts": ["/work/repo"],
        "key_absent": True,
    }
    assert record["price_table_sha256"] == TABLE
    chosen = routes.ROUTES[route]
    assert record["model"] == chosen.pi_model
    (call,) = [
        json.loads(line) for line in (fake_security / "calls.jsonl").read_text().splitlines()
    ]
    assert call == ["find-generic-password", "-s", chosen.credentials[0].service, "-w"]
    assert record["credential_source"] == "keychain"
    calls = docker_calls(fake_docker)
    (relay,) = [c for c in calls if "--detach" in c]
    (agent,) = [c for c in calls if "testbed-pi" in c]
    root = tmp_path / "run"
    # The key directory is a private temporary directory outside the run directory.
    (keys,) = [m.split(":")[0] for m in mounts(relay) if m.endswith(":/key")]
    assert Path(keys).parent == tmp_path / "keys"
    assert not Path(keys).is_relative_to(root)
    modes = json.loads((fake_docker / "key_modes.json").read_text())
    assert modes == {"dir": 0o700, "file": 0o600}
    assert not any(m.startswith(keys) or "/key" in m for m in mounts(agent))
    assert not any(key in arg for c in calls for arg in c)
    assert not Path(keys).exists()
    assert not (root / "key").exists()
    policy = json.loads((root / "relay" / "control" / "policy.json").read_text())
    assert policy["upstream"] == chosen.upstream
    assert policy["credential_file"] == "/key/credential"
    assert policy["spend"] == {
        "per_run_usd_nanos": 1_110_000_000,
        "max_total_usd_nanos": 20_000_000_000,
        "prior_usd_nanos": 0,
        "price_table_sha256": TABLE,
    }
    # The agent container is removed after it is inspected.
    assert ["rm", "--force", agent[agent.index("--name") + 1]] in calls


def test_a_paid_run_removes_the_key_directory_that_an_ended_run_left(
    tmp_path, fake_docker, fake_security
):
    # A controller that was killed leaves its key directory, named after its process id.
    (tmp_path / "keys").mkdir(mode=0o700)
    left = tmp_path / "keys" / "run-999999999-killed"
    left.mkdir(mode=0o700)
    (left / "credential").write_text("sk-left-over-key-0123456789abcdef")
    # The key directory of a controller that still runs stays.
    live = tmp_path / "keys" / f"run-{os.getppid()}-live"
    live.mkdir(mode=0o700)
    assert paid_run(tmp_path)["passed"]
    assert not left.exists()
    assert live.exists()


@pytest.mark.parametrize(
    ("scenario", "check"),
    [("key_in_agent", "agent_inspect"), ("key_in_log", "key_absent_from_files")],
)
def test_a_paid_run_that_exposes_the_key_does_not_pass(
    tmp_path, fake_docker, fake_security, monkeypatch, scenario, check
):
    monkeypatch.setenv("FAKE_DOCKER_SCENARIO", scenario)
    record = paid_run(tmp_path)
    assert not record["passed"] and not record["relay_clean"]
    if check == "agent_inspect":
        assert record["agent_inspect"]["key_absent"] is False
        assert os.environ["FAKE_SECURITY_KEY"] not in json.dumps(record)
    else:
        assert record["key_checks"][check] is False


@pytest.mark.parametrize("scenario", ["key_kept", "secret_is_key"])
def test_a_relay_that_keeps_the_key_file_or_hands_out_the_key_stops_the_run(
    tmp_path, fake_docker, fake_security, monkeypatch, scenario
):
    monkeypatch.setenv("FAKE_DOCKER_SCENARIO", scenario)
    with pytest.raises(RuntimeError, match="key handling failed"):
        paid_run(tmp_path)
    calls = docker_calls(fake_docker)
    assert not any("testbed-pi" in call for call in calls)
    assert calls[-1][:2] == ["network", "rm"]
    assert list((tmp_path / "keys").iterdir()) == []


def test_a_missing_keychain_item_starts_no_relay(tmp_path, fake_docker, fake_security, monkeypatch):
    monkeypatch.setenv("FAKE_SECURITY_MISSING", "1")
    with pytest.raises(RuntimeError, match="keychain item hippo-testbed-openrouter"):
        paid_run(tmp_path)
    calls = docker_calls(fake_docker)
    assert not any("--detach" in call for call in calls)
    assert not any(call[:2] == ["network", "create"] for call in calls)


def test_a_paid_run_needs_its_pinned_model_and_spend_caps(tmp_path):
    with pytest.raises(ValueError, match="pinned model"):
        testbed.run("canary", tmp_path / "a", route="openrouter")
    with pytest.raises(ValueError, match="pinned model"):
        testbed.run(
            "canary", tmp_path / "b", route="anthropic", model="omlx/m", spend=testbed.Spend(1, 2)
        )
    with pytest.raises(ValueError, match="no spend caps"):
        testbed.run("canary", tmp_path / "c", spend=testbed.Spend(1, 2))


# probe-route.


def probe(tmp_path, route="openrouter"):
    (tmp_path / "ledger").mkdir(exist_ok=True)
    return testbed.probe_route(route, tmp_path / "probe", image="img", ledger=tmp_path / "ledger")


@pytest.mark.parametrize("route", ["openrouter", "anthropic"])
def test_a_probe_passes_one_settled_request_with_the_key_kept_in_the_relay(
    tmp_path, fake_docker, fake_security, route
):
    result = probe(tmp_path, route)
    assert result["passed"], result
    assert set(result["checks"]) == {
        "one_request_settled",
        "usd_above_zero_below_per_run",
        "key_file_deleted",
        "key_absent_from_agent_container",
        "run_secret_is_not_key",
        "key_absent_from_files",
        "relay_clean",
        "agent_completed",
    }
    assert json.loads((tmp_path / "probe" / "probe.json").read_text()) == result
    caps = json.loads(testbed.COHORTS.read_text())["cohorts"][f"aa_calibration_{route}"]
    assert result["per_run_usd"] == caps["per_run_usd"]
    (agent,) = [c for c in docker_calls(fake_docker) if "testbed-pi" in c]
    pi = agent[agent.index("testbed-pi") + 1 :]
    assert "--no-tools" in pi and "--tools" not in pi
    assert pi[pi.index("--model") + 1] == routes.ROUTES[route].pi_model
    assert mounts(agent) == [
        f"{tmp_path / 'probe' / 'repo'}:/work/repo",
        f"{tmp_path / 'probe' / 'prompt.txt'}:/run/task/prompt.txt:ro",
    ]
    policy = json.loads((tmp_path / "probe" / "relay" / "control" / "policy.json").read_text())
    assert policy["max_run_requests"] == 1


@pytest.mark.parametrize(
    ("scenario", "usd", "failed"),
    [
        ("two_requests", "5000", "one_request_settled"),
        ("", "0", "usd_above_zero_below_per_run"),
        ("", "1110000000", "usd_above_zero_below_per_run"),
        ("key_in_agent", "5000", "key_absent_from_agent_container"),
        ("key_in_log", "5000", "key_absent_from_files"),
    ],
)
def test_a_probe_fails_each_check_that_does_not_hold(
    tmp_path, fake_docker, fake_security, monkeypatch, scenario, usd, failed
):
    monkeypatch.setenv("FAKE_DOCKER_SCENARIO", scenario)
    monkeypatch.setenv("FAKE_DOCKER_USD", usd)
    result = probe(tmp_path)
    assert not result["passed"]
    assert result["checks"][failed] is False


def test_a_probe_that_cannot_start_records_the_error(
    tmp_path, fake_docker, fake_security, monkeypatch
):
    monkeypatch.setenv("FAKE_DOCKER_SCENARIO", "key_kept")
    result = probe(tmp_path)
    assert not result["passed"]
    assert "key handling failed" in result["error"]
    assert os.environ["FAKE_SECURITY_KEY"] not in (tmp_path / "probe" / "probe.json").read_text()


def test_a_probe_takes_the_caps_of_the_route_cohort_and_refuses_the_local_route(tmp_path):
    cohorts = json.loads(testbed.COHORTS.read_text())
    assert testbed.route_caps(cohorts, "anthropic") == testbed.Spend(11.11, 200)
    del cohorts["cohorts"]["aa_calibration_anthropic"]["per_run_usd"]
    with pytest.raises(ValueError, match="per_run_usd and max_total_usd"):
        testbed.route_caps(cohorts, "anthropic")
    with pytest.raises(ValueError, match="paid route"):
        testbed.probe_route("local", tmp_path / "p")


def test_the_cli_probes_a_route(tmp_path, fake_docker, fake_security, capsys):
    code = testbed.main(["probe-route", "--route", "openrouter", "--out", str(tmp_path / "p")])
    assert code == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["passed"] is True and printed["route"] == "openrouter"
