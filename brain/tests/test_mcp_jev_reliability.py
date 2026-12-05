"""MCP rerank reliability: decision deadlines under load and the Jev key path."""

import asyncio
import logging
import re
import subprocess
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

import hippo_brain.mcp as mcp_module
from hippo_brain import rag, retrieval

# The autouse dispatched fixture replaces AsyncClient.post; a MockTransport test restores this.
_REAL_POST = httpx.AsyncClient.post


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


@pytest.mark.parametrize(
    "ref_toml", ["false", "123", '"op://vault/item\\nfield"', '"op://vault/\\u0000x"', '"   "']
)
async def test_a_malformed_reference_refuses_jev_without_the_env_key(
    tmp_path, tmp_db, monkeypatch, dispatched, mcp_log, ref_toml
):
    """A malformed reference is not "no reference": no socket read, no env key, one warning."""
    _, path = tmp_db
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setenv("TYPESAFE_API_KEY", "stale-inherited-key")
    config = tmp_path / ".config/hippo/config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(
        f'[retrieval]\nrerank=true\nrerank_backend="jev"\n[brain]\ntypesafe_api_key_op_ref={ref_toml}\n'
    )
    reads = []
    monkeypatch.setattr(mcp_module, "read_brain_key", lambda d: reads.append(d) or ("", "k"))

    def no_vector_db(_):
        raise OSError("vector store not needed")

    monkeypatch.setattr(mcp_module, "open_vector_db", no_vector_db)
    monkeypatch.setattr(mcp_module, "_state", SimpleNamespace())
    mcp_module._init_state()
    monkeypatch.setattr(retrieval, "search", lambda *a, **k: _results())

    for _ in range(2):
        mcp_module._state.jev_retry_at = 0.0
        assert mcp_module._retry_jev_lookup() is None
        _, diagnostics = await mcp_module._search_context(
            None, "q", None, retrieval.Filters(), mode="lexical", limit=3
        )
        assert diagnostics["fallback_cause"] == "no_credentials"

    assert mcp_module._state.jev_client is None
    assert reads == [] and dispatched == []
    assert "TYPESAFE_API_KEY" not in mcp_module.os.environ
    assert mcp_log.text.count("typesafe_api_key_op_ref is malformed") == 1


