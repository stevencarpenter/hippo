"""Hippo MCP Server — expose the knowledge base as tools for Claude Code."""

import asyncio
import dataclasses
import hashlib
import hmac
import json
import os
import sqlite3
import threading
import time
import tomllib
from collections.abc import Callable, Coroutine
from contextlib import asynccontextmanager, contextmanager, nullcontext
from dataclasses import dataclass
from functools import wraps
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from hippo_brain import (
    _default_config_path,
    _storage_data_dir,
    analogue_tools,
    investigation_tools,
    procedure_tools,
    reconsideration_tools,
)
from hippo_brain.agent_query import (
    AGENT_QUERY_MODES,
    AgentQueryRequest,
    agent_query_parameters,
    refresh_agent_query_response,
    run_agent_query,
)
from hippo_brain.client import InferenceClient
from hippo_brain.decision_capture import capture_decision, capture_query
from hippo_brain.decision_evidence import OVER_BUDGET
from hippo_brain.jev_key_socket import read_key as read_brain_key
from hippo_brain.embeddings import (
    EMBED_DIM,
    _pad_or_truncate,
    get_or_create_table,
    open_vector_db,
)
from hippo_brain.mcp_logging import setup_logging
from hippo_brain.mcp_queries import (
    MAX_LIMIT,
    format_context_block,
    get_ci_status_impl,
    get_entities_impl,
    get_lessons_impl,
    list_projects_impl,
    parse_since,
    search_events_impl,
    search_knowledge_lexical,
)
from hippo_brain.memory_query import (
    MemoryQueryRequest,
    query_memory_current,
    resolve_limit,
    run_memory_history_query,
)
from hippo_brain.projects import (
    directory_in_project,
    directory_repos,
    load_aliases,
    mixed_repository_nodes,
)
from hippo_brain.rag import ask as rag_ask
from hippo_brain.rag import format_rag_response
from hippo_brain.retrieval import timed_stage
from hippo_brain.retrieval_eligibility import include_excluded_from_env
from hippo_brain.schema_version import require_accepted_schema
from hippo_brain.scorecard_queries import agent_scorecards
from hippo_brain.telemetry import add as _add
from hippo_brain.telemetry import get_meter
from hippo_brain.telemetry import get_tracer as _get_tracer
from hippo_brain.telemetry import hist as _hist
from hippo_brain.telemetry import prime_decision_metrics

logger = setup_logging("hippo-mcp")
READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False)

_tool_calls = None
_tool_errors = None
_tool_duration = None
_result_outcomes = None
_result_count = None


def _init_telemetry_instruments() -> None:
    global _tool_calls, _tool_errors, _tool_duration, _result_outcomes, _result_count
    meter = get_meter()
    if meter is None:
        return
    _tool_calls = meter.create_counter(
        "hippo.brain.mcp.tool_calls", description="MCP tool invocations"
    )
    _tool_errors = meter.create_counter(
        "hippo.brain.mcp.tool_errors", description="MCP tool failures"
    )
    _tool_duration = meter.create_histogram(
        "hippo.brain.mcp.tool_duration", description="MCP tool latency", unit="ms"
    )
    _result_outcomes = meter.create_counter(
        "hippo.brain.mcp.result_outcomes",
        description="Lookup outcomes by tool (hit, empty, degraded, abstained, or other)",
    )
    _result_count = meter.create_histogram(
        "hippo.brain.mcp.result_count", description="Results or sources returned by a lookup"
    )


def _record_result(tool: str, count: int, *, degraded: bool = False, **labels: str) -> None:
    outcome = "degraded" if degraded else "hit" if count else "empty"
    _add(_result_outcomes, tool=tool, outcome=outcome, **labels)
    _hist(_result_count, count, tool=tool, **labels)


_OPT_IN_TOOLS = frozenset(
    {
        *investigation_tools.NAMES,
        *procedure_tools.NAMES,
        analogue_tools.NAME,
        reconsideration_tools.NAME,
    }
)
_OPT_IN_OUTCOMES = {
    "saved": "hit",
    "checkpoint": "hit",
    "procedure_candidate": "hit",
    "analogue_candidate": "hit",
    "analogue_candidates": "hit",
    "comparison": "hit",
    "no_checkpoint": "empty",
    "no_analogue": "empty",
    "no_match": "empty",
    "abstained": "abstained",
    # bind_procedure withholds bound_argv until the declared files are rechecked.
    "procedure_recheck_required": "abstained",
}
# Reason labels must stay code constants: caller text never becomes a label value.
_ABSTENTION_REASONS = frozenset(
    {
        "ambiguous_identity",
        "artifact_not_authorized",
        "artifact_unavailable",
        "circular_lineage",
        "declared_file_identity_changed_or_unknown",
        "dependency_budget_exceeded",
        "disclosure_not_authorized",
        "disclosure_policy_or_root_changed",
        "expired_or_future_checkpoint",
        "future_evidence",
        "input_budget_exceeded",
        "invalid_derivation_order",
        "missing_evidence",
        "missing_lineage",
        "missing_origin",
        "response_budget_exceeded",
        "retracted_evidence",
        "source_changed_during_binding",
        "source_changed_during_derivation",
        "source_changed_or_binding_mismatch",
        "source_changed_or_unavailable",
        "source_excluded",
        "source_not_authorized",
        "source_scope_unavailable",
        "source_unavailable",
        "superseded_evidence",
    }
)


def _opt_in_outcome(result: Any) -> dict[str, str]:
    content = getattr(result, "structured_content", None)
    if not isinstance(content, dict) or not isinstance(content.get("status"), str):
        return {"outcome": "other"}
    outcome = _OPT_IN_OUTCOMES.get(content["status"], "other")
    if outcome != "abstained":
        return {"outcome": outcome}
    reason = content.get("reason")
    known = isinstance(reason, str) and reason in _ABSTENTION_REASONS
    return {"outcome": outcome, "reason": reason if known else "other"}


class _ObservedServer(MCPServer):
    """Records metrics for the opt-in tools; every other tool records its own."""

    async def call_tool(self, name, arguments, context=None):
        if name not in _OPT_IN_TOOLS or self._tool_manager.get_tool(name) is None:
            return await super().call_tool(name, arguments, context)
        _add(_tool_calls, tool=name)
        t0 = time.monotonic()
        try:
            result = await super().call_tool(name, arguments, context)
        except BaseException:
            _add(_tool_errors, tool=name)
            raise
        _hist(_tool_duration, (time.monotonic() - t0) * 1000, tool=name)
        _add(_result_outcomes, tool=name, **_opt_in_outcome(result))
        return result


def _load_config() -> dict:
    config_path = _default_config_path()
    data_dir = _storage_data_dir({})
    defaults = {
        "db_path": str(data_dir / "hippo.db"),
        "data_dir": str(data_dir),
        "inference_base_url": "http://127.0.0.1:42069/v1",
        "embedding_model": "",
        "query_model": "",
        "retrieval": {},
        "classification": {},
        "investigations": {},
        "procedures": {},
        "analogues": {},
        "reconsideration": {},
        "typesafe_api_key_op_ref": "",
    }

    if not config_path.exists():
        logger.warning("Config not found at %s, using defaults", config_path)
        return defaults

    with config_path.open("rb") as f:
        config = tomllib.load(f)

    data_dir = _storage_data_dir(config)

    if "lmstudio" in config and "inference" not in config:
        raise RuntimeError(
            "config.toml uses the deprecated [lmstudio] section. Rename it to [inference]."
        )
    inference = config.get("inference", {})
    models = config.get("models", {})

    return {
        "db_path": str(data_dir / "hippo.db"),
        "data_dir": str(data_dir),
        "inference_base_url": inference.get("base_url", "http://127.0.0.1:42069/v1"),
        "embedding_model": models.get("embedding", ""),
        "query_model": models.get("query", "") or models.get("enrichment", ""),
        "retrieval": config.get("retrieval", {}),
        "classification": config.get("classification", {}),
        "investigations": config.get("investigations", {}),
        "procedures": config.get("procedures", {}),
        "analogues": config.get("analogues", {}),
        "reconsideration": config.get("reconsideration", {}),
        "typesafe_api_key_op_ref": config.get("brain", {}).get("typesafe_api_key_op_ref", ""),
    }


@dataclass
class _ServerState:
    db_path: str = ""
    inference_client: InferenceClient | None = None
    embedding_model: str = ""
    query_model: str = ""
    vector_table: object | None = None
    jev_client: object | None = None
    jev_enabled: bool = False
    jev_ref: str = ""
    jev_key_source: str = ""
    jev_generation: int = 0
    data_dir: str = ""
    jev_retry_at: float = 0.0
    jev_rejected_fingerprints: dict[str, float] = dataclasses.field(default_factory=dict)
    jev_rejection_warned: set[str] = dataclasses.field(default_factory=set)
    jev_refresh_pending: dict[str, str] = dataclasses.field(default_factory=dict)
    jev_lookup_disabled: bool = False
    jev_lookup_running: bool = False
    jev_lookup_started: float = 0.0
    jev_lookup_owner: object | None = None
    classification_enabled: bool = False


