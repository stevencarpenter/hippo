"""MCP rerank reliability: decision deadlines under load and the Jev key path."""

import asyncio
import subprocess
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

import hippo_brain.mcp as mcp_module
from hippo_brain import rag, retrieval


@pytest.fixture(autouse=True)
def _restore_tuning():
    yield
    retrieval.configure({})


@pytest.fixture(autouse=True)
def dispatched(monkeypatch):
    """Record every Jev HTTP dispatch and keep these tests off the network."""
    sent = []

    async def post(self, url, **kwargs):
        sent.append(kwargs["headers"]["Authorization"])
        raise httpx.ConnectError("no network in tests")

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    return sent


def _results(count=3):
    return [
        retrieval.SearchResult(f"node-{i}", 0.8, f"summary {i}", "detail", None, [], "", "", 1)
        for i in range(count)
    ]


class QuickJev:
    """Answers every question with full relevance after a short awaited delay."""

    model = "1.13.0"

    def __init__(self, delay=0.02):
        self.delay = delay
        self.calls = 0

    async def assess(self, state, questions, *, timeout_seconds=None):
        self.calls += 1
        await asyncio.sleep(self.delay)
        return {
            "model": "1.13.0",
            "answers": {
                key: {"type": "noul", "noul": 1.0}
                if question["type"] == "noul"
                else {
                    "type": "score",
                    "score": 3,
                    "confidence": 0.9,
                    "probabilities": {"0": 0.0, "1": 0.0, "2": 0.0, "3": 1.0},
                }
                for key, question in questions.items()
            },
            "usage": {"input_tokens": 10, "output_tokens": 1},
        }

    async def aclose(self):
        pass


def _blocking_search(seconds):
    def search(*_args, **_kwargs):
        time.sleep(seconds)
        return _results()

    return search


async def test_sync_work_in_other_tool_calls_cannot_starve_a_rerank_deadline(monkeypatch):
    retrieval.configure({"rerank": True, "rerank_backend": "jev", "decision_deadline_ms": 150})
    monkeypatch.setattr(retrieval, "search", _blocking_search(0.2))
    jev = QuickJev()
    monkeypatch.setattr(mcp_module._state, "jev_client", jev)

    outcomes = await asyncio.gather(
        *(
            mcp_module._search_context(
                None, "q", None, retrieval.Filters(), mode="lexical", limit=3
            )
            for _ in range(4)
        )
    )

    assert [diagnostics["fallback_reason"] for _, diagnostics in outcomes] == [None] * 4
    assert jev.calls == 4


async def test_ask_rerank_deadline_survives_blocking_sibling_calls(tmp_db, monkeypatch):
    _, path = tmp_db
    retrieval.configure({"rerank": True, "rerank_backend": "jev", "decision_deadline_ms": 150})
    monkeypatch.setattr(rag, "retrieval_search", _blocking_search(0.2))
    decisions = []
    monkeypatch.setattr(rag, "capture_decision", lambda trace, **_: decisions.append(trace))
    inference = AsyncMock()
    inference.embed.return_value = [[0.0] * 768]
    inference.chat.return_value = "answer"
    for name, value in (
        ("db_path", str(path)),
        ("inference_client", inference),
        ("vector_table", object()),
        ("query_model", "query"),
        ("embedding_model", "embed"),
        ("classification_enabled", False),
        ("jev_client", QuickJev()),
    ):
        monkeypatch.setattr(mcp_module._state, name, value)

    await asyncio.gather(*(mcp_module.ask(question="q", limit=3) for _ in range(3)))

    assert [trace["fallback_reason"] for trace in decisions] == [None] * 3