@pytest.mark.parametrize("ref", ["", "op://vault/item/field"])
async def test_the_socket_switch_turns_off_every_socket_read(
    tmp_path, monkeypatch, dispatched, mcp_log, ref
):
    """HIPPO_JEV_KEY_SOCKET=off: no read at startup or in a retry. Without a reference the env
    key is used; with one there is no key."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setenv("TYPESAFE_API_KEY", "env-key")
    monkeypatch.setenv("HIPPO_JEV_KEY_SOCKET", "off")
    config = tmp_path / ".config/hippo/config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(
        f'[retrieval]\nrerank=true\nrerank_backend="jev"\n[brain]\ntypesafe_api_key_op_ref="{ref}"\n'
    )
    reads = []
    monkeypatch.setattr(mcp_module, "read_brain_key", lambda d: reads.append(d) or ("", "brain"))

    def no_vector_db(_):
        raise OSError("vector store not needed")

    monkeypatch.setattr(mcp_module, "open_vector_db", no_vector_db)
    monkeypatch.setattr(mcp_module, "_state", SimpleNamespace())
    mcp_module._init_state()
    try:
        state = mcp_module._state
        if ref:
            assert (state.jev_client, state.jev_key_source) == (None, "")
            assert "HIPPO_JEV_KEY_SOCKET=off" in mcp_log.text
        else:
            assert (state.jev_client._api_key, state.jev_key_source) == ("env-key", "env")
        state.jev_retry_at = 0.0
        # With a reference there is no key source; without one, a lookup could only give the
        # same env key to a working env client. Neither starts a lookup.
        assert mcp_module._retry_jev_lookup() is None
        assert reads == [], "neither startup nor the retry read the socket"
        if ref:
            assert state.jev_client is None
        else:
            assert state.jev_client._api_key == "env-key"
    finally:
        await mcp_module._close_jev_client()
    assert dispatched == []


@pytest.mark.parametrize("ref", ["", "op://vault/item/field"])
async def test_the_rerank_switch_turns_off_jev_for_the_process(
    tmp_path, tmp_db, monkeypatch, dispatched, mcp_log, ref
):
    """HIPPO_JEV_RERANK=off: no client, no socket read, no env key, also for a key that a launcher
    adds later; reranks fall back and one INFO line says why."""
    mcp_log.set_level(logging.INFO, logger=mcp_module.logger.name)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.delenv("HIPPO_JEV_KEY_SOCKET", raising=False)
    monkeypatch.setenv("TYPESAFE_API_KEY", "env-key")
    monkeypatch.setenv("HIPPO_JEV_RERANK", "off")
    config = tmp_path / ".config/hippo/config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(
        f'[retrieval]\nrerank=true\nrerank_backend="jev"\n[brain]\ntypesafe_api_key_op_ref="{ref}"\n'
    )
    reads = []
    monkeypatch.setattr(mcp_module, "read_brain_key", lambda d: reads.append(d) or ("", "brain"))

    def no_lookup(_config):
        raise AssertionError("no key lookup with HIPPO_JEV_RERANK=off")

    def no_vector_db(_):
        raise OSError("vector store not needed")

    monkeypatch.setattr(mcp_module, "_jev_lookup", no_lookup)
    monkeypatch.setattr(mcp_module, "open_vector_db", no_vector_db)
    monkeypatch.setattr(mcp_module, "_state", SimpleNamespace())
    mcp_module._init_state()
    monkeypatch.setattr(retrieval, "search", lambda *a, **k: _results())

    state = mcp_module._state
    assert (state.jev_enabled, state.jev_client, state.jev_key_source) == (False, None, "")
    assert "TYPESAFE_API_KEY" not in mcp_module.os.environ
    # A launcher that loads a key after startup (uv run --env-file) changes nothing.
    monkeypatch.setenv("TYPESAFE_API_KEY", "late-key")
    for _ in range(2):
        state.jev_retry_at = 0.0
        assert mcp_module._retry_jev_lookup() is None
        _, diagnostics = await mcp_module._search_context(
            None, "q", None, retrieval.Filters(), mode="lexical", limit=3
        )
        assert diagnostics["fallback_cause"] == "no_credentials"
    assert state.jev_client is None
    assert reads == [] and dispatched == []
    switch = [r for r in mcp_log.records if "HIPPO_JEV_RERANK=off" in r.getMessage()]
    assert [r.levelname for r in switch] == ["INFO"]


@pytest.mark.parametrize("ref", ["", "op://vault/item/field"])
async def test_the_rerank_switch_also_covers_the_ask_path(
    tmp_path, tmp_db, monkeypatch, dispatched, ref
):
    """HIPPO_JEV_RERANK=off: ask sends no Jev request and starts no key lookup, also with a key
    that a launcher adds after startup."""
    _, path = tmp_db
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.delenv("HIPPO_JEV_KEY_SOCKET", raising=False)
    monkeypatch.setenv("TYPESAFE_API_KEY", "env-key")
    monkeypatch.setenv("HIPPO_JEV_RERANK", "off")
    config = tmp_path / ".config/hippo/config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(
        f'[retrieval]\nrerank=true\nrerank_backend="jev"\n[brain]\ntypesafe_api_key_op_ref="{ref}"\n'
    )
    reads, lookups, threads = [], [], []
    monkeypatch.setattr(mcp_module, "read_brain_key", lambda d: reads.append(d) or ("", "brain"))
    monkeypatch.setattr(mcp_module, "_jev_lookup", lambda c: lookups.append(c) or (None, "brain"))
    retry = mcp_module._retry_jev_lookup

    def recorded_retry():
        thread = retry()
        threads.append(thread)
        return thread

    monkeypatch.setattr(mcp_module, "_retry_jev_lookup", recorded_retry)

    def no_vector_db(_):
        raise OSError("vector store not needed")

    monkeypatch.setattr(mcp_module, "open_vector_db", no_vector_db)
    monkeypatch.setattr(mcp_module, "_state", SimpleNamespace())
    mcp_module._init_state()
    monkeypatch.setattr(rag, "retrieval_search", lambda *a, **k: _results())
    decisions = []
    monkeypatch.setattr(rag, "capture_decision", lambda trace, **_: decisions.append(trace))
    inference = AsyncMock()
    inference.embed.return_value = [[0.0] * 768]
    inference.chat.return_value = "answer"
    state = mcp_module._state
    state.db_path = str(path)
    state.inference_client = inference
    state.vector_table = object()
    state.query_model = "query"
    # A launcher that loads a key after startup (uv run --env-file) changes nothing.
    monkeypatch.setenv("TYPESAFE_API_KEY", "late-key")

    for _ in range(2):
        state.jev_retry_at = 0.0
        await mcp_module.ask(question="q", limit=3)

    assert (state.jev_enabled, state.jev_client) == (False, None)
    assert threads == [None, None], "each ask tries a lookup and starts no thread"
    assert lookups == [] and reads == [] and dispatched == []
    assert [trace["fallback_cause"] for trace in decisions] == ["no_credentials"] * 2


@pytest.mark.parametrize("value", ["OFF", "0", "false", ""])
async def test_only_the_exact_value_off_turns_off_jev_reranking(tmp_path, monkeypatch, value):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setenv("HIPPO_JEV_KEY_SOCKET", "off")
    monkeypatch.setenv("TYPESAFE_API_KEY", "env-key")
    monkeypatch.setenv("HIPPO_JEV_RERANK", value)
    config = tmp_path / ".config/hippo/config.toml"
    config.parent.mkdir(parents=True)
    config.write_text('[retrieval]\nrerank=true\nrerank_backend="jev"\n')

    def no_vector_db(_):
        raise OSError("vector store not needed")

    monkeypatch.setattr(mcp_module, "open_vector_db", no_vector_db)
    monkeypatch.setattr(mcp_module, "_state", SimpleNamespace())
    mcp_module._init_state()
    state = mcp_module._state
    try:
        assert state.jev_enabled is True
        assert (state.jev_client._api_key, state.jev_key_source) == ("env-key", "env")
    finally:
        await mcp_module._close_jev_client()


def _start_mcp_with_reference(tmp_path, monkeypatch, read_key):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setenv("TYPESAFE_API_KEY", "env-key")
    config = tmp_path / ".config/hippo/config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(
        '[retrieval]\nrerank=true\nrerank_backend="jev"\n'
        '[brain]\ntypesafe_api_key_op_ref="op://vault/item/field"\n'
    )
    monkeypatch.setattr(mcp_module, "read_brain_key", read_key)

    def no_vector_db(_):
        raise OSError("vector store not needed")

    monkeypatch.setattr(mcp_module, "open_vector_db", no_vector_db)
    monkeypatch.setattr(mcp_module, "_state", SimpleNamespace())
    mcp_module._init_state()
    return mcp_module._state


async def test_with_a_reference_the_socket_switch_warns_once_and_stops_lookups(
    tmp_path, monkeypatch, dispatched, mcp_log
):
    """A reference allows only the brain's key, and HIPPO_JEV_KEY_SOCKET=off forbids the
    socket: no key source exists for the process lifetime. One warning at init, then no
    background lookup and no further warning; every rerank falls back with no_credentials."""
    monkeypatch.setenv("HIPPO_JEV_KEY_SOCKET", "off")
    reads = []
    state = _start_mcp_with_reference(
        tmp_path, monkeypatch, lambda d: reads.append(d) or ("op://vault/item/field", "k")
    )
    monkeypatch.setattr(retrieval, "search", lambda *a, **k: _results())
    started = []
    real_thread = mcp_module.threading.Thread
    monkeypatch.setattr(
        mcp_module.threading,
        "Thread",
        lambda *a, **k: started.append(k.get("name")) or real_thread(*a, **k),
    )
    try:
        assert state.jev_lookup_disabled is True
        for _ in range(3):
            state.jev_retry_at = 0.0
            assert mcp_module._retry_jev_lookup() is None
            _, diagnostics = await mcp_module._search_context(
                None, "q", None, retrieval.Filters(), mode="lexical", limit=3
            )
            assert diagnostics["fallback_cause"] == "no_credentials"
        assert "hippo-jev-key" not in started, "no background lookup thread starts"
        assert state.jev_client is None
    finally:
        await mcp_module._close_jev_client()
    assert reads == [] and dispatched == []
    assert "TYPESAFE_API_KEY" not in mcp_module.os.environ
    warnings = [
        r for r in mcp_log.records if r.name == mcp_module.logger.name and r.levelname == "WARNING"
    ]
    assert len(warnings) == 1, [r.getMessage() for r in warnings]
    assert "HIPPO_JEV_KEY_SOCKET=off" in warnings[0].getMessage()
    assert "no key source" in warnings[0].getMessage()


def _start_mcp_without_reference(tmp_path, monkeypatch, read_key):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    config = tmp_path / ".config/hippo/config.toml"
    config.parent.mkdir(parents=True)
    config.write_text('[retrieval]\nrerank=true\nrerank_backend="jev"\n')
    monkeypatch.setattr(mcp_module, "read_brain_key", read_key)

    def no_vector_db(_):
        raise OSError("vector store not needed")

    monkeypatch.setattr(mcp_module, "open_vector_db", no_vector_db)
    monkeypatch.setattr(mcp_module, "_state", SimpleNamespace())
    mcp_module._init_state()
    return mcp_module._state


async def test_without_a_reference_or_env_key_the_socket_switch_stops_lookups(
    tmp_path, monkeypatch, dispatched, mcp_log
):
    """HIPPO_JEV_KEY_SOCKET=off forbids the socket, and with no reference only TYPESAFE_API_KEY
    remains; it is unset, so no key source exists for the process lifetime. One warning at init,
    then no background lookup; every rerank falls back with no_credentials."""
    monkeypatch.setenv("HIPPO_JEV_KEY_SOCKET", "off")
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    reads = []
    state = _start_mcp_without_reference(
        tmp_path, monkeypatch, lambda d: reads.append(d) or ("", "k")
    )
    monkeypatch.setattr(retrieval, "search", lambda *a, **k: _results())
    started = []
    real_thread = mcp_module.threading.Thread
    monkeypatch.setattr(
        mcp_module.threading,
        "Thread",
        lambda *a, **k: started.append(k.get("name")) or real_thread(*a, **k),
    )
    try:
        assert state.jev_lookup_disabled is True
        assert state.jev_client is None
        for _ in range(3):
            state.jev_retry_at = 0.0
            assert mcp_module._retry_jev_lookup() is None
            _, diagnostics = await mcp_module._search_context(
                None, "q", None, retrieval.Filters(), mode="lexical", limit=3
            )
            assert diagnostics["fallback_cause"] == "no_credentials"
        assert "hippo-jev-key" not in started, "no background lookup thread starts"
    finally:
        await mcp_module._close_jev_client()
    assert reads == [] and dispatched == []
    warnings = [
        r for r in mcp_log.records if r.name == mcp_module.logger.name and r.levelname == "WARNING"
    ]
    assert len(warnings) == 1, [r.getMessage() for r in warnings]
    assert "HIPPO_JEV_KEY_SOCKET=off" in warnings[0].getMessage()
    assert "no key source" in warnings[0].getMessage()


async def test_without_a_reference_the_socket_switch_keeps_an_env_key(tmp_path, monkeypatch):
    """With TYPESAFE_API_KEY set, the switch leaves a key source: lookups stay on."""
    monkeypatch.setenv("HIPPO_JEV_KEY_SOCKET", "off")
    monkeypatch.setenv("TYPESAFE_API_KEY", "env-key")
    state = _start_mcp_without_reference(tmp_path, monkeypatch, _no_brain)
    try:
        assert state.jev_lookup_disabled is False
        assert (state.jev_client._api_key, state.jev_key_source) == ("env-key", "env")
    finally:
        await mcp_module._close_jev_client()


async def test_without_a_reference_a_malformed_env_key_is_no_key_source(
    tmp_path, monkeypatch, dispatched, mcp_log
):
    """With the socket off and no reference, a TYPESAFE_API_KEY that fails the key check (here a
    trailing space) cannot build a client, so no key source exists: one warning, no lookups."""
    monkeypatch.setenv("HIPPO_JEV_KEY_SOCKET", "off")
    monkeypatch.setenv("TYPESAFE_API_KEY", "env-key ")
    reads = []
    state = _start_mcp_without_reference(
        tmp_path, monkeypatch, lambda d: reads.append(d) or ("", "k")
    )
    started = []
    real_thread = mcp_module.threading.Thread
    monkeypatch.setattr(
        mcp_module.threading,
        "Thread",
        lambda *a, **k: started.append(k.get("name")) or real_thread(*a, **k),
    )
    try:
        assert state.jev_lookup_disabled is True
        assert state.jev_client is None
        state.jev_retry_at = 0.0
        assert mcp_module._retry_jev_lookup() is None
        assert "hippo-jev-key" not in started, "no background lookup thread starts"
    finally:
        await mcp_module._close_jev_client()
    assert reads == [] and dispatched == []
    warnings = [
        r for r in mcp_log.records if r.name == mcp_module.logger.name and r.levelname == "WARNING"
    ]
    assert len(warnings) == 1, [r.getMessage() for r in warnings]
    assert "no key source" in warnings[0].getMessage()
    assert "env-key" not in mcp_log.text


async def test_with_a_reference_a_recoverable_socket_failure_is_still_retried(
    tmp_path, monkeypatch, dispatched
):
    """Without the switch, a failed socket read is recoverable: later lookups still run."""
    reads = []

    def read_key(data_dir):
        reads.append(data_dir)
        raise ConnectionRefusedError("brain not running")

    state = _start_mcp_with_reference(tmp_path, monkeypatch, read_key)
    try:
        assert state.jev_lookup_disabled is False
        for expected in (2, 3):
            state.jev_retry_at = 0.0
            await _run_lookup()
            assert len(reads) == expected
        assert state.jev_client is None
    finally:
        await mcp_module._close_jev_client()
    assert dispatched == []


@pytest.mark.parametrize("value", ["", "on", "OFF", "0"])
def test_only_the_exact_value_off_turns_off_the_socket(monkeypatch, value):
    monkeypatch.setenv("HIPPO_JEV_KEY_SOCKET", value)
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.setattr(mcp_module, "read_brain_key", lambda _d: ("", "brain-key"))
    client, source = mcp_module._jev_lookup({"typesafe_api_key_op_ref": "", "data_dir": "/d"})
    assert (client._api_key, source) == ("brain-key", "brain")
    mcp_module._discard_jev_client(client)


def test_the_lookup_refuses_a_malformed_reference(monkeypatch):
    from hippo_brain.jev import op_reference

    monkeypatch.setenv("TYPESAFE_API_KEY", "stale-inherited-key")
    monkeypatch.setattr(mcp_module, "read_brain_key", _no_brain)
    for ref in (False, None, 0, "a\nb", "a\x00b", "a\rb", " \t "):
        with pytest.raises(ValueError):
            op_reference(ref)
        with pytest.raises(ValueError):
            mcp_module._jev_lookup({"typesafe_api_key_op_ref": ref, "data_dir": "/hippo-data"})
    assert op_reference("") == ""
    assert op_reference(" op://v/i/f ") == " op://v/i/f ", "a valid reference is never altered"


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
    _reject(first)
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

    state = mcp_module._state
    assert state.jev_client is None
    assert state.jev_lookup_running is False, "the discarded lookup cleared its flag"
    # A later retry starts a new lookup, and its key is installed.
    monkeypatch.setattr(
        mcp_module, "read_brain_key", lambda _d: ("op://vault/item/field", "next-key")
    )
    state.jev_retry_at = 0.0
    try:
        await _run_lookup()
        assert (state.jev_client._api_key, state.jev_key_source) == ("next-key", "brain")
        assert state.jev_lookup_running is False
    finally:
        await mcp_module._close_jev_client()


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
        # The decision in flight on the old client gets a 401: its key is recorded.
        mcp_module._rejection_recorder(old._api_key)()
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


async def test_the_same_rejected_key_from_the_brain_retires_the_client(tmp_path, monkeypatch):
    """Jev rejected the key and the brain serves it again: no request uses it until expiry."""
    from hippo_brain.jev import JevClient

    lookups = []
    _start_mcp_with_failing_key_lookup(tmp_path, monkeypatch, lookups)
    current = JevClient("hippo-key")
    _reject(current)
    current._failures = 3
    current._cooldown_until = time.monotonic() + 30.0
    cooldown = current._cooldown_until
    mcp_module._state.jev_client = current
    mcp_module._state.jev_key_source = "brain"
    mcp_module._state.jev_retry_at = 0.0

    await asyncio.to_thread(mcp_module._retry_jev_lookup().join, 5)

    assert len(lookups) == 2
    assert mcp_module._state.jev_client is None
    assert list(mcp_module._state.jev_rejected_fingerprints) == [_fingerprint("hippo-key")]
    assert (current._failures, current._cooldown_until) == (3, cooldown)
    await mcp_module._close_jev_client()


async def test_the_same_working_key_keeps_the_client_and_its_cooldown(tmp_path, monkeypatch):
    from hippo_brain.jev import JevClient

    lookups = []
    _start_mcp_with_failing_key_lookup(tmp_path, monkeypatch, lookups)
    current = JevClient("hippo-key")
    current._failures = 2
    current._cooldown_until = time.monotonic() + 30.0
    cooldown = current._cooldown_until
    mcp_module._state.jev_client = current
    mcp_module._state.jev_key_source = "env"
    mcp_module._state.jev_retry_at = 0.0

    await asyncio.to_thread(mcp_module._retry_jev_lookup().join, 5)

    assert mcp_module._state.jev_client is current
    assert mcp_module._state.jev_key_source == "brain"
    assert (current._failures, current._cooldown_until) == (2, cooldown)
    assert mcp_module._state.jev_rejected_fingerprints == {}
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


@pytest.fixture
def mcp_log(caplog):
    """The hippo-mcp logger does not propagate, so attach caplog to it directly."""
    mcp_module.logger.addHandler(caplog.handler)
    yield caplog
    mcp_module.logger.removeHandler(caplog.handler)


def _jev_state(monkeypatch, client, *, source="brain", ref=""):
    state = SimpleNamespace(
        jev_enabled=True,
        jev_client=client,
        jev_key_source=source,
        jev_generation=0,
        jev_ref=ref,
        data_dir="/hippo-data",
        jev_retry_at=0.0,
    )
    monkeypatch.setattr(mcp_module, "_state", state)
    return state


async def _run_lookup():
    thread = mcp_module._retry_jev_lookup()
    assert thread is not None
    await asyncio.to_thread(thread.join, 5)
    assert not thread.is_alive()


def _no_brain(_data_dir):
    raise FileNotFoundError("no brain socket")


@pytest.mark.parametrize("env_key", ["rotated-env-key", "rejected-key", None])
async def test_without_a_reference_a_rejected_client_takes_a_different_env_key_or_retires(
    monkeypatch, env_key
):
    from hippo_brain.jev import JevClient

    monkeypatch.setattr(mcp_module, "read_brain_key", _no_brain)
    if env_key is None:
        monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    else:
        monkeypatch.setenv("TYPESAFE_API_KEY", env_key)
    current = JevClient("rejected-key")
    state = _jev_state(monkeypatch, current, source="env")
    _reject(current)

    await _run_lookup()

    try:
        if env_key == "rotated-env-key":
            assert (state.jev_client._api_key, state.jev_key_source) == ("rotated-env-key", "env")
        else:
            # Neither the brain nor the environment has a key Jev has not rejected.
            assert (state.jev_client, state.jev_key_source) == (None, "")
            for _ in range(100):
                if current._client.is_closed:
                    break
                await asyncio.sleep(0.01)
            assert current._client.is_closed
    finally:
        await mcp_module._close_jev_client()


async def test_a_lookup_thread_that_does_not_start_keeps_the_client(monkeypatch, mcp_log):
    class NoThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            raise RuntimeError("can't start new thread")

    # An inherited-key client with the socket on needs a lookup, and it is not rejected, so a
    # query can still lease it.
    monkeypatch.delenv("HIPPO_JEV_KEY_SOCKET", raising=False)
    current = _FakeClient("env-key")
    state = _jev_state(monkeypatch, current, source="env")
    monkeypatch.setattr(
        mcp_module, "threading", SimpleNamespace(Thread=NoThread, Lock=threading.Lock)
    )
    before = time.monotonic()

    assert mcp_module._retry_jev_lookup() is None

    assert state.jev_client is current
    assert state.jev_retry_at >= before + mcp_module._JEV_RETRY_SECONDS
    assert mcp_log.text.count("Jev key lookup not started (RuntimeError)") == 1
    assert mcp_module._retry_jev_lookup() is None, "the retry deadline still applies"
    assert mcp_log.text.count("Jev key lookup not started") == 1
    with mcp_module._leased_jev_client() as client:
        assert client is current, "the query goes on with the current client"


async def test_a_lookup_running_past_the_stale_bound_lets_a_new_one_start(monkeypatch, mcp_log):
    """A lookup still running after 60 s no longer blocks retries. The stale lookup neither
    clears the new lookup's flag nor installs its key when it ends first."""
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.delenv("HIPPO_JEV_KEY_SOCKET", raising=False)
    now = [500.0]
    monkeypatch.setattr(mcp_module, "_lookup_clock", lambda: now[0])
    state = _jev_state(monkeypatch, _FakeClient("env-key"), source="env")
    gates = [threading.Event(), threading.Event()]
    # Set once the stale lookup's read has claimed gate 0, so the replacement claims gate 1.
    claimed = threading.Event()
    reads = []

    def read_key(_data_dir):
        index = len(reads)
        reads.append(index)
        if index == 0:
            claimed.set()
        gates[index].wait(5)
        return "", ("stale-key", "new-key")[index]

    monkeypatch.setattr(mcp_module, "read_brain_key", read_key)
    stale = mcp_module._retry_jev_lookup()
    assert stale is not None
    try:
        assert await asyncio.to_thread(claimed.wait, 5)
        now[0] += mcp_module._JEV_LOOKUP_STALE_SECONDS
        state.jev_retry_at = 0.0
        assert mcp_module._retry_jev_lookup() is None, "60 s is not past the bound"
        assert "still running" not in mcp_log.text

        now[0] += 1.0
        state.jev_retry_at = 0.0
        fresh = mcp_module._retry_jev_lookup()
        assert fresh is not None
        assert mcp_log.text.count("Jev key lookup still running after 60 s; starting another") == 1
        assert [r.levelname for r in mcp_log.records if "still running" in r.getMessage()] == [
            "WARNING"
        ]

        gates[0].set()
        await asyncio.to_thread(stale.join, 5)
        assert state.jev_client._api_key == "env-key", "the stale result is discarded"
        assert state.jev_lookup_running is True, "the stale lookup leaves the new one's flag"
        state.jev_retry_at = 0.0
        assert mcp_module._retry_jev_lookup() is None, "the new lookup still runs"

        gates[1].set()
        await asyncio.to_thread(fresh.join, 5)
        assert (state.jev_client._api_key, state.jev_key_source) == ("new-key", "brain")
        assert state.jev_lookup_running is False
        assert mcp_log.text.count("still running") == 1
    finally:
        for gate in gates:
            gate.set()
        await mcp_module._close_jev_client()