_state = _ServerState()
_JEV_LOOKUP_ERRORS = (OSError, ValueError, RuntimeError)
_JEV_RETRY_SECONDS = 30.0
_JEV_LOOKUP_STALE_SECONDS = 60.0
_lookup_clock = time.monotonic
_JEV_KEY_FROM_BRAIN = "brain"
_JEV_KEY_FROM_ENV = "env"
_JEV_REJECTED_MAX = 8
_JEV_REJECTED_SECONDS = 600.0
# HIPPO_JEV_KEY_SOCKET=off disables all reads from the brain key socket.
_JEV_KEY_SOCKET_ENV = "HIPPO_JEV_KEY_SOCKET"
# HIPPO_JEV_RERANK=off disables Jev reranking even when the process inherits TYPESAFE_API_KEY.
_JEV_RERANK_ENV = "HIPPO_JEV_RERANK"
_rejection_clock = time.monotonic
_jev_lock = threading.Lock()
_jev_lookup_thread: threading.Thread | None = None
_jev_leases: dict[int, int] = {}
_jev_retired: dict[int, object] = {}
_jev_retired_sources: dict[int, str] = {}
_decision_loop: asyncio.AbstractEventLoop | None = None


def _on_decision_loop(coro: Coroutine[Any, Any, Any]) -> "asyncio.Future[Any]":
    global _decision_loop
    if _decision_loop is None:
        loop = asyncio.new_event_loop()
        try:
            threading.Thread(target=loop.run_forever, name="hippo-decisions", daemon=True).start()
        except BaseException:
            coro.close()
            loop.close()
            raise
        _decision_loop = loop
    return asyncio.wrap_future(asyncio.run_coroutine_threadsafe(coro, _decision_loop))


def _jev_needs_lookup(state) -> bool:
    client = state.jev_client
    if client is None or _is_rejected_key(state, client) or _is_refresh_pending_key(state, client):
        return True
    return (
        state.jev_key_source == _JEV_KEY_FROM_ENV and os.environ.get(_JEV_KEY_SOCKET_ENV) != "off"
    )


def _close_jev_client_now(coro: Coroutine[Any, Any, Any]) -> None:
    try:
        asyncio.run(coro)
    except Exception as exc:
        logger.debug("Jev client close failed (%s)", type(exc).__name__)


def _discard_jev_client(client) -> None:
    """Close a client from any thread; it only ever opened connections on the decision loop.

    Without a live decision loop the client has no connection to keep, so a private loop
    closes it: in this thread, or in a short thread when this thread runs a loop already.
    """
    if client is None:
        return
    coro = client.aclose()
    loop = _decision_loop
    if loop is not None:
        try:
            asyncio.run_coroutine_threadsafe(coro, loop)
            return
        except RuntimeError:
            pass  # The loop is closed; the coroutine never started.
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        _close_jev_client_now(coro)
        return
    threading.Thread(
        target=_close_jev_client_now, args=(coro,), name="hippo-jev-close", daemon=True
    ).start()


@contextmanager
def _leased_jev_client():
    with _jev_lock:
        client = _state.jev_client
        if client is not None and (
            _is_rejected_key(_state, client) or _is_refresh_pending_key(_state, client)
        ):
            client = None
        if client is not None:
            _jev_leases[id(client)] = _jev_leases.get(id(client), 0) + 1
    try:
        yield client
    finally:
        if client is not None:
            retired = None
            with _jev_lock:
                remaining = _jev_leases[id(client)] - 1
                if remaining:
                    _jev_leases[id(client)] = remaining
                else:
                    del _jev_leases[id(client)]
                    retired = _jev_retired.pop(id(client), None)
                    _jev_retired_sources.pop(id(client), None)
            _discard_jev_client(retired)


def _retire_jev_client(client, source: str = "") -> object | None:
    if client is None or not _jev_leases.get(id(client)):
        return client
    _jev_retired[id(client)] = client
    _jev_retired_sources[id(client)] = source
    return None


def _same_key(a, b) -> bool:
    key_a, key_b = getattr(a, "_api_key", None), getattr(b, "_api_key", None)
    if not (isinstance(key_a, str) and isinstance(key_b, str)):
        return False
    # compare_digest raises TypeError for a str with non-ASCII characters; bytes never do.
    return hmac.compare_digest(
        key_a.encode("utf-8", "surrogatepass"), key_b.encode("utf-8", "surrogatepass")
    )


def _fingerprint(key: object) -> str:
    if not isinstance(key, str) or not key:
        return ""
    return hashlib.sha256(key.encode("utf-8", "surrogatepass")).hexdigest()


def _key_fingerprint(client) -> str:
    return _fingerprint(getattr(client, "_api_key", None))


def _rejected_fingerprints(state) -> dict[str, float]:
    rejected = getattr(state, "jev_rejected_fingerprints", None)
    if rejected is None:
        rejected = state.jev_rejected_fingerprints = {}
    now = _rejection_clock()
    for fingerprint in [fp for fp, expiry in rejected.items() if expiry <= now]:
        del rejected[fingerprint]
    _rejection_warned(state).intersection_update(rejected)
    return rejected


def _rejection_warned(state) -> set[str]:
    warned = getattr(state, "jev_rejection_warned", None)
    if warned is None:
        warned = state.jev_rejection_warned = set()
    return warned


def _record_rejected(state, fingerprint: str) -> None:
    if not fingerprint:
        return
    rejected = _rejected_fingerprints(state)
    rejected.pop(fingerprint, None)
    rejected[fingerprint] = _rejection_clock() + _JEV_REJECTED_SECONDS
    _rejection_warned(state).discard(fingerprint)
    while len(rejected) > _JEV_REJECTED_MAX:
        del rejected[next(iter(rejected))]
    _rejection_warned(state).intersection_update(rejected)


def _refresh_pending(state) -> dict[str, str]:
    pending = getattr(state, "jev_refresh_pending", None)
    if pending is None:
        pending = state.jev_refresh_pending = {}
    return pending


def _is_refresh_pending_key(state, client) -> bool:
    fingerprint = _key_fingerprint(client)
    return bool(fingerprint) and any(
        hmac.compare_digest(fingerprint, pending) for pending in _refresh_pending(state)
    )


def _pending_source(state, fingerprint: str) -> str:
    if not fingerprint:
        return ""
    for pending, source in _refresh_pending(state).items():
        if hmac.compare_digest(fingerprint, pending):
            return source
    return ""


def _end_env_refreshes(state) -> None:
    pending = _refresh_pending(state)
    for fingerprint in [fp for fp, source in pending.items() if source != _JEV_KEY_FROM_BRAIN]:
        del pending[fingerprint]


def _held_key_source(state, fingerprint: str) -> str:
    if fingerprint:
        current = getattr(state, "jev_client", None)
        if (
            current is not None
            and getattr(state, "jev_key_source", "") == _JEV_KEY_FROM_BRAIN
            and hmac.compare_digest(fingerprint, _key_fingerprint(current))
        ):
            return _JEV_KEY_FROM_BRAIN
        for client_id, client in _jev_retired.items():
            if _jev_retired_sources.get(client_id) == _JEV_KEY_FROM_BRAIN and (
                hmac.compare_digest(fingerprint, _key_fingerprint(client))
            ):
                return _JEV_KEY_FROM_BRAIN
    return _JEV_KEY_FROM_ENV


def _mark_refresh_pending(state, fingerprint: str, source: str = _JEV_KEY_FROM_ENV) -> None:
    if not fingerprint:
        return
    pending = _refresh_pending(state)
    if pending.pop(fingerprint, None) == _JEV_KEY_FROM_BRAIN:
        source = _JEV_KEY_FROM_BRAIN
    pending[fingerprint] = source
    while len(pending) > _JEV_REJECTED_MAX:
        del pending[next(iter(pending))]


class _RejectionRecorder:
    __slots__ = ("fingerprint", "source")

    def __init__(self, key: str, source: str = "") -> None:
        self.fingerprint = _fingerprint(key)
        self.source = source

    def __call__(self) -> None:
        with _jev_lock:
            _record_rejected(_state, self.fingerprint)
            held = _held_key_source(_state, self.fingerprint)
            if _JEV_KEY_FROM_BRAIN in (self.source, held):
                held = _JEV_KEY_FROM_BRAIN
            _mark_refresh_pending(_state, self.fingerprint, held)


def _rejection_recorder(key: str, source: str = "") -> Callable[[], None]:
    return _RejectionRecorder(key, source)


def _promote_key_source(client) -> None:
    recorder = getattr(client, "_on_auth_rejected", None)
    if isinstance(recorder, _RejectionRecorder):
        recorder.source = _JEV_KEY_FROM_BRAIN


def _new_jev_client(key: str, source: str = ""):
    from hippo_brain.jev import JevClient

    return JevClient(key, on_auth_rejected=_rejection_recorder(key, source))


def _is_rejected_key(state, client) -> bool:
    fingerprint = _key_fingerprint(client)
    return bool(fingerprint) and any(
        hmac.compare_digest(fingerprint, rejected) for rejected in _rejected_fingerprints(state)
    )


def _lookup_failure(exc: BaseException) -> str:
    from hippo_brain.jev import JevUnavailable

    if isinstance(exc, JevUnavailable):
        return f"{type(exc).__name__}: {exc}"
    return type(exc).__name__


