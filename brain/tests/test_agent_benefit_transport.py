import asyncio
import json

import httpx
import pytest

from hippo_brain.bench import agent_benefit_transport as transport
from hippo_brain.bench.agent_benefit_budget import BudgetPolicy


class Chunks(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            if isinstance(chunk, Exception):
                raise chunk
            yield chunk

    async def aclose(self):
        self.closed = True


def frame(value, newline=b"\n"):
    return b"data: " + json.dumps(value).encode() + newline * 2


def completed(*, identity="response-1", total=10, cached=0, **changes):
    response = {
        "id": identity,
        "model": "fixture-model",
        "status": "completed",
        "usage": {
            "input_tokens": total - 2,
            "output_tokens": 2,
            "total_tokens": total,
            "input_tokens_details": {"cached_tokens": cached},
        },
    }
    response.update(changes)
    return {"type": "response.completed", "response": response}


def payload(**changes):
    value = {
        "model": "fixture-model",
        "stream": True,
        "store": False,
        "input": [
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "Authored fixture only."}],
            }
        ],
        "tools": [{"type": "function", "name": "fixture"}],
    }
    value.update(changes)
    return value


@pytest.fixture
def relay_factory(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    tmp_path.chmod(0o700)
    count = 0

    def make(chunks=None, *, total=100, bound=60, seconds=20, status=200, handler=None):
        nonlocal count
        count += 1
        root = tmp_path / f"relay-{count}"
        calls, streams = [], []

        async def upstream(request):
            calls.append(request)
            records = [json.loads(path.read_text()) for path in sorted(root.glob("*.json"))]
            assert records[-1]["event"] == "request_reserved"
            if handler:
                return await handler(request)
            stream = Chunks(chunks if chunks is not None else [frame(completed())])
            streams.append(stream)
            return httpx.Response(
                status, headers={"content-type": "text/event-stream"}, stream=stream
            )

        policy = BudgetPolicy("a" * 64, "b" * 64, "fixture-model", 18, total, seconds, bound)
        relay = transport.ResponsesRelay(
            root,
            policy,
            "http://127.0.0.1:1234/responses",
            mode="fixture",
            transport=httpx.MockTransport(upstream),
        )
        relay.start_run("run-1")
        return relay, calls, streams, root

    return make


async def post(relay, value=None, *, headers=None, path="/responses", method="POST", raw=None):
    request_headers = {"content-type": "application/json", "x-hippo-request-key": relay.secret}
    if headers:
        request_headers.update(headers)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=relay), base_url="http://localhost"
    ) as client:
        return await client.request(
            method,
            path,
            content=raw
            if raw is not None
            else json.dumps(value if value is not None else payload()).encode(),
            headers=request_headers,
        )


async def test_reservation_precedes_forwarding_and_receipt_precedes_terminal(relay_factory):
    relay, calls, streams, root = relay_factory()
    response = await post(
        relay,
        headers={
            "authorization": "Bearer fixture-only-token",
            "x-unrelated-secret": "do-not-forward",
        },
    )
    assert response.status_code == 200
    assert b"response.completed" in response.content
    assert len(calls) == 1 and streams[0].closed
    assert calls[0].headers["authorization"] == "Bearer fixture-only-token"
    assert "x-hippo-request-key" not in calls[0].headers
    assert "x-unrelated-secret" not in calls[0].headers
    snapshot = relay.snapshot()
    assert snapshot["transport_mode"] == "fixture"
    assert snapshot["upstream"] == "http://127.0.0.1:1234/responses"
    assert snapshot["settled_tokens"] == 10 and snapshot["unsettled_reserved_tokens"] == 0
    relay.finish_run("run-1", terminal="completed")
    relay.close()
    archived = "".join(path.read_text() for path in root.glob("*.json"))
    assert relay.secret not in archived and "fixture-only-token" not in archived
    assert "Authored fixture only" not in archived