async def test_a_superseded_lookup_whose_read_fails_drops_nothing(
    monkeypatch, dispatched, mcp_log, rejection_clock
):
    """A stale lookup for a rejected client is superseded, then its socket read fails. It logs at
    debug and drops nothing; the newer lookup installs its key."""
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.delenv("HIPPO_JEV_KEY_SOCKET", raising=False)
    mcp_log.set_level(logging.DEBUG, logger=mcp_module.logger.name)
    now = [500.0]
    monkeypatch.setattr(mcp_module, "_lookup_clock", lambda: now[0])
    current = _FakeClient("rejected-key")
    state = _jev_state(monkeypatch, current)
    _reject(current)
    gates = [threading.Event(), threading.Event()]
    claimed = threading.Event()
    reads = []

    def read_key(_data_dir):
        index = len(reads)
        reads.append(index)
        if index == 0:
            claimed.set()
            assert gates[0].wait(5)
            raise OSError("brain socket read failed")
        assert gates[1].wait(5)
        return "", "new-key"

    monkeypatch.setattr(mcp_module, "read_brain_key", read_key)
    stale = mcp_module._retry_jev_lookup()
    assert stale is not None
    try:
        assert await asyncio.to_thread(claimed.wait, 5)
        now[0] += mcp_module._JEV_LOOKUP_STALE_SECONDS + 1.0
        state.jev_retry_at = 0.0
        fresh = mcp_module._retry_jev_lookup()
        assert fresh is not None

        gates[0].set()
        await asyncio.to_thread(stale.join, 5)
        assert not stale.is_alive()
        assert (state.jev_client, state.jev_key_source) == (current, "brain"), "nothing dropped"
        assert mcp_module._jev_retired == {}
        assert state.jev_lookup_running is True, "the newer lookup still owns the flag"
        discarded = [r for r in mcp_log.records if "newer lookup replaced it" in r.getMessage()]
        assert [r.levelname for r in discarded] == ["DEBUG"]
        assert "Jev unavailable" not in mcp_log.text
        assert "no replacement found" not in mcp_log.text

        gates[1].set()
        await asyncio.to_thread(fresh.join, 5)
        assert (state.jev_client._api_key, state.jev_key_source) == ("new-key", "brain")
        assert state.jev_lookup_running is False
    finally:
        for gate in gates:
            gate.set()
        await mcp_module._close_jev_client()
    assert dispatched == []


async def test_a_lookup_started_after_a_failed_reads_ownership_check_keeps_its_client(
    monkeypatch, dispatched, mcp_log, rejection_clock
):
    """A failed read checks ownership and detaches the rejected client in one locked section. A
    newer lookup that starts right after that section looks up for no client and installs its
    key; the failed lookup cannot drop a client the newer lookup started for."""
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.delenv("HIPPO_JEV_KEY_SOCKET", raising=False)
    now = [500.0]
    monkeypatch.setattr(mcp_module, "_lookup_clock", lambda: now[0])
    current = _FakeClient("rejected-key")
    state = _jev_state(monkeypatch, current)
    _reject(current)
    reads = []

    def read_key(_data_dir):
        reads.append(len(reads))
        if len(reads) == 1:
            raise OSError("brain socket read failed")
        return "", "new-key"

    newer = []
    failure = mcp_module._lookup_failure

    def start_newer_lookup(exc):
        # Runs after the failed lookup's ownership check, before it logs.
        now[0] += mcp_module._JEV_LOOKUP_STALE_SECONDS + 1.0
        state.jev_retry_at = 0.0
        newer.append(mcp_module._retry_jev_lookup())
        return failure(exc)

    monkeypatch.setattr(mcp_module, "read_brain_key", read_key)
    monkeypatch.setattr(mcp_module, "_lookup_failure", start_newer_lookup)
    try:
        await _run_lookup()
        assert len(newer) == 1 and newer[0] is not None
        await asyncio.to_thread(newer[0].join, 5)
        assert (state.jev_client._api_key, state.jev_key_source) == ("new-key", "brain")
        assert state.jev_lookup_running is False
    finally:
        await mcp_module._close_jev_client()
    assert dispatched == []


async def test_a_lookup_thread_that_cannot_be_built_clears_the_running_flag(monkeypatch, mcp_log):
    class NoThread:
        def __init__(self, *args, **kwargs):
            raise RuntimeError("can't create thread")

    monkeypatch.delenv("HIPPO_JEV_KEY_SOCKET", raising=False)
    monkeypatch.setattr(mcp_module, "read_brain_key", lambda _d: ("", "brain-key"))
    current = _FakeClient("env-key")
    state = _jev_state(monkeypatch, current, source="env")
    monkeypatch.setattr(
        mcp_module, "threading", SimpleNamespace(Thread=NoThread, Lock=threading.Lock)
    )

    assert mcp_module._retry_jev_lookup() is None

    assert state.jev_client is current
    # A lookup that never started never set the flag or took ownership.
    assert not getattr(state, "jev_lookup_running", False)
    assert getattr(state, "jev_lookup_owner", None) is None
    assert mcp_log.text.count("Jev key lookup not started (RuntimeError)") == 1
    monkeypatch.setattr(mcp_module, "threading", threading)
    state.jev_retry_at = 0.0
    try:
        await _run_lookup()
        assert state.jev_client._api_key == "brain-key", "a later retry starts a lookup"
    finally:
        await mcp_module._close_jev_client()


async def test_an_env_key_never_replaces_a_working_client(monkeypatch):
    from hippo_brain.jev import JevClient

    monkeypatch.setattr(mcp_module, "read_brain_key", _no_brain)
    monkeypatch.setenv("TYPESAFE_API_KEY", "other-env-key")
    current = JevClient("env-key")
    state = _jev_state(monkeypatch, current, source="env")

    await _run_lookup()

    try:
        assert state.jev_client is current
    finally:
        await mcp_module._close_jev_client()


def test_same_key_compares_non_ascii_keys_as_bytes():
    def client(key):
        return SimpleNamespace(_api_key=key)

    assert mcp_module._same_key(client("clé-ключ"), client("clé-ключ"))
    assert not mcp_module._same_key(client("clé-ключ"), client("clé-ключа"))
    assert mcp_module._same_key(client("k\udcff"), client("k\udcff"))
    assert not mcp_module._same_key(client("key"), SimpleNamespace())


async def test_an_unexpected_lookup_error_is_logged_and_later_retries_run(monkeypatch, mcp_log):
    from hippo_brain.jev import JevClient

    closed = []

    class Fresh(QuickJev):
        _api_key = "fresh-key"

        async def aclose(self):
            closed.append(self)

    current = JevClient("rejected-key")
    state = _jev_state(monkeypatch, current)
    _reject(current)
    monkeypatch.setattr(mcp_module, "_jev_lookup", lambda _config: (Fresh(), "brain"))

    def broken(_a, _b):
        raise TypeError("comparison failed")

    monkeypatch.setattr(mcp_module, "_same_key", broken)
    await _run_lookup()

    assert "Jev key lookup failed (TypeError)" in mcp_log.text
    assert state.jev_client is current
    for _ in range(100):
        if closed:
            break
        await asyncio.sleep(0.01)
    assert len(closed) == 1, "the client built by the failed lookup is closed"

    monkeypatch.undo()
    state = _jev_state(monkeypatch, current)
    _reject(current)
    monkeypatch.setattr(mcp_module, "read_brain_key", lambda _d: ("", "rotated-key"))
    await _run_lookup()
    try:
        assert state.jev_client._api_key == "rotated-key"
    finally:
        await mcp_module._close_jev_client()


async def test_a_reference_mismatch_is_logged_with_its_cause(monkeypatch, mcp_log):
    monkeypatch.setattr(mcp_module, "read_brain_key", lambda _d: ("", "shell-key"))
    _jev_state(monkeypatch, None, ref="op://vault/item/field")

    await _run_lookup()

    assert (
        "Jev unavailable (JevUnavailable: the brain's key did not come from the configured "
        "reference)" in mcp_log.text
    )
    assert "shell-key" not in mcp_log.text


def test_a_timeout_is_logged_by_type_only(monkeypatch, mcp_log):
    def timeout(_d):
        raise TimeoutError("/secret/path timed out")

    monkeypatch.setattr(mcp_module, "read_brain_key", timeout)
    _jev_state(monkeypatch, None, ref="op://vault/item/field")
    mcp_module._retry_jev_lookup().join(5)
    assert "Jev unavailable (TimeoutError)" in mcp_log.text


def _closes_cleanly(run):
    import gc
    import warnings

    from hippo_brain.jev import JevClient

    client = JevClient("key")
    # Collect garbage from earlier tests first, so their warnings are not counted here.
    gc.collect()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        run(client)
        gc.collect()
    assert client._client.is_closed
    # Count only the client's own warnings, not unrelated ones such as an unclosed sqlite3
    # connection from another test.
    client_warnings = re.compile(r"httpx|transport|coroutine", re.IGNORECASE)
    assert not [
        w
        for w in caught
        if issubclass(w.category, (ResourceWarning, RuntimeWarning))
        and client_warnings.search(str(w.message))
    ]


def test_a_discarded_client_closes_without_a_decision_loop(monkeypatch):
    monkeypatch.setattr(mcp_module, "_decision_loop", None)
    _closes_cleanly(mcp_module._discard_jev_client)


def test_a_discarded_client_closes_when_the_decision_loop_is_closed(monkeypatch):
    loop = asyncio.new_event_loop()
    loop.close()
    monkeypatch.setattr(mcp_module, "_decision_loop", loop)
    _closes_cleanly(mcp_module._discard_jev_client)


async def test_a_discarded_client_closes_from_a_running_loop_without_a_decision_loop(monkeypatch):
    monkeypatch.setattr(mcp_module, "_decision_loop", None)

    def discard_and_wait(client):
        mcp_module._discard_jev_client(client)
        for _ in range(100):
            if client._client.is_closed:
                return
            time.sleep(0.01)

    _closes_cleanly(discard_and_wait)