def _retry_jev_lookup() -> threading.Thread | None:
    global _jev_lookup_thread
    state = _state
    if (
        not state.jev_enabled
        or getattr(state, "jev_lookup_disabled", False)
        or time.monotonic() < state.jev_retry_at
    ):
        return None
    token = object()

    def owns_lookup() -> bool:
        return getattr(state, "jev_lookup_owner", None) is token

    def lookup_done() -> None:
        with _jev_lock:
            if owns_lookup():
                state.jev_lookup_running = False
                state.jev_lookup_owner = None

    def lookup() -> None:
        try:
            run_lookup()
        finally:
            lookup_done()

    def run_lookup() -> None:
        fresh = None
        try:
            try:
                fresh, source = _jev_lookup(config)
            except _JEV_LOOKUP_ERRORS as exc:
                with _jev_lock:
                    owned = owns_lookup()
                    dropped = (
                        _detach_rejected_client(state, generation, looked_up_for) if owned else None
                    )
                if not owned:
                    logger.debug("Jev key lookup discarded (a newer lookup replaced it)")
                    return
                logger.warning("Jev unavailable (%s)", _lookup_failure(exc))
                if dropped is not None:
                    _finish_drop(*dropped)
                return
            old = None
            with _jev_lock:
                current = state.jev_client
                same_generation = generation == state.jev_generation
                superseded = current is not looked_up_for or not owns_lookup()
                rejected_again = _is_rejected_key(state, fresh)
                waits_for_brain = source == _JEV_KEY_FROM_ENV and (
                    _pending_source(state, _key_fingerprint(fresh)) == _JEV_KEY_FROM_BRAIN
                )
                keep_current = (
                    superseded
                    or rejected_again
                    or waits_for_brain
                    or not same_generation
                    or not _jev_needs_lookup(state)
                )
                if not keep_current and source == _JEV_KEY_FROM_ENV and current is not None:
                    keep_current = not (
                        _is_rejected_key(state, current) or _is_refresh_pending_key(state, current)
                    )
                ended_refresh = False
                if not keep_current and _same_key(current, fresh):
                    keep_current = True
                    refresh_was_pending = _is_refresh_pending_key(state, current)
                    env_client_confirmed = (
                        source == _JEV_KEY_FROM_ENV and state.jev_key_source == _JEV_KEY_FROM_ENV
                    )
                    if source == _JEV_KEY_FROM_BRAIN:
                        state.jev_key_source = source
                        _promote_key_source(current)
                    if source == _JEV_KEY_FROM_BRAIN:
                        _refresh_pending(state).clear()
                    elif os.environ.get(_JEV_KEY_SOCKET_ENV) == "off":
                        _end_env_refreshes(state)
                    elif env_client_confirmed:
                        fingerprint = _key_fingerprint(current)
                        if _pending_source(state, fingerprint) == _JEV_KEY_FROM_ENV:
                            _refresh_pending(state).pop(fingerprint, None)
                    ended_refresh = refresh_was_pending and not _is_refresh_pending_key(
                        state, current
                    )
                if not keep_current:
                    if source == _JEV_KEY_FROM_BRAIN:
                        _refresh_pending(state).clear()
                    else:
                        _end_env_refreshes(state)
                    old_source = state.jev_key_source
                    old, state.jev_client, state.jev_key_source = current, fresh, source
                    fresh = None
                    old = _retire_jev_client(old, old_source)
                first_refusal = dropped = None
                if rejected_again and not superseded:
                    if source == _JEV_KEY_FROM_BRAIN and same_generation:
                        _mark_refresh_pending(state, _key_fingerprint(fresh), _JEV_KEY_FROM_BRAIN)
                    if current is None:
                        first_refusal = _note_rejected_before(state, _key_fingerprint(fresh))
                    dropped = _detach_rejected_client(
                        state,
                        generation,
                        looked_up_for,
                        brain_key_rejected=source == _JEV_KEY_FROM_BRAIN,
                        refused_fingerprint=_key_fingerprint(fresh),
                    )
                    if (
                        dropped is None
                        and current is not None
                        and _is_refresh_pending_key(state, current)
                    ):
                        first_refusal = _note_rejected_before(state, _key_fingerprint(fresh))
            if fresh is not None:
                _discard_jev_client(fresh)
                if first_refusal is not None:
                    _warn_rejected_before(first_refusal)
                if dropped is not None:
                    _finish_drop(*dropped)
                elif superseded:
                    logger.debug(
                        "Jev key lookup discarded (the client changed or a newer lookup started)"
                    )
                elif waits_for_brain:
                    logger.debug("Jev unavailable (the key waits for the brain to serve a key)")
                if ended_refresh:
                    logger.info("Jev key lookup recovered (source=%s)", source)
                return
            _discard_jev_client(old)
            logger.info("Jev key lookup recovered (source=%s)", source)
        except Exception as exc:
            logger.error("Jev key lookup failed (%s)", type(exc).__name__, exc_info=True)
            _discard_jev_client(fresh)

    not_started: Exception | None = None
    with _jev_lock:
        now = _lookup_clock()
        stale = getattr(state, "jev_lookup_running", False)
        if stale and now - getattr(state, "jev_lookup_started", now) <= _JEV_LOOKUP_STALE_SECONDS:
            return None
        if not _jev_needs_lookup(state):
            return None
        looked_up_for = state.jev_client
        generation = state.jev_generation
        config = {"typesafe_api_key_op_ref": state.jev_ref, "data_dir": state.data_dir}
        state.jev_retry_at = time.monotonic() + _JEV_RETRY_SECONDS
        try:
            thread = threading.Thread(target=lookup, name="hippo-jev-key", daemon=True)
            thread.start()
        except Exception as exc:
            not_started = exc
        else:
            state.jev_lookup_running = True
            state.jev_lookup_started = now
            state.jev_lookup_owner = token
    if not_started is not None:
        logger.warning("Jev key lookup not started (%s)", type(not_started).__name__)
        return None
    if stale:
        logger.warning(
            "Jev key lookup still running after %d s; starting another",
            int(_JEV_LOOKUP_STALE_SECONDS),
        )
    _jev_lookup_thread = thread
    return thread


def _note_rejected_before(state, fingerprint: str) -> bool:
    warned = _rejection_warned(state)
    first = fingerprint not in warned
    if fingerprint in _rejected_fingerprints(state):
        warned.add(fingerprint)
    return first


def _warn_rejected_before(first: bool) -> None:
    (logger.warning if first else logger.debug)("Jev unavailable (the key was rejected before)")


def _detach_rejected_client(
    state,
    generation: int,
    client,
    *,
    brain_key_rejected: bool = False,
    refused_fingerprint: str = "",
) -> tuple[object | None, bool, bool] | None:
    rejected_client = client is not None and _is_rejected_key(state, client)
    env_client_for_brain_key = brain_key_rejected and state.jev_key_source == _JEV_KEY_FROM_ENV
    if (
        client is None
        or generation != state.jev_generation
        or state.jev_client is not client
        or not (rejected_client or env_client_for_brain_key)
    ):
        return None
    active = _rejected_fingerprints(state)
    own_fingerprint = _key_fingerprint(client) if rejected_client else ""
    records = [fp for fp in (refused_fingerprint, own_fingerprint) if fp and fp in active]
    warned = _rejection_warned(state)
    first = not records or any(fp not in warned for fp in records)
    warned.update(records)
    retired = _retire_jev_client(client, state.jev_key_source)
    state.jev_client, state.jev_key_source = None, ""
    return retired, not rejected_client, first


def _finish_drop(retired, working_env_client: bool, first: bool = True) -> None:
    _discard_jev_client(retired)
    log = logger.warning if first else logger.debug
    if working_env_client:
        log("Jev unavailable: the brain serves a key that was rejected; not using TYPESAFE_API_KEY")
    else:
        log("Jev key rejected and no replacement found; reranking without Jev")


def _drop_rejected_client(
    state,
    generation: int,
    client,
    *,
    brain_key_rejected: bool = False,
    refused_fingerprint: str = "",
) -> None:
    with _jev_lock:
        dropped = _detach_rejected_client(
            state,
            generation,
            client,
            brain_key_rejected=brain_key_rejected,
            refused_fingerprint=refused_fingerprint,
        )
    if dropped is not None:
        _finish_drop(*dropped)


async def _close_jev_client() -> None:
    """Close the client on the loop that owns its connections; later lookups are discarded."""
    with _jev_lock:
        client, _state.jev_client = _state.jev_client, None
        _state.jev_key_source = ""
        _state.jev_generation = getattr(_state, "jev_generation", 0) + 1
        _refresh_pending(_state).clear()
        retired = list(_jev_retired.values())
        _jev_retired.clear()
        _jev_retired_sources.clear()
    for old in retired:
        await _on_decision_loop(old.aclose())
    if client is not None:
        await _on_decision_loop(client.aclose())


def _query_priority(handler):
    @wraps(handler)
    async def wrapped(*args, **kwargs):
        from hippo_brain.classification import query_activity

        with query_activity(_state.db_path, enabled=_state.classification_enabled):
            return await handler(*args, **kwargs)

    return wrapped