async def test_cached_input_consumes_allowance_before_a_second_request(relay_factory):
    relay, calls, _, _ = relay_factory(
        [frame(completed(total=90, cached=85))], total=150, bound=100
    )
    await post(relay)
    assert relay.snapshot()["settled_tokens"] == 90
    denied = await post(relay, payload(instructions="Second distinct request"))
    assert denied.status_code == 502 and len(calls) == 1
    assert relay.snapshot()["reason"] == "token_budget_not_available"


async def test_no_retry_within_run_but_identical_new_run_is_allowed(relay_factory):
    relay, calls, _, _ = relay_factory()
    await post(relay)
    denied = await post(relay)
    assert denied.status_code == 502 and len(calls) == 1
    assert relay.snapshot()["closed"]
    other, calls, _, _ = relay_factory()
    await post(other)
    other.finish_run("run-1", terminal="completed")
    other.start_run("run-2")
    # Same upstream response identity is not a valid new receipt.
    await post(other)
    assert len(calls) == 2
    assert other.snapshot()["reason"] == "duplicate_response_identity"


@pytest.mark.parametrize(
    "terminal",
    [
        completed(usage=None),
        completed(model="other-model"),
        completed(status="incomplete"),
        completed(usage={"input_tokens": 8, "output_tokens": 2, "total_tokens": 11}),
        completed(identity="bad/identity"),
        completed(error={"message": "private upstream error"}),
    ],
)
async def test_invalid_receipt_never_releases_terminal_or_reservation(relay_factory, terminal):
    relay, calls, streams, _ = relay_factory([frame(terminal)])
    response = await post(relay)
    assert b"response.completed" not in response.content
    assert b"private upstream error" not in response.content
    assert relay.snapshot()["closed"] and relay.snapshot()["unsettled_reserved_tokens"] == 60
    await post(relay, payload(instructions="No further forwarding"))
    assert len(calls) == 1 and streams[0].closed


@pytest.mark.parametrize(
    "chunks",
    [
        [],
        [b"data: {}\n"],
        [b"data: {}\n\n"],
        [b"data: [DONE]\n\n"],
        [b'data: {"type":"response.completed","type":"different"}\n\n'],
        [frame(completed()), frame(completed(identity="response-2"))],
        [frame(completed()), frame({"type": "response.output_text.delta", "delta": "after"})],
        [frame({"type": "response.created", "response": {"id": "different"}}), frame(completed())],
        [frame({"type": "response.failed", "response": {"error": "private"}})],
        [b"data: \xff\n\n"],
        [frame(completed()), httpx.ReadError("private error")],
    ],
)
async def test_malformed_missing_and_truncated_streams_keep_full_reservation(relay_factory, chunks):
    relay, calls, streams, _ = relay_factory(chunks)
    response = await post(relay)
    assert b"response.completed" not in response.content
    assert relay.snapshot()["closed"] and relay.snapshot()["unsettled_reserved_tokens"] == 60
    assert len(calls) == 1 and streams[0].closed


async def test_chunk_boundaries_crlf_and_done_marker(relay_factory):
    wire = (
        frame({"type": "response.created", "response": {"id": "response-1"}}, b"\r\n")
        + frame(completed(), b"\r\n")
        + b"data: [DONE]\r\n\r\n"
    )
    relay, _, _, _ = relay_factory([wire[i : i + 1] for i in range(len(wire))])
    response = await post(relay)
    assert response.content == wire
    assert relay.snapshot()["settled_tokens"] == 10


@pytest.mark.parametrize(
    "change",
    [
        {"model": "other"},
        {"stream": False},
        {"store": True},
        {"background": True},
        {"previous_response_id": "old"},
        {"conversation": "old"},
        {"prompt": {}},
        {"input": "not-inline"},
        {"input": [{"type": "item_reference", "id": "old"}]},
        {"tools": [{"type": "web_search"}]},
        {"tools": [{"type": "namespace", "tools": [{"type": "file_search"}]}]},
        {
            "input": [
                {"type": "message", "content": [{"type": "input_image", "image_url": "private"}]}
            ]
        },
    ],
)
async def test_request_recipe_rejection_occurs_before_network(relay_factory, change):
    relay, calls, _, _ = relay_factory()
    response = await post(relay, payload(**change))
    assert response.status_code == 502 and not calls
    assert relay.snapshot()["requests_reserved"] == 0 and relay.snapshot()["closed"]


