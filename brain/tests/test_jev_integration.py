"""Runtime wiring, configuration parity, and background worker ownership."""

import asyncio
import logging
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hippo_brain import _load_runtime_settings, classification, rag, retrieval
from hippo_brain import server as server_module
from hippo_brain import mcp as mcp_module
from hippo_brain.jev import JevUnavailable
from hippo_brain.server import BrainServer, _jev_credential


@pytest.fixture(autouse=True)
def reset_settings():
    old = retrieval.get_tuning()
    yield
    retrieval._active_tuning = old
    classification.configure(False)


@pytest.mark.asyncio
async def test_rag_dispatch_preserves_inputs_and_capture_when_reranking_disabled(monkeypatch):
    client = AsyncMock()
    client.embed.return_value = [[0.0] * 768]
    client.chat.return_value = "answer"
    result = retrieval.SearchResult("node", 0.8, "summary", "detail", None, [], "", "", 1)
    monkeypatch.setattr(rag, "retrieval_search", lambda *a, **k: [result])
    captured = []
    monkeypatch.setattr(rag, "capture_query", lambda *a, **k: captured.append((a, k)))
    reranker = AsyncMock(return_value=[result])
    monkeypatch.setattr(rag, "rerank_results", reranker)
    with sqlite3.connect(":memory:") as conn:
        retrieval.configure({})
        await rag.ask("q", client, conn, "local", "embedding", skip_preflight=True)
        assert len(captured) == 1 and captured[0][0][1] == [result]
        reranker.assert_not_awaited()
        jev = object()
        retrieval.configure({"rerank": True, "rerank_backend": "jev", "rerank_adaptive": True})
        await rag.ask("q", client, conn, "local", "embedding", skip_preflight=True, jev_client=jev)
        args = reranker.await_args
        assert args.args[3] == [result]
        assert args.kwargs["jev_client"] is jev and args.kwargs["conn"] is conn
        assert args.kwargs["backend"] == "jev" and args.kwargs["adaptive"] is True


def test_http_and_mcp_read_identical_query_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    path = tmp_path / ".config/hippo/config.toml"
    path.parent.mkdir(parents=True)
    path.write_text(
        '[retrieval]\nrerank=true\nrerank_backend="jev"\nrerank_recipe="single-v1"\ndecision_deadline_ms=700\n[classification]\nenabled=true\n'
    )
    http = _load_runtime_settings()
    mcp = mcp_module._load_config()
    assert http["retrieval"] == mcp["retrieval"]
    assert http["classification"]["enabled"] is True
    assert http["classification"] == mcp["classification"]


def primed_rerank_outcomes(monkeypatch):
    from collections import defaultdict

    from hippo_brain import telemetry

    records = defaultdict(list)

    class Meter:
        def create_counter(self, name, **_):
            class Counter:
                def add(self, value, attrs):
                    records[name].append((value, attrs))

            return Counter()

        create_histogram = create_counter

    monkeypatch.setattr(telemetry, "get_meter", lambda _: Meter())
    return records


def test_mcp_startup_primes_decision_counters_for_jev_rerank(tmp_path, monkeypatch):
    from types import SimpleNamespace

    records = primed_rerank_outcomes(monkeypatch)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    path = tmp_path / ".config/hippo/config.toml"
    path.parent.mkdir(parents=True)
    path.write_text('[retrieval]\nrerank=true\nrerank_backend="jev"\n')
    monkeypatch.setattr(mcp_module, "_state", SimpleNamespace())
    monkeypatch.setattr(mcp_module, "_jev_lookup", lambda _: (None, ""))

    def no_vector_db(_):
        raise OSError("vector store not needed")

    monkeypatch.setattr(mcp_module, "open_vector_db", no_vector_db)
    mcp_module._init_state()
    assert {
        (attrs["task"], attrs["outcome"])
        for value, attrs in records["hippo.brain.decision.count"]
        if value == 0 and attrs["backend"] == "jev"
    } == {
        ("rerank", "success"),
        ("rerank", "fallback"),
        ("rerank", "cancelled"),
        ("rerank", "skipped"),
    }


