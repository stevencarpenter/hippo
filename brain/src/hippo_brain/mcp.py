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

from hippo_brain import _default_config_path, _storage_data_dir
from hippo_brain.agent_query import AgentQueryRequest, agent_query_parameters, run_agent_query
from hippo_brain.client import InferenceClient
from hippo_brain.decision_capture import capture_decision, capture_query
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
    """Create MCP metric instruments against the live MeterProvider.

    Must be called from main() after init_telemetry() has replaced the global
    MeterProvider. Mutates the module-level globals so all tool handlers
    pick up real instruments transparently.
    """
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
        description="Lookup outcomes by tool (hit, empty, or degraded)",
    )
    _result_count = meter.create_histogram(
        "hippo.brain.mcp.result_count", description="Results or sources returned by a lookup"
    )


def _record_result(tool: str, count: int, *, degraded: bool = False) -> None:
    outcome = "degraded" if degraded else "hit" if count else "empty"
    _add(_result_outcomes, tool=tool, outcome=outcome)
    _hist(_result_count, count, tool=tool)


def _load_config() -> dict:
    """Load Hippo config from the XDG config directory, falling back to HOME.

    Returns a dict with db_path, data_dir, inference_base_url, embedding_model, query_model.
    """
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
        "typesafe_api_key_op_ref": config.get("brain", {}).get("typesafe_api_key_op_ref", ""),
    }


@dataclass
class _ServerState:
    """Holds initialized resources for the MCP server."""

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
    # SHA-256 of keys Jev rejected (never the keys) to the monotonic time their refusal ends,
    # oldest first, so later reads refuse them until then.
    jev_rejected_fingerprints: dict[str, float] = dataclasses.field(default_factory=dict)
    # Fingerprints whose current rejection record was warned about as "rejected before": always
    # keys of jev_rejected_fingerprints, and cleared when the key is recorded again.
    jev_rejection_warned: set[str] = dataclasses.field(default_factory=set)
    # Fingerprints of keys Jev rejected that wait for a key refresh, oldest first, each mapped to
    # the source of the client that held the key ("brain" or "env"; "brain" wins when both did).
    # A 401 or 403 sets one, and a lookup that refuses a rejected key the brain serves sets a
    # "brain" one. A key the brain serves ends every entry, whether the lookup installs
    # it or keeps the client that holds it. A TYPESAFE_API_KEY key ends only "env" entries: an
    # install of it ends them all, and keeping the same env client ends its own entry (with
    # HIPPO_JEV_KEY_SOCKET=off, every "env" entry). It never ends a "brain" entry, and a lookup
    # never installs it while its own fingerprint has one. This survives the rejection record's
    # expiry, so a key the brain rotated while the process was idle is fetched before the old key
    # is used again.
    jev_refresh_pending: dict[str, str] = dataclasses.field(default_factory=dict)
    # HIPPO_JEV_KEY_SOCKET=off with a reference, or with neither a reference nor a valid
    # TYPESAFE_API_KEY: no key source exists for the process lifetime, so no background lookup
    # runs.
    jev_lookup_disabled: bool = False
    # A background key lookup is running. Set and cleared under _jev_lock, so at most one lookup
    # runs at a time; it is cleared when the lookup ends, also on an exception. A lookup that runs
    # longer than _JEV_LOOKUP_STALE_SECONDS no longer blocks a new one: once the new lookup's
    # thread has started, jev_lookup_owner names it, and only the owner clears the flag or acts
    # on its result. A new lookup whose thread does not start leaves the old one its ownership.
    jev_lookup_running: bool = False
    jev_lookup_started: float = 0.0
    jev_lookup_owner: object | None = None
    classification_enabled: bool = False