@pytest.mark.parametrize(
    "options",
    [
        {"path": "/responses/compact"},
        {"path": "/responses?extra=1"},
        {"method": "GET"},
        {"path": "/models"},
        {"method": "GET", "path": "/models/fixture-model"},
        {"method": "GET", "path": "/v1/models"},
        {"headers": {"authorization": "Bearer actual-credential-shaped-value"}},
        {"headers": {"content-encoding": "gzip"}},
        {"raw": b"[]"},
        {"raw": b'{"model":"fixture-model","model":"other"}'},
    ],
)
async def test_route_and_framing_rejection_before_network(relay_factory, options):
    relay, calls, _, _ = relay_factory()
    response = await post(relay, **options)
    assert response.status_code == 502 and not calls
    assert relay.snapshot()["closed"]


async def test_only_affinity_and_request_headers_pass_back(relay_factory):
    async def handler(_request):
        return httpx.Response(
            200,
            headers={
                "Content-Type": "text/event-stream",
                "X-Codex-Turn-State": "fixture-state",
                "X-Request-Id": "fixture-request",
                "Set-Cookie": "do-not-forward",
            },
            stream=Chunks([frame(completed())]),
        )

    relay, _, _, _ = relay_factory(handler=handler)
    response = await post(relay)
    assert response.headers["x-codex-turn-state"] == "fixture-state"
    assert response.headers["x-request-id"] == "fixture-request"
    assert "set-cookie" not in response.headers


@pytest.mark.parametrize("path", ["/models", "/models?client_version=0.178.0"])
async def test_model_metadata_request_gets_404_without_budget_or_network(relay_factory, path):
    relay, calls, _, root = relay_factory()
    response = await post(relay, method="GET", path=path, raw=b"")
    assert response.status_code == 404 and not calls
    snapshot = relay.snapshot()
    assert snapshot["requests_reserved"] == 0
    assert (snapshot["closed"], snapshot["transport_failure"]) == (False, None)
    assert [json.loads(p.read_text())["event"] for p in sorted(root.glob("*.json"))] == [
        "opened",
        "run_reserved",
    ]
    assert (await post(relay)).status_code == 200 and len(calls) == 1


async def test_unauthenticated_model_metadata_request_gets_401(relay_factory):
    relay, calls, _, _ = relay_factory()
    response = await post(relay, method="GET", path="/models", headers={"x-hippo-request-key": "x"})
    assert response.status_code == 401 and not calls
    assert relay.snapshot()["transport_failure"] is None


async def test_unauthorized_request_cannot_close_budget(relay_factory):
    relay, calls, _, _ = relay_factory()
    response = await post(relay, headers={"x-hippo-request-key": "wrong"})
    assert response.status_code == 401 and not calls
    assert not relay.snapshot()["closed"]


@pytest.mark.parametrize("status", [301, 307, 401, 429, 500])
async def test_no_redirect_or_status_retry(relay_factory, status):
    relay, calls, _, _ = relay_factory(status=status)
    response = await post(relay)
    assert response.status_code == 502 and len(calls) == 1
    assert relay.snapshot()["unsettled_reserved_tokens"] == 60


async def test_over_bound_receipt_is_preserved_not_hidden(relay_factory):
    relay, _, _, _ = relay_factory([frame(completed(total=61))])
    response = await post(relay)
    assert b"response.completed" not in response.content
    assert relay.snapshot()["settled_tokens"] == 61
    assert relay.snapshot()["provider_bound_violated"]