async def test_mcp_with_no_client_never_sends_the_inherited_key(tmp_db, monkeypatch, dispatched):
    """Without a client, MCP reranks fall back with no_credentials even when the env holds a key."""
    _, path = tmp_db
    retrieval.configure({"rerank": True, "rerank_backend": "jev"})
    monkeypatch.setenv("TYPESAFE_API_KEY", "stale-inherited-key")
    monkeypatch.setattr(retrieval, "search", lambda *a, **k: _results())
    monkeypatch.setattr(rag, "retrieval_search", lambda *a, **k: _results())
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
        ("jev_client", None),
        ("jev_enabled", False),
    ):
        monkeypatch.setattr(mcp_module._state, name, value)

    _, diagnostics = await mcp_module._search_context(
        None, "q", None, retrieval.Filters(), mode="lexical", limit=3
    )
    await mcp_module.ask(question="q", limit=3)

    assert dispatched == []
    assert (diagnostics["fallback_reason"], diagnostics["fallback_cause"]) == (
        "JevUnavailable",
        "no_credentials",
    )
    assert [(t["fallback_reason"], t["fallback_cause"]) for t in decisions] == [
        ("JevUnavailable", "no_credentials")
    ]


async def test_a_dropped_env_key_is_never_installed_again(monkeypatch, dispatched, mcp_log):
    """After a drop, later reads refuse the same inherited key until the brain serves another."""
    import hashlib

    from hippo_brain.jev import JevClient

    monkeypatch.setattr(mcp_module, "read_brain_key", _no_brain)
    monkeypatch.setenv("TYPESAFE_API_KEY", "rejected-key")
    retrieval.configure({"rerank": True, "rerank_backend": "jev"})
    monkeypatch.setattr(retrieval, "search", lambda *a, **k: _results())
    current = JevClient("rejected-key")
    state = _jev_state(monkeypatch, current, source="env")
    _reject(current)
    state.inference_client, state.query_model = None, ""

    await _run_lookup()
    assert state.jev_client is None, "the rejected client is dropped"
    rejected = hashlib.sha256(b"rejected-key").hexdigest()
    assert list(state.jev_rejected_fingerprints) == [rejected]
    assert "rejected-key" not in repr(vars(state))

    for _ in range(2):
        state.jev_retry_at = 0.0
        await _run_lookup()
        assert state.jev_client is None, "the same inherited key is refused"
        _, diagnostics = await mcp_module._search_context(
            None, "q", None, retrieval.Filters(), mode="lexical", limit=3
        )
        assert diagnostics["fallback_cause"] == "no_credentials"
    assert dispatched == []
    # The drop warning was the warning for this record; later refusals log at debug level.
    assert mcp_log.text.count("Jev key rejected and no replacement found") == 1
    assert "the key was rejected before" not in mcp_log.text

    monkeypatch.setattr(mcp_module, "read_brain_key", lambda _d: ("", "rotated-key"))
    state.jev_retry_at = 0.0
    await _run_lookup()
    try:
        assert state.jev_client._api_key == "rotated-key"
        assert list(state.jev_rejected_fingerprints) == [rejected], "a brain key never clears it"
    finally:
        await mcp_module._close_jev_client()


class _FakeClient:
    """A client stand-in with a key; tests flip auth_rejected as a 401 or a success would."""

    def __init__(self, key):
        self._api_key = key
        self.auth_rejected = False

    async def aclose(self):
        pass


def _fingerprint(key):
    import hashlib

    return hashlib.sha256(key.encode()).hexdigest()


def _reject(client):
    """What a 401 or 403 does when it arrives: set the flag and record the key's fingerprint."""
    client.auth_rejected = True
    mcp_module._rejection_recorder(client._api_key)()


@pytest.mark.parametrize("current_key", [None, "working-env-key"])
async def test_a_brain_key_with_a_rejected_fingerprint_is_never_installed(
    monkeypatch, dispatched, mcp_log, current_key
):
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    current = None if current_key is None else _FakeClient(current_key)
    state = _jev_state(monkeypatch, current, source="env" if current else "")
    state.jev_rejected_fingerprints = {_fingerprint("rejected-key"): time.monotonic() + 600.0}
    monkeypatch.setattr(mcp_module, "read_brain_key", lambda _d: ("", "rejected-key"))
    before = time.monotonic()

    await _run_lookup()

    # The brain serves a key, so a working env client does not stand in for it either.
    assert (state.jev_client, state.jev_key_source) == (None, "")
    assert list(state.jev_rejected_fingerprints) == [_fingerprint("rejected-key")]
    assert state.jev_retry_at >= before + mcp_module._JEV_RETRY_SECONDS, "the cooldown is kept"
    assert mcp_module._retry_jev_lookup() is None
    assert dispatched == []
    assert "rejected-key" not in mcp_log.text


def test_the_rejected_set_is_bounded_and_keeps_the_newest():
    state = SimpleNamespace()
    keys = [f"key-{i}" for i in range(mcp_module._JEV_REJECTED_MAX + 3)]
    for key in keys:
        mcp_module._record_rejected(state, _fingerprint(key))
    assert list(state.jev_rejected_fingerprints) == [_fingerprint(k) for k in keys[3:]]
    assert not mcp_module._is_rejected_key(state, _FakeClient(keys[0]))
    assert mcp_module._is_rejected_key(state, _FakeClient(keys[-1]))


@pytest.fixture
def rejection_clock(monkeypatch):
    """A fake clock for rejected-key expiry; the decision and lookup clocks stay real."""
    now = [1000.0]
    monkeypatch.setattr(mcp_module, "_rejection_clock", lambda: now[0])
    return now


async def test_a_rejected_brain_key_is_installed_again_after_expiry(
    monkeypatch, dispatched, rejection_clock
):
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    current = _FakeClient("brain-key")
    state = _jev_state(monkeypatch, current)
    _reject(current)
    monkeypatch.setattr(mcp_module, "read_brain_key", lambda _d: ("", "brain-key"))

    await _run_lookup()
    assert state.jev_client is None, "the rejected key is not used again"
    expiry = 1000.0 + mcp_module._JEV_REJECTED_SECONDS
    assert state.jev_rejected_fingerprints == {_fingerprint("brain-key"): expiry}

    rejection_clock[0] = expiry - 0.001
    state.jev_retry_at = 0.0
    await _run_lookup()
    assert state.jev_client is None, "the key is refused until its record expires"

    rejection_clock[0] = expiry
    state.jev_retry_at = 0.0
    await _run_lookup()
    try:
        assert state.jev_client._api_key == "brain-key"
        assert state.jev_client.auth_rejected is False
        assert state.jev_rejected_fingerprints == {}, "the expired record is removed"
        # The lookup built the reinstalled client with a recorder: a new 401 or 403 records the
        # key again when it arrives.
        with mcp_module._leased_jev_client() as client:
            client._on_auth_rejected()
        assert state.jev_rejected_fingerprints == {
            _fingerprint("brain-key"): expiry + mcp_module._JEV_REJECTED_SECONDS
        }
    finally:
        await mcp_module._close_jev_client()
    assert dispatched == []


async def test_a_retired_client_rejected_after_rotation_is_recorded(monkeypatch, rejection_clock):
    """The 401 or 403 records the key when it arrives, before the lease on the retired client ends."""
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    current = _FakeClient("old-key")
    state = _jev_state(monkeypatch, current, source="env")
    monkeypatch.setattr(mcp_module, "read_brain_key", lambda _d: ("", "new-key"))

    with mcp_module._leased_jev_client() as leased:
        await _run_lookup()
        assert state.jev_client._api_key == "new-key", "the brain key replaces the env key"
        assert mcp_module._jev_retired == {id(current): current}
        assert state.jev_rejected_fingerprints == {}
        # The request in flight on the retired client is rejected after the rotation.
        _reject(leased)
        assert state.jev_rejected_fingerprints == {
            _fingerprint("old-key"): 1000.0 + mcp_module._JEV_REJECTED_SECONDS
        }
    try:
        assert state.jev_rejected_fingerprints == {
            _fingerprint("old-key"): 1000.0 + mcp_module._JEV_REJECTED_SECONDS
        }, "the end of the lease records nothing more"
        assert mcp_module._jev_retired == {} and mcp_module._jev_leases == {}
    finally:
        await mcp_module._close_jev_client()


async def test_a_late_rejection_of_a_promoted_env_client_waits_for_the_brain(
    monkeypatch, rejection_clock
):
    """An env client that the brain's same key promoted keeps "brain" after it retires: a 401
    that arrives after its last lease ended marks a "brain" refresh, not an "env" one."""
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.delenv("HIPPO_JEV_KEY_SOCKET", raising=False)
    current = mcp_module._new_jev_client("shared-key", "env")
    state = _jev_state(monkeypatch, current, source="env")
    served = ["shared-key"]
    monkeypatch.setattr(mcp_module, "read_brain_key", lambda _d: ("", served[0]))

    await _run_lookup()
    assert state.jev_client is current and state.jev_key_source == "brain", "promoted"

    leased_now = asyncio.Event()
    release = asyncio.Event()

    async def decision():
        with mcp_module._leased_jev_client() as leased:
            assert leased is current
            leased_now.set()
            await release.wait()

    task = asyncio.create_task(decision())
    try:
        await asyncio.wait_for(leased_now.wait(), 5)
        # A 401 in the lease, then the brain rotates: the lookup retires the leased client.
        current._on_auth_rejected()
        served[0] = "rotated-key"
        state.jev_retry_at = 0.0
        await _run_lookup()
        assert state.jev_client._api_key == "rotated-key"
        assert mcp_module._jev_retired == {id(current): current}
        assert state.jev_refresh_pending == {}, "the brain's key ended the refresh"
        # The lease ends by cancellation, so the retired client has no lease and no source entry.
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert mcp_module._jev_retired == {} and mcp_module._jev_retired_sources == {}

        current._on_auth_rejected()  # a late 401 on the retired client

        assert state.jev_refresh_pending == {_fingerprint("shared-key"): "brain"}
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await mcp_module._close_jev_client()


async def test_a_later_success_never_removes_a_rejected_fingerprint(
    monkeypatch, mcp_log, rejection_clock
):
    monkeypatch.setattr(mcp_module, "read_brain_key", _no_brain)
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    current = _FakeClient("flaky-key")
    state = _jev_state(monkeypatch, current)
    fingerprint = _fingerprint("flaky-key")

    with mcp_module._leased_jev_client() as first:
        with mcp_module._leased_jev_client():
            _reject(first)
            await _run_lookup()
            assert state.jev_client is None, "the rejected client is retired"
            # A concurrent request on the retired client succeeds: auth_rejected is cleared.
            first.auth_rejected = False
    assert list(state.jev_rejected_fingerprints) == [fingerprint]
    assert not hasattr(mcp_module, "_forget_rejected")

    monkeypatch.setattr(mcp_module, "read_brain_key", lambda _d: ("", "flaky-key"))
    state.jev_retry_at = 0.0
    await _run_lookup()
    assert state.jev_client is None, "the key stays refused until its record expires"
    assert list(state.jev_rejected_fingerprints) == [fingerprint]


_QUESTION = {"q": {"type": "noul", "instructions": "relevant?"}}
_SUCCESS = {"model": "jev-1.13.0", "answers": {"q": {"type": "noul", "noul": 0.9}}}


async def _client_with_statuses(key, statuses):
    """An MCP-built client whose requests get these HTTP statuses in order from a mocked
    transport. A 200 is answered 10 ms late, so it arrives after a rejection sent with it."""
    client = mcp_module._new_jev_client(key)
    await client._client.aclose()
    pending = list(statuses)

    class Transport:
        async def post(self, url, **_kwargs):
            status = pending.pop(0)
            if status == 200:
                await asyncio.sleep(0.01)
            body = _SUCCESS if status == 200 else {}
            return httpx.Response(status, json=body, request=httpx.Request("POST", url))

        async def aclose(self):
            pass

    client._client = Transport()
    return client