def test_brain_server_startup_primes_rerank_and_classification_counters(tmp_db, monkeypatch):
    _, path = tmp_db
    records = primed_rerank_outcomes(monkeypatch)
    retrieval.configure({"rerank": True, "rerank_backend": "jev"})
    BrainServer(db_path=str(path), classification_enabled=True)
    primed = {
        (attrs["task"], attrs["outcome"])
        for value, attrs in records["hippo.brain.decision.count"]
        if value == 0
    }
    assert ("rerank", "success") in primed
    assert ("classification", "stale") in primed


@pytest.mark.asyncio
async def test_jev_client_flags_a_rejected_key():
    import httpx

    from hippo_brain.jev import JevClient

    status = 401
    success = {"model": "jev-1.13.0", "answers": {"q": {"type": "noul", "noul": 0.9}}}
    transport = httpx.MockTransport(
        lambda _request: httpx.Response(status, json=success if status == 200 else {})
    )
    async with httpx.AsyncClient(transport=transport) as http:
        client = JevClient("old-key", client=http)
        question = {"q": {"type": "noul", "instructions": "relevant?"}}
        for status in (401, 500):
            with pytest.raises(httpx.HTTPStatusError):
                await client.assess({"text": "x"}, question)
            # A server error after a rejection does not prove the key works.
            assert client.auth_rejected is True
        status = 200
        await client.assess({"text": "x"}, question)
        assert client.auth_rejected is False
        status = 403
        with pytest.raises(httpx.HTTPStatusError):
            await client.assess({"text": "x"}, question)
        assert client.auth_rejected is True


@pytest.mark.asyncio
async def test_jev_client_calls_on_auth_rejected_on_each_rejection_as_it_arrives():
    import httpx

    from hippo_brain.jev import JevClient

    statuses = [401, 200, 500, 403, 401]
    calls = []
    success = {"model": "jev-1.13.0", "answers": {"q": {"type": "noul", "noul": 0.9}}}

    def respond(_request):
        status = statuses[len(calls_seen)]
        calls_seen.append(status)
        return httpx.Response(status, json=success if status == 200 else {})

    calls_seen = []
    transport = httpx.MockTransport(respond)
    async with httpx.AsyncClient(transport=transport) as http:
        client = JevClient(
            "old-key", client=http, on_auth_rejected=lambda: calls.append(calls_seen[-1])
        )
        question = {"q": {"type": "noul", "instructions": "relevant?"}}
        for status in statuses:
            if status == 200:
                await client.assess({"text": "x"}, question)
            else:
                with pytest.raises(httpx.HTTPStatusError):
                    await client.assess({"text": "x"}, question)
    # Called once per 401 or 403, before the response is raised, and with no argument.
    assert calls == [401, 403, 401]


def test_mcp_jev_uses_configured_key_without_inherited_fallback(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "rolled-key")
    calls = []

    def read_key(data_dir):
        calls.append(data_dir)
        return "op://vault/item/field", "hippo-key"

    monkeypatch.setattr(mcp_module, "read_brain_key", read_key)
    config = {"typesafe_api_key_op_ref": "op://vault/item/field", "data_dir": "/hippo-data"}
    client, source = mcp_module._jev_lookup(config)
    try:
        assert (client._api_key, source) == ("hippo-key", "brain")
        assert calls == ["/hippo-data"]
    finally:
        asyncio.run(client.aclose())

    def fail_lookup(_data_dir):
        raise ConnectionRefusedError

    monkeypatch.setattr(mcp_module, "read_brain_key", fail_lookup)
    with pytest.raises(ConnectionRefusedError):
        mcp_module._jev_lookup(config)


@pytest.mark.parametrize("served_ref", ["", "op://other/item/field"])
def test_mcp_with_a_reference_refuses_a_key_from_another_source(monkeypatch, served_ref):
    monkeypatch.setattr(mcp_module, "read_brain_key", lambda _data_dir: (served_ref, "shell-key"))
    config = {"typesafe_api_key_op_ref": "op://vault/item/field", "data_dir": "/hippo-data"}
    with pytest.raises(JevUnavailable):
        mcp_module._jev_lookup(config)