async def test_size_limits_before_forward_and_before_refund(relay_factory, monkeypatch):
    monkeypatch.setattr(transport, "MAX_REQUEST_BYTES", 4)
    relay, calls, _, _ = relay_factory()
    assert (await post(relay)).status_code == 502 and not calls
    monkeypatch.setattr(transport, "MAX_REQUEST_BYTES", 1024 * 1024)
    monkeypatch.setattr(transport, "MAX_EVENT_BYTES", 10)
    relay, _, _, _ = relay_factory()
    await post(relay)
    assert relay.snapshot()["unsettled_reserved_tokens"] == 60


async def test_cancellation_closes_owned_upstream_and_retains_reservation(relay_factory):
    entered = asyncio.Event()

    async def handler(_request):
        entered.set()
        await asyncio.Event().wait()

    relay, calls, _, _ = relay_factory(handler=handler)
    task = asyncio.create_task(post(relay))
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(calls) == 1 and relay.snapshot()["closed"]
    assert relay.snapshot()["unsettled_reserved_tokens"] == 60


async def test_overlapping_requests_stop_admission(relay_factory):
    entered, finish = asyncio.Event(), asyncio.Event()

    async def handler(_request):
        entered.set()
        await finish.wait()
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=Chunks([frame(completed())])
        )

    relay, calls, _, _ = relay_factory(handler=handler)
    first = asyncio.create_task(post(relay))
    await asyncio.wait_for(entered.wait(), 2)
    try:
        assert (await post(relay, payload(instructions="Overlap"))).status_code == 502
        assert len(calls) == 1 and relay.snapshot()["closed"]
    finally:
        finish.set()
        await first
    assert relay.snapshot()["settled_tokens"] == 10


async def test_client_disconnect_cancels_pending_upstream(relay_factory):
    entered = asyncio.Event()
    disconnected = asyncio.Event()

    async def handler(_request):
        entered.set()
        await asyncio.Event().wait()

    relay, calls, _, _ = relay_factory(handler=handler)
    first = True

    async def receive():
        nonlocal first
        if first:
            first = False
            return {
                "type": "http.request",
                "body": json.dumps(payload()).encode(),
                "more_body": False,
            }
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(_message):
        pass

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/responses",
        "query_string": b"",
        "headers": [
            (b"content-type", b"application/json"),
            (b"x-hippo-request-key", relay.secret.encode()),
        ],
    }
    task = asyncio.create_task(relay(scope, receive, send))
    await asyncio.wait_for(entered.wait(), 2)
    disconnected.set()
    try:
        done, _ = await asyncio.wait({task}, timeout=0.5)
        assert task in done, "disconnect must cancel pending forwarding, not await the deadline"
        await task
        assert len(calls) == 1 and relay.snapshot()["closed"]
        assert relay.snapshot()["unsettled_reserved_tokens"] == 60
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_terminal_waits_for_eof_and_durable_settlement(relay_factory):
    seen, finish = asyncio.Event(), asyncio.Event()

    class Held(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield frame(completed())
            seen.set()
            await finish.wait()

    async def handler(_request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Held())

    relay, _, _, _ = relay_factory(handler=handler)
    task = asyncio.create_task(post(relay))
    await asyncio.wait_for(seen.wait(), 2)
    try:
        assert not task.done()
        assert relay.snapshot()["unsettled_reserved_tokens"] == 60
        assert relay.snapshot()["settled_tokens"] == 0
    finally:
        finish.set()
    response = await task
    assert b"response.completed" in response.content
    assert relay.snapshot()["settled_tokens"] == 10


async def test_completed_event_is_sent_only_after_receipt_publication(relay_factory):
    relay, _, _, root = relay_factory()
    first = True
    sent_terminal = False

    async def receive():
        nonlocal first
        if first:
            first = False
            return {
                "type": "http.request",
                "body": json.dumps(payload()).encode(),
                "more_body": False,
            }
        await asyncio.Event().wait()

    async def send(message):
        nonlocal sent_terminal
        if b"response.completed" in message.get("body", b""):
            records = [json.loads(path.read_text()) for path in sorted(root.glob("*.json"))]
            assert records[-1]["event"] == "request_settled"
            assert relay.snapshot()["unsettled_reserved_tokens"] == 0
            sent_terminal = True

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/responses",
        "query_string": b"",
        "headers": [
            (b"content-type", b"application/json"),
            (b"x-hippo-request-key", relay.secret.encode()),
        ],
    }
    await relay(scope, receive, send)
    assert sent_terminal