async def test_a_concurrent_success_cannot_hide_a_rejection(monkeypatch, rejection_clock):
    """A 401 and a later 200 on the same client while both leases are open: the 401 is recorded
    when it arrives, although the 200 clears auth_rejected before either lease ends. The record,
    not the flag, then decides: the key gets no new lease and a lookup is due, until the record
    expires. After that, the pending refresh holds the lease until a lookup serves a key."""
    client = await _client_with_statuses("flaky-key", [401, 200])
    state = _jev_state(monkeypatch, client)
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.setattr(mcp_module, "read_brain_key", lambda _d: ("", "flaky-key"))
    expiry = 1000.0 + mcp_module._JEV_REJECTED_SECONDS
    try:
        with mcp_module._leased_jev_client() as first, mcp_module._leased_jev_client() as second:
            rejected, succeeded = await asyncio.gather(
                first.assess({"text": "x"}, _QUESTION),
                second.assess({"text": "x"}, _QUESTION),
                return_exceptions=True,
            )
            assert isinstance(rejected, httpx.HTTPStatusError)
            assert rejected.response.status_code == 401
            assert succeeded["answers"]["q"]["noul"] == 0.9
            assert client.auth_rejected is False, "the success cleared the flag"
        assert state.jev_rejected_fingerprints == {_fingerprint("flaky-key"): expiry}
        with mcp_module._leased_jev_client() as leased:
            assert leased is None, "the 200 does not bring the recorded key back into use"
        with mcp_module._jev_lock:
            assert mcp_module._jev_needs_lookup(state), "a lookup is due for a different key"

        rejection_clock[0] = expiry
        with mcp_module._leased_jev_client() as leased:
            assert leased is None, "the refresh is still pending after the record expires"
        with mcp_module._jev_lock:
            assert mcp_module._jev_needs_lookup(state)
        await _run_lookup()
        assert state.jev_client is client, "the brain serves the same key: the client stays"
        with mcp_module._leased_jev_client() as leased:
            assert leased is client, "a lookup that served the key ends the pending refresh"
        with mcp_module._jev_lock:
            assert not mcp_module._jev_needs_lookup(state)
    finally:
        await client.aclose()


async def test_an_old_rejected_flag_never_extends_an_expired_record(monkeypatch, rejection_clock):
    """A 401, an idle hour with the flag still set: the record expired and nothing records the key
    again. The pending refresh, not the flag, holds the lease and makes one lookup due; the
    lookup keeps the same served key and ends the refresh."""
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    client = await _client_with_statuses("brain-key", [401])
    state = _jev_state(monkeypatch, client)
    monkeypatch.setattr(mcp_module, "read_brain_key", lambda _d: ("", "brain-key"))
    with mcp_module._leased_jev_client() as leased:
        with pytest.raises(httpx.HTTPStatusError):
            await leased.assess({"text": "x"}, _QUESTION)
    assert state.jev_rejected_fingerprints == {
        _fingerprint("brain-key"): 1000.0 + mcp_module._JEV_REJECTED_SECONDS
    }

    rejection_clock[0] += 3600.0
    assert client.auth_rejected is True, "no request has cleared the old flag"
    with mcp_module._leased_jev_client() as leased:
        assert leased is None, "the refresh is pending until a lookup serves a key"
    try:
        with mcp_module._jev_lock:
            assert mcp_module._jev_needs_lookup(state), "the pending refresh makes a lookup due"
        await _run_lookup()
        assert state.jev_rejected_fingerprints == {}, "the expired record is not extended"
        assert state.jev_client is client, "the same key, no longer refused, keeps its client"
        with mcp_module._leased_jev_client() as leased:
            assert leased is client
        with mcp_module._jev_lock:
            assert not mcp_module._jev_needs_lookup(state), "the flag alone makes no lookup due"
        assert mcp_module._retry_jev_lookup() is None
    finally:
        await mcp_module._close_jev_client()


@pytest.mark.parametrize("env_key", ["env-key", "brain-key", "bad env key", None])
async def test_without_a_reference_a_rejected_brain_key_is_never_replaced_by_the_env_key(
    monkeypatch, dispatched, rejection_clock, env_key
):
    """The socket serves a key Jev rejected: Jev is unavailable, whatever TYPESAFE_API_KEY holds."""
    if env_key is None:
        monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    else:
        monkeypatch.setenv("TYPESAFE_API_KEY", env_key)
    current = _FakeClient("brain-key")
    state = _jev_state(monkeypatch, current)
    _reject(current)
    monkeypatch.setattr(mcp_module, "read_brain_key", lambda _d: ("", "brain-key"))

    await _run_lookup()

    assert (state.jev_client, state.jev_key_source) == (None, ""), "the env key is not installed"
    state.jev_retry_at = 0.0
    await _run_lookup()
    assert (state.jev_client, state.jev_key_source) == (None, ""), "later lookups refuse it too"
    assert dispatched == []


async def test_without_a_reference_a_new_brain_key_replaces_a_rejected_one(
    monkeypatch, dispatched, rejection_clock
):
    monkeypatch.setenv("TYPESAFE_API_KEY", "env-key")
    current = _FakeClient("brain-key")
    state = _jev_state(monkeypatch, current)
    _reject(current)
    served = ["brain-key"]
    monkeypatch.setattr(mcp_module, "read_brain_key", lambda _d: ("", served[0]))
    try:
        await _run_lookup()
        assert (state.jev_client, state.jev_key_source) == (None, "")

        served[0] = "rotated-brain-key"
        state.jev_retry_at = 0.0
        await _run_lookup()
        assert (state.jev_client._api_key, state.jev_key_source) == ("rotated-brain-key", "brain")
    finally:
        await mcp_module._close_jev_client()
    assert dispatched == []


async def test_without_a_reference_an_expired_record_reinstalls_the_brain_key(
    monkeypatch, dispatched, rejection_clock
):
    monkeypatch.setenv("TYPESAFE_API_KEY", "env-key")
    current = _FakeClient("brain-key")
    state = _jev_state(monkeypatch, current)
    _reject(current)
    monkeypatch.setattr(mcp_module, "read_brain_key", lambda _d: ("", "brain-key"))
    try:
        await _run_lookup()
        assert (state.jev_client, state.jev_key_source) == (None, "")

        rejection_clock[0] += mcp_module._JEV_REJECTED_SECONDS
        state.jev_retry_at = 0.0
        await _run_lookup()
        assert (state.jev_client._api_key, state.jev_key_source) == ("brain-key", "brain")
        assert state.jev_rejected_fingerprints == {}
    finally:
        await mcp_module._close_jev_client()
    assert dispatched == []


async def test_without_a_reference_a_socket_failure_installs_the_env_key(
    monkeypatch, dispatched, rejection_clock
):
    """The socket serves no key: the env key replaces a rejected brain client."""
    monkeypatch.setenv("TYPESAFE_API_KEY", "env-key")
    current = _FakeClient("brain-key")
    state = _jev_state(monkeypatch, current)
    _reject(current)

    def refused(_data_dir):
        raise ConnectionRefusedError("brain socket refused")

    monkeypatch.setattr(mcp_module, "read_brain_key", refused)
    try:
        await _run_lookup()
        assert (state.jev_client._api_key, state.jev_key_source) == ("env-key", "env")
    finally:
        await mcp_module._close_jev_client()
    assert dispatched == []


@pytest.mark.parametrize("client", ["working", "rejected", None])
async def test_with_the_socket_off_only_a_missing_or_rejected_client_starts_a_lookup(
    monkeypatch, client
):
    """HIPPO_JEV_KEY_SOCKET=off: a lookup can only give the same env key, so a working env client
    starts no lookup thread and keeps its retry deadline."""
    monkeypatch.setenv("HIPPO_JEV_KEY_SOCKET", "off")
    monkeypatch.setenv("TYPESAFE_API_KEY", "env-key")

    def read_key(_data_dir):
        raise AssertionError("the socket is off")

    monkeypatch.setattr(mcp_module, "read_brain_key", read_key)
    started = []

    class RecordingThread(threading.Thread):
        def start(self):
            started.append(self)
            super().start()

    monkeypatch.setattr(
        mcp_module, "threading", SimpleNamespace(Thread=RecordingThread, Lock=threading.Lock)
    )
    current = None if client is None else _FakeClient("env-key")
    state = _jev_state(monkeypatch, current, source="env" if current else "")
    if client == "rejected":
        _reject(current)
    try:
        if client == "working":
            assert not mcp_module._jev_needs_lookup(state)
            assert mcp_module._retry_jev_lookup() is None
            assert started == []
            assert state.jev_retry_at == 0.0, "no lookup set a retry deadline"
            assert state.jev_client is current
        else:
            assert mcp_module._jev_needs_lookup(state)
            await _run_lookup()
            assert len(started) == 1
    finally:
        await mcp_module._close_jev_client()


async def test_with_a_reference_a_rejected_brain_key_never_gives_way_to_the_env_key(
    monkeypatch, dispatched, rejection_clock
):
    ref = "op://vault/item/field"
    monkeypatch.setenv("TYPESAFE_API_KEY", "env-key")
    current = _FakeClient("brain-key")
    state = _jev_state(monkeypatch, current, ref=ref)
    _reject(current)
    monkeypatch.setattr(mcp_module, "read_brain_key", lambda _d: (ref, "brain-key"))

    client, source = mcp_module._jev_lookup({"typesafe_api_key_op_ref": ref, "data_dir": "/d"})
    try:
        assert (client._api_key, source) == ("brain-key", "brain")
    finally:
        await client.aclose()

    await _run_lookup()
    assert (state.jev_client, state.jev_key_source) == (None, ""), "the env key is never used"
    assert dispatched == []


async def test_a_refused_brain_key_still_waits_for_the_brain_after_another_key_was_installed(
    monkeypatch, dispatched, mcp_log, rejection_clock
):
    """A is rejected, the brain serves B (installed, which ends A's refresh), B is rejected, and
    the brain serves A again before its record expires. The refusal marks A as waiting for a key
    the brain serves, without extending its record, so TYPESAFE_API_KEY = A never installs or
    leases A after the socket disappears; only the brain serving A again installs it."""
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.delenv("HIPPO_JEV_KEY_SOCKET", raising=False)
    served = ["key-b"]

    def read_key(_data_dir):
        if served[0] is None:
            raise FileNotFoundError("no brain socket")
        return "", served[0]

    monkeypatch.setattr(mcp_module, "read_brain_key", read_key)
    current = _FakeClient("key-a")
    state = _jev_state(monkeypatch, current)
    _reject(current)
    expiry_a = 1000.0 + mcp_module._JEV_REJECTED_SECONDS

    # The brain serves B: it is installed and ends A's refresh.
    await _run_lookup()
    assert (state.jev_client._api_key, state.jev_key_source) == ("key-b", "brain")
    assert state.jev_refresh_pending == {}

    # B is rejected; the brain serves A again before A's record expires.
    rejection_clock[0] += 10.0
    _reject(state.jev_client)
    served[0] = "key-a"
    state.jev_retry_at = 0.0
    await _run_lookup()
    assert (state.jev_client, state.jev_key_source) == (None, "")
    assert state.jev_rejected_fingerprints[_fingerprint("key-a")] == expiry_a, "not extended"
    assert state.jev_refresh_pending[_fingerprint("key-a")] == "brain"

    # The socket disappears and the environment holds A.
    served[0] = None
    monkeypatch.setenv("TYPESAFE_API_KEY", "key-a")
    for now in (expiry_a, expiry_a + mcp_module._JEV_REJECTED_SECONDS):
        rejection_clock[0] = now
        state.jev_retry_at = 0.0
        await _run_lookup()
        assert _fingerprint("key-a") not in state.jev_rejected_fingerprints
        assert (state.jev_client, state.jev_key_source) == (None, ""), "env A is never installed"
        with mcp_module._leased_jev_client() as client:
            assert client is None, "env A is never leased"

    # The brain serves A again: a key the brain serves ends the refresh and installs it.
    served[0] = "key-a"
    state.jev_retry_at = 0.0
    await _run_lookup()
    try:
        assert (state.jev_client._api_key, state.jev_key_source) == ("key-a", "brain")
        assert state.jev_refresh_pending == {}
        with mcp_module._leased_jev_client() as client:
            assert client is state.jev_client
    finally:
        await mcp_module._close_jev_client()
    assert dispatched == []
    assert "key-a" not in mcp_log.text and "key-b" not in mcp_log.text


async def test_rejected_before_is_warned_once_per_key_record(
    monkeypatch, dispatched, mcp_log, rejection_clock
):
    """Keys A, B, A warn twice: the flag is per fingerprint record, not the last one warned."""
    import logging

    mcp_log.set_level(logging.DEBUG, logger=mcp_module.logger.name)
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    state = _jev_state(monkeypatch, None)
    for key in ("key-a", "key-b"):
        mcp_module._rejection_recorder(key)()
    served = ["key-a"]
    monkeypatch.setattr(mcp_module, "read_brain_key", lambda _d: ("", served[0]))

    def levels():
        return [
            r.levelno for r in mcp_log.records if "the key was rejected before" in r.getMessage()
        ]

    for key in ("key-a", "key-b", "key-a"):
        served[0] = key
        state.jev_retry_at = 0.0
        await _run_lookup()
    assert levels() == [logging.WARNING, logging.WARNING, logging.DEBUG]
    assert state.jev_rejection_warned == {_fingerprint("key-a"), _fingerprint("key-b")}

    # A new 401 or 403 re-records A: its next refusal warns again, B's still does not.
    rejection_clock[0] += 60.0
    mcp_module._rejection_recorder("key-a")()
    for key in ("key-a", "key-b"):
        served[0] = key
        state.jev_retry_at = 0.0
        await _run_lookup()
    assert levels()[3:] == [logging.WARNING, logging.DEBUG]

    # Expired records take their flags with them; the flags stay within the bounded map.
    rejection_clock[0] += mcp_module._JEV_REJECTED_SECONDS
    with mcp_module._jev_lock:
        mcp_module._rejected_fingerprints(state)
    assert state.jev_rejection_warned == set()
    assert dispatched == []
    assert "key-a" not in mcp_log.text and "key-b" not in mcp_log.text