def test_the_reference_label_is_trusted_only_for_a_wrapped_launch(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "brain-key")
    monkeypatch.setenv("HIPPO_TYPESAFE_KEY_REF", "op://vault/item/field")
    monkeypatch.setenv("HIPPO_BRAIN_WRAPPED", "1")
    assert _jev_credential() == ("brain-key", "op://vault/item/field")
    for unwrapped in ("", "true"):
        monkeypatch.setenv("HIPPO_BRAIN_WRAPPED", unwrapped)
        assert _jev_credential() == ("brain-key", "")
    monkeypatch.delenv("HIPPO_BRAIN_WRAPPED")
    assert _jev_credential() == ("brain-key", "")


@pytest.mark.parametrize(
    ("rerank", "serves"),
    [({"rerank": False}, False), ({"rerank": True, "rerank_backend": "jev"}, True)],
)
async def test_the_brain_lifespan_opens_the_key_socket_only_for_jev_reranking(
    monkeypatch, rerank, serves
):
    import shutil
    import tempfile
    from pathlib import Path

    from hippo_brain.jev_key_socket import read_key, socket_path
    from hippo_brain.server import create_app

    monkeypatch.setenv("TYPESAFE_API_KEY", "brain-key")
    monkeypatch.delenv("HIPPO_BRAIN_WRAPPED", raising=False)
    started = []
    monkeypatch.setattr(BrainServer, "start_enrichment", lambda self: started.append(self))
    monkeypatch.setattr(BrainServer, "stop_enrichment", AsyncMock())
    data_dir = Path(tempfile.mkdtemp(prefix="hk-", dir="/tmp"))
    try:
        retrieval.configure(rerank)
        app = create_app(db_path=":memory:", data_dir=str(data_dir), classification_enabled=True)
        async with app.router.lifespan_context(app):
            assert socket_path(data_dir).exists() is serves
            # Classification still gets the brain's own client without the socket.
            assert started[0].jev_client._api_key == "brain-key"
            await started[0].jev_client.aclose()
        with pytest.raises(OSError):
            read_key(data_dir)
    finally:
        retrieval.configure(None)
        shutil.rmtree(data_dir, ignore_errors=True)


def test_mcp_jev_prefers_brain_key_without_reference(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "env-key")
    monkeypatch.setattr(
        mcp_module, "read_brain_key", lambda _data_dir: ("op://other/item/field", "brain-key")
    )
    config = {"typesafe_api_key_op_ref": "", "data_dir": "/hippo-data"}
    client, source = mcp_module._jev_lookup(config)
    try:
        assert (client._api_key, source) == ("brain-key", "brain")
    finally:
        asyncio.run(client.aclose())

    def fail_lookup(_data_dir):
        raise FileNotFoundError

    monkeypatch.setattr(mcp_module, "read_brain_key", fail_lookup)
    client, source = mcp_module._jev_lookup(config)
    try:
        assert (client._api_key, source) == ("env-key", "env")
    finally:
        asyncio.run(client.aclose())


@pytest.mark.asyncio
async def test_wide_query_keeps_tail_but_only_ranks_thirty(monkeypatch):
    from dataclasses import replace

    client = AsyncMock()
    client.embed.return_value = [[0.0] * 768]
    client.chat.return_value = "answer"
    base = retrieval.SearchResult("node", 0.8, "summary", "detail", None, [], "", "", 1)
    results = [replace(base, uuid=f"node-{i}") for i in range(50)]
    monkeypatch.setattr(rag, "retrieval_search", lambda *a, **k: results)
    reranker = AsyncMock(return_value=list(reversed(results[:30])))
    monkeypatch.setattr(rag, "rerank_results", reranker)
    retrieval.configure({"rerank": True, "rerank_backend": "jev"})
    diagnostics = {}
    with sqlite3.connect(":memory:") as conn:
        response = await rag.ask(
            "q",
            client,
            conn,
            "local",
            "embedding",
            limit=50,
            skip_preflight=True,
            decision_diagnostics=diagnostics,
        )
    assert reranker.await_args.args[3] == results[:30]
    assert reranker.await_args.args[4] == 30
    assert diagnostics["unranked_tail_count"] == 20
    assert [row["uuid"] for row in response["sources"]] == [
        row.uuid for row in list(reversed(results[:30])) + results[30:]
    ]