async def test_deadline_interrupts_inflight_without_refund(relay_factory):
    entered = asyncio.Event()

    async def handler(_request):
        entered.set()
        await asyncio.Event().wait()

    relay, calls, _, _ = relay_factory(handler=handler)
    relay._deadline = transport.monotonic() + 0.25
    with pytest.raises(transport.TransportError, match="transport_deadline"):
        await asyncio.wait_for(post(relay), 2)
    assert entered.is_set() and len(calls) == 1
    assert relay.snapshot()["unsettled_reserved_tokens"] == 60
    assert relay.snapshot()["closed"]


async def test_deadline_is_rechecked_after_reservation_publication(relay_factory, monkeypatch):
    from hippo_brain.bench import agent_benefit_budget as budget

    relay, calls, _, root = relay_factory()
    original = budget._sync_directory

    def sync(path):
        original(path)
        if path == root and (root / "000002.json").exists():
            relay._deadline = transport.monotonic() - 1

    monkeypatch.setattr(budget, "_sync_directory", sync)
    with pytest.raises(transport.TransportError, match="transport_deadline"):
        await post(relay)
    assert not calls
    assert relay.snapshot()["requests_reserved"] == 1
    assert relay.snapshot()["unsettled_reserved_tokens"] == 60


async def test_failed_publication_prevents_network(relay_factory, monkeypatch):
    from hippo_brain.bench import agent_benefit_budget as budget

    relay, calls, _, _ = relay_factory()
    original = budget.write_artifact

    def write(path, value):
        if value["event"] == "request_reserved":
            raise OSError("fixture write failure")
        original(path, value)

    monkeypatch.setattr(budget, "write_artifact", write)
    response = await post(relay)
    assert response.status_code == 502 and not calls
    assert relay.snapshot()["reason"] == "journal_write_failed"


async def test_identical_request_in_a_new_run_with_fresh_receipt(relay_factory):
    counter = 0

    async def handler(_request):
        nonlocal counter
        counter += 1
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=Chunks([frame(completed(identity=f"response-{counter}"))]),
        )

    relay, calls, _, _ = relay_factory(handler=handler)
    assert b"response.completed" in (await post(relay)).content
    relay.finish_run("run-1", terminal="completed")
    relay.start_run("run-2")
    assert b"response.completed" in (await post(relay)).content
    assert len(calls) == 2 and relay.snapshot()["settled_tokens"] == 20


@pytest.mark.parametrize("now", [float("nan"), float("inf"), -1.0])
async def test_invalid_transport_clock_prevents_forwarding(relay_factory, monkeypatch, now):
    relay, calls, _, _ = relay_factory()
    monkeypatch.setattr(transport, "monotonic", lambda: now)
    with pytest.raises(transport.TransportError, match="transport_clock_invalid"):
        await post(relay)
    assert not calls
    assert relay.snapshot()["transport_failure"] == "transport_clock_invalid"