_state = _ServerState()
_JEV_LOOKUP_ERRORS = (OSError, ValueError, RuntimeError)
_JEV_RETRY_SECONDS = 30.0
# A lookup still running after this long (a hung socket read, say) no longer blocks a new one.
_JEV_LOOKUP_STALE_SECONDS = 60.0
_lookup_clock = time.monotonic
_JEV_KEY_FROM_BRAIN = "brain"
_JEV_KEY_FROM_ENV = "env"
# Enough for a few rotations; the oldest fingerprint is forgotten first.
_JEV_REJECTED_MAX = 8
# A rejected key is refused for this long after its last recorded 401 or 403.
_JEV_REJECTED_SECONDS = 600.0
# HIPPO_JEV_KEY_SOCKET=off turns off every brain socket read, at startup and in each retry. The
# bench harness sets it so an isolated replay can never read the live brain's key.
_JEV_KEY_SOCKET_ENV = "HIPPO_JEV_KEY_SOCKET"
# HIPPO_JEV_RERANK=off turns off Jev reranking for the process: no key lookup, no socket read and
# no use of TYPESAFE_API_KEY, as when the config does not rerank with Jev. Replays set it, so a key
# that a launcher loads later (uv run --env-file) is ignored.
_JEV_RERANK_ENV = "HIPPO_JEV_RERANK"
_rejection_clock = time.monotonic
_jev_lock = threading.Lock()
_jev_lookup_thread: threading.Thread | None = None
# Decisions in flight per client (by id), and replaced clients waiting for theirs to finish.
_jev_leases: dict[int, int] = {}
_jev_retired: dict[int, object] = {}
# The key source of each deferred client in _jev_retired, so a late 401 or 403 on it records the
# source of the client that held the key.
_jev_retired_sources: dict[int, str] = {}
_decision_loop: asyncio.AbstractEventLoop | None = None


def _on_decision_loop(coro: Coroutine[Any, Any, Any]) -> "asyncio.Future[Any]":
    """Run a Jev decision on a private loop.

    Tool handlers run synchronous SQLite on the server loop. A decision awaiting
    there could not observe its response or its deadline while another call held
    the loop, so on-time answers were discarded as timeouts.
    """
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
    """Call with _jev_lock held. A missing client, an inherited-key client, or a client whose key
    has an unexpired rejection record all need the brain's key.

    The record, not the client's auth_rejected flag, decides: a 200 that arrives after a 401 on
    the same client clears the flag but not the record. A pending refresh of the installed
    client's key (jev_refresh_pending) also needs a lookup after the record expired. A pending
    refresh of another key does not: a late 401 or 403 on a client that a lookup already retired
    keeps the record of its key, so that key is not installed again, but schedules no lookup for
    a working replacement. With HIPPO_JEV_KEY_SOCKET=off a lookup can only give the same
    environment key, so only a missing client, a rejected one, or one whose refresh is pending
    needs a lookup.
    """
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
    """Yield the current client; a replacement closes it only after every lease ends.

    Yield None while the installed client's key has an unexpired rejection record, so a new
    decision falls back with no_credentials and sends no request with that key. The record alone
    decides: a later 200 on the same client clears auth_rejected but cannot lease the key again.
    A lookup within _JEV_RETRY_SECONDS cannot replace or drop that client yet. Leases taken before
    the rejection finish on the client. After the record expires, the client is leased again only
    when no refresh of its key is pending: a lookup must first install a client or confirm this
    client's key (see jev_refresh_pending in _ServerState).
    """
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
    """Call with _jev_lock held. Return the client when it can close now, else defer it with the
    key source it was installed under."""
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
    """SHA-256 of a key, or "" for no key. The key itself is never stored."""
    if not isinstance(key, str) or not key:
        return ""
    return hashlib.sha256(key.encode("utf-8", "surrogatepass")).hexdigest()


def _key_fingerprint(client) -> str:
    """SHA-256 of a client's key, or "" when it has none."""
    return _fingerprint(getattr(client, "_api_key", None))


def _rejected_fingerprints(state) -> dict[str, float]:
    """Call with _jev_lock held. Unexpired rejected fingerprints to their expiry, oldest first."""
    rejected = getattr(state, "jev_rejected_fingerprints", None)
    if rejected is None:
        rejected = state.jev_rejected_fingerprints = {}
    now = _rejection_clock()
    for fingerprint in [fp for fp, expiry in rejected.items() if expiry <= now]:
        del rejected[fingerprint]
    _rejection_warned(state).intersection_update(rejected)
    return rejected