def test_the_warned_flags_stay_within_the_bounded_map():
    state = SimpleNamespace()
    keys = [f"key-{i}" for i in range(mcp_module._JEV_REJECTED_MAX + 3)]
    for key in keys:
        mcp_module._record_rejected(state, _fingerprint(key))
        state.jev_rejection_warned.add(_fingerprint(key))
        mcp_module._record_rejected(state, _fingerprint(keys[-1]))
    assert state.jev_rejection_warned <= set(state.jev_rejected_fingerprints)
    assert len(state.jev_rejected_fingerprints) == mcp_module._JEV_REJECTED_MAX


async def test_rejected_before_is_warned_once_per_recorded_rejection(
    monkeypatch, dispatched, mcp_log, rejection_clock
):
    import logging

    mcp_log.set_level(logging.DEBUG, logger=mcp_module.logger.name)
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    state = _jev_state(monkeypatch, None)
    record = mcp_module._rejection_recorder("brain-key")
    record()
    monkeypatch.setattr(mcp_module, "read_brain_key", lambda _d: ("", "brain-key"))

    def levels():
        return [
            r.levelno for r in mcp_log.records if "the key was rejected before" in r.getMessage()
        ]

    for _ in range(3):
        state.jev_retry_at = 0.0
        await _run_lookup()
    assert levels() == [logging.WARNING, logging.DEBUG, logging.DEBUG]

    # A new 401 or 403 records the key again: a new rejection, warned once more.
    rejection_clock[0] += 60.0
    record()
    for _ in range(2):
        state.jev_retry_at = 0.0
        await _run_lookup()
    assert levels()[3:] == [logging.WARNING, logging.DEBUG]
    assert state.jev_client is None
    assert dispatched == []
    assert "brain-key" not in mcp_log.text


async def test_no_new_request_uses_a_rejected_key_during_the_lookup_cooldown(monkeypatch, mcp_log):
    """A lookup installs the brain key, Jev answers 401, and the next rerank inside the 30 s
    lookup limit falls back with no_credentials and sends nothing with that key."""
    from hippo_brain.jev import JevClient

    sent = []

    def respond(request):
        sent.append(request.headers["Authorization"])
        return httpx.Response(401, json={"error": "unauthorized"})

    http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(httpx.AsyncClient, "post", _REAL_POST)
    monkeypatch.setattr(
        mcp_module,
        "_new_jev_client",
        lambda key, source="": JevClient(
            key, client=http, on_auth_rejected=mcp_module._rejection_recorder(key, source)
        ),
    )
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.setattr(mcp_module, "read_brain_key", lambda _d: ("", "brain-key"))
    retrieval.configure({"rerank": True, "rerank_backend": "jev"})
    monkeypatch.setattr(retrieval, "search", lambda *a, **k: _results())
    state = _jev_state(monkeypatch, None, source="")
    state.inference_client, state.query_model = None, ""
    try:
        await _run_lookup()
        installed = state.jev_client
        assert (installed._api_key, state.jev_key_source) == ("brain-key", "brain")

        _, first = await mcp_module._search_context(
            None, "q", None, retrieval.Filters(), mode="lexical", limit=3
        )
        assert first["fallback_cause"] == "http_auth"
        assert sent and set(sent) == {"Bearer brain-key"}
        sent_before = len(sent)
        assert installed.auth_rejected
        assert list(state.jev_rejected_fingerprints) == [_fingerprint("brain-key")]

        assert mcp_module._retry_jev_lookup() is None, "the 30 s lookup limit still applies"
        assert state.jev_client is installed, "no lookup replaced or dropped the client yet"
        with mcp_module._leased_jev_client() as leased:
            assert leased is None
        _, second = await mcp_module._search_context(
            None, "q", None, retrieval.Filters(), mode="lexical", limit=3
        )
        assert second["fallback_cause"] == "no_credentials"
        assert len(sent) == sent_before, "no request goes out with the rejected key"
    finally:
        await mcp_module._close_jev_client()
        await http.aclose()
    assert "brain-key" not in mcp_log.text


async def test_a_lease_taken_before_the_rejection_finishes_on_the_client(
    monkeypatch, rejection_clock
):
    current = _FakeClient("brain-key")
    state = _jev_state(monkeypatch, current)
    with mcp_module._leased_jev_client() as leased:
        _reject(current)
        assert leased is current, "a decision in flight keeps its client"
        with mcp_module._leased_jev_client() as fresh:
            assert fresh is None
    assert state.jev_client is current and mcp_module._jev_leases == {}

    rejection_clock[0] += mcp_module._JEV_REJECTED_SECONDS
    with mcp_module._leased_jev_client() as leased:
        assert leased is None, "after the record expires, the refresh is still pending"
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.setattr(mcp_module, "read_brain_key", lambda _d: ("", "brain-key"))
    await _run_lookup()
    with mcp_module._leased_jev_client() as leased:
        assert leased is current, "a lookup that served the key leases the client again"


async def test_dropping_a_working_env_client_warns_once_for_the_brain_key_record(
    monkeypatch, dispatched, mcp_log, rejection_clock
):
    """The drop says why the env key is not used, and the next refusal of the same record does
    not warn again."""
    import logging

    mcp_log.set_level(logging.DEBUG, logger=mcp_module.logger.name)
    monkeypatch.setenv("TYPESAFE_API_KEY", "env-key")
    current = _FakeClient("env-key")
    state = _jev_state(monkeypatch, current, source="env")
    mcp_module._rejection_recorder("brain-key")()
    monkeypatch.setattr(mcp_module, "read_brain_key", lambda _d: ("", "brain-key"))

    def messages():
        return [
            (r.levelno, r.getMessage()) for r in mcp_log.records if r.getMessage().startswith("Jev")
        ]

    await _run_lookup()
    assert (state.jev_client, state.jev_key_source) == (None, "")
    assert messages() == [
        (
            logging.WARNING,
            "Jev unavailable: the brain serves a key that was rejected; not using TYPESAFE_API_KEY",
        )
    ]
    assert state.jev_rejection_warned == {_fingerprint("brain-key")}

    state.jev_retry_at = 0.0
    await _run_lookup()
    assert messages()[1:] == [(logging.DEBUG, "Jev unavailable (the key was rejected before)")]

    # A new 401 or 403 records the key again: its next refusal warns again.
    rejection_clock[0] += 60.0
    mcp_module._rejection_recorder("brain-key")()
    state.jev_retry_at = 0.0
    await _run_lookup()
    assert messages()[2:] == [(logging.WARNING, "Jev unavailable (the key was rejected before)")]
    assert dispatched == []
    assert "brain-key" not in mcp_log.text and "env-key" not in mcp_log.text


async def test_dropping_a_rejected_env_client_warns_once_for_the_brain_key_record(
    monkeypatch, dispatched, mcp_log, rejection_clock
):
    """Jev rejected the env key and the brain serves a key K that it also rejected: the drop warns,
    and the next refusal of K's record logs at debug level, not as a second warning."""
    import logging

    mcp_log.set_level(logging.DEBUG, logger=mcp_module.logger.name)
    monkeypatch.setenv("TYPESAFE_API_KEY", "env-key")
    current = _FakeClient("env-key")
    state = _jev_state(monkeypatch, current, source="env")
    _reject(current)
    mcp_module._rejection_recorder("brain-key")()
    monkeypatch.setattr(mcp_module, "read_brain_key", lambda _d: ("", "brain-key"))

    def warnings():
        return [r.getMessage() for r in mcp_log.records if r.levelno >= logging.WARNING]

    await _run_lookup()
    assert (state.jev_client, state.jev_key_source) == (None, "")
    assert warnings() == ["Jev key rejected and no replacement found; reranking without Jev"]
    assert state.jev_rejection_warned == {_fingerprint("brain-key"), _fingerprint("env-key")}

    state.jev_retry_at = 0.0
    await _run_lookup()
    assert warnings() == ["Jev key rejected and no replacement found; reranking without Jev"]
    assert [
        r.levelno for r in mcp_log.records if "the key was rejected before" in r.getMessage()
    ] == [logging.DEBUG]
    assert dispatched == []
    assert "brain-key" not in mcp_log.text and "env-key" not in mcp_log.text


@pytest.mark.parametrize("newer", ["client", "generation"])
async def test_a_brain_key_drop_keeps_a_newer_client(monkeypatch, rejection_clock, newer):
    """A lookup that saw a rejected brain key drops only the env client it saw, in its generation."""
    old = _FakeClient("env-key")
    state = _jev_state(monkeypatch, old, source="env")
    mcp_module._rejection_recorder("brain-key")()
    generation = state.jev_generation
    replacement = _FakeClient("new-env-key")
    state.jev_client = replacement
    if newer == "generation":
        state.jev_generation += 1

    mcp_module._drop_rejected_client(
        state,
        generation,
        old if newer == "client" else replacement,
        brain_key_rejected=True,
        refused_fingerprint=_fingerprint("brain-key"),
    )

    assert (state.jev_client, state.jev_key_source) == (replacement, "env")
    assert state.jev_rejection_warned == set(), "a drop that did not happen warned for nothing"


async def test_a_lease_after_the_brain_key_check_gets_no_env_client(
    monkeypatch, dispatched, rejection_clock
):
    """A lookup sees a rejected brain key and drops the working env client in the locked section
    that checked the fingerprint: a lease attempted right after that section gets None, and a
    lease taken before it finishes on the env client, which closes only when the lease ends."""
    monkeypatch.setenv("TYPESAFE_API_KEY", "env-key")
    current = _FakeClient("env-key")
    closed = []

    async def aclose():
        closed.append(current)

    current.aclose = aclose
    state = _jev_state(monkeypatch, current, source="env")
    mcp_module._rejection_recorder("brain-key")()
    monkeypatch.setattr(mcp_module, "read_brain_key", lambda _d: ("", "brain-key"))
    seen = []
    discard = mcp_module._discard_jev_client

    def after_locked_section(client):
        # The first call closes the refused brain client, right after the locked section.
        if client is not None and not seen:
            with mcp_module._leased_jev_client() as leased:
                seen.append((leased, state.jev_client, state.jev_key_source))
        discard(client)

    monkeypatch.setattr(mcp_module, "_discard_jev_client", after_locked_section)
    with mcp_module._leased_jev_client() as before:
        assert before is current
        await _run_lookup()
        assert seen == [(None, None, "")], "no lease gets the env client after the check"
        assert mcp_module._jev_retired == {id(current): current}
        assert closed == [], "the lease taken before the check finishes on the env client"
    for _ in range(100):
        if closed:
            break
        await asyncio.sleep(0.01)
    assert closed == [current]
    assert mcp_module._jev_retired == {} and mcp_module._jev_leases == {}
    assert dispatched == []