@pytest.mark.parametrize("status", [200, 500])
async def test_review_error_delivery_cannot_outlast_deadline(relay_factory, status):
    relay, calls, _, _ = relay_factory(
        [
            frame({"type": "response.created", "response": {"id": "response-1"}}),
            frame(completed()),
        ],
        status=status,
    )
    relay._deadline = transport.monotonic() + 0.15
    first = True

    async def receive():
        nonlocal first
        if first:
            first = False
            return {
                "type": "http.request",
                "body": json.dumps(payload()).encode(),
                "more_body": False,
            }
        await asyncio.Event().wait()

    async def send(message):
        if message["type"] == "http.response.body":
            await asyncio.Event().wait()

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/responses",
        "query_string": b"",
        "headers": [
            (b"content-type", b"application/json"),
            (b"x-hippo-request-key", relay.secret.encode()),
        ],
    }
    task = asyncio.create_task(relay(scope, receive, send))
    try:
        done, _ = await asyncio.wait({task}, timeout=0.6)
        assert task in done, "error delivery must not create a second unbounded send"
        with pytest.raises((TimeoutError, transport.TransportError)):
            await task
        assert len(calls) == 1 and relay.snapshot()["closed"]
        assert relay.snapshot()["unsettled_reserved_tokens"] == 60
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("kind", ["function_call_output", "custom_tool_call_output"])
@pytest.mark.parametrize(
    "content",
    [
        {"type": "input_file", "file_id": "stored-file"},
        {"type": "input_image", "image_url": "https://example.invalid/image"},
    ],
)
async def test_review_tool_output_references_stop_before_admission(relay_factory, kind, content):
    relay, calls, _, _ = relay_factory()
    response = await post(
        relay,
        payload(
            input=[
                {
                    "type": kind,
                    "call_id": "fixture-call",
                    "output": [content],
                }
            ]
        ),
    )
    assert response.status_code == 502 and not calls
    assert relay.snapshot()["requests_reserved"] == 0


@pytest.mark.parametrize("kind", ["function_call_output", "custom_tool_call_output"])
@pytest.mark.parametrize(
    "output", ["Fixture result", [{"type": "input_text", "text": "Fixture result"}]]
)
async def test_inline_text_tool_outputs_are_allowed(relay_factory, kind, output):
    relay, calls, _, _ = relay_factory()
    response = await post(
        relay,
        payload(
            input=[
                {
                    "type": kind,
                    "call_id": "fixture-call",
                    "output": output,
                }
            ]
        ),
    )
    assert response.status_code == 200 and len(calls) == 1
    assert relay.snapshot()["settled_tokens"] == 10


async def test_native_additional_tools_envelope_is_accepted(relay_factory):
    relay, calls, _, _ = relay_factory()
    value = payload()
    tools = value.pop("tools")
    value["input"].insert(
        0,
        {
            "type": "additional_tools",
            "id": "fixture-tools",
            "role": "developer",
            "tools": [{"type": "namespace", "name": "fixture", "tools": tools}],
        },
    )
    response = await post(relay, value)
    assert response.status_code == 200 and len(calls) == 1
    assert json.loads(calls[0].content) == value


@pytest.mark.parametrize("kind", ["web_search", "file_search", "mcp", "tool_search"])
async def test_additional_tools_cannot_hide_server_tools(relay_factory, kind):
    relay, calls, _, _ = relay_factory()
    value = payload()
    value["input"].insert(
        0,
        {
            "type": "additional_tools",
            "role": "developer",
            "tools": [{"type": "namespace", "name": "fixture", "tools": [{"type": kind}]}],
        },
    )
    response = await post(relay, value)
    assert response.status_code == 502 and not calls
    assert relay.snapshot()["requests_reserved"] == 0


@pytest.mark.parametrize(
    "scope_type,authorized", [("http", False), ("websocket", False), ("websocket", True)]
)
async def test_review_early_rejections_have_bounded_delivery(relay_factory, scope_type, authorized):
    relay, calls, _, _ = relay_factory()
    before = relay.snapshot()
    relay._deadline = transport.monotonic() + 0.15

    async def receive():
        await asyncio.Event().wait()

    async def send(_message):
        await asyncio.Event().wait()

    scope = {
        "type": scope_type,
        "method": "POST",
        "path": "/responses",
        "query_string": b"",
        "headers": [
            (b"content-type", b"application/json"),
            (b"x-hippo-request-key", relay.secret.encode() if authorized else b"wrong"),
        ],
    }
    task = asyncio.create_task(relay(scope, receive, send))
    try:
        done, _ = await asyncio.wait({task}, timeout=0.6)
        assert task in done, "early rejection delivery must use the existing deadline"
        with pytest.raises((TimeoutError, transport.TransportError)):
            await task
        assert not calls and relay.snapshot()["requests_reserved"] == 0
        if authorized:
            assert relay.snapshot()["closed"]
        else:
            assert relay.snapshot() == before
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize(
    "setting", [[{"type": "compaction", "compact_threshold": 200000}], [], None]
)
async def test_inline_compaction_stops_before_admission(relay_factory, setting):
    relay, calls, _, _ = relay_factory()
    response = await post(relay, payload(context_management=setting))
    assert response.status_code == 502 and not calls
    assert relay.snapshot()["requests_reserved"] == 0