def _rejection_warned(state) -> set[str]:
    """Call with _jev_lock held. Rejected fingerprints whose current record was warned about."""
    warned = getattr(state, "jev_rejection_warned", None)
    if warned is None:
        warned = state.jev_rejection_warned = set()
    return warned


def _record_rejected(state, fingerprint: str) -> None:
    """Call with _jev_lock held. Refuse this key fingerprint for _JEV_REJECTED_SECONDS from now."""
    if not fingerprint:
        return
    rejected = _rejected_fingerprints(state)
    rejected.pop(fingerprint, None)
    rejected[fingerprint] = _rejection_clock() + _JEV_REJECTED_SECONDS
    # A new record: the next lookup that refuses this key warns again.
    _rejection_warned(state).discard(fingerprint)
    while len(rejected) > _JEV_REJECTED_MAX:
        del rejected[next(iter(rejected))]
    _rejection_warned(state).intersection_update(rejected)


def _refresh_pending(state) -> dict[str, str]:
    """Call with _jev_lock held. Fingerprints of rejected keys that wait for a key refresh, each
    mapped to the source of the client that held the key."""
    pending = getattr(state, "jev_refresh_pending", None)
    if pending is None:
        pending = state.jev_refresh_pending = {}
    return pending


def _is_refresh_pending_key(state, client) -> bool:
    """Call with _jev_lock held. True when this client's key waits for a refresh."""
    fingerprint = _key_fingerprint(client)
    return bool(fingerprint) and any(
        hmac.compare_digest(fingerprint, pending) for pending in _refresh_pending(state)
    )


def _pending_source(state, fingerprint: str) -> str:
    """Call with _jev_lock held. The source of this fingerprint's pending refresh, or "" for none."""
    if not fingerprint:
        return ""
    for pending, source in _refresh_pending(state).items():
        if hmac.compare_digest(fingerprint, pending):
            return source
    return ""


def _end_env_refreshes(state) -> None:
    """Call with _jev_lock held. End the pending refreshes of keys only env clients held."""
    pending = _refresh_pending(state)
    for fingerprint in [fp for fp, source in pending.items() if source != _JEV_KEY_FROM_BRAIN]:
        del pending[fingerprint]


def _held_key_source(state, fingerprint: str) -> str:
    """Call with _jev_lock held. "brain" when a brain-sourced client holds this key: the installed
    client, or a replaced one that still finishes a decision. Otherwise "env"."""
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
    """Call with _jev_lock held. A lookup must serve a key before this key is leased again. Only a
    key the brain serves ends a "brain" entry, so an "env" mark never downgrades one."""
    if not fingerprint:
        return
    pending = _refresh_pending(state)
    if pending.pop(fingerprint, None) == _JEV_KEY_FROM_BRAIN:
        source = _JEV_KEY_FROM_BRAIN
    pending[fingerprint] = source
    while len(pending) > _JEV_REJECTED_MAX:
        del pending[next(iter(pending))]


class _RejectionRecorder:
    """The on_auth_rejected callback for a client with this key and key source.

    The client calls it on each 401 or 403 when the response arrives, so a later success on the
    same client cannot hide the rejection, and an old auth_rejected flag is never sampled again.
    The refresh it marks takes the stronger of its source and _held_key_source ("brain" ranks
    highest), so a late 401 on a brain client whose leases all ended still waits for a key the
    brain serves. The source is read and changed under _jev_lock: a lookup that relabels an env
    client to "brain" also sets it here (_promote_key_source). It holds only the fingerprint,
    never the key.
    """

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
    """The on_auth_rejected callback for a client with this key and key source."""
    return _RejectionRecorder(key, source)


def _promote_key_source(client) -> None:
    """Call with _jev_lock held. The brain serves this client's key: a later 401 or 403 on it,
    also after a lookup retired it and its last lease ended, marks a "brain" refresh."""
    recorder = getattr(client, "_on_auth_rejected", None)
    if isinstance(recorder, _RejectionRecorder):
        recorder.source = _JEV_KEY_FROM_BRAIN