def _clamp_limit(limit: int) -> int:
    return max(0, min(limit, MAX_LIMIT))


# An MCP client rejects a tool result near 50,000 characters, or keeps only a
# 2 KB preview of it. Stay well below that: a lookup does not need more.
RESULT_BUDGET_CHARS = 24_000
_SUMMARY_CAP = 500
_TEXT_CAP = 300
_LIST_CAP = 5
_EVIDENCE_CAP = 3


def _clip(text: str, cap: int) -> str:
    return text if len(text) <= cap else text[: cap - 1] + "…"


def _snippet(text: str, query: str, cap: int = _SUMMARY_CAP) -> str:
    at = text.lower().find(query.lower()) if query else -1
    if len(text) <= cap or at < cap // 2:
        return _clip(text, cap)
    start = at - cap // 4
    body = text[start : start + cap - 2]
    return "…" + body + ("…" if start + len(body) < len(text) else "")


def _compact(value):
    if isinstance(value, str):
        return _clip(value, _TEXT_CAP)
    if isinstance(value, dict):
        return {k: _compact(v) for k, v in list(value.items())[:_LIST_CAP]}
    if isinstance(value, list | tuple):
        return [_compact(v) for v in value[:_LIST_CAP]]
    return value


def _compact_hit(hit: dict, query: str) -> dict:
    out = {}
    for key, value in hit.items():
        if key == "summary" and isinstance(value, str):
            out[key] = _snippet(value, query)
        elif key == "evidence" and isinstance(value, list):
            out[key] = [
                {
                    "ref": packet.get("ref"),
                    "source_kind": packet.get("source_kind"),
                    "timestamp_ms": packet.get("timestamp_ms"),
                    "stale": bool((packet.get("freshness") or {}).get("stale")),
                }
                for packet in value[:_EVIDENCE_CAP]
                if isinstance(packet, dict)
            ]
            if len(value) > _EVIDENCE_CAP:
                out["evidence_total"] = len(value)
        elif key == "confidence" and isinstance(value, dict):
            out[key] = {k: value[k] for k in ("level", "score") if k in value}
            if value.get("withheld"):
                out[key]["withheld"] = True
        else:
            out[key] = _compact(value)
    return out


def _size(value) -> int:
    """Characters as an MCP client counts them: compact JSON, not ASCII-escaped."""
    return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False))


def _fit(hits: list[dict], budget: int, *, whole_hits: bool = False) -> list[dict]:
    kept: list[dict] = []
    used = 0
    for hit in hits:
        size = _size(hit) + 1
        if (kept or whole_hits) and used + size > budget:
            break
        if size > budget and isinstance(hit.get("evidence"), list):
            packets = hit["evidence"]
            hit = {**hit, "evidence": [], "evidence_total": hit.get("evidence_total", len(packets))}
            room = budget - _size(hit) - 1
            for packet in packets:
                room -= _size(packet) + 1
                if room < 0:
                    break
                hit["evidence"].append(packet)
            size = _size(hit) + 1
        kept.append(hit)
        used += size
    return kept


def _bounded(hits: list[dict], query: str = "") -> list[dict]:
    marker_room = 200
    out = _fit(
        [_compact_hit(hit, query) for hit in hits],
        RESULT_BUDGET_CHARS - len('{"result":[]}') - marker_room,
    )
    if len(out) < len(hits):
        out.append(
            {
                "truncated": True,
                "omitted_hits": len(hits) - len(out),
                "hint": "Result size limit reached. Lower `limit` or narrow the query.",
            }
        )
    return out


def _checkout(path: Path) -> tuple[Path, Path] | None:
    for directory in (path, *path.parents):
        marker = directory / ".git"
        if directory == Path.home() or not marker.exists():
            continue
        if marker.is_file():  # linked worktree: "gitdir: <main>/.git/worktrees/<name>"
            main, found, _ = marker.read_text(errors="replace").partition("/.git/worktrees/")
            if found:
                return Path(main.removeprefix("gitdir:").strip()), directory
        return directory, directory
    return None


def _server_project() -> str | None:
    try:
        checkout = _checkout(Path.cwd())
    except OSError:
        return None
    return str(checkout[0]) if checkout else None


def _get_conn(db_path: str = "") -> sqlite3.Connection:
    path = db_path or _state.db_path
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA secure_delete=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    require_accepted_schema(conn)
    return conn


def _jev_lookup(config: dict):
    from hippo_brain.jev import JevUnavailable, op_reference

    ref = op_reference(config.get("typesafe_api_key_op_ref", ""))
    try:
        if os.environ.get(_JEV_KEY_SOCKET_ENV) == "off":
            raise JevUnavailable(f"the brain key socket is off ({_JEV_KEY_SOCKET_ENV}=off)")
        served_ref, key = read_brain_key(config["data_dir"])
    except _JEV_LOOKUP_ERRORS:
        if ref:
            raise
        env_key = os.environ.get("TYPESAFE_API_KEY", "")
        return _new_jev_client(env_key, _JEV_KEY_FROM_ENV), _JEV_KEY_FROM_ENV
    if ref and served_ref != ref:
        # A brain started outside brain-wrapper.sh may hold a stale shell key.
        raise JevUnavailable("the brain's key did not come from the configured reference")
    return _new_jev_client(key, _JEV_KEY_FROM_BRAIN), _JEV_KEY_FROM_BRAIN


def _init_state() -> None:
    from hippo_brain import retrieval as _retrieval_mod
    from hippo_brain import classification
    from hippo_brain.jev import op_reference, valid_api_key
    from hippo_brain.investigation_tools import register_investigation_tools
    from hippo_brain.procedure_tools import register_procedure_tools
    from hippo_brain.analogue_tools import register_analogue_tools
    from hippo_brain.reconsideration_tools import register_reconsideration_tools

    config = _load_config()
    register_reconsideration_tools(mcp, config.get("reconsideration", {}))
    register_analogue_tools(mcp, config.get("analogues", {}), config["data_dir"])
    register_investigation_tools(mcp, config.get("investigations", {}), config["data_dir"])
    register_procedure_tools(
        mcp,
        config.get("procedures", {}),
        base_url=config["inference_base_url"],
        model=config["query_model"],
        connection_factory=lambda: _get_conn(config["db_path"]),
    )
    tuning = _retrieval_mod.configure(config.get("retrieval"))
    prime_decision_metrics(tuning.rerank_backend if tuning.rerank else None)
    classification.configure(
        False, classification.load_recipe(config.get("classification", {}).get("recipe_path"))
    )
    _state.db_path = config["db_path"]
    _state.classification_enabled = config.get("classification", {}).get("enabled") is True
    _state.embedding_model = config["embedding_model"]
    _state.query_model = config["query_model"]
    _state.inference_client = InferenceClient(base_url=config["inference_base_url"])
    _state.jev_client = None
    _state.jev_enabled = _retrieval_mod.jev_rerank_enabled(tuning)
    _state.jev_ref = ""
    _state.jev_key_source = ""
    _state.jev_generation = getattr(_state, "jev_generation", 0)
    _state.data_dir = config["data_dir"]
    _state.jev_retry_at = 0.0
    _state.jev_rejected_fingerprints = {}
    _state.jev_rejection_warned = set()
    _state.jev_refresh_pending = {}
    _state.jev_lookup_disabled = False
    if os.environ.get(_JEV_RERANK_ENV) == "off":
        _state.jev_enabled = False
        os.environ.pop("TYPESAFE_API_KEY", None)
        logger.info("Jev reranking off for this process (%s=off)", _JEV_RERANK_ENV)
    if _state.jev_enabled:
        try:
            _state.jev_ref = op_reference(config.get("typesafe_api_key_op_ref", ""))
        except ValueError:
            os.environ.pop("TYPESAFE_API_KEY", None)
            _state.jev_enabled = False
            logger.warning("Jev unavailable (typesafe_api_key_op_ref is malformed)")
    if _state.jev_enabled:
        if _state.jev_ref:
            os.environ.pop("TYPESAFE_API_KEY", None)
        if os.environ.get(_JEV_KEY_SOCKET_ENV) == "off":
            if _state.jev_ref:
                reason = "with typesafe_api_key_op_ref set"
            elif not valid_api_key(os.environ.get("TYPESAFE_API_KEY", "")):
                reason = "without typesafe_api_key_op_ref or a valid TYPESAFE_API_KEY"
            else:
                reason = ""
            if reason:
                _state.jev_lookup_disabled = True
                logger.warning(
                    "Jev unavailable for this process (%s=off %s: no key source)",
                    _JEV_KEY_SOCKET_ENV,
                    reason,
                )
    if _state.jev_enabled and not _state.jev_lookup_disabled:
        try:
            _state.jev_client, _state.jev_key_source = _jev_lookup(config)
            if _state.jev_key_source == _JEV_KEY_FROM_ENV:
                _state.jev_retry_at = time.monotonic() + _JEV_RETRY_SECONDS
        except _JEV_LOOKUP_ERRORS as exc:
            logger.warning("Jev unavailable (%s)", _lookup_failure(exc))
            _state.jev_retry_at = time.monotonic() + _JEV_RETRY_SECONDS

    try:
        db = open_vector_db(config["data_dir"])
        _state.vector_table = get_or_create_table(db)
        logger.info("Vector table initialized at %s/vectors", config["data_dir"])
    except Exception:
        logger.exception("Failed to initialize vector table — semantic search unavailable")
        _state.vector_table = None

    logger.info(
        "Hippo MCP server initialized (db=%s, embedding_model=%s, query_model=%s)",
        _state.db_path,
        _state.embedding_model or "<none>",
        _state.query_model or "<none>",
    )