async def test_opaque_compaction_input_stops_before_admission(relay_factory):
    relay, calls, _, _ = relay_factory()
    value = payload()
    value["input"].insert(
        0,
        {
            "type": "compaction",
            "id": "fixture-compaction",
            "encrypted_content": "fixture-opaque-context",
        },
    )
    response = await post(relay, value)
    assert response.status_code == 502 and not calls
    assert relay.snapshot()["requests_reserved"] == 0


async def test_reasoning_input_remains_supported(relay_factory):
    relay, calls, _, _ = relay_factory()
    value = payload()
    value["input"].insert(
        0,
        {
            "type": "reasoning",
            "id": "fixture-reasoning",
            "summary": [],
            "encrypted_content": "fixture-opaque-reasoning",
        },
    )
    response = await post(relay, value)
    assert response.status_code == 200 and len(calls) == 1
    assert relay.snapshot()["settled_tokens"] == 10


def test_endpoint_rejects_credential_egress_and_alternate_routes(tmp_path):
    policy = BudgetPolicy("a" * 64, "b" * 64, "fixture-model", 18, 100, 20, 60)
    for url, mode in [
        ("https://example.com/responses", "chatgpt_oauth"),
        ("https://api.openai.com/v1/responses", "chatgpt_oauth"),
        ("http://localhost:1234/responses", "fixture"),
        ("http://name:secret@127.0.0.1:1234/responses", "fixture"),
        ("http://127.0.0.1:1234/responses?secret=value", "fixture"),
    ]:
        with pytest.raises(ValueError):
            transport.ResponsesRelay(tmp_path / "unused", policy, url, mode=mode)
    assert not (tmp_path / "unused").exists()


async def test_fixture_route_forwards_to_a_v1_loopback_responses_path(tmp_path):
    """oMLX serves POST /v1/responses on loopback."""
    calls = []

    async def upstream(request):
        calls.append(str(request.url))
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=Chunks([frame(completed())])
        )

    policy = BudgetPolicy("a" * 64, "b" * 64, "fixture-model", 18, 100, 20, 60)
    url = "http://127.0.0.1:42069/v1/responses"
    relay = transport.ResponsesRelay(
        tmp_path / "relay", policy, url, mode="fixture", transport=httpx.MockTransport(upstream)
    )
    relay.start_run("run-1")
    response = await post(relay)
    assert response.status_code == 200
    assert calls == [url]


@pytest.mark.parametrize(
    "path", ["/v2/responses", "/v1/chat/completions", "/v1/responses/", "/api/v1/responses", "/"]
)
def test_fixture_route_refuses_other_loopback_paths(tmp_path, path):
    policy = BudgetPolicy("a" * 64, "b" * 64, "fixture-model", 18, 100, 20, 60)
    with pytest.raises(ValueError):
        transport.ResponsesRelay(
            tmp_path / "unused", policy, "http://127.0.0.1:42069" + path, mode="fixture"
        )
    assert not (tmp_path / "unused").exists()


def mock_upstream_client(monkeypatch, handler):
    """Give the relay's own client, which passes no transport, a mock transport.

    Clients that pass a transport, such as the test's ASGI client, keep theirs.
    """
    real = httpx.AsyncClient

    def client(**kwargs):
        return real(
            **{**kwargs, "transport": kwargs.get("transport") or httpx.MockTransport(handler)}
        )

    monkeypatch.setattr(httpx, "AsyncClient", client)