def _new_jev_client(key: str, source: str = ""):
    """A JevClient whose 401 and 403 responses record its key fingerprint, with the key source it
    was created for, as they arrive."""
    from hippo_brain.jev import JevClient

    return JevClient(key, on_auth_rejected=_rejection_recorder(key, source))


def _is_rejected_key(state, client) -> bool:
    """Call with _jev_lock held. True when Jev rejected this client's key and it has not expired."""
    fingerprint = _key_fingerprint(client)
    return bool(fingerprint) and any(
        hmac.compare_digest(fingerprint, rejected) for rejected in _rejected_fingerprints(state)
    )


def _lookup_failure(exc: BaseException) -> str:
    """Name a lookup failure. JevUnavailable messages say why and never hold the key."""
    from hippo_brain.jev import JevUnavailable

    if isinstance(exc, JevUnavailable):
        return f"{type(exc).__name__}: {exc}"
    return type(exc).__name__


def _retry_jev_lookup() -> threading.Thread | None:
    """Fetch the brain's key in the background; the current decision keeps the current client."""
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
        """Call with _jev_lock held. False once a newer lookup replaced this stale one."""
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
                # Check ownership and detach in one locked section, so a newer lookup that starts
                # after the check cannot lose its client to this one.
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
                # The installed client changed while this lookup ran, or a newer lookup replaced
                # this stale one: its result was for the client it started with, so it neither
                # installs nor drops anything.
                superseded = current is not looked_up_for or not owns_lookup()
                # Jev rejected this key within _JEV_REJECTED_SECONDS, from the environment or the
                # brain: do not install it, even when no client is installed. Each 401 or 403
                # records the key when it arrives (_rejection_recorder); this lookup records
                # nothing. Nothing removes the record before it expires.
                rejected_again = _is_rejected_key(state, fresh)
                # A brain-sourced client held this key and Jev rejected it: only a key the brain
                # serves ends that refresh, so TYPESAFE_API_KEY never installs or confirms it.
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
                    # An inherited key replaces a current client only while Jev's rejection of
                    # the current key is recorded, or its refresh is still pending.
                    keep_current = not (
                        _is_rejected_key(state, current) or _is_refresh_pending_key(state, current)
                    )
                ended_refresh = False
                if not keep_current and _same_key(current, fresh):
                    # The same key, which Jev has not rejected: keep the client and its cooldown.
                    keep_current = True
                    refresh_was_pending = _is_refresh_pending_key(state, current)
                    env_client_confirmed = (
                        source == _JEV_KEY_FROM_ENV and state.jev_key_source == _JEV_KEY_FROM_ENV
                    )
                    # Relabel only env to brain, when the brain served the key. A brain client
                    # keeps its label when the key came from TYPESAFE_API_KEY after a failed
                    # socket read, so its pending refresh ends only when the brain serves a key.
                    if source == _JEV_KEY_FROM_BRAIN:
                        state.jev_key_source = source
                        _promote_key_source(current)
                    # A key the brain served ends every pending refresh. With the socket off,
                    # the environment is the only key source, so its key ends the "env" ones.
                    if source == _JEV_KEY_FROM_BRAIN:
                        _refresh_pending(state).clear()
                    elif os.environ.get(_JEV_KEY_SOCKET_ENV) == "off":
                        _end_env_refreshes(state)
                    elif env_client_confirmed:
                        # The socket serves no key and the env client's record has expired: the
                        # environment is the only key source, so the env key ends its own "env"
                        # refresh. A brain client still waits for a key the brain serves, and a
                        # brain key on a later lookup still replaces this client.
                        fingerprint = _key_fingerprint(current)
                        if _pending_source(state, fingerprint) == _JEV_KEY_FROM_ENV:
                            _refresh_pending(state).pop(fingerprint, None)
                    # The kept client's key is leased again: the lookup recovered Jev.
                    ended_refresh = refresh_was_pending and not _is_refresh_pending_key(
                        state, current
                    )
                if not keep_current:
                    # The new key confirms every refresh when the brain served it, and only the
                    # "env" ones when it came from TYPESAFE_API_KEY.
                    if source == _JEV_KEY_FROM_BRAIN:
                        _refresh_pending(state).clear()
                    else:
                        _end_env_refreshes(state)
                    old_source = state.jev_key_source
                    old, state.jev_client, state.jev_key_source = current, fresh, source
                    # Clear fresh first: if retiring raises, the handler must not close the
                    # client that is now installed.
                    fresh = None
                    old = _retire_jev_client(old, old_source)
                first_refusal = dropped = None
                if rejected_again and not superseded:
                    if source == _JEV_KEY_FROM_BRAIN and same_generation:
                        # The brain still serves this rejected key: only a key the brain serves
                        # ends its refresh, so TYPESAFE_API_KEY cannot confirm it after the record
                        # expires, also when installing another key ended its earlier refresh.
                        # The record keeps its expiry: only a 401 or 403 records the key.
                        _mark_refresh_pending(state, _key_fingerprint(fresh), _JEV_KEY_FROM_BRAIN)
                    if current is None:
                        first_refusal = _note_rejected_before(state, _key_fingerprint(fresh))
                    # The brain serves a key, so an env client no longer stands in either: Jev is
                    # unavailable until the brain serves another key, or until the record has
                    # expired and a read serves a usable key.
                    # Detach it in this locked section, so no lease takes it after the check.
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
                        # The installed client waits for a refresh and the lookup refused an
                        # older rejected key: warn once per record that Jev stays unavailable.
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
            # The next retry still starts after _JEV_RETRY_SECONDS; nothing waits on this thread.
            logger.error("Jev key lookup failed (%s)", type(exc).__name__, exc_info=True)
            _discard_jev_client(fresh)

    not_started: Exception | None = None
    with _jev_lock:
        # One lookup at a time: a second one could act on a client the first one replaces. A
        # stale one is superseded: it neither clears the flag nor acts on its result.
        now = _lookup_clock()
        stale = getattr(state, "jev_lookup_running", False)
        if stale and now - getattr(state, "jev_lookup_started", now) <= _JEV_LOOKUP_STALE_SECONDS:
            return None
        if not _jev_needs_lookup(state):
            return None
        looked_up_for = state.jev_client
        generation = state.jev_generation
        config = {"typesafe_api_key_op_ref": state.jev_ref, "data_dir": state.data_dir}
        # The retry deadline applies also when the thread does not start.
        state.jev_retry_at = time.monotonic() + _JEV_RETRY_SECONDS
        # Build and start the thread before it takes ownership, so a stale lookup keeps its
        # ownership when either step raises. The thread reads its ownership only under _jev_lock,
        # which this section holds until the transfer.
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
        # Keep the current client, any running lookup's ownership and the retry deadline; this
        # query goes on without a new lookup.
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
    """Call with _jev_lock held. True when this refusal is the first for the key's current record.

    The flag is kept per fingerprint, so keys A, B, A warn twice. A new 401 or 403 records the key
    again, which clears its flag and counts as a new rejection.
    """
    warned = _rejection_warned(state)
    first = fingerprint not in warned
    if fingerprint in _rejected_fingerprints(state):
        warned.add(fingerprint)
    return first