@asynccontextmanager
async def _mcp_lifespan(_server):
    try:
        yield {}
    finally:
        await _close_jev_client()


mcp = _ObservedServer(
    "hippo",
    lifespan=_mcp_lifespan,
    instructions=(
        "Hippo is a local knowledge base capturing shell activity, agent sessions, "
        "and browser history. "
        "Use search_knowledge or search_hybrid to look up past work; hits are compact. "
        "Use get_lessons before work in a project: it returns recurring failures and the "
        "problems past sessions recorded. "
        "Use ask for a synthesized answer; it runs a local LLM and is the slowest tool. "
        "Use query_memory for current Claude auto-memory documents and "
        "query_memory_history for explicit revision history. "
        "Use search_events for raw event history. "
        "Use get_entities to explore the knowledge graph."
    ),
)


@mcp.tool(annotations=READ_ONLY)
@_query_priority
async def search_knowledge(
    query: str,
    mode: str = "hybrid",
    limit: int = 10,
    project: str = "",
    since: str = "",
    source: str = "",
    branch: str = "",
    category: str = "",
    include_excluded: bool = False,
) -> list[dict]:
    """Search the Hippo knowledge base for enriched knowledge nodes.

    Hits are compact: long fields are clipped and each evidence packet is reduced
    to its ``ref``. A final ``{"truncated": true}`` entry reports hits omitted to
    keep the result small. Use ``agent_query`` with mode ``evidence`` for full packets.

    Args:
        query: Search query text.
        mode: "hybrid" (RRF fusion of vector + FTS5 keyword search, default),
              "semantic" (pure vector similarity), or "lexical" (FTS5 BM25).
              Falls back to a SQL LIKE scan if vec0/FTS5 are unavailable.
        limit: Maximum number of results to return (default 10).
        project: Knowledge project scope; see docs/canonical-project-identity.md.
        since: Window like "24h", "7d", "30m". Empty means no time filter.
        source: Restrict to nodes linked to a specific source: "shell",
                "claude", "browser", "workflow", or "claude-auto-memory".
                Empty means all sources; an unrecognized source raises.
        branch: Exact match on git_branch of linked events/sessions.
        category: Auto-memory category filter (feedback, project, reference, user, index).
        include_excluded: Operator mode — include probe/diagnostic rows (default false).
    """
    include_excluded = include_excluded or include_excluded_from_env()
    limit = _clamp_limit(limit)
    _add(_tool_calls, tool="search_knowledge")
    t0 = time.monotonic()
    tracer = _get_tracer()
    span_ctx = (
        tracer.start_as_current_span(
            "mcp.search_knowledge",
            attributes={"hippo.query_length": len(query), "hippo.mode": mode},
        )
        if tracer
        else nullcontext()
    )
    with span_ctx:
        try:
            if query and mode in ("hybrid", "semantic", "lexical"):
                try:
                    results = await _retrieve_filtered(
                        query=query,
                        mode=mode,
                        limit=limit,
                        project=project,
                        since=since,
                        source=source,
                        branch=branch,
                        category=category,
                        include_excluded=include_excluded,
                    )
                    elapsed = time.monotonic() - t0
                    _hist(_tool_duration, elapsed * 1000, tool="search_knowledge")
                    _record_result("search_knowledge", len(results))
                    logger.info(
                        "search_knowledge completed: %d results in %.3fs (%s)",
                        len(results),
                        elapsed,
                        mode,
                    )
                    return _bounded(results, query)
                except Exception:
                    logger.exception("%s search failed, falling back to LIKE scan", mode)

            conn = _get_conn()
            try:
                results = search_knowledge_lexical(
                    conn,
                    query,
                    limit=limit,
                    project=project,
                    since=since,
                    source=source,
                    branch=branch,
                    category=category,
                    include_excluded=include_excluded,
                )
            finally:
                conn.close()

            elapsed = time.monotonic() - t0
            _hist(_tool_duration, elapsed * 1000, tool="search_knowledge")
            _record_result("search_knowledge", len(results))
            logger.info(
                "search_knowledge completed: %d results in %.3fs (lexical)",
                len(results),
                elapsed,
            )
            return _bounded(results, query)

        except Exception:
            _add(_tool_errors, tool="search_knowledge")
            logger.exception("search_knowledge failed")
            raise


@mcp.tool(annotations=READ_ONLY)
@_query_priority
async def ask(
    question: str,
    limit: int = 10,
    project: str = "",
    since: str = "",
    source: str = "",
    branch: str = "",
    include_excluded: bool = False,
) -> str:
    """Ask a question and get a synthesized answer from your knowledge base.

    Uses semantic search to find relevant knowledge nodes, then synthesizes
    a conversational answer using a local LLM. Returns the answer along
    with source references.

    Use this tool when you need to understand past activity, recall specific
    commands or decisions, or answer questions about work history. Synthesis
    takes about 10 to 60 seconds. For a lookup, ``search_knowledge`` and
    ``get_lessons`` are faster. If the inference server is down, the answer is
    replaced by raw notes from a keyword search.

    Args:
        question: The natural language question to answer.
        limit: Number of knowledge nodes to retrieve for context (default 10).
        project: Knowledge project scope; see docs/canonical-project-identity.md.
        since: Window like "24h", "7d". Empty means no time filter.
        source: Restrict to nodes linked to "shell", "claude", "browser",
                or "workflow". Empty means all sources.
        branch: Exact match on git_branch of linked events/sessions.
        include_excluded: Operator mode — include probe/diagnostic rows (default false).
    """
    include_excluded = include_excluded or include_excluded_from_env()
    limit = _clamp_limit(limit)
    _add(_tool_calls, tool="ask")
    t0 = time.monotonic()
    since_ms = _parse_since_ms(since) if since else None

    if not _state.inference_client or not _state.vector_table:
        _record_result("ask", 0, degraded=True)
        return "Error: Semantic search not available (inference client or vector store not initialized)"

    if not _state.query_model:
        _record_result("ask", 0, degraded=True)
        return "Error: No query model configured (set models.query in config.toml)"

    conn = _open_retrieval_conn()
    _retry_jev_lookup()
    try:
        with _leased_jev_client() as jev_client:
            result = await rag_ask(
                question=question,
                inference_client=_state.inference_client,
                vector_table=_state.vector_table,
                query_model=_state.query_model,
                embedding_model=_state.embedding_model,
                limit=limit,
                project=project or None,
                since=since_ms,
                source=source or None,
                branch=branch or None,
                include_excluded=include_excluded,
                conn=conn,
                jev_client=jev_client,
                env_fallback=False,
                capture_origin="mcp",
                decision_runner=_on_decision_loop,
            )
    except Exception:
        _add(_tool_errors, tool="ask")
        logger.exception("ask failed")
        raise
    finally:
        conn.close()

    elapsed = time.monotonic() - t0
    _hist(_tool_duration, elapsed * 1000, tool="ask")
    _record_result("ask", len(result.get("sources", [])), degraded=bool(result.get("degraded")))
    logger.info("ask completed in %.3fs", elapsed)

    return format_rag_response(result)


@mcp.tool(annotations=READ_ONLY)
@_query_priority
async def search_events(
    query: str = "",
    source: str = "all",
    since: str = "",
    project: str = "",
    branch: str = "",
    limit: int = 20,
) -> list[dict]:
    """Search raw events across shell commands, Claude sessions, and browser history.

    A long session summary is cut to the part that contains ``query``.

    Args:
        query: Text to search for in event content.
        source: Filter by source: "shell", "claude", "browser", or "all" (default).
        since: Time window like "24h", "7d", "30m". Empty means no time filter.
        project: Filter by project directory (substring match on cwd).
        branch: Exact-match git_branch filter (ignored for browser events).
        limit: Maximum number of results (default 20).
    """
    limit = _clamp_limit(limit)
    _add(_tool_calls, tool="search_events")
    t0 = time.monotonic()
    tracer = _get_tracer()
    span_ctx = (
        tracer.start_as_current_span(
            "mcp.search_events",
            attributes={"hippo.query_length": len(query), "hippo.mode": source},
        )
        if tracer
        else nullcontext()
    )
    with span_ctx:
        try:
            conn = _get_conn()
            try:
                results = search_events_impl(
                    conn,
                    query=query,
                    source=source,
                    since=since,
                    project=project,
                    branch=branch,
                    limit=limit,
                )
            finally:
                conn.close()

            elapsed = time.monotonic() - t0
            _hist(_tool_duration, elapsed * 1000, tool="search_events")
            _record_result("search_events", len(results))
            logger.info("search_events completed: %d results in %.3fs", len(results), elapsed)
            return _bounded(results, query)

        except Exception:
            _add(_tool_errors, tool="search_events")
            logger.exception("search_events failed")
            raise