@pytest.mark.asyncio
async def test_classification_pause_query_priority_and_shutdown(tmp_db):
    _, path = tmp_db
    server = BrainServer(db_path=str(path), poll_interval_secs=0)
    worker = AsyncMock()
    worker.process_batch.return_value = {"claimed": 0}
    server._classification_worker = worker
    server._paused = True
    task = asyncio.create_task(server._classification_loop())
    server._classification_task = task
    await asyncio.sleep(0.02)
    worker.process_batch.assert_not_awaited()
    server._paused = False
    server._query_inflight = 1
    await asyncio.sleep(0.11)
    worker.process_batch.assert_not_awaited()
    server._query_inflight = 0
    await asyncio.sleep(0.11)
    worker.process_batch.assert_awaited()
    jev = AsyncMock()
    server.jev_client = jev
    await server.stop_enrichment()
    assert not server.classification_status["running"] and task.done()
    jev.aclose.assert_awaited_once()
    server.close()


@pytest.mark.asyncio
async def test_mcp_lifespan_closes_only_its_decision_client(monkeypatch):
    client = AsyncMock()
    monkeypatch.setattr(mcp_module._state, "jev_client", client)
    async with mcp_module._mcp_lifespan(None):
        assert mcp_module._state.jev_client is client
    client.aclose.assert_awaited_once()
    assert mcp_module._state.jev_client is None


@pytest.mark.asyncio
async def test_failed_worker_does_not_skip_shutdown_cleanup(tmp_db):
    _, path = tmp_db
    server = BrainServer(db_path=str(path))

    async def failed():
        raise RuntimeError("worker failed")

    server._enrichment_task = asyncio.create_task(failed())
    server._classification_task = asyncio.create_task(asyncio.sleep(60))
    pending = server._classification_task
    jev = AsyncMock()
    server.jev_client = jev
    await asyncio.sleep(0)
    with pytest.raises(RuntimeError, match="worker failed"):
        await server.stop_enrichment()
    assert pending.done() and server._enrichment_task is None and server.jev_client is None
    jev.aclose.assert_awaited_once()
    server.close()


@pytest.mark.asyncio
async def test_http_probe_origin_is_explicit_not_inferred_from_output_cap(tmp_db, monkeypatch):
    from hippo_brain import server as server_module

    _, path = tmp_db
    server = BrainServer(db_path=str(path), embedding_model="embed", query_model="query")
    server._vector_table = object()
    ask = AsyncMock(return_value={"answer": "ok", "sources": []})
    monkeypatch.setattr(server_module, "rag_ask", ask)
    request = AsyncMock()
    request.json.return_value = {"question": "q", "max_tokens": 200}
    for headers, origin in (({}, "http"), ({"x-hippo-query-origin": "probe"}, "probe")):
        request.headers = headers
        await server.ask(request)
        assert ask.await_args.kwargs["capture_origin"] == origin
    server.close()


@pytest.mark.asyncio
async def test_mcp_retrieval_captures_filters_and_exposes_topics(tmp_db, monkeypatch):
    _, path = tmp_db
    monkeypatch.setattr(mcp_module._state, "db_path", str(path))
    monkeypatch.setattr(mcp_module._state, "inference_client", None)
    result = retrieval.SearchResult("node", 0.8, "summary", "detail", None, [], "", "", 1)
    result.controlled_topics = {"database-storage": 0.95}
    monkeypatch.setattr(retrieval, "search", lambda *a, **kw: [result])
    captures = []
    monkeypatch.setattr(mcp_module, "capture_query", lambda *a, **kw: captures.append((a, kw)))
    rows = await mcp_module._retrieve_filtered(
        query="database",
        mode="lexical",
        limit=5,
        project="hippo",
        since="",
        source="shell",
        branch="jev",
    )
    assert rows[0]["controlled_topics"] == {"database-storage": 0.95}
    assert captures[0][1]["origin"] == "mcp"
    assert captures[0][1]["filters"].project == "hippo"


@pytest.mark.asyncio
async def test_missing_classification_schema_does_not_prevent_service_start(tmp_path, monkeypatch):
    path = tmp_path / "old.sqlite"
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA user_version=24")
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    server = BrainServer(db_path=str(path), classification_enabled=True)
    server.jev_client = AsyncMock()

    async def idle():
        await asyncio.Event().wait()

    for name in ("_enrichment_loop", "_reaper_loop", "_embed_reaper_loop"):
        monkeypatch.setattr(server, name, idle)
    server.start_enrichment()
    assert server._classification_task is None
    assert server.classification_status["last_error"] == "classification schema unavailable"
    await server.stop_enrichment()
    server.close()