def _warn_rejected_before(first: bool) -> None:
    """Warn once per recorded rejection of each key; a lookup every _JEV_RETRY_SECONDS repeats at
    debug (_note_rejected_before decides which)."""
    (logger.warning if first else logger.debug)("Jev unavailable (the key was rejected before)")


def _detach_rejected_client(
    state,
    generation: int,
    client,
    *,
    brain_key_rejected: bool = False,
    refused_fingerprint: str = "",
) -> tuple[object | None, bool, bool] | None:
    """Call with _jev_lock held. Detach a client Jev rejected, so reranks fall back with
    no_credentials and send no request. Return None when nothing is detached, else the client to
    close now (None while leases finish on it), whether it was a working env client, and whether
    the drop warns: False when every unexpired record it counts for was warned about already, so
    a repeated drop with no new 401 or 403 logs at debug level (_finish_drop).

    A client is rejected while its key has an unexpired rejection record; its auth_rejected flag
    does not decide, because a later 200 clears the flag but not the record. Only the same rejected
    client is detached: a lookup that installed a client meanwhile, or a client whose record
    expired, keeps it. With brain_key_rejected (the brain serves a key Jev rejected), an env client
    is detached too, rejected or not: the environment key is used only while the socket serves no
    key. A caller that checked the brain key's fingerprint detaches in the same locked section, so
    no lease takes the env client after that check. Leases taken before it finish on the client.
    The 401 or 403 recorded the key when it arrived, so detaching records nothing. Each drop counts
    as the warn-once warning for the unexpired records of the refused key (refused_fingerprint,
    from the brain or the environment) and of the dropped client's own key, so the next lookup
    that refuses either key logs at debug level (_note_rejected_before).
    """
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
    """Close a detached client outside _jev_lock and log the drop: a warning for the first drop of
    a rejection record, debug for a repeat with no new 401 or 403 (_detach_rejected_client)."""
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
    """Detach a rejected client under _jev_lock (_detach_rejected_client), then close it."""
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
    """Let separate MCP processes suppress new background classification claims."""

    @wraps(handler)
    async def wrapped(*args, **kwargs):
        from hippo_brain.classification import query_activity

        with query_activity(_state.db_path, enabled=_state.classification_enabled):
            return await handler(*args, **kwargs)

    return wrapped