def test_oauth_route_refuses_an_injected_transport(tmp_path):
    policy = BudgetPolicy("a" * 64, "b" * 64, "fixture-model", 18, 100, 20, 60)
    with pytest.raises(ValueError, match="unsupported upstream route"):
        transport.ResponsesRelay(
            tmp_path / "unused",
            policy,
            transport.OAUTH_RESPONSES_URL,
            mode="chatgpt_oauth",
            transport=httpx.MockTransport(lambda request: httpx.Response(200)),
        )
    assert not (tmp_path / "unused").exists()


async def test_oauth_route_forwards_the_client_authorization_to_the_fixed_url(
    relay_factory, tmp_path, monkeypatch
):
    root, calls = tmp_path / "oauth", []

    async def upstream(request):
        records = [json.loads(path.read_text()) for path in sorted(root.glob("*.json"))]
        assert records[-1]["event"] == "request_reserved"
        calls.append(request)
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=Chunks([frame(completed())])
        )

    mock_upstream_client(monkeypatch, upstream)
    policy = BudgetPolicy("a" * 64, "b" * 64, "fixture-model", 18, 100, 20, 60)
    relay = transport.ResponsesRelay(
        root, policy, transport.OAUTH_RESPONSES_URL, mode="chatgpt_oauth"
    )
    relay.start_run("run-1")
    token = "oauth-sentinel-" + "7" * 32
    response = await post(
        relay, headers={"authorization": "Bearer " + token, "chatgpt-account-id": "acct-sentinel"}
    )
    assert response.status_code == 200
    (call,) = calls
    assert str(call.url) == transport.OAUTH_RESPONSES_URL
    assert call.headers["authorization"] == "Bearer " + token
    assert call.headers["chatgpt-account-id"] == "acct-sentinel"
    assert "x-hippo-request-key" not in call.headers
    relay.finish_run("run-1", terminal="completed")
    relay.close()
    snapshot = relay.snapshot()
    assert (snapshot["transport_mode"], snapshot["settled_tokens"]) == ("chatgpt_oauth", 10)
    assert token not in json.dumps(snapshot)
    for path in root.rglob("*"):
        assert token.encode() not in path.read_bytes()
        assert b"acct-sentinel" not in path.read_bytes()


async def test_oauth_route_answers_model_metadata_with_404_and_forwards_nothing(
    tmp_path, monkeypatch
):
    calls = []
    mock_upstream_client(monkeypatch, lambda request: calls.append(request))
    policy = BudgetPolicy("a" * 64, "b" * 64, "fixture-model", 18, 100, 20, 60)
    relay = transport.ResponsesRelay(
        tmp_path / "oauth", policy, transport.OAUTH_RESPONSES_URL, mode="chatgpt_oauth"
    )
    relay.start_run("run-1")
    response = await post(
        relay,
        method="GET",
        path="/models?client_version=0.178.0",
        raw=b"",
        headers={"authorization": "Bearer oauth-sentinel"},
    )
    assert response.status_code == 404 and calls == []
    snapshot = relay.snapshot()
    assert (snapshot["requests_reserved"], snapshot["closed"]) == (0, False)
    assert snapshot["transport_failure"] is None


@pytest.mark.parametrize("authorization", [None, "Bearer ", "Basic abc"])
async def test_oauth_route_refuses_a_request_without_one_bearer_header(
    relay_factory, tmp_path, monkeypatch, authorization
):
    calls = []
    mock_upstream_client(monkeypatch, lambda request: calls.append(request))
    policy = BudgetPolicy("a" * 64, "b" * 64, "fixture-model", 18, 100, 20, 60)
    relay = transport.ResponsesRelay(
        tmp_path / "oauth", policy, transport.OAUTH_RESPONSES_URL, mode="chatgpt_oauth"
    )
    relay.start_run("run-1")
    headers = {} if authorization is None else {"authorization": authorization}
    response = await post(relay, headers=headers)
    assert response.status_code == 502
    assert calls == []
    assert relay.snapshot()["transport_failure"] == "oauth_header_required"
    assert relay.snapshot()["requests_reserved"] == 0