_OP_REF = "op://vault/item/field"


@pytest.fixture
def stand_in_op(tmp_path, monkeypatch):
    """Put a stand-in op first on PATH; it records each call and prints a key only for _OP_REF."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "op-calls"

    def install(exit_code):
        op = bin_dir / "op"
        op.write_text(
            "#!/bin/sh\n"
            f'printf "%s\\n" "$*" >> "{calls}"\n'
            f'if [ {exit_code} -eq 0 ] && [ "$1 $2" = "read {_OP_REF}" ]; then\n'
            "  printf 'op-key\\n'; exit 0\n"
            "fi\n"
            "exit 1\n"
        )
        op.chmod(0o700)

    monkeypatch.setenv("PATH", str(bin_dir))
    # The fixed fallback paths would find a real op on this machine.
    monkeypatch.setattr(server_module, "_OP_FALLBACKS", ("/nonexistent/op",))
    monkeypatch.setenv("TYPESAFE_API_KEY", "shell-key")
    monkeypatch.delenv("HIPPO_TYPESAFE_KEY_REF", raising=False)
    monkeypatch.delenv("HIPPO_BRAIN_WRAPPED", raising=False)
    # Restore the process-wide retrieval tuning after the test.
    monkeypatch.setattr(retrieval, "_active_tuning", retrieval.get_tuning())
    retrieval.configure({"rerank": True, "rerank_backend": "jev"})
    return SimpleNamespace(install=install, calls=calls)


def test_a_foreground_brain_reads_the_configured_reference_itself(stand_in_op, caplog):
    stand_in_op.install(0)
    with caplog.at_level(logging.DEBUG):
        assert _jev_credential(_OP_REF) == ("op-key", _OP_REF)
    assert stand_in_op.calls.read_text() == f"read {_OP_REF}\n"
    assert "op-key" not in caplog.text


@pytest.mark.parametrize("op", ["fails", "missing"])
def test_a_foreground_brain_uses_no_key_when_op_fails(stand_in_op, caplog, op):
    if op == "fails":
        stand_in_op.install(1)
    with caplog.at_level(logging.WARNING):
        assert _jev_credential(_OP_REF) == ("", "")
    assert "Jev key unavailable" in caplog.text
    assert "shell-key" not in caplog.text


@pytest.mark.parametrize(
    "ref",
    [123, False, "op://vault/item\nfield", "op://vault/item\x00field", "op://a\rb", "  "],
)
def test_a_malformed_reference_is_never_passed_to_op(stand_in_op, caplog, ref):
    stand_in_op.install(0)
    with caplog.at_level(logging.WARNING):
        assert _jev_credential(ref) == ("", "")
    assert "typesafe_api_key_op_ref is malformed" in caplog.text
    assert "shell-key" not in caplog.text
    assert not stand_in_op.calls.exists()


@pytest.mark.parametrize(
    # An environment variable cannot hold a NUL.
    "ref",
    ["op://vault/item\nfield", "op://a\rb", "  "],
)
def test_a_wrapped_brain_refuses_a_malformed_wrapped_reference(
    stand_in_op, monkeypatch, caplog, ref
):
    """The wrapper's reference gets the same check as a configured one: no key, no op."""
    stand_in_op.install(0)
    monkeypatch.setenv("HIPPO_BRAIN_WRAPPED", "1")
    monkeypatch.setenv("HIPPO_TYPESAFE_KEY_REF", ref)
    with caplog.at_level(logging.WARNING):
        assert _jev_credential(_OP_REF) == ("", "")
    assert "HIPPO_TYPESAFE_KEY_REF is malformed" in caplog.text
    assert ref.strip() == "" or ref not in caplog.text
    assert "shell-key" not in caplog.text
    assert not stand_in_op.calls.exists()


def test_a_wrapped_brain_passes_its_reference_through_op_reference(monkeypatch):
    from hippo_brain import jev

    checked = []
    real = jev.op_reference

    def spy(value):
        checked.append(value)
        return real(value)

    monkeypatch.setattr(jev, "op_reference", spy)
    monkeypatch.setenv("TYPESAFE_API_KEY", "brain-key")
    monkeypatch.setenv("HIPPO_BRAIN_WRAPPED", "1")
    monkeypatch.setenv("HIPPO_TYPESAFE_KEY_REF", _OP_REF)
    assert _jev_credential() == ("brain-key", _OP_REF)
    monkeypatch.delenv("HIPPO_TYPESAFE_KEY_REF")
    assert _jev_credential() == ("brain-key", "")
    assert checked == [_OP_REF, ""]