def _start_mcp_with_failing_key_lookup(tmp_path, monkeypatch, lookups, gate=None):
    """Initialise MCP state with a configured reference whose first brain-socket read times out.

    Later reads wait for `gate` when one is given, so a test controls when a retry ends.
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setenv("TYPESAFE_API_KEY", "stale-inherited-key")
    config = tmp_path / ".config/hippo/config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(
        '[retrieval]\nrerank=true\nrerank_backend="jev"\n'
        '[brain]\ntypesafe_api_key_op_ref="op://vault/item/field"\n'
    )

    def read_key(data_dir):
        lookups.append(data_dir)
        if len(lookups) == 1:
            raise TimeoutError("brain socket timed out")
        if gate is not None:
            gate.wait(5)
        return "op://vault/item/field", "hippo-key"

    def no_subprocess(*args, **_kwargs):
        raise AssertionError(f"unexpected subprocess: {args!r}")

    monkeypatch.setattr(mcp_module, "read_brain_key", read_key)
    monkeypatch.setattr(subprocess, "run", no_subprocess)
    monkeypatch.setattr(mcp_module, "_state", SimpleNamespace())

    def no_vector_db(_):
        raise OSError("vector store not needed")

    monkeypatch.setattr(mcp_module, "open_vector_db", no_vector_db)
    mcp_module._init_state()


async def test_failed_key_lookup_never_dispatches_the_inherited_key(
    tmp_path, tmp_db, monkeypatch, dispatched
):
    _, path = tmp_db
    lookups = []
    _start_mcp_with_failing_key_lookup(tmp_path, monkeypatch, lookups)
    monkeypatch.setattr(mcp_module._state, "jev_retry_at", float("inf"), raising=False)
    monkeypatch.setattr(retrieval, "search", lambda *a, **k: _results())
    monkeypatch.setattr(rag, "retrieval_search", lambda *a, **k: _results())
    decisions = []
    monkeypatch.setattr(rag, "capture_decision", lambda trace, **_: decisions.append(trace))

    _, diagnostics = await mcp_module._search_context(
        None, "q", None, retrieval.Filters(), mode="lexical", limit=3
    )

    inference = AsyncMock()
    inference.embed.return_value = [[0.0] * 768]
    inference.chat.return_value = "answer"
    mcp_module._state.db_path = str(path)
    mcp_module._state.inference_client = inference
    mcp_module._state.vector_table = object()
    mcp_module._state.query_model = "query"
    await mcp_module.ask(question="q", limit=3)

    assert dispatched == []
    assert diagnostics["fallback_reason"] == "JevUnavailable"
    assert (diagnostics["fallback_cause"], diagnostics["effect"]) == ("no_credentials", None)
    assert [trace["fallback_reason"] for trace in decisions] == ["JevUnavailable"]


async def test_failed_key_lookup_is_retried_without_blocking_the_decision(
    tmp_path, monkeypatch, dispatched
):
    lookups = []
    gate = threading.Event()
    _start_mcp_with_failing_key_lookup(tmp_path, monkeypatch, lookups, gate)
    assert mcp_module._state.jev_client is None
    monkeypatch.setattr(retrieval, "search", lambda *a, **k: _results())
    mcp_module._state.jev_retry_at = 0.0

    _, first = await mcp_module._search_context(
        None, "q", None, retrieval.Filters(), mode="lexical", limit=3
    )
    gate.set()
    await asyncio.to_thread(mcp_module._jev_lookup_thread.join, 5)

    assert first["fallback_reason"] == "JevUnavailable" and dispatched == []
    assert len(lookups) == 2
    assert mcp_module._state.jev_client._api_key == "hippo-key"
    await mcp_module._close_jev_client()


async def test_adaptive_rerank_reads_the_retrieval_connection_from_the_decision_loop(
    tmp_db, monkeypatch
):
    _, path = tmp_db
    retrieval.configure(
        {
            "rerank": True,
            "rerank_backend": "jev",
            "rerank_adaptive": True,
            "rerank_recipe": "multi-v1",
        }
    )
    monkeypatch.setattr(retrieval, "search", lambda *a, **k: _results())
    monkeypatch.setattr(mcp_module._state, "db_path", str(path))
    monkeypatch.setattr(mcp_module._state, "jev_client", QuickJev())
    conn = mcp_module._open_retrieval_conn()
    try:
        _, diagnostics = await mcp_module._search_context(
            conn, "q", None, retrieval.Filters(), mode="lexical", limit=3
        )
    finally:
        conn.close()

    assert diagnostics["fallback_reason"] is None


async def test_hits_carry_jev_relevance_only_when_jev_ranked_them(tmp_db, monkeypatch):
    _, path = tmp_db
    retrieval.configure({"rerank": True, "rerank_backend": "jev"})
    monkeypatch.setattr(retrieval, "search", lambda *a, **k: _results())
    monkeypatch.setattr(mcp_module._state, "db_path", str(path))
    monkeypatch.setattr(mcp_module._state, "inference_client", None)
    query = dict(query="q", mode="lexical", limit=3, project="", since="", source="", branch="")

    monkeypatch.setattr(mcp_module._state, "jev_client", QuickJev())
    ranked = await mcp_module._retrieve_filtered(**query)

    class Failing(QuickJev):
        async def assess(self, state, questions, *, timeout_seconds=None):
            raise TimeoutError

    monkeypatch.setattr(mcp_module._state, "jev_client", Failing())
    fallback = await mcp_module._retrieve_filtered(**query)

    assert [hit["relevance"] for hit in ranked] == [1.0, 1.0, 1.0]
    assert all("relevance" not in hit for hit in fallback)


async def test_ask_also_retries_a_failed_key_lookup(tmp_path, tmp_db, monkeypatch, dispatched):
    _, path = tmp_db
    lookups = []
    gate = threading.Event()
    _start_mcp_with_failing_key_lookup(tmp_path, monkeypatch, lookups, gate)
    monkeypatch.setattr(rag, "retrieval_search", lambda *a, **k: _results())
    inference = AsyncMock()
    inference.embed.return_value = [[0.0] * 768]
    inference.chat.return_value = "answer"
    mcp_module._state.db_path = str(path)
    mcp_module._state.inference_client = inference
    mcp_module._state.vector_table = object()
    mcp_module._state.query_model = "query"
    mcp_module._state.jev_retry_at = 0.0

    await mcp_module.ask(question="q", limit=3)
    gate.set()
    await asyncio.to_thread(mcp_module._jev_lookup_thread.join, 5)

    assert len(lookups) == 2 and dispatched == []
    await mcp_module._close_jev_client()


async def test_an_auth_rejected_key_is_read_again_from_the_brain(tmp_path, monkeypatch):
    lookups = []
    _start_mcp_with_failing_key_lookup(tmp_path, monkeypatch, lookups)
    mcp_module._state.jev_retry_at = 0.0
    await asyncio.to_thread(mcp_module._retry_jev_lookup().join, 5)
    first = mcp_module._state.jev_client
    assert first._api_key == "hippo-key"

    assert mcp_module._retry_jev_lookup() is None

    def rotated(data_dir):
        lookups.append(data_dir)
        return "op://vault/item/field", "rotated-key"

    monkeypatch.setattr(mcp_module, "read_brain_key", rotated)
    first.auth_rejected = True
    assert mcp_module._retry_jev_lookup() is None, "the 30 s limit also applies to auth failures"
    mcp_module._state.jev_retry_at = 0.0
    await asyncio.to_thread(mcp_module._retry_jev_lookup().join, 5)

    assert len(lookups) == 3
    assert mcp_module._state.jev_client._api_key == "rotated-key"
    assert mcp_module._state.jev_client.auth_rejected is False
    await mcp_module._close_jev_client()


async def test_a_lookup_that_ends_after_close_is_discarded(tmp_path, monkeypatch):
    lookups = []
    _start_mcp_with_failing_key_lookup(tmp_path, monkeypatch, lookups)
    release = threading.Event()

    def slow_key(_data_dir):
        release.wait(5)
        return "op://vault/item/field", "late-key"

    monkeypatch.setattr(mcp_module, "read_brain_key", slow_key)
    mcp_module._state.jev_retry_at = 0.0
    thread = mcp_module._retry_jev_lookup()
    await mcp_module._close_jev_client()
    release.set()
    await asyncio.to_thread(thread.join, 5)

    assert mcp_module._state.jev_client is None


async def test_a_replaced_client_closes_only_after_its_decisions_finish(tmp_path, monkeypatch):
    lookups = []
    _start_mcp_with_failing_key_lookup(tmp_path, monkeypatch, lookups)
    closed = []

    class Client(QuickJev):
        _api_key = "rejected-key"
        auth_rejected = True

        async def aclose(self):
            closed.append(self)

    old = Client()
    mcp_module._state.jev_client = old
    mcp_module._state.jev_key_source = "brain"
    mcp_module._state.jev_retry_at = 0.0
    await mcp_module._close_jev_client()  # start the decision loop the client lives on
    closed.clear()
    mcp_module._state.jev_client = old
    mcp_module._state.jev_key_source = "brain"
    with mcp_module._leased_jev_client() as leased:
        await asyncio.to_thread(mcp_module._retry_jev_lookup().join, 5)
        replacement = mcp_module._state.jev_client
        assert leased is old and replacement is not old
        await asyncio.sleep(0.05)
        assert closed == [], "an in-flight decision still uses the old client"
        with mcp_module._leased_jev_client() as fresh:
            assert fresh is replacement
    for _ in range(100):
        if closed:
            break
        await asyncio.sleep(0.01)
    assert closed == [old]
    assert mcp_module._jev_leases == {} and mcp_module._jev_retired == {}
    await mcp_module._close_jev_client()


async def test_the_same_rejected_key_keeps_the_client_and_its_cooldown(tmp_path, monkeypatch):
    from hippo_brain.jev import JevClient

    lookups = []
    _start_mcp_with_failing_key_lookup(tmp_path, monkeypatch, lookups)
    current = JevClient("hippo-key")
    current.auth_rejected = True
    current._failures = 3
    current._cooldown_until = time.monotonic() + 30.0
    cooldown = current._cooldown_until
    mcp_module._state.jev_client = current
    mcp_module._state.jev_key_source = "brain"
    mcp_module._state.jev_retry_at = 0.0

    await asyncio.to_thread(mcp_module._retry_jev_lookup().join, 5)

    assert len(lookups) == 2
    assert mcp_module._state.jev_client is current
    assert (current._failures, current._cooldown_until) == (3, cooldown)
    await mcp_module._close_jev_client()


async def test_the_jev_client_is_closed_on_the_loop_that_owns_it(monkeypatch):
    import threading

    closed_on = []

    class Client(QuickJev):
        async def aclose(self):
            closed_on.append(threading.current_thread().name)

    monkeypatch.setattr(mcp_module._state, "jev_client", Client())
    await mcp_module._close_jev_client()
    assert closed_on == ["hippo-decisions"] and mcp_module._state.jev_client is None


async def test_the_local_backend_stays_on_the_server_loop(monkeypatch):
    """Its inference client belongs to the server loop; only Jev and rules move."""
    import threading

    ran_on = []

    class Inference:
        async def chat(self, messages, model):
            ran_on.append(threading.current_thread() is threading.main_thread())
            return "[2, 1, 3]"

    retrieval.configure({"rerank": True, "rerank_backend": "local"})
    monkeypatch.setattr(retrieval, "search", lambda *a, **k: _results())
    monkeypatch.setattr(mcp_module._state, "inference_client", Inference())
    monkeypatch.setattr(mcp_module._state, "query_model", "query", raising=False)
    results, _ = await mcp_module._search_context(
        None, "q", None, retrieval.Filters(), mode="lexical", limit=3
    )
    assert ran_on == [True] and [r.uuid for r in results] == ["node-1", "node-0", "node-2"]


async def test_cancelling_a_tool_call_cancels_its_decision(monkeypatch):
    cancelled = asyncio.Event()
    loop = asyncio.get_running_loop()

    class Slow(QuickJev):
        async def assess(self, state, questions, *, timeout_seconds=None):
            try:
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                loop.call_soon_threadsafe(cancelled.set)
                raise

    retrieval.configure({"rerank": True, "rerank_backend": "jev"})
    monkeypatch.setattr(retrieval, "search", lambda *a, **k: _results())
    monkeypatch.setattr(mcp_module._state, "jev_client", Slow())
    task = asyncio.create_task(
        mcp_module._search_context(None, "q", None, retrieval.Filters(), mode="lexical", limit=3)
    )
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(cancelled.wait(), timeout=1)


async def test_a_failed_loop_start_does_not_strand_later_decisions(monkeypatch):
    import threading

    monkeypatch.setattr(mcp_module, "_decision_loop", None)
    real_start = threading.Thread.start
    failures = [RuntimeError("can't start new thread")]

    def start(self):
        if failures and self.name == "hippo-decisions":
            raise failures.pop()
        real_start(self)

    monkeypatch.setattr(threading.Thread, "start", start)

    async def answer():
        return 42

    with pytest.raises(RuntimeError):
        await mcp_module._on_decision_loop(answer())
    assert await asyncio.wait_for(mcp_module._on_decision_loop(answer()), timeout=2) == 42