@mcp.tool(annotations=READ_ONLY)
@_query_priority
async def get_entities(
    type: str = "",
    query: str = "",
    limit: int = 50,
    project: str = "",
    since: str = "",
) -> list[dict]:
    """List entities from the Hippo knowledge graph.

    Args:
        type: Filter by entity type: "project", "tool", "file", "domain", "concept", "service".
              Empty means all types.
        query: Filter entities whose name matches this substring.
        limit: Maximum number of results (default 50).
        project: Substring match on cwd/git_repo of co-occurring knowledge nodes.
        since: Window like "24h", "7d". Filters by entities.last_seen.
    """
    limit = _clamp_limit(limit)
    _add(_tool_calls, tool="get_entities")
    t0 = time.monotonic()
    tracer = _get_tracer()
    span_ctx = (
        tracer.start_as_current_span(
            "mcp.get_entities",
            attributes={"hippo.query_length": len(query), "hippo.mode": type},
        )
        if tracer
        else nullcontext()
    )
    with span_ctx:
        try:
            conn = _get_conn()
            try:
                results = get_entities_impl(
                    conn,
                    entity_type=type,
                    query=query,
                    limit=limit,
                    project=project,
                    since=since,
                )
            finally:
                conn.close()

            elapsed = time.monotonic() - t0
            _hist(_tool_duration, elapsed * 1000, tool="get_entities")
            _record_result("get_entities", len(results))
            logger.info("get_entities completed: %d results in %.3fs", len(results), elapsed)
            return results

        except Exception:
            _add(_tool_errors, tool="get_entities")
            logger.exception("get_entities failed")
            raise


@mcp.tool(annotations=READ_ONLY)
@_query_priority
async def get_ci_status(
    repo: str,
    sha: str | None = None,
    branch: str | None = None,
) -> dict:
    """Return the most recent CI workflow run for a repo, filtered by SHA or branch.

    Use this after a 'git push' to check whether CI passed. Returns structured
    job and annotation data — prefer over `ask` for known-shape queries.

    Args:
        repo: Repository in 'owner/repo' format.
        sha: Git commit SHA to look up.
        branch: Branch name (used when sha is not provided).
    """
    _add(_tool_calls, tool="get_ci_status")
    t0 = time.monotonic()
    tracer = _get_tracer()
    span_ctx = (
        tracer.start_as_current_span(
            "mcp.get_ci_status",
            attributes={"hippo.repo_present": bool(repo)},
        )
        if tracer
        else nullcontext()
    )
    with span_ctx:
        try:
            status = get_ci_status_impl(_state.db_path, repo=repo, sha=sha, branch=branch)
            result = dataclasses.asdict(status) if status else {}
            elapsed = time.monotonic() - t0
            _hist(_tool_duration, elapsed * 1000, tool="get_ci_status")
            _record_result("get_ci_status", int(status is not None))
            logger.info("get_ci_status completed: found=%s in %.3fs", status is not None, elapsed)
            return result
        except Exception:
            _add(_tool_errors, tool="get_ci_status")
            logger.exception("get_ci_status failed")
            raise