def test_a_wrapped_brain_never_runs_op(stand_in_op, monkeypatch):
    stand_in_op.install(0)
    monkeypatch.setenv("HIPPO_BRAIN_WRAPPED", "1")
    monkeypatch.setenv("HIPPO_TYPESAFE_KEY_REF", _OP_REF)
    assert _jev_credential(_OP_REF) == ("shell-key", _OP_REF)
    assert not stand_in_op.calls.exists()


@pytest.mark.parametrize("ref", [_OP_REF, "op://vault/item\nfield"])
async def test_a_foreground_brain_uses_one_credential_for_its_client_and_the_socket(
    stand_in_op, monkeypatch, ref
):
    """The op key reaches both the brain's own client and the socket; a bad reference gives neither."""
    import shutil
    import tempfile
    from pathlib import Path

    from hippo_brain.jev_key_socket import read_key
    from hippo_brain.server import create_app

    stand_in_op.install(0)
    started = []
    monkeypatch.setattr(BrainServer, "start_enrichment", lambda self: started.append(self))
    monkeypatch.setattr(BrainServer, "stop_enrichment", AsyncMock())
    data_dir = Path(tempfile.mkdtemp(prefix="hk-", dir="/tmp"))
    try:
        app = create_app(
            db_path=":memory:",
            data_dir=str(data_dir),
            classification_enabled=True,
            typesafe_api_key_op_ref=ref,
        )
        async with app.router.lifespan_context(app):
            server = started[0]
            if ref == _OP_REF:
                assert await asyncio.to_thread(read_key, data_dir) == (_OP_REF, "op-key")
                assert server.jev_client._api_key == "op-key"
                await server.jev_client.aclose()
            else:
                with pytest.raises(OSError):
                    read_key(data_dir)
                assert server.jev_client is None
        if ref == _OP_REF:
            assert stand_in_op.calls.read_text() == f"read {_OP_REF}\n", "op runs once"
        else:
            assert not stand_in_op.calls.exists()
    finally:
        shutil.rmtree(data_dir, ignore_errors=True)


async def test_a_brain_without_jev_creates_no_socket_files(monkeypatch, tmp_path):
    from hippo_brain import jev_key_socket
    from hippo_brain.server import create_app

    monkeypatch.setattr(retrieval, "_active_tuning", retrieval.get_tuning())
    retrieval.configure({"rerank": False})
    monkeypatch.setenv("TYPESAFE_API_KEY", "shell-key")

    def no_credential(_ref):
        raise AssertionError("a brain without Jev resolves no key")

    monkeypatch.setattr(server_module, "_jev_credential", no_credential)
    started = []
    monkeypatch.setattr(BrainServer, "start_enrichment", lambda self: started.append(self))
    monkeypatch.setattr(BrainServer, "stop_enrichment", AsyncMock())
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    app = create_app(
        db_path=":memory:",
        data_dir=str(data_dir),
        classification_enabled=False,
        typesafe_api_key_op_ref=_OP_REF,
    )
    async with app.router.lifespan_context(app):
        assert started[0].jev_client is None
        assert not started[0].jev_reranks
        assert not jev_key_socket._socket_dir().exists()
        assert not jev_key_socket._fallback_dir().exists()
    assert not jev_key_socket._socket_dir().exists()
    assert not jev_key_socket._fallback_dir().exists()
    assert not list(data_dir.glob("*.sock*"))