def _clamp_limit(limit: int) -> int:
    """Keep tool limits within the supported inclusive range."""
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
    """Return at most ``cap`` characters of ``text``, around the first ``query`` match if any."""
    at = text.lower().find(query.lower()) if query else -1
    if len(text) <= cap or at < cap // 2:
        return _clip(text, cap)
    start = at - cap // 4
    body = text[start : start + cap - 2]
    return "…" + body + ("…" if start + len(body) < len(text) else "")


def _compact(value):
    """Clip strings and keep the first items of lists and dicts."""
    if isinstance(value, str):
        return _clip(value, _TEXT_CAP)
    if isinstance(value, dict):
        return {k: _compact(v) for k, v in list(value.items())[:_LIST_CAP]}
    if isinstance(value, list | tuple):
        return [_compact(v) for v in value[:_LIST_CAP]]
    return value


def _compact_hit(hit: dict, query: str) -> dict:
    """Bound one hit. Evidence stays citable by ``ref``; ``agent_query`` returns full packets."""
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


def _fit(hits: list[dict], budget: int) -> list[dict]:
    """Keep the top-ranked hits whose JSON fits ``budget`` characters."""
    kept: list[dict] = []
    used = 0
    for hit in hits:
        size = _size(hit) + 1
        if kept and used + size > budget:
            break
        if size > budget and isinstance(hit.get("evidence"), list):
            packets = hit["evidence"]
            hit = {**hit, "evidence": [], "evidence_total": len(packets)}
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
    """Compact every hit, then keep the top-ranked hits that fit ``RESULT_BUDGET_CHARS``.

    The client counts the list wrapped as ``{"result": [...]}``.
    """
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
    """Return ``(project root, checkout directory)`` for ``path``, or None outside a repository.

    The checkout is the nearest directory with ``.git``. For a linked worktree
    the project root is its main checkout, so a worktree directory of any name
    maps to the project.
    """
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
    """The repository the MCP client started this server in, or None outside a repository."""
    try:
        checkout = _checkout(Path.cwd())
    except OSError:
        return None
    return str(checkout[0]) if checkout else None


def _get_conn(db_path: str = "") -> sqlite3.Connection:
    """Open a SQLite connection with WAL mode and busy timeout."""
    path = db_path or _state.db_path
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA secure_delete=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    require_accepted_schema(conn)
    return conn