@mcp.tool(annotations=READ_ONLY)
@_query_priority
async def get_lessons(
    repo: str | None = None,
    path: str | None = None,
    tool: str | None = None,
    limit: int = 10,
    query: str | None = None,
) -> list[dict]:
    """Return lessons for a project: recurring failures and problems past sessions recorded.

    Call it before work in a project. With no arguments it returns lessons for
    the repository the MCP server was started in.

    Each lesson has a ``source``. ``ci`` and ``capture-alarm`` lessons recur
    (``occurrences``). ``session`` lessons are problems, with their resolution,
    that one past session recorded (``uuid`` is its knowledge node); ``ci-run``
    lessons are the same for one CI run.

    Args:
        repo: Project to scope to. Any spelling works: 'owner/repo', a bare name,
            or a checkout path. The owner is ignored.
        path: File or directory in the repository. Recurring lessons match when
            their directory contains it or lies under it.
        tool: Tool or technology name (e.g. 'ruff', 'sqlx', 'launchd').
        limit: Maximum number of results to return (default 10).
        query: Free-text topic, such as the change you plan to make.
    """
    limit = _clamp_limit(limit)
    _add(_tool_calls, tool="get_lessons")
    t0 = time.monotonic()
    tracer = _get_tracer()
    span_ctx = (
        tracer.start_as_current_span(
            "mcp.get_lessons",
            attributes={"hippo.repo_present": bool(repo)},
        )
        if tracer
        else nullcontext()
    )
    with span_ctx:
        try:
            tool = tool or None
            project, in_repo_path = repo, path or None
            if repo and repo.startswith("/") and (checkout := _checkout(Path(repo))):
                project = str(checkout[0])
            if path and path.startswith("/"):
                checkout = _checkout(Path(path))
                project = project or str(checkout[0] if checkout else path)
                inside = Path(path).relative_to(checkout[1]).as_posix() if checkout else "."
                in_repo_path = None if inside == "." else inside
            if not any((repo, path, tool, query)):
                project = _server_project()
            recurring = [
                {
                    "source": "capture-alarm"
                    if lesson.tool.startswith(("hippo-capture:", "hippo-watchdog"))
                    else "ci",
                    **dataclasses.asdict(lesson),
                }
                for lesson in get_lessons_impl(
                    _state.db_path, repo=project, path=in_repo_path, tool=tool, limit=limit
                )
                if not query or project or in_repo_path or tool
            ]
            topic = " ".join(part for part in (query, tool, in_repo_path) if part)
            session = await _session_lessons(project, topic, limit)
            recurring = recurring[: max(limit - len(session), (limit + 1) // 2)]
            result = recurring + session[: limit - len(recurring)]
            elapsed = time.monotonic() - t0
            _hist(_tool_duration, elapsed * 1000, tool="get_lessons")
            _record_result("get_lessons", len(result))
            logger.info("get_lessons completed: %d results in %.3fs", len(result), elapsed)
            return result
        except Exception:
            _add(_tool_errors, tool="get_lessons")
            logger.exception("get_lessons failed")
            raise


async def _session_lessons(project: str | None, topic: str, limit: int) -> list[dict]:
    if limit <= 0:
        return []
    try:
        hits = await _retrieve_filtered(
            query=topic,
            mode="hybrid" if topic else "recent",
            limit=min(limit * 3, MAX_LIMIT),
            project=project or "",
            since="",
            source="",
            branch="",
        )
    except Exception:
        logger.exception("session lessons lookup failed")
        return []
    lessons: list[dict] = []
    seen: set[str] = set()
    elsewhere: set[str] = set()
    mixed: set[str] = set()
    if project and hits:
        aliases = load_aliases()
        cwds = {hit.get("cwd") or "" for hit in hits}
        conn = _get_conn()
        try:
            evidence = directory_repos(conn, cwds)
            mixed = mixed_repository_nodes(
                conn,
                {hit.get("uuid", ""): hit.get("linked_event_ids") or [] for hit in hits},
                aliases,
            )
        finally:
            conn.close()
        elsewhere = {
            cwd for cwd in cwds if directory_in_project(project, (cwd,), evidence, aliases) is False
        }
    for hit in hits:
        cwd = hit.get("cwd") or ""
        if cwd in elsewhere or hit.get("uuid", "") in mixed:
            continue
        from_run = any(
            str(ref).startswith("workflow-") for ref in hit.get("linked_source_ids") or []
        )
        for problem in hit.get("problems_encountered") or []:
            key = " ".join(str(problem).lower().split())
            if key in seen:
                continue
            seen.add(key)
            lessons.append(
                {
                    "source": "ci-run" if from_run else "session",
                    "summary": _clip(str(problem), _SUMMARY_CAP),
                    "cwd": cwd,
                    "git_branch": hit.get("git_branch", ""),
                    "last_seen_at": hit.get("captured_at", 0),
                    "uuid": hit.get("uuid", ""),
                }
            )
    if topic and project and not lessons:
        return await _session_lessons(project, "", limit)
    return lessons[:limit]


@mcp.tool(annotations=READ_ONLY)
@_query_priority
async def get_agent_scorecard(
    agent: str = "",
    since: str = "",
    project: str = "",
    model: str = "",
) -> dict:
    """Return per-agent scorecards: usage, review findings, verdict rates, escapes, benchmarks.

    Aggregates only: no finding claim, source line, or verdict or escape note
    is returned. Every rate carries its denominator; a rate over fewer than 5
    judged findings has low_sample true.

    Args:
        agent: Registry agent name (Claude subagent type or review agent, e.g.
            'blind-reviewer'). Empty returns a scorecard for every agent seen.
        since: Window like '24h', '30d'. Empty means all time.
        project: Substring of the session cwd or project dir, or of the review
            repository slug or path.
        model: Exact model id or requested model alias.
    """
    _add(_tool_calls, tool="get_agent_scorecard")
    t0 = time.monotonic()
    try:
        conn = _get_conn()
        try:
            result = agent_scorecards(
                conn, agent, since_ms=parse_since(since), project=project, model=model
            )
        finally:
            conn.close()
        elapsed = time.monotonic() - t0
        count = len(result["scorecards"])
        _hist(_tool_duration, elapsed * 1000, tool="get_agent_scorecard")
        _record_result("get_agent_scorecard", count)
        logger.info("get_agent_scorecard completed: %d agents in %.3fs", count, elapsed)
        return result
    except Exception:
        _add(_tool_errors, tool="get_agent_scorecard")
        logger.exception("get_agent_scorecard failed")
        raise


def _result_to_dict(result) -> dict:
    return {
        "uuid": result.uuid,
        "score": result.score,
        "summary": result.summary,
        "embed_text": result.embed_text,
        "intent": result.intent,
        "commands_raw": result.commands_raw,
        "key_decisions": list(result.key_decisions),
        "problems_encountered": list(result.problems_encountered),
        "outcome": result.outcome,
        "tags": list(result.tags),
        "cwd": result.cwd,
        "git_branch": result.git_branch,
        "captured_at": result.captured_at,
        "design_decisions": list(result.design_decisions),
        "linked_event_ids": list(result.linked_event_ids),
        "linked_source_ids": list(result.linked_source_ids),
        "evidence": list(result.evidence),
        "confidence": dict(result.confidence) if result.confidence else {},
        **(
            {"controlled_topics": dict(result.controlled_topics)}
            if result.controlled_topics
            else {}
        ),
        **({"relevance": result.relevance} if result.relevance is not None else {}),
    }


async def _search_context(conn, query, query_vec, filters, *, mode, limit):
    from hippo_brain import retrieval
    from hippo_brain.rerank import rerank_results

    tuning = retrieval.get_tuning()
    enabled = tuning.rerank and mode != "recent" and limit > 0
    pool = min(tuning.rerank_pool, 30) if tuning.rerank_backend != "local" else tuning.rerank_pool
    results = retrieval.search(
        conn,
        query,
        query_vec,
        filters,
        mode=mode,
        limit=max(limit, pool) if enabled else limit,
    )
    capture_query(query, results, filters=filters, origin="mcp")
    diagnostics = {}
    if enabled:
        tail = results[30:] if tuning.rerank_backend != "local" else []
        if tuning.rerank_backend == "jev":
            _retry_jev_lookup()
        with _leased_jev_client() as jev_client:
            decision = rerank_results(
                _state.inference_client,
                _state.query_model,
                query,
                results[:30] if tuning.rerank_backend != "local" else results,
                min(limit, 30) if tuning.rerank_backend != "local" else limit,
                backend=tuning.rerank_backend,
                adaptive=tuning.rerank_adaptive,
                deadline_ms=tuning.decision_deadline_ms,
                conn=conn,
                effective_filters=filters,
                jev_client=jev_client,
                env_fallback=False,
                diagnostics=diagnostics,
                recipe=tuning.rerank_recipe,
            )
            results = await (
                _on_decision_loop(decision) if tuning.rerank_backend != "local" else decision
            )
        results = (results + tail)[:limit]
        if diagnostics:
            capture_decision(diagnostics, origin="mcp")
    return results, {
        "rerank_enabled": enabled,
        "backend": tuning.rerank_backend if enabled else None,
        "fallback_reason": diagnostics.get("fallback_reason"),
        "fallback_cause": diagnostics.get("fallback_cause"),
        "stop_reason": diagnostics.get("stop_reason"),
        "effect": diagnostics.get("effect"),
    }


async def _retrieve_filtered(
    *,
    query: str,
    mode: str,
    limit: int,
    project: str,
    since: str,
    source: str,
    branch: str,
    category: str = "",
    entity: str = "",
    include_excluded: bool = False,
) -> list[dict]:
    from hippo_brain import retrieval as _retrieval

    since_ms = _parse_since_ms(since)
    filters = _retrieval.Filters(
        project=project or None,
        since_ms=since_ms or None,
        source=source or None,
        branch=branch or None,
        entity=entity or None,
        memory_category=category or None,
        include_excluded=include_excluded or include_excluded_from_env(),
    )

    query_vec = None
    if mode in ("hybrid", "semantic") and _state.inference_client and query:
        try:
            vecs = await _state.inference_client.embed([query], model=_state.embedding_model)
            query_vec = _pad_or_truncate(vecs[0], EMBED_DIM)
        except Exception:
            logger.exception("query embedding failed in _retrieve_filtered")

    with timed_stage("conn_open", mode=mode):
        conn = _open_retrieval_conn()
    try:
        try:
            results, _ = await _search_context(
                conn, query, query_vec, filters, mode=mode, limit=limit
            )
            return [_result_to_dict(r) for r in results]
        except Exception:
            logger.exception("retrieval.search failed; falling back to lexical SQL")
            results = search_knowledge_lexical(
                conn,
                query,
                limit=limit,
                project=project,
                since=since,
                source=source,
                branch=branch,
                category=category,
                include_excluded=filters.include_excluded,
            )
            capture_query(query, results, filters=filters, origin="mcp")
            return results
    finally:
        conn.close()


def _parse_since_ms(since: str) -> int:
    from hippo_brain.mcp_queries import parse_since

    return parse_since(since)


def _open_retrieval_conn() -> sqlite3.Connection:
    try:
        from hippo_brain.vector_store import open_conn

        conn = open_conn(_state.db_path, check_same_thread=False)
    except ImportError:
        return _get_conn()
    require_accepted_schema(conn)
    return conn


@mcp.tool(annotations=READ_ONLY)
@_query_priority
async def search_hybrid(
    query: str,
    mode: str = "hybrid",
    limit: int = 10,
    project: str = "",
    since: str = "",
    source: str = "",
    branch: str = "",
    entity: str = "",
) -> list[dict]:
    """Hybrid retrieval over the knowledge base — no synthesis.

    Returns compact hits (uuid, score, summary, intent, outcome, tags, cwd,
    git_branch, captured_at, key_decisions, problems_encountered,
    design_decisions, evidence refs, confidence level). Long fields are clipped.
    A final ``{"truncated": true}`` entry reports hits omitted to keep the result
    small. Use ``agent_query`` with mode ``evidence`` for full evidence packets.

    Args:
        query: Natural language query.
        mode: "hybrid" (default), "semantic", "lexical", or "recent".
        limit: Maximum number of results (default 10).
        project: Knowledge project scope; see docs/canonical-project-identity.md.
        since: Window like "24h", "7d". Empty means no time filter.
        source: "shell" | "claude" | "browser" | "workflow" | "" (all).
        branch: Exact-match git_branch filter.
        entity: Canonical entity name to require among linked entities.
    """
    limit = _clamp_limit(limit)
    _add(_tool_calls, tool="search_hybrid")
    t0 = time.monotonic()
    try:
        results = await _retrieve_filtered(
            query=query,
            mode=mode,
            limit=limit,
            project=project,
            since=since,
            source=source,
            branch=branch,
            entity=entity,
        )
        elapsed = time.monotonic() - t0
        _hist(_tool_duration, elapsed * 1000, tool="search_hybrid")
        _record_result("search_hybrid", len(results))
        logger.info("search_hybrid completed: %d results in %.3fs", len(results), elapsed)
        return _bounded(results, query)
    except Exception:
        _add(_tool_errors, tool="search_hybrid")
        logger.exception("search_hybrid failed")
        raise


@mcp.tool(annotations=READ_ONLY)
@_query_priority
async def get_context(
    query: str,
    limit: int = 5,
    project: str = "",
    since: str = "",
    source: str = "",
) -> str:
    """Return a Markdown context block ready to paste into an agent prompt.

    Performs a hybrid retrieval and renders the top hits as a numbered list
    with summary, outcome, cwd, branch, captured-at timestamp, and uuid.
    Embed text is truncated per-hit to keep the block prompt-friendly.

    Args:
        query: Natural language query.
        limit: Maximum number of sources to embed (default 5).
        project: Knowledge project scope; see docs/canonical-project-identity.md.
        since: Window like "24h", "7d". Empty means no time filter.
        source: "shell" | "claude" | "browser" | "workflow" | "" (all).
    """
    limit = _clamp_limit(limit)
    _add(_tool_calls, tool="get_context")
    t0 = time.monotonic()
    try:
        results = await _retrieve_filtered(
            query=query,
            mode="hybrid",
            limit=limit,
            project=project,
            since=since,
            source=source,
            branch="",
        )
        block = format_context_block(query, results)
        elapsed = time.monotonic() - t0
        _hist(_tool_duration, elapsed * 1000, tool="get_context")
        _record_result("get_context", len(results))
        logger.info("get_context completed: %d sources in %.3fs", len(results), elapsed)
        return block
    except Exception:
        _add(_tool_errors, tool="get_context")
        logger.exception("get_context failed")
        raise


@mcp.tool(annotations=READ_ONLY, structured_output=True)
@_query_priority
async def agent_query(
    query: str,
    mode: str = "known",
    limit: int = 10,
    project: str = "",
    since: str = "",
    source: str = "",
    branch: str = "",
    include_excluded: bool = False,
) -> dict[str, Any]:
    """Compact agent query — concise answer plus evidence packets.

    Modes:
    - ``known``: what Hippo knows about the topic (default)
    - ``evidence``: answer summarizes evidence packet counts; hits carry full packets
    - ``recent``: recent knowledge around the topic
    - ``decisions``: nodes with documented design decisions
    - ``decision_evidence``: matching question/answer fields from captured user-role wrappers
      on cited Codex segments. Authorship, approval and current applicability are unverified.

    Returns bounded extracted notes: summary, key decisions, prior failures,
    design decisions and source excerpts. Hits are dropped from the end, and
    ``truncated`` is set, when the response would exceed the result size limit;
    lower ``limit`` to read the packets of fewer hits. Answers and counts describe only
    returned hits. Omitted conflict details retain a warning, not unsupported claim text.
    If no whole evidence packet fits, the response abstains. Verify notes against cited evidence;
    ranking is not factual confidence. Refine with search_knowledge or
    search_hybrid when the first lookup lacks the needed fact.
    """
    limit = _clamp_limit(limit)
    labels = {"mode": mode if mode in AGENT_QUERY_MODES else "invalid"}
    _add(_tool_calls, tool="agent_query", **labels)
    t0 = time.monotonic()
    req = AgentQueryRequest(
        query=query,
        mode=mode,
        source=source,
        since=since,
        project=project,
        branch=branch,
        limit=limit,
        include_excluded=include_excluded or include_excluded_from_env(),
    )
    try:
        filters, fetch_limit = agent_query_parameters(req)
    except ValueError as exc:
        _add(_tool_errors, tool="agent_query", **labels)
        _record_result("agent_query", 0, degraded=True, **labels)
        return {"error": str(exc)}

    query_vec = None
    if mode != "decision_evidence" and _state.inference_client and query:
        try:
            vecs = await _state.inference_client.embed([query], model=_state.embedding_model)
            query_vec = _pad_or_truncate(vecs[0], EMBED_DIM)
        except Exception:
            logger.exception("query embedding failed in agent_query")

    retrieval_mode = "recent" if req.mode == "recent" else "hybrid"
    with timed_stage("conn_open", mode=retrieval_mode):
        conn = _open_retrieval_conn()
    try:
        try:
            if mode == "decision_evidence":
                result = run_agent_query(conn, req)
            else:
                results, diagnostics = await _search_context(
                    conn,
                    query,
                    query_vec,
                    filters,
                    mode=retrieval_mode,
                    limit=fetch_limit,
                )
                result = run_agent_query(conn, req, query_vec, results=results)
                result["retrieval"] = diagnostics
            while _size(result) > RESULT_BUDGET_CHARS:
                hits = result.get("hits", [])
                if not hits:
                    raise ValueError("agent_query metadata exceeds the response budget")
                if len(hits) > 1 or mode == "decision_evidence":
                    kept = hits[:-1]
                else:
                    kept = _fit(hits, RESULT_BUDGET_CHARS - _size({**result, "hits": []}))
                    if kept == hits or (hits[0].get("evidence") and not kept[0].get("evidence")):
                        kept = []
                result["hits"], result["truncated"] = kept, True
                if mode == "decision_evidence":
                    if not kept:
                        result["answer"] = OVER_BUDGET
                else:
                    refresh_agent_query_response(result)
        except ValueError as exc:
            _add(_tool_errors, tool="agent_query", **labels)
            _record_result("agent_query", 0, degraded=True, **labels)
            return {"error": str(exc)}
    finally:
        conn.close()

    elapsed = time.monotonic() - t0
    _hist(_tool_duration, elapsed * 1000, tool="agent_query", **labels)
    _record_result("agent_query", len(result.get("hits", [])), **labels)
    logger.info("agent_query completed in %.3fs", elapsed)
    return result


@mcp.tool(annotations=READ_ONLY)
@_query_priority
async def query_memory(
    query: str = "",
    repository: str = "",
    category: str = "",
    logical_path: str = "",
    document_uuid: str = "",
    since: str = "",
    limit: int = 20,
    offset: int = 0,
    include_non_queryable: bool = False,
    include_source_path: bool = False,
) -> dict:
    """Query current Claude auto-memory documents (projected chunks only by default).

    Returns bounded provenance-rich chunks. Use ``query_memory_history`` for
    explicit prior revisions. Local ``source_path`` is omitted unless
    ``include_source_path=true`` (diagnostics only).
    """
    limit = resolve_limit(limit)
    _add(_tool_calls, tool="query_memory")
    t0 = time.monotonic()
    req = MemoryQueryRequest(
        query=query,
        repository=repository,
        category=category,
        logical_path=logical_path,
        document_uuid=document_uuid,
        since=since,
        limit=limit,
        offset=offset,
        include_non_queryable=include_non_queryable,
        include_source_path=include_source_path,
    )
    conn = _open_retrieval_conn()
    try:
        try:
            result = query_memory_current(conn, req)
        except ValueError as exc:
            _add(_tool_errors, tool="query_memory")
            _record_result("query_memory", 0, degraded=True)
            return {"error": str(exc)}
    finally:
        conn.close()
    elapsed = time.monotonic() - t0
    _hist(_tool_duration, elapsed * 1000, tool="query_memory")
    _record_result("query_memory", len(result["results"]))
    logger.info("query_memory completed: %d results in %.3fs", len(result["results"]), elapsed)
    return result


@mcp.tool(annotations=READ_ONLY)
@_query_priority
async def query_memory_history(
    repository: str = "",
    logical_path: str = "",
    document_uuid: str = "",
    limit: int = 50,
    include_source_path: bool = False,
) -> dict:
    """Return bounded revision history for one auto-memory document.

    Requires ``document_uuid`` or both ``repository`` and ``logical_path``.
    History never mixes into ``query_memory`` current results.
    """
    limit = resolve_limit(limit, default=50)
    _add(_tool_calls, tool="query_memory_history")
    t0 = time.monotonic()
    if not document_uuid and not (repository and logical_path):
        _record_result("query_memory_history", 0, degraded=True)
        return {
            "error": "document_uuid or repository+logical_path is required for history",
        }
    conn = _open_retrieval_conn()
    try:
        try:
            result = run_memory_history_query(
                conn,
                repository=repository,
                logical_path=logical_path,
                document_uuid=document_uuid,
                limit=limit,
                include_source_path=include_source_path,
            )
        except ValueError as exc:
            _add(_tool_errors, tool="query_memory_history")
            _record_result("query_memory_history", 0, degraded=True)
            return {"error": str(exc)}
    finally:
        conn.close()
    elapsed = time.monotonic() - t0
    _hist(_tool_duration, elapsed * 1000, tool="query_memory_history")
    _record_result("query_memory_history", len(result["results"]))
    logger.info(
        "query_memory_history completed: %d revisions in %.3fs",
        len(result["results"]),
        elapsed,
    )
    return result


@mcp.tool(annotations=READ_ONLY)
@_query_priority
async def list_projects(limit: int = 50) -> list[dict]:
    """Return distinct projects (git_repo + cwd_root) seen in the knowledge base.

    Ordered by most recent activity first. Use this for discovery before
    filtering other tools by ``project``.

    Args:
        limit: Maximum number of projects to return (default 50).
    """
    limit = _clamp_limit(limit)
    _add(_tool_calls, tool="list_projects")
    t0 = time.monotonic()
    logger.info("list_projects called: limit=%d", limit)

    try:
        conn = _get_conn()
        try:
            results = list_projects_impl(conn, limit=limit)
        finally:
            conn.close()
        elapsed = time.monotonic() - t0
        _hist(_tool_duration, elapsed * 1000, tool="list_projects")
        _record_result("list_projects", len(results))
        logger.info("list_projects completed: %d results in %.3fs", len(results), elapsed)
        return results
    except Exception:
        _add(_tool_errors, tool="list_projects")
        logger.exception("list_projects failed")
        raise


def main() -> None:
    """Entry point for the hippo-mcp script."""
    import argparse

    from hippo_brain import _load_runtime_settings, _secure_data_dir
    from hippo_brain.telemetry import init_telemetry

    parser = argparse.ArgumentParser(
        prog="hippo-mcp",
        description=(
            "Hippo MCP server — exposes ask / search_knowledge / search_events "
            "/ get_entities tools over stdio. Intended to be spawned by an MCP "
            "client (e.g., Claude Code, Claude Desktop). Reads the hippo config "
            "from ~/.config/hippo/config.toml and the SQLite DB from "
            "~/.local/share/hippo/hippo.db."
        ),
        epilog=(
            "This server communicates over stdio (newline-delimited JSON-RPC). "
            "Running it interactively in a terminal will appear to hang — the "
            "process is waiting for MCP messages on stdin."
        ),
    )
    parser.parse_args()

    settings = _load_runtime_settings()
    _secure_data_dir(settings["data_dir"])
    otel_endpoint = settings.get("telemetry_endpoint", "").replace(":4317", ":4318")
    otel_shutdown = init_telemetry("hippo-mcp", endpoint=otel_endpoint)
    _init_telemetry_instruments()

    _init_state()
    try:
        mcp.run(transport="stdio")
    finally:
        if otel_shutdown:
            otel_shutdown()


if __name__ == "__main__":
    main()