@pytest.mark.parametrize(
    "bad_key",
    ["key\nmore", "key\rmore", "ke\x00y", "key\udcff", " \t ", "clé-key", "sk 1", "sk-1\x7f"],
)
async def test_an_invalid_resolved_key_turns_jev_off_and_serves_nothing(
    stand_in_op, monkeypatch, caplog, bad_key
):
    """One check before both uses: no brain client, no classification client, no socket."""
    import shutil
    import tempfile
    from pathlib import Path

    from hippo_brain.jev_key_socket import read_key, socket_path
    from hippo_brain.server import create_app

    monkeypatch.setattr(server_module, "_jev_credential", lambda _ref: (bad_key, _OP_REF))
    started = []
    monkeypatch.setattr(BrainServer, "start_enrichment", lambda self: started.append(self))
    monkeypatch.setattr(BrainServer, "stop_enrichment", AsyncMock())
    data_dir = Path(tempfile.mkdtemp(prefix="hk-", dir="/tmp"))
    try:
        app = create_app(
            db_path=":memory:",
            data_dir=str(data_dir),
            classification_enabled=True,
            typesafe_api_key_op_ref=_OP_REF,
        )
        with caplog.at_level(logging.WARNING):
            async with app.router.lifespan_context(app):
                assert started[0].jev_client is None
                assert not socket_path(data_dir).exists()
                with pytest.raises(OSError):
                    read_key(data_dir)
        assert (
            "the key must be non-empty and contain only ASCII characters 0x21 to 0x7E; "
            "Jev is off and no key is served"
        ) in caplog.text
        assert bad_key.strip() == "" or bad_key not in caplog.text
    finally:
        shutil.rmtree(data_dir, ignore_errors=True)


@pytest.mark.parametrize(
    "bad_key",
    [
        "key\nmore",
        "key\rmore",
        "ke\x00y",
        "key\udcff",
        "   ",
        "clé",
        "sk-1 ",
        " sk-1",
        "sk 1",
        "sk\t1",
        "sk-1\x7f",
        "",
    ],
)
def test_a_jev_client_refuses_an_invalid_key(bad_key):
    from hippo_brain.jev import JevClient, JevUnavailable, valid_api_key

    assert not valid_api_key(bad_key)
    with pytest.raises(JevUnavailable) as raised:
        JevClient(bad_key)
    assert not bad_key.strip() or bad_key not in str(raised.value)


def test_a_bearer_safe_key_is_valid_and_unchanged():
    from hippo_brain.jev import JevClient, valid_api_key

    key = "!sk-AZaz09_~./+="
    assert valid_api_key(key)
    assert JevClient(key)._api_key == key
    assert not valid_api_key(None) and not valid_api_key(b"key")


async def test_a_foreground_brain_whose_op_fails_sends_no_jev_request_from_ask(
    stand_in_op, monkeypatch, tmp_db
):
    """A failed op read leaves the brain without a client; /ask never uses the shell key."""
    import shutil
    import tempfile
    from pathlib import Path

    import httpx

    from hippo_brain.server import create_app

    conn, path = tmp_db
    stand_in_op.install(1)
    sent = []

    async def post(self, url, **kwargs):
        sent.append(url)
        raise httpx.ConnectError("no network in tests")

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    started = []
    monkeypatch.setattr(BrainServer, "start_enrichment", lambda self: started.append(self))
    monkeypatch.setattr(BrainServer, "stop_enrichment", AsyncMock())
    results = [
        retrieval.SearchResult(f"node-{i}", 0.8, f"summary {i}", "detail", None, [], "", "", 1)
        for i in range(3)
    ]
    monkeypatch.setattr(rag, "retrieval_search", lambda *a, **k: results)
    decisions = []
    monkeypatch.setattr(rag, "capture_decision", lambda trace, **_: decisions.append(trace))
    inference = AsyncMock()
    inference.embed.return_value = [[0.0] * 768]
    inference.chat.return_value = "answer"
    data_dir = Path(tempfile.mkdtemp(prefix="hk-", dir="/tmp"))
    try:
        app = create_app(
            db_path=str(path),
            data_dir=str(data_dir),
            embedding_model="embed",
            query_model="query",
            typesafe_api_key_op_ref=_OP_REF,
        )
        async with app.router.lifespan_context(app):
            server = started[0]
            assert server.jev_client is None
            server.client = inference
            server._vector_table = conn
            request = AsyncMock()
            request.json.return_value = {"question": "q", "limit": 3}
            request.headers = {}
            response = await server.ask(request)
        assert response.status_code == 200
    finally:
        shutil.rmtree(data_dir, ignore_errors=True)
    assert sent == []
    assert [(t["fallback_reason"], t["fallback_cause"]) for t in decisions] == [
        ("JevUnavailable", "no_credentials")
    ]