def _jev_lookup(config: dict):
    """Return a client and its key source.

    The brain socket is tried even without a reference, so an MCP process gets the brain's key
    whether or not this config names one. Only the brain reads the reference. With a reference,
    only a served key whose reference matches is used, never the environment key. Without one,
    a served key is always used, and TYPESAFE_API_KEY only when the socket serves no key: the
    socket is missing, the read fails, or HIPPO_JEV_KEY_SOCKET=off. A served key that Jev
    rejected is returned all the same; the caller refuses it until its record expires.
    """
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
    """Load config and initialize the inference client and vector table (called once at startup)."""
    from hippo_brain import retrieval as _retrieval_mod
    from hippo_brain import classification
    from hippo_brain.jev import op_reference, valid_api_key

    config = _load_config()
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
        # Reranks take the same path as with Jev reranking off in the config: no client, so each
        # Jev rerank falls back with no_credentials. The env key is removed so nothing sends it.
        _state.jev_enabled = False
        os.environ.pop("TYPESAFE_API_KEY", None)
        logger.info("Jev reranking off for this process (%s=off)", _JEV_RERANK_ENV)
    if _state.jev_enabled:
        try:
            _state.jev_ref = op_reference(config.get("typesafe_api_key_op_ref", ""))
        except ValueError:
            # A malformed reference is not "no reference": never fall back to an inherited key.
            os.environ.pop("TYPESAFE_API_KEY", None)
            _state.jev_enabled = False
            logger.warning("Jev unavailable (typesafe_api_key_op_ref is malformed)")
    if _state.jev_enabled:
        if _state.jev_ref:
            os.environ.pop("TYPESAFE_API_KEY", None)
        if os.environ.get(_JEV_KEY_SOCKET_ENV) == "off":
            # The socket is off. A reference allows only the brain's key; without one, only
            # TYPESAFE_API_KEY remains. When neither gives a valid key, no key source exists
            # until the process restarts, so warn once and never look up again.
            if _state.jev_ref:
                reason = "with typesafe_api_key_op_ref set"
            elif not valid_api_key(os.environ.get("TYPESAFE_API_KEY", "")):
                # A malformed key cannot build a client, so it is no key source.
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


mcp = MCPServer(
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
    """Problems that enriched sessions recorded: ranked by ``topic``, else newest first.

    A topic with no match in a project falls back to that project's newest problems.
    """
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
    """Convert a retrieval.SearchResult to the public MCP dict shape."""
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
    """Apply configured reranking to the MCP retrieval paths, before compaction."""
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
    """Run a filtered retrieval, returning SearchResult-shaped dicts.

    Delegates to :func:`hippo_brain.retrieval.search` when sqlite-vec is
    available. Falls back to the SQL-only ``search_knowledge_lexical`` path
    if vec0/FTS5 are not loadable (e.g. older DB or test fixtures).
    """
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
    """Reuse the parse_since helper without importing it for one call."""
    from hippo_brain.mcp_queries import parse_since

    return parse_since(since)


def _open_retrieval_conn() -> sqlite3.Connection:
    """Open a sqlite3 connection with sqlite-vec loaded when available."""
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

    Returns bounded extracted notes: summary, key decisions, prior failures,
    design decisions and source excerpts. Hits are dropped from the end, and
    ``truncated`` is set, when the response would exceed the result size limit;
    lower ``limit`` to read the packets of fewer hits. Verify notes against cited evidence;
    ranking is not factual confidence. Refine with search_knowledge or
    search_hybrid when the first lookup lacks the needed fact.
    """
    limit = _clamp_limit(limit)
    _add(_tool_calls, tool="agent_query")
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
        _add(_tool_errors, tool="agent_query")
        _record_result("agent_query", 0, degraded=True)
        return {"error": str(exc)}

    query_vec = None
    if _state.inference_client and query:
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
            hits = result.get("hits", [])
            kept = _fit(hits, RESULT_BUDGET_CHARS - _size({**result, "hits": []}))
            if kept != hits:
                result["hits"], result["truncated"] = kept, True
        except ValueError as exc:
            _add(_tool_errors, tool="agent_query")
            _record_result("agent_query", 0, degraded=True)
            return {"error": str(exc)}
    finally:
        conn.close()

    elapsed = time.monotonic() - t0
    _hist(_tool_duration, elapsed * 1000, tool="agent_query")
    _record_result("agent_query", len(result.get("hits", [])))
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