async def test_a_pending_refresh_survives_the_rejection_record_expiry(
    monkeypatch, mcp_log, rejection_clock
):
    """Jev rejects brain key K, the process is idle for 11 minutes, and the brain now serves R.
    The record of K has expired, but the next rerank starts a lookup and sends nothing with K:
    the lookup installs R before any request uses K again."""
    from hippo_brain.jev import JevClient

    sent = []

    def respond(request):
        sent.append(request.headers["Authorization"])
        if request.headers["Authorization"] == "Bearer brain-key":
            return httpx.Response(401, json={"error": "unauthorized"})
        return httpx.Response(503, json={"error": "unavailable"})

    http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(httpx.AsyncClient, "post", _REAL_POST)
    monkeypatch.setattr(
        mcp_module,
        "_new_jev_client",
        lambda key, source="": JevClient(
            key, client=http, on_auth_rejected=mcp_module._rejection_recorder(key, source)
        ),
    )
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    served = ["brain-key"]
    # Holds the lookup's socket read, so the rerank that starts it takes its lease first.
    gate = threading.Event()
    gate.set()

    def read_key(_data_dir):
        assert gate.wait(5)
        return "", served[0]

    monkeypatch.setattr(mcp_module, "read_brain_key", read_key)
    retrieval.configure({"rerank": True, "rerank_backend": "jev"})
    monkeypatch.setattr(retrieval, "search", lambda *a, **k: _results())
    state = _jev_state(monkeypatch, None, source="")
    state.inference_client, state.query_model = None, ""

    async def rerank():
        _, diagnostics = await mcp_module._search_context(
            None, "q", None, retrieval.Filters(), mode="lexical", limit=3
        )
        return diagnostics

    try:
        await _run_lookup()
        assert state.jev_client._api_key == "brain-key"
        assert (await rerank())["fallback_cause"] == "http_auth"
        assert set(sent) == {"Bearer brain-key"}

        # 11 minutes with no request: the record of K expires and the 30 s lookup limit passed.
        rejection_clock[0] += 11 * 60.0
        state.jev_retry_at = 0.0
        served[0] = "rotated-key"
        gate.clear()
        sent_before = len(sent)
        with mcp_module._jev_lock:
            assert mcp_module._rejected_fingerprints(state) == {}, "the record of K expired"
            assert mcp_module._jev_needs_lookup(state), "the refresh of K is still pending"

        first = await rerank()
        assert first["fallback_cause"] == "no_credentials", "K gets no lease while it waits"
        assert len(sent) == sent_before
        gate.set()
        lookup = mcp_module._jev_lookup_thread
        await asyncio.to_thread(lookup.join, 5)
        assert not lookup.is_alive()
        assert (state.jev_client._api_key, state.jev_key_source) == ("rotated-key", "brain")
        with mcp_module._jev_lock:
            assert not mcp_module._jev_needs_lookup(state), "R ended the pending refresh"

        await rerank()
        after_expiry = sent[sent_before:]
        assert "Bearer brain-key" not in after_expiry, "no request with K after the expiry"
        assert after_expiry and set(after_expiry) == {"Bearer rotated-key"}
    finally:
        await mcp_module._close_jev_client()
        await http.aclose()
    assert "brain-key" not in mcp_log.text and "rotated-key" not in mcp_log.text


@pytest.mark.parametrize("source", ["brain", "env-socket-off", "env-socket-failed"])
async def test_dropping_a_rejected_client_warns_once_for_its_record(
    monkeypatch, dispatched, mcp_log, rejection_clock, source
):
    """A lookup that refuses the rejected client's own key drops the client with one warning; the
    next lookup that refuses the same record logs at debug level, not a second warning."""
    import logging

    mcp_log.set_level(logging.DEBUG, logger=mcp_module.logger.name)
    if source == "brain":
        monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
        monkeypatch.setattr(mcp_module, "read_brain_key", lambda _d: ("", "the-key"))
    else:
        monkeypatch.setenv("TYPESAFE_API_KEY", "the-key")
        if source == "env-socket-off":
            monkeypatch.setenv("HIPPO_JEV_KEY_SOCKET", "off")
        monkeypatch.setattr(mcp_module, "read_brain_key", _no_brain)
    current = _FakeClient("the-key")
    state = _jev_state(monkeypatch, current, source="brain" if source == "brain" else "env")
    _reject(current)

    def messages():
        return [
            (r.levelno, r.getMessage()) for r in mcp_log.records if r.getMessage().startswith("Jev")
        ]

    await _run_lookup()
    assert (state.jev_client, state.jev_key_source) == (None, "")
    warnings = [m for level, m in messages() if level >= logging.WARNING]
    assert warnings[-1:] == ["Jev key rejected and no replacement found; reranking without Jev"]
    assert state.jev_rejection_warned == {_fingerprint("the-key")}

    count = len(messages())
    state.jev_retry_at = 0.0
    await _run_lookup()
    assert messages()[count:] == [(logging.DEBUG, "Jev unavailable (the key was rejected before)")]
    assert state.jev_client is None
    assert dispatched == []
    assert "the-key" not in mcp_log.text


async def test_an_env_client_whose_record_expired_is_leased_again_without_the_socket(
    monkeypatch, dispatched, mcp_log, rejection_clock
):
    """No reference and the socket serves no key: Jev rejects the env key once, 11 minutes pass
    with no rerank, and the next lookup reads the same env key. The env key is the only key
    source, so that lookup ends the pending refresh and the env client is leased again."""
    monkeypatch.setenv("TYPESAFE_API_KEY", "env-key")
    monkeypatch.setattr(mcp_module, "read_brain_key", _no_brain)
    current = _FakeClient("env-key")
    state = _jev_state(monkeypatch, current, source="env")
    _reject(current)
    try:
        rejection_clock[0] += 11 * 60.0
        with mcp_module._jev_lock:
            assert mcp_module._rejected_fingerprints(state) == {}, "the record expired"
            assert mcp_module._is_refresh_pending_key(state, current)
        with mcp_module._leased_jev_client() as leased:
            assert leased is None, "no lease while the refresh is pending"

        await _run_lookup()
        assert (state.jev_client, state.jev_key_source) == (current, "env")
        with mcp_module._jev_lock:
            assert not mcp_module._is_refresh_pending_key(state, current)
        with mcp_module._leased_jev_client() as leased:
            assert leased is current, "the env client is leased again"

        # The next lookups still read the socket and keep the env client.
        state.jev_retry_at = 0.0
        await _run_lookup()
        with mcp_module._leased_jev_client() as leased:
            assert leased is current
    finally:
        await mcp_module._close_jev_client()
    assert dispatched == []
    assert "env-key" not in mcp_log.text


async def test_a_brain_client_whose_record_expired_still_needs_a_brain_key(
    monkeypatch, dispatched, rejection_clock
):
    """The same key read from TYPESAFE_API_KEY after a socket failure does not end the refresh of
    a brain client, and does not relabel it as an env client: three such lookups 30 s apart
    leave it unleased. Only a key the brain serves ends the refresh."""
    monkeypatch.setenv("TYPESAFE_API_KEY", "the-key")
    monkeypatch.setattr(mcp_module, "read_brain_key", _no_brain)
    current = _FakeClient("the-key")
    state = _jev_state(monkeypatch, current, source="brain")
    _reject(current)
    try:
        rejection_clock[0] += 11 * 60.0
        for attempt in range(3):
            if attempt:
                # The lookup cooldown runs on the real clock: reset it for each 30 s step.
                rejection_clock[0] += mcp_module._JEV_RETRY_SECONDS
                state.jev_retry_at = 0.0
            await _run_lookup()
            assert (state.jev_client, state.jev_key_source) == (current, "brain"), attempt
            with mcp_module._jev_lock:
                assert mcp_module._is_refresh_pending_key(state, current), attempt
            with mcp_module._leased_jev_client() as leased:
                assert leased is None, f"no lease after socket failure {attempt + 1}"

        monkeypatch.setattr(mcp_module, "read_brain_key", lambda _d: ("", "the-key"))
        state.jev_retry_at = 0.0
        await _run_lookup()
        assert (state.jev_client, state.jev_key_source) == (current, "brain")
        with mcp_module._leased_jev_client() as leased:
            assert leased is current
    finally:
        await mcp_module._close_jev_client()
    assert dispatched == []


async def test_a_dropped_brain_client_key_is_never_installed_from_the_env_key(
    monkeypatch, dispatched, rejection_clock
):
    """Path B: Jev rejects brain client K, and TYPESAFE_API_KEY holds the same K. A socket failure
    during the 10-minute record drops the client, the record expires, and later socket failures
    read K from the environment: K is never installed or leased from it. Only a key the brain
    serves ends the refresh."""
    monkeypatch.setenv("TYPESAFE_API_KEY", "the-key")
    served = [None]

    def read_key(_data_dir):
        if served[0] is None:
            raise FileNotFoundError("no brain socket")
        return "", served[0]

    monkeypatch.setattr(mcp_module, "read_brain_key", read_key)
    current = _FakeClient("the-key")
    state = _jev_state(monkeypatch, current, source="brain")
    _reject(current)
    try:
        with mcp_module._jev_lock:
            assert state.jev_refresh_pending == {_fingerprint("the-key"): "brain"}
        await _run_lookup()
        assert (state.jev_client, state.jev_key_source) == (None, ""), "the record drops K"

        rejection_clock[0] += 11 * 60.0
        for attempt in range(3):
            if attempt:
                rejection_clock[0] += mcp_module._JEV_RETRY_SECONDS
            state.jev_retry_at = 0.0
            await _run_lookup()
            assert (state.jev_client, state.jev_key_source) == (None, ""), attempt
            with mcp_module._jev_lock:
                assert mcp_module._rejected_fingerprints(state) == {}, "the record expired"
                assert state.jev_refresh_pending == {_fingerprint("the-key"): "brain"}, attempt
            with mcp_module._leased_jev_client() as leased:
                assert leased is None, f"no lease after socket failure {attempt + 1}"

        served[0] = "the-key"
        state.jev_retry_at = 0.0
        await _run_lookup()
        assert (state.jev_client._api_key, state.jev_key_source) == ("the-key", "brain")
        with mcp_module._jev_lock:
            assert state.jev_refresh_pending == {}, "the key the brain served ended the refresh"
        with mcp_module._leased_jev_client() as leased:
            assert leased is state.jev_client
    finally:
        await mcp_module._close_jev_client()
    assert dispatched == []


async def test_a_late_rejection_of_a_retired_brain_client_waits_for_the_brain(
    monkeypatch, dispatched, rejection_clock
):
    """A brain client still finishing a decision after a lookup replaced it gets a late 401: its
    key's refresh is recorded as a brain one, so TYPESAFE_API_KEY cannot end it."""
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.setattr(mcp_module, "read_brain_key", lambda _d: ("", "new-key"))
    old = _FakeClient("old-key")
    state = _jev_state(monkeypatch, old, source="brain")
    try:
        with mcp_module._leased_jev_client() as leased:
            assert leased is old
            _reject(old)
            await _run_lookup()
            assert (state.jev_client._api_key, state.jev_key_source) == ("new-key", "brain")
            with mcp_module._jev_lock:
                assert state.jev_refresh_pending == {}
            _reject(old)  # The late 401 on the retired client, while its lease runs.
            with mcp_module._jev_lock:
                assert state.jev_refresh_pending == {_fingerprint("old-key"): "brain"}
        assert mcp_module._jev_retired == {} and mcp_module._jev_retired_sources == {}
    finally:
        await mcp_module._close_jev_client()
    assert dispatched == []


async def test_a_late_rejection_of_a_retired_key_schedules_no_lookup_for_its_replacement(
    monkeypatch, dispatched, mcp_log, rejection_clock
):
    """A reference is configured. Jev rejects brain key K, a lookup installs the rotated key R,
    and then a late 401 arrives on the retired K client. R is healthy, so the brain going away
    starts no lookup, R is still leased, and the new record of K keeps K from being installed."""
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    ref = "op://vault/item/field"
    served = ["new-key"]

    def read_key(_data_dir):
        if served[0] is None:
            raise FileNotFoundError("no brain socket")
        return ref, served[0]

    monkeypatch.setattr(mcp_module, "read_brain_key", read_key)
    old = _FakeClient("old-key")
    state = _jev_state(monkeypatch, old, ref=ref)
    try:
        _reject(old)
        await _run_lookup()
        replacement = state.jev_client
        assert (replacement._api_key, state.jev_key_source) == ("new-key", "brain")

        _reject(old)  # The late 401 on the retired client.
        with mcp_module._jev_lock:
            assert mcp_module._is_rejected_key(state, old), "the record of K is kept"
        served[0] = None
        state.jev_retry_at = 0.0
        with mcp_module._jev_lock:
            assert not mcp_module._jev_needs_lookup(state)
        assert mcp_module._retry_jev_lookup() is None, "no lookup for the healthy replacement"
        with mcp_module._leased_jev_client() as leased:
            assert leased is replacement

        served[0] = "old-key"
        with mcp_module._jev_lock:
            assert mcp_module._is_rejected_key(state, _FakeClient("old-key"))
    finally:
        await mcp_module._close_jev_client()
    assert dispatched == []
    assert "old-key" not in mcp_log.text and "new-key" not in mcp_log.text


async def test_a_second_lookup_does_not_start_while_one_runs(monkeypatch, dispatched):
    """Two lookups never overlap: a retry while one runs starts no thread, and the next retry
    after it ends starts one."""
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    state = _jev_state(monkeypatch, None, source="")
    reads = []
    gate = threading.Event()

    def read_key(_data_dir):
        reads.append(threading.current_thread().name)
        assert gate.wait(5)
        return "", "brain-key"

    monkeypatch.setattr(mcp_module, "read_brain_key", read_key)
    try:
        first = mcp_module._retry_jev_lookup()
        assert first is not None
        for _ in range(100):
            if reads:
                break
            await asyncio.sleep(0.01)
        assert reads and state.jev_lookup_running
        state.jev_retry_at = 0.0
        assert mcp_module._retry_jev_lookup() is None, "the first lookup still runs"
        assert len(reads) == 1

        gate.set()
        await asyncio.to_thread(first.join, 5)
        assert not first.is_alive() and not state.jev_lookup_running
        assert state.jev_client._api_key == "brain-key"

        # A second controlled lookup starts once the first has ended.
        state.jev_retry_at = 0.0
        mcp_module._rejection_recorder("brain-key")()
        second = mcp_module._retry_jev_lookup()
        assert second is not None
        await asyncio.to_thread(second.join, 5)
        assert len(reads) == 2 and not state.jev_lookup_running
    finally:
        gate.set()
        await mcp_module._close_jev_client()
    assert dispatched == []


async def test_a_lookup_that_raises_ends_its_running_mark(monkeypatch, mcp_log):
    state = _jev_state(monkeypatch, None, source="")

    def broken(_config):
        raise KeyError("data_dir")

    monkeypatch.setattr(mcp_module, "_jev_lookup", broken)
    await _run_lookup()
    assert not state.jev_lookup_running
    state.jev_retry_at = 0.0
    await _run_lookup()
    assert not state.jev_lookup_running


@pytest.mark.parametrize("failure", ["construct", "start"])
async def test_a_replacement_lookup_that_does_not_start_leaves_the_stale_lookup_its_ownership(
    monkeypatch, mcp_log, failure
):
    """After 60 s a replacement lookup is due, but its thread cannot be built or started. The
    stale lookup keeps its ownership: it still installs its key and clears the running flag."""
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.delenv("HIPPO_JEV_KEY_SOCKET", raising=False)
    now = [500.0]
    monkeypatch.setattr(mcp_module, "_lookup_clock", lambda: now[0])
    state = _jev_state(monkeypatch, _FakeClient("env-key"), source="env")
    gate = threading.Event()
    claimed = threading.Event()

    def read_key(_data_dir):
        claimed.set()
        gate.wait(5)
        return "", "stale-key"

    monkeypatch.setattr(mcp_module, "read_brain_key", read_key)
    stale = mcp_module._retry_jev_lookup()
    assert stale is not None
    try:
        assert await asyncio.to_thread(claimed.wait, 5)
        owner = state.jev_lookup_owner
        started = state.jev_lookup_started

        class FailingThread(threading.Thread):
            def __init__(self, *args, **kwargs):
                if failure == "construct":
                    raise RuntimeError("can't create thread")
                super().__init__(*args, **kwargs)

            def start(self):
                raise RuntimeError("can't start new thread")

        monkeypatch.setattr(
            mcp_module, "threading", SimpleNamespace(Thread=FailingThread, Lock=threading.Lock)
        )
        now[0] += mcp_module._JEV_LOOKUP_STALE_SECONDS + 1.0
        state.jev_retry_at = 0.0
        assert mcp_module._retry_jev_lookup() is None
        assert mcp_log.text.count("Jev key lookup not started (RuntimeError)") == 1
        assert "still running" not in mcp_log.text, "no replacement started"
        assert state.jev_lookup_owner is owner, "the stale lookup keeps its ownership"
        assert (state.jev_lookup_running, state.jev_lookup_started) == (True, started)

        gate.set()
        await asyncio.to_thread(stale.join, 5)
        assert (state.jev_client._api_key, state.jev_key_source) == ("stale-key", "brain")
        assert (state.jev_lookup_running, state.jev_lookup_owner) == (False, None)
    finally:
        gate.set()
        monkeypatch.setattr(mcp_module, "threading", threading)
        await mcp_module._close_jev_client()


def test_a_lookup_thread_that_fails_to_start_ends_its_running_mark(monkeypatch, mcp_log):
    state = _jev_state(monkeypatch, None, source="")

    def no_start(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", no_start)
    assert mcp_module._retry_jev_lookup() is None
    assert not getattr(state, "jev_lookup_running", False)
    assert getattr(state, "jev_lookup_owner", None) is None


@pytest.mark.parametrize("served", ["rejected", "usable"])
async def test_a_stale_lookup_result_keeps_a_newer_client(
    monkeypatch, dispatched, mcp_log, rejection_clock, served
):
    """A lookup starts for a working env client, and a newer client is installed while it reads
    the socket. Its result was for the old client: a rejected brain key does not drop the newer
    client, and a usable one does not replace it."""
    monkeypatch.setenv("TYPESAFE_API_KEY", "env-key")
    old = _FakeClient("env-key")
    state = _jev_state(monkeypatch, old, source="env")
    mcp_module._rejection_recorder("rejected-key")()
    gate = threading.Event()
    key = "rejected-key" if served == "rejected" else "fresh-key"

    def read_key(_data_dir):
        assert gate.wait(5)
        return "", key

    monkeypatch.setattr(mcp_module, "read_brain_key", read_key)
    lookup = mcp_module._retry_jev_lookup()
    assert lookup is not None
    newer = _FakeClient("newer-env-key")
    with mcp_module._jev_lock:
        state.jev_client = newer
    gate.set()
    await asyncio.to_thread(lookup.join, 5)

    assert not lookup.is_alive()
    assert (state.jev_client, state.jev_key_source) == (newer, "env")
    assert mcp_module._jev_retired == {}
    assert not any(r.levelno >= 30 for r in mcp_log.records)
    assert dispatched == []


async def test_a_socket_that_alternates_warns_once_for_the_same_rejected_brain_key(
    monkeypatch, dispatched, mcp_log, rejection_clock
):
    """The socket alternates between no key and the same rejected brain key K. Each read of K
    drops the env client again, but only the first drop of K's record warns; a new 401 or 403 on
    K would warn again."""
    import logging

    mcp_log.set_level(logging.DEBUG, logger=mcp_module.logger.name)
    monkeypatch.setenv("TYPESAFE_API_KEY", "env-key")
    state = _jev_state(monkeypatch, _FakeClient("env-key"), source="env")
    mcp_module._rejection_recorder("brain-key")()
    served = ["brain-key"]

    def read_key(_data_dir):
        if served[0] is None:
            raise FileNotFoundError("no brain socket")
        return "", served[0]

    monkeypatch.setattr(mcp_module, "read_brain_key", read_key)
    try:
        for attempt in range(6):
            served[0] = None if attempt % 2 else "brain-key"
            state.jev_retry_at = 0.0
            await _run_lookup()
            if attempt % 2:
                assert (state.jev_client._api_key, state.jev_key_source) == ("env-key", "env")
            else:
                assert (state.jev_client, state.jev_key_source) == (None, ""), attempt
        warnings = [r.getMessage() for r in mcp_log.records if r.levelno >= logging.WARNING]
        assert warnings == [
            "Jev unavailable: the brain serves a key that was rejected; not using TYPESAFE_API_KEY"
        ]
        repeated = [
            r.levelno
            for r in mcp_log.records
            if r.getMessage().startswith("Jev unavailable: the brain serves")
        ]
        assert repeated == [logging.WARNING, logging.DEBUG, logging.DEBUG]
    finally:
        await mcp_module._close_jev_client()
    assert dispatched == []
    assert "brain-key" not in mcp_log.text and "env-key" not in mcp_log.text


async def test_a_late_rejection_after_a_brain_clients_leases_end_waits_for_the_brain(
    monkeypatch, dispatched, rejection_clock
):
    """A lookup replaces brain client K while a decision holds it. The decision is cancelled, so
    its lease ends and K closes, and then the 401 of its request arrives. No client holds K any
    more, but K's client was created for a brain key: the pending refresh is a brain one."""
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.setattr(mcp_module, "read_brain_key", lambda _d: ("", "new-key"))
    old = mcp_module._new_jev_client("old-key", "brain")
    state = _jev_state(monkeypatch, old, source="brain")
    leased = asyncio.Event()

    async def decision():
        with mcp_module._leased_jev_client() as client:
            assert client is old
            leased.set()
            await asyncio.Event().wait()

    task = asyncio.ensure_future(decision())
    try:
        await asyncio.wait_for(leased.wait(), 5)
        old._on_auth_rejected()  # The first 401 on K starts the lookup.
        await _run_lookup()
        assert (state.jev_client._api_key, state.jev_key_source) == ("new-key", "brain")
        assert mcp_module._jev_retired_sources == {id(old): "brain"}
        with mcp_module._jev_lock:
            assert mcp_module._refresh_pending(state) == {}, "the brain key ended the refresh"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert mcp_module._jev_retired == {} and mcp_module._jev_retired_sources == {}

        old._on_auth_rejected()  # The late 401 of the cancelled request.
        with mcp_module._jev_lock:
            assert mcp_module._refresh_pending(state)[_fingerprint("old-key")] == "brain"
    finally:
        task.cancel()
        await mcp_module._close_jev_client()
    assert dispatched == []


def test_an_env_bound_client_rejected_with_no_holder_marks_an_env_refresh(monkeypatch):
    state = _jev_state(monkeypatch, None, source="")
    mcp_module._new_jev_client("env-key", "env")._on_auth_rejected()
    mcp_module._new_jev_client("other-key")._on_auth_rejected()
    with mcp_module._jev_lock:
        assert mcp_module._refresh_pending(state) == {
            _fingerprint("env-key"): "env",
            _fingerprint("other-key"): "env",
        }


@pytest.mark.parametrize("source", ["brain", "env-socket-off", "env-socket-failed"])
async def test_a_lookup_that_ends_a_pending_refresh_with_the_same_key_logs_recovery(
    monkeypatch, dispatched, mcp_log, rejection_clock, source
):
    """The record of the installed client's key expired and its refresh is pending. A lookup that
    serves the same key keeps the client and ends the refresh: it logs the recovery."""
    import logging

    mcp_log.set_level(logging.DEBUG, logger=mcp_module.logger.name)
    if source == "brain":
        monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
        monkeypatch.setattr(mcp_module, "read_brain_key", lambda _d: ("", "the-key"))
    else:
        monkeypatch.setenv("TYPESAFE_API_KEY", "the-key")
        if source == "env-socket-off":
            monkeypatch.setenv("HIPPO_JEV_KEY_SOCKET", "off")
        monkeypatch.setattr(mcp_module, "read_brain_key", _no_brain)
    current = _FakeClient("the-key")
    state = _jev_state(monkeypatch, current, source="brain" if source == "brain" else "env")
    with mcp_module._leased_jev_client():
        _reject(current)  # A lease keeps the client installed until the record expires.
    rejection_clock[0] += mcp_module._JEV_REJECTED_SECONDS + 1.0

    await _run_lookup()

    assert state.jev_client is current
    with mcp_module._jev_lock:
        assert not mcp_module._is_refresh_pending_key(state, current)
    expected = "brain" if source == "brain" else "env"
    assert [r.getMessage() for r in mcp_log.records if r.levelno == logging.INFO] == [
        f"Jev key lookup recovered (source={expected})"
    ]
    assert dispatched == []
    assert "the-key" not in mcp_log.text


async def test_refusing_an_older_rejected_key_for_a_client_waiting_for_a_refresh_warns_once(
    monkeypatch, dispatched, mcp_log, rejection_clock
):
    """The installed brain client waits for a refresh, and the brain serves an older key K whose
    rejection is recorded. Nothing is dropped, but the refusal warns once per record of K."""
    import logging

    mcp_log.set_level(logging.DEBUG, logger=mcp_module.logger.name)
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.setattr(mcp_module, "read_brain_key", lambda _d: ("", "old-key"))
    current = _FakeClient("new-key")
    state = _jev_state(monkeypatch, current, source="brain")
    mcp_module._rejection_recorder("old-key", "brain")()
    with mcp_module._jev_lock:
        mcp_module._mark_refresh_pending(state, _fingerprint("new-key"), "brain")

    def refusals():
        return [
            r.levelno for r in mcp_log.records if "the key was rejected before" in r.getMessage()
        ]

    for _ in range(3):
        state.jev_retry_at = 0.0
        await _run_lookup()
        assert (state.jev_client, state.jev_key_source) == (current, "brain")
    assert refusals() == [logging.WARNING, logging.DEBUG, logging.DEBUG]
    assert [r.levelno for r in mcp_log.records if r.levelno >= logging.WARNING] == [logging.WARNING]
    assert dispatched == []
    assert "old-key" not in mcp_log.text and "new-key" not in mcp_log.text
