import asyncio
import datetime as _dt
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import time
from contextlib import asynccontextmanager, nullcontext
from functools import wraps
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import sqlite_vec  # type: ignore[import-untyped]
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from hippo_brain.agent_query import AgentQueryRequest, run_agent_query
from hippo_brain.auto_memory import (
    MEMORY_ENRICHMENT_SYSTEM_PROMPT,
    build_memory_enrichment_prompt,
    mark_memory_enrichment_failed,
    write_memory_knowledge_node,
)
from hippo_brain.browser_enrichment import (
    BROWSER_SYSTEM_PROMPT,
    build_browser_enrichment_prompt,
    format_browser_context_for_shell_prompt,
    get_correlated_browser_events,
    mark_browser_queue_failed,
    write_browser_knowledge_node,
)
from hippo_brain.capture_alarm_lessons import sync_capture_alarms_to_lessons
from hippo_brain.claude_sessions import (
    CLAUDE_SYSTEM_PROMPT,
    mark_claude_queue_failed,
    write_claude_knowledge_node,
)
from hippo_brain.client import InferenceClient
from hippo_brain.embeddings import (
    embed_dict_from_result,
    embed_knowledge_node,
    get_or_create_table,
    open_vector_db,
    search_similar,
)
from hippo_brain.enrichment import (
    SYSTEM_PROMPT,
    build_enrichment_prompt,
    mark_queue_failed,
    parse_enrichment_response,
    write_knowledge_node,
)
from hippo_brain.enrichment_modes import DEFAULT_PROFILES, EVERYDAY, EnrichmentProfile
from hippo_brain.enrichment_sources import claim_all_sources, enrich_all_sources, renew_claims
from hippo_brain.enrichment_state import read_state
from hippo_brain.jev_key_socket import start_key_server
from hippo_brain.redaction import index_text
from hippo_brain.mcp_queries import parse_since
from hippo_brain.memory_query import (
    MemoryQueryRequest,
    query_memory_current,
    resolve_limit,
    run_memory_history_query,
)
from hippo_brain.openapi import build_openapi_spec
from hippo_brain.opencode_sessions import (
    OPENCODE_ENRICHMENT_PROMPT,
    build_opencode_enrichment_prompt,
    mark_opencode_queue_failed,
    write_opencode_knowledge_node,
)
from hippo_brain.rag import ask as rag_ask
from hippo_brain.scorecard_queries import ScorecardSchemaError, agent_scorecards
from hippo_brain.schema_version import (
    ACCEPTED_READ_VERSIONS,
    EXPECTED_SCHEMA_VERSION,
    require_accepted_schema,
)
from hippo_brain.telemetry import (
    add as _add,
)
from hippo_brain.telemetry import (
    get_meter,
    is_telemetry_active,
    is_telemetry_enabled,
    prime_decision_metrics,
)
from hippo_brain.telemetry import (
    get_tracer as _get_tracer,
)
from hippo_brain.telemetry import (
    hist as _hist,
)
from hippo_brain.vector_store import get_stored_embed_model
from hippo_brain.version import get_version
from hippo_brain.watchdog import (
    DEFAULT_LOCK_TIMEOUT_MS,
    DEFAULT_MAX_CLAIM_BATCH,
    preflight_inference,
    reap_stale_locks,
)
from hippo_brain.workflow_enrichment import (
    enrich_one_async,
    mark_workflow_queue_failed,
)

_meter = get_meter()
_events_claimed = (
    _meter.create_counter(
        "hippo.brain.enrichment.events_claimed", description="Events pulled from enrichment queue"
    )
    if _meter
    else None
)
_nodes_created = (
    _meter.create_counter(
        "hippo.brain.enrichment.nodes_created", description="Knowledge nodes written"
    )
    if _meter
    else None
)
_enrichment_failures = (
    _meter.create_counter(
        "hippo.brain.enrichment.failures", description="Enrichment batch failures"
    )
    if _meter
    else None
)
_loop_duration = (
    _meter.create_histogram(
        "hippo.brain.enrichment.loop_duration",
        description="Enrichment cycle wall clock",
        unit="ms",
    )
    if _meter
    else None
)


logging.basicConfig(level=logging.INFO, format="%(levelname)s:%(name)s:%(message)s")
logger = logging.getLogger("hippo_brain")

MAX_QUERY_LIMIT = 100
MAX_ANSWER_TOKENS_CEILING = 16384

MAX_LIST_LIMIT = 500

_SINCE_RE = re.compile(r"\d+[mhd]")
_LOCAL_AUTHORITY = re.compile(r"(localhost|127\.0\.0\.1|\[::1\])(?::([0-9]{1,5}))?", re.I)


def _local_authority(value: str, scheme: str) -> tuple[str, int] | None:
    match = _LOCAL_AUTHORITY.fullmatch(value)
    if match is None or scheme not in ("http", "https"):
        return None
    port = int(match[2]) if match[2] else (443 if scheme == "https" else 80)
    return (match[1].lower(), port) if 1 <= port <= 65535 else None


async def _require_local_http(request: Request, call_next: RequestResponseEndpoint) -> Response:
    """Block DNS rebinding and browser cross-origin access to the local API.

    CLI clients omit Origin. This is a browser boundary, not OS-user authentication.
    Reject duplicate headers and noncanonical authorities before any route runs.
    """
    hosts = request.headers.getlist("host")
    origins = request.headers.getlist("origin")
    scheme = request.scope["scheme"]
    host = _local_authority(hosts[0], scheme) if len(hosts) == 1 else None
    if host is None:
        return JSONResponse({"error": "local Host required"}, status_code=400)
    if origins:
        try:
            origin = urlsplit(origins[0])
            valid = (
                len(origins) == 1
                and origins[0] == f"{origin.scheme}://{origin.netloc}"
                and origin.scheme == scheme
                and _local_authority(origin.netloc, origin.scheme) == host
            )
        except ValueError:
            valid = False
        if not valid:
            return JSONResponse({"error": "same-origin request required"}, status_code=403)
    return await call_next(request)


QUEUE_DEPTH_STATUSES = ("pending", "processing", "failed")
CODEX_SOURCE_SQL = (
    "s.source_file LIKE '%/.codex/%' OR s.source_file LIKE '%/CodingAssistant/codex/%'"
)
CURSOR_SOURCE_SQL = "s.source_file LIKE '%/.cursor/%'"
PI_SOURCE_SQL = "s.source_file LIKE '%/.pi/%'"


def _is_codex_source_file(source_file: str | None) -> bool:
    return bool(
        source_file and ("/.codex/" in source_file or "/CodingAssistant/codex/" in source_file)
    )


def _is_cursor_source_file(source_file: str | None) -> bool:
    return bool(source_file and "/.cursor/" in source_file)


def _is_pi_source_file(source_file: str | None) -> bool:
    return bool(source_file and "/.pi/" in source_file)


def _source_label_for_claude_segments(segments: list[dict]) -> str:
    harnesses = {seg.get("harness") for seg in segments if seg.get("harness")}
    if len(harnesses) == 1:
        harness = next(iter(harnesses))
        return {
            "claude-code": "claude",
            "codex": "codex",
            "cursor": "cursor",
            "opencode": "opencode",
            "pi": "pi",
        }.get(harness, "claude")
    if segments and all(_is_codex_source_file(seg.get("source_file")) for seg in segments):
        return "codex"
    if segments and all(_is_cursor_source_file(seg.get("source_file")) for seg in segments):
        return "cursor"
    if segments and all(_is_pi_source_file(seg.get("source_file")) for seg in segments):
        return "pi"
    return "claude"


def _collect_queue_depths(conn: sqlite3.Connection) -> list[tuple[str, str, int]]:
    queries = {
        "shell": "SELECT COUNT(*) FROM enrichment_queue WHERE status = ?",
        "claude": """
            SELECT COUNT(*)
            FROM agentic_enrichment_queue q
            JOIN agentic_sessions s ON q.session_id = s.id
            WHERE q.status = ?
              AND s.probe_tag IS NULL
              AND s.harness = 'claude-code'
        """,
        "cursor": """
            SELECT COUNT(*)
            FROM agentic_enrichment_queue q
            JOIN agentic_sessions s ON q.session_id = s.id
            WHERE q.status = ?
              AND s.probe_tag IS NULL
              AND s.harness = 'cursor'
        """,
        "codex": """
            SELECT COUNT(*)
            FROM agentic_enrichment_queue q
            JOIN agentic_sessions s ON q.session_id = s.id
            WHERE q.status = ?
              AND s.probe_tag IS NULL
              AND s.harness = 'codex'
        """,
        "pi": """
            SELECT COUNT(*)
            FROM agentic_enrichment_queue q
            JOIN agentic_sessions s ON q.session_id = s.id
            WHERE q.status = ?
              AND s.probe_tag IS NULL
              AND s.harness = 'pi'
        """,
        "browser": "SELECT COUNT(*) FROM browser_enrichment_queue WHERE status = ?",
        "workflow": "SELECT COUNT(*) FROM workflow_enrichment_queue WHERE status = ?",
        "opencode": """
            SELECT COUNT(*)
            FROM agentic_enrichment_queue q
            JOIN agentic_sessions s ON q.session_id = s.id
            WHERE q.status = ?
              AND s.harness = 'opencode'
              AND s.probe_tag IS NULL
        """,
        "claude-auto-memory": """
            SELECT COUNT(*) FROM memory_enrichment_queue WHERE status = ?
        """,
    }
    depths: list[tuple[str, str, int]] = []
    for source, sql in queries.items():
        for status in QUEUE_DEPTH_STATUSES:
            try:
                count = conn.execute(sql, (status,)).fetchone()[0]
                depths.append((source, status, int(count)))
            except sqlite3.OperationalError:
                break
    return depths


def _collect_classification_depths(conn: sqlite3.Connection) -> list[tuple[str, int]]:
    try:
        counts = dict(
            conn.execute(
                "SELECT status, COUNT(*) FROM knowledge_node_classifications GROUP BY status"
            )
        )
    except sqlite3.OperationalError:
        return []
    return [(status, int(counts.get(status, 0))) for status in QUEUE_DEPTH_STATUSES]


def _query_priority(handler):
    @wraps(handler)
    async def wrapped(self, request):
        from hippo_brain.classification import query_activity

        if self._paused:
            return JSONResponse({"error": "brain is paused"}, status_code=503)
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"error": "request body must be a JSON object"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "request body must be a JSON object"}, status_code=400)
        if self._paused:
            return JSONResponse({"error": "brain is paused"}, status_code=503)
        self._query_inflight += 1
        self._query_arrived.set()
        try:
            with query_activity(self.db_path, enabled=self.classification_enabled):
                return await handler(self, request)
        finally:
            self._query_inflight = max(0, self._query_inflight - 1)
            if self._query_inflight == 0:
                self._query_arrived.clear()

    return wrapped


class BrainServer:
    def __init__(
        self,
        db_path: str = "",
        data_dir: str = "",
        inference_base_url: str = "http://127.0.0.1:42069/v1",
        inference_timeout_secs: float = 300.0,
        enrichment_model: str = "",
        embedding_model: str = "",
        query_model: str = "",
        poll_interval_secs: int = 5,
        enrichment_batch_size: int = 30,
        session_stale_secs: int = 120,
        max_claim_batch: int = DEFAULT_MAX_CLAIM_BATCH,
        enrichment_profiles: dict[str, EnrichmentProfile] | None = None,
        lock_timeout_ms: int = DEFAULT_LOCK_TIMEOUT_MS,
        long_dwell_bypass_ms: int = 120_000,
        embed_reaper_interval_secs: int = 300,
        embed_reaper_batch_size: int = 50,
        embed_orphan_stale_secs: int = 900,
        classification_enabled: bool = False,
        classification_recipe_path: str | None = None,
        eval_linkage_gh_pr_lookup: bool = False,
    ):
        if not db_path:
            db_path = str(Path.home() / ".local" / "share" / "hippo" / "hippo.db")
        if not data_dir:
            data_dir = str(Path(db_path).expanduser().parent)
        self.db_path = db_path
        self.data_dir = data_dir
        self.client = InferenceClient(base_url=inference_base_url, timeout=inference_timeout_secs)
        self._preferred_model = enrichment_model
        self.enrichment_model = enrichment_model
        self.embedding_model = embedding_model
        self.query_model = query_model
        self.poll_interval_secs = poll_interval_secs
        self.enrichment_batch_size = enrichment_batch_size
        self.session_stale_secs = session_stale_secs
        self.max_claim_batch = max_claim_batch
        self.enrichment_profiles = enrichment_profiles or DEFAULT_PROFILES
        self.enrichment_mode = EVERYDAY
        self._enrichment_slots = asyncio.Semaphore(self.enrichment_profile.concurrency)
        self._unstarted_items = 0
        self._running_items = 0
        self._claimed_items_started = asyncio.Event()
        self._enrichment_cycles: dict[asyncio.Task, dict[str, list[Any]]] = {}
        self._claims_renewed_at = time.monotonic()
        self.lock_timeout_ms = lock_timeout_ms
        self.long_dwell_bypass_ms = long_dwell_bypass_ms
        self.embed_reaper_interval_secs = embed_reaper_interval_secs
        self.embed_reaper_batch_size = embed_reaper_batch_size
        self.embed_orphan_stale_secs = embed_orphan_stale_secs
        self.eval_linkage_gh_pr_lookup = eval_linkage_gh_pr_lookup is True
        self._eval_linkage_task = None
        self.classification_enabled = classification_enabled is True
        self._classification_task = None
        self._classification_active = False
        self._classification_worker = None
        self.classification_status = {
            "enabled": self.classification_enabled,
            "running": False,
            "last_error": None,
        }
        self.jev_client = None
        from hippo_brain import classification
        from hippo_brain.retrieval import get_tuning

        self.classification_recipe = classification.load_recipe(classification_recipe_path)
        classification.configure(
            enabled=self.classification_enabled, recipe=self.classification_recipe
        )
        tuning = get_tuning()
        self.jev_reranks = bool(tuning.rerank and tuning.rerank_backend == "jev")
        prime_decision_metrics(
            tuning.rerank_backend if tuning.rerank else None,
            classification=self.classification_enabled,
        )
        self.enrichment_running = False
        self._paused: bool = False
        self._paused_at_iso: str | None = None
        self._operator_paused_seen: bool | None = None
        self._query_inflight: int = 0
        self._enrichment_active: bool = False
        self._embed_reaper_active: bool = False
        self._query_arrived = asyncio.Event()
        self._resume_event = asyncio.Event()
        self._enrichment_task = None
        self._reaper_task = None
        self._embed_reaper_task = None
        self._vector_db = None
        self._vector_table = None
        if self.embedding_model:
            try:
                self._vector_db = open_vector_db(self.data_dir)
                self._vector_table = get_or_create_table(self._vector_db)
                logger.info("vector store initialized: %s", self._vector_table)
            except Exception as e:
                if self._vector_db is not None:
                    self._vector_db.close()
                    self._vector_db = None
                self._vector_table = None
                logger.error("failed to initialize vector store: %s", e)
        self.last_success_at_ms: int | None = None
        self.last_error: str | None = None
        self.last_error_at_ms: int | None = None

    def _get_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        try:
            conn.enable_load_extension(True)
            sqlite_vec.load(conn)
            conn.enable_load_extension(False)
        except Exception:
            conn.close()
            raise
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA secure_delete=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        require_accepted_schema(conn)
        return conn

    async def health(self, request: Request) -> JSONResponse:
        reachable = await self.client.is_reachable()
        if self._classification_worker is not None:
            try:
                self.classification_status.update(self._classification_worker.status())
            except sqlite3.Error as exc:
                self.classification_status["last_error"] = type(exc).__name__

        queue_depth = 0
        queue_failed = 0
        claude_queue_depth = 0
        claude_queue_failed = 0
        browser_queue_depth = 0
        browser_queue_failed = 0
        workflow_queue_depth = 0
        workflow_queue_failed = 0
        memory_queue_depth = 0
        memory_queue_failed = 0
        db_reachable = True
        try:
            conn = self._get_conn()
            try:
                queue_depth = conn.execute(
                    "SELECT COUNT(*) FROM enrichment_queue WHERE status = 'pending'"
                ).fetchone()[0]
                queue_failed = conn.execute(
                    "SELECT COUNT(*) FROM enrichment_queue WHERE status = 'failed'"
                ).fetchone()[0]
                claude_queue_depth = conn.execute(
                    """
                    SELECT COUNT(*)
                    FROM agentic_enrichment_queue q
                    JOIN agentic_sessions s ON q.session_id = s.id
                    WHERE q.status = 'pending' AND s.harness = 'claude-code'
                    """
                ).fetchone()[0]
                claude_queue_failed = conn.execute(
                    """
                    SELECT COUNT(*)
                    FROM agentic_enrichment_queue q
                    JOIN agentic_sessions s ON q.session_id = s.id
                    WHERE q.status = 'failed' AND s.harness = 'claude-code'
                    """
                ).fetchone()[0]
                try:
                    browser_queue_depth = conn.execute(
                        "SELECT COUNT(*) FROM browser_enrichment_queue WHERE status = 'pending'"
                    ).fetchone()[0]
                    browser_queue_failed = conn.execute(
                        "SELECT COUNT(*) FROM browser_enrichment_queue WHERE status = 'failed'"
                    ).fetchone()[0]
                except Exception:
                    browser_queue_depth = 0
                    browser_queue_failed = 0
                try:
                    workflow_queue_depth = conn.execute(
                        "SELECT COUNT(*) FROM workflow_enrichment_queue WHERE status = 'pending'"
                    ).fetchone()[0]
                    workflow_queue_failed = conn.execute(
                        "SELECT COUNT(*) FROM workflow_enrichment_queue WHERE status = 'failed'"
                    ).fetchone()[0]
                except Exception:
                    workflow_queue_depth = 0
                    workflow_queue_failed = 0
                try:
                    memory_queue_depth = conn.execute(
                        "SELECT COUNT(*) FROM memory_enrichment_queue WHERE status = 'pending'"
                    ).fetchone()[0]
                    memory_queue_failed = conn.execute(
                        "SELECT COUNT(*) FROM memory_enrichment_queue WHERE status = 'failed'"
                    ).fetchone()[0]
                except Exception:
                    memory_queue_depth = 0
                    memory_queue_failed = 0
            finally:
                conn.close()
        except Exception:
            db_reachable = False

        embed_model_drift: str | None = None
        if self._vector_db is not None and self.embedding_model:
            try:
                stored = get_stored_embed_model(self._vector_db)
                if stored is not None and stored != self.embedding_model:
                    embed_model_drift = f"stored={stored!r} live={self.embedding_model!r}"
            except Exception:
                pass

        status = "ok" if db_reachable else "degraded"
        if embed_model_drift:
            status = "degraded"

        operator_state = read_state(self.data_dir)
        return JSONResponse(
            {
                "status": status,
                "pid": os.getpid(),
                "version": get_version(),
                "expected_schema_version": EXPECTED_SCHEMA_VERSION,
                "accepted_read_versions": sorted(ACCEPTED_READ_VERSIONS),
                "inference_reachable": reachable,
                "enrichment_running": self.enrichment_running,
                "paused": self._paused,
                "paused_at": self._paused_at_iso,
                "enrichment_paused": operator_state.paused,
                "enrichment_paused_since_ms": (
                    operator_state.changed_at_ms
                    if operator_state.paused and operator_state.valid
                    else None
                ),
                "enrichment_state_valid": operator_state.valid,
                "enrichment_mode": operator_state.mode,
                "db_reachable": db_reachable,
                "queue_depth": queue_depth,
                "queue_failed": queue_failed,
                "claude_queue_depth": claude_queue_depth,
                "claude_queue_failed": claude_queue_failed,
                "browser_queue_depth": browser_queue_depth,
                "browser_queue_failed": browser_queue_failed,
                "workflow_queue_depth": workflow_queue_depth,
                "workflow_queue_failed": workflow_queue_failed,
                "memory_queue_depth": memory_queue_depth,
                "memory_queue_failed": memory_queue_failed,
                "enrichment_model": self.enrichment_model,
                "enrichment_model_preferred": self._preferred_model,
                "query_inflight": self._query_inflight,
                "embed_model_drift": embed_model_drift,
                "classification": dict(self.classification_status),
                "jev": self.jev_client.diagnostics()
                if self.jev_client is not None
                else {"available": False},
                "last_success_at_ms": self.last_success_at_ms,
                "last_error": self.last_error,
                "last_error_at_ms": self.last_error_at_ms,
                "telemetry_enabled": is_telemetry_enabled(),
                "telemetry_active": is_telemetry_active(),
            }
        )

    def _query_lexical(self, text: str, limit: int = 10) -> dict:
        conn = self._get_conn()
        try:
            pattern = f"%{text}%"
            cursor = conn.execute(
                """SELECT id, command, cwd, timestamp
                   FROM events
                   WHERE command LIKE ?
                     AND probe_tag IS NULL
                   ORDER BY timestamp DESC LIMIT ?""",
                (pattern, limit),
            )
            events = [
                {"event_id": r[0], "command": r[1], "cwd": r[2], "timestamp": r[3]}
                for r in cursor.fetchall()
            ]

            cursor = conn.execute(
                """SELECT id, uuid, content, embed_text
                   FROM knowledge_nodes
                   WHERE content LIKE ?
                       OR embed_text LIKE ?
                   ORDER BY created_at DESC LIMIT ?""",
                (pattern, pattern, limit),
            )
            nodes = [
                {"id": r[0], "uuid": r[1], "content": r[2], "embed_text": r[3]}
                for r in cursor.fetchall()
            ]
            return {"mode": "lexical", "events": events, "nodes": nodes}
        finally:
            conn.close()

    @_query_priority
    async def query(self, request: Request) -> JSONResponse:
        body = await request.json()
        text = body.get("text", "")
        if not text:
            return JSONResponse({"error": "text is required"}, status_code=400)

        mode = body.get("mode", "semantic")
        limit = body.get("limit", 10)

        try:
            limit = int(limit)
        except (TypeError, ValueError):  # fmt: skip
            return JSONResponse({"error": "limit must be an integer"}, status_code=400)

        if limit <= 0:
            return JSONResponse({"error": "limit must be greater than 0"}, status_code=400)
        if limit > MAX_QUERY_LIMIT:
            return JSONResponse(
                {"error": f"limit must be <= {MAX_QUERY_LIMIT}"},
                status_code=400,
            )

        if mode == "lexical":
            try:
                return JSONResponse(self._query_lexical(text, limit=limit))
            except Exception as e:
                logger.error("query error: %s", e)
                return JSONResponse({"error": str(e)}, status_code=500)

        if not self.embedding_model or self._vector_table is None:
            try:
                result = self._query_lexical(text, limit=limit)
                result["warning"] = "semantic search unavailable, fell back to lexical"
                return JSONResponse(result)
            except Exception as e:
                logger.error("query error: %s", e)
                return JSONResponse({"error": str(e)}, status_code=500)

        try:
            vecs = await self.client.embed([text], model=self.embedding_model)
            hits = search_similar(self._vector_table, vecs[0], limit=limit)
            results = [
                {
                    "score": round(1.0 - hit.get("_distance", 0.0), 4),
                    "summary": hit.get("summary", ""),
                    "tags": hit.get("tags", ""),
                    "key_decisions": hit.get("key_decisions", ""),
                    "problems_encountered": hit.get("problems_encountered", ""),
                    "cwd": hit.get("cwd", ""),
                    "git_branch": hit.get("git_branch", ""),
                    "session_id": hit.get("session_id", 0),
                    "commands_raw": hit.get("commands_raw", ""),
                    "embed_text": hit.get("embed_text", ""),
                }
                for hit in hits
            ]
            return JSONResponse({"mode": "semantic", "results": results})
        except Exception as e:
            logger.warning("semantic search failed, falling back to lexical: %s", e)
            try:
                result = self._query_lexical(text, limit=limit)
                result["warning"] = f"semantic search failed: {e}"
                return JSONResponse(result)
            except Exception as e2:
                logger.error("query error: %s", e2)
                return JSONResponse({"error": str(e2)}, status_code=500)

    async def list_knowledge(self, request: Request) -> JSONResponse:
        """List knowledge nodes with pagination and filtering."""
        import json

        limit = request.query_params.get("limit", "20")
        offset = request.query_params.get("offset", "0")
        node_type = request.query_params.get("node_type")
        since_ms = request.query_params.get("since_ms")

        try:
            limit = int(limit)
            offset = int(offset)
        except ValueError:
            return JSONResponse({"error": "limit and offset must be integers"}, status_code=400)
        if limit <= 0 or limit > MAX_LIST_LIMIT:
            return JSONResponse(
                {"error": f"limit must be in 1..{MAX_LIST_LIMIT}"},
                status_code=400,
            )
        if offset < 0:
            return JSONResponse({"error": "offset must be >= 0"}, status_code=400)

        if since_ms:
            try:
                since_ms = int(since_ms)
            except ValueError:
                return JSONResponse({"error": "since_ms must be an integer"}, status_code=400)

        conn = self._get_conn()
        try:
            sql = (
                "SELECT id, uuid, content, node_type, outcome, tags, created_at "
                "FROM knowledge_nodes"
            )
            params = []
            conditions = []

            if node_type:
                conditions.append("node_type = ?")
                params.append(node_type)

            if since_ms:
                conditions.append("created_at > ?")
                params.append(since_ms)

            if conditions:
                sql += " WHERE " + " AND ".join(conditions)

            sql += " ORDER BY created_at DESC LIMIT ? OFFSET ?"
            params.extend([limit, offset])

            cursor = conn.execute(sql, params)
            nodes = []
            for r in cursor.fetchall():
                try:
                    tags = json.loads(r[5]) if r[5] else []
                except (json.JSONDecodeError, TypeError):  # fmt: skip
                    tags = []
                nodes.append(
                    {
                        "id": r[0],
                        "uuid": r[1],
                        "content": r[2] or "",
                        "node_type": r[3],
                        "outcome": r[4],
                        "tags": tags,
                        "created_at": r[6],
                    }
                )

            count_sql = "SELECT COUNT(*) FROM knowledge_nodes"
            count_params = params[:-2]
            if conditions:
                count_sql += " WHERE " + " AND ".join(conditions)
            total = conn.execute(count_sql, count_params).fetchone()[0]

            return JSONResponse({"nodes": nodes, "total": total})
        except Exception as e:
            logger.error("list_knowledge error: %s", e)
            return JSONResponse({"error": str(e)}, status_code=500)
        finally:
            conn.close()

    async def get_knowledge(self, request: Request) -> JSONResponse:
        """Get a single knowledge node by ID."""
        import json

        node_id = request.path_params["id"]

        conn = self._get_conn()
        try:
            cursor = conn.execute(
                "SELECT id, uuid, content, embed_text, node_type, outcome, tags, created_at "
                "FROM knowledge_nodes WHERE id = ?",
                (node_id,),
            )
            row = cursor.fetchone()
            if not row:
                return JSONResponse({"error": "Knowledge node not found"}, status_code=404)

            try:
                tags = json.loads(row[6]) if row[6] else []
            except (json.JSONDecodeError, TypeError):  # fmt: skip
                tags = []

            related_entities = [
                {"id": entity_id, "name": name, "type": entity_type}
                for entity_id, name, entity_type in conn.execute(
                    """
                    SELECT e.id, e.name, e.type
                    FROM entities e
                    JOIN knowledge_node_entities kne ON kne.entity_id = e.id
                    WHERE kne.knowledge_node_id = ?
                    ORDER BY e.type, e.name
                    """,
                    (node_id,),
                ).fetchall()
            ]
            related_events = [
                {"id": event_id, "command": command}
                for event_id, command in conn.execute(
                    """
                    SELECT ev.id, ev.command
                    FROM events ev
                    JOIN knowledge_node_events kne ON kne.event_id = ev.id
                    WHERE kne.knowledge_node_id = ?
                      AND ev.probe_tag IS NULL
                    ORDER BY ev.timestamp DESC
                    """,
                    (node_id,),
                ).fetchall()
            ]

            return JSONResponse(
                {
                    "id": row[0],
                    "uuid": row[1],
                    "content": row[2] or "",
                    "embed_text": row[3],
                    "node_type": row[4],
                    "outcome": row[5],
                    "tags": tags,
                    "created_at": row[7],
                    "related_entities": related_entities,
                    "related_events": related_events,
                }
            )
        except Exception as e:
            logger.error("get_knowledge error: %s", e)
            return JSONResponse({"error": str(e)}, status_code=500)
        finally:
            conn.close()

    async def list_events(self, request: Request) -> JSONResponse:
        """List shell events with pagination and filtering."""
        limit = request.query_params.get("limit", "20")
        offset = request.query_params.get("offset", "0")
        session_id = request.query_params.get("session_id")
        since_ms = request.query_params.get("since_ms")
        project = request.query_params.get("project")

        try:
            limit = int(limit)
            offset = int(offset)
        except ValueError:
            return JSONResponse({"error": "limit and offset must be integers"}, status_code=400)
        if limit <= 0 or limit > MAX_LIST_LIMIT:
            return JSONResponse(
                {"error": f"limit must be in 1..{MAX_LIST_LIMIT}"},
                status_code=400,
            )
        if offset < 0:
            return JSONResponse({"error": "offset must be >= 0"}, status_code=400)

        if since_ms:
            try:
                since_ms = int(since_ms)
            except ValueError:
                return JSONResponse({"error": "since_ms must be an integer"}, status_code=400)

        conn = self._get_conn()
        try:
            sql = (
                "SELECT id, session_id, timestamp, command, exit_code, duration_ms, cwd, git_branch "
                "FROM events"
            )
            params = []
            conditions = ["probe_tag IS NULL"]

            if session_id:
                try:
                    session_id = int(session_id)
                except ValueError:
                    return JSONResponse({"error": "session_id must be an integer"}, status_code=400)
                conditions.append("session_id = ?")
                params.append(session_id)

            if since_ms:
                conditions.append("timestamp > ?")
                params.append(since_ms)

            if project:
                conditions.append("cwd LIKE ?")
                params.append(f"%{project}%")

            if conditions:
                sql += " WHERE " + " AND ".join(conditions)

            sql += " ORDER BY timestamp DESC LIMIT ? OFFSET ?"
            params.extend([limit, offset])

            cursor = conn.execute(sql, params)
            events = [
                {
                    "id": r[0],
                    "session_id": r[1],
                    "timestamp": r[2],
                    "command": r[3],
                    "exit_code": r[4],
                    "duration_ms": r[5],
                    "cwd": r[6],
                    "git_branch": r[7],
                }
                for r in cursor.fetchall()
            ]

            count_sql = "SELECT COUNT(*) FROM events"
            count_params = params[:-2]
            if conditions:
                count_sql += " WHERE " + " AND ".join(conditions)
            total = conn.execute(count_sql, count_params).fetchone()[0]

            return JSONResponse({"events": events, "total": total})
        except Exception as e:
            logger.error("list_events error: %s", e)
            return JSONResponse({"error": str(e)}, status_code=500)
        finally:
            conn.close()

    async def list_sessions(self, request: Request) -> JSONResponse:
        """List sessions with event counts, pagination, and filtering."""
        limit = request.query_params.get("limit", "20")
        offset = request.query_params.get("offset", "0")
        since_ms = request.query_params.get("since_ms")

        try:
            limit = int(limit)
            offset = int(offset)
        except ValueError:
            return JSONResponse({"error": "limit and offset must be integers"}, status_code=400)
        if limit <= 0 or limit > MAX_LIST_LIMIT:
            return JSONResponse(
                {"error": f"limit must be in 1..{MAX_LIST_LIMIT}"},
                status_code=400,
            )
        if offset < 0:
            return JSONResponse({"error": "offset must be >= 0"}, status_code=400)

        if since_ms:
            try:
                since_ms = int(since_ms)
            except ValueError:
                return JSONResponse({"error": "since_ms must be an integer"}, status_code=400)

        conn = self._get_conn()
        try:
            sql = """
                SELECT s.id, s.start_time, s.hostname, s.shell,
                       (SELECT COUNT(*) FROM events e
                        WHERE e.session_id = s.id AND e.probe_tag IS NULL) as event_count
                FROM sessions s
            """
            params = []
            conditions = []

            if since_ms:
                conditions.append("s.start_time > ?")
                params.append(since_ms)

            if conditions:
                sql += " WHERE " + " AND ".join(conditions)

            sql += " ORDER BY s.start_time DESC LIMIT ? OFFSET ?"
            params.extend([limit, offset])

            cursor = conn.execute(sql, params)
            sessions = [
                {
                    "id": r[0],
                    "start_time": r[1],
                    "hostname": r[2],
                    "shell": r[3],
                    "event_count": r[4],
                }
                for r in cursor.fetchall()
            ]

            count_sql = "SELECT COUNT(*) FROM sessions s"
            count_params = []
            if conditions:
                count_sql += " WHERE " + " AND ".join(conditions)
                count_params = params[:-2]
            total = conn.execute(count_sql, count_params).fetchone()[0]

            return JSONResponse({"sessions": sessions, "total": total})
        except Exception as e:
            logger.error("list_sessions error: %s", e)
            return JSONResponse({"error": str(e)}, status_code=500)
        finally:
            conn.close()

    @_query_priority
    async def ask(self, request: Request) -> JSONResponse:
        """RAG endpoint: retrieve relevant knowledge and synthesize an answer."""
        body = await request.json()
        question = body.get("question", "")
        if not question:
            return JSONResponse({"error": "question is required"}, status_code=400)

        limit = body.get("limit", 10)
        try:
            limit = int(limit)
        except (TypeError, ValueError):  # fmt: skip
            return JSONResponse({"error": "limit must be an integer"}, status_code=400)
        if limit <= 0:
            return JSONResponse({"error": "limit must be greater than 0"}, status_code=400)
        if limit > MAX_QUERY_LIMIT:
            return JSONResponse(
                {"error": f"limit must be <= {MAX_QUERY_LIMIT}"},
                status_code=400,
            )

        max_tokens = body.get("max_tokens")
        if max_tokens is not None:
            try:
                max_tokens = int(max_tokens)
            except (TypeError, ValueError):  # fmt: skip
                return JSONResponse({"error": "max_tokens must be an integer"}, status_code=400)
            if max_tokens <= 0:
                return JSONResponse({"error": "max_tokens must be greater than 0"}, status_code=400)
            if max_tokens > MAX_ANSWER_TOKENS_CEILING:
                return JSONResponse(
                    {"error": f"max_tokens must be <= {MAX_ANSWER_TOKENS_CEILING}"},
                    status_code=400,
                )

        if not self.embedding_model or self._vector_table is None:
            return JSONResponse(
                {"error": "Semantic search unavailable (no embedding model or vector store)"},
                status_code=503,
            )

        model = self.query_model or self.enrichment_model
        if not model:
            return JSONResponse(
                {"error": "No query model configured (set models.query in config.toml)"},
                status_code=503,
            )

        result = await rag_ask(
            question=question,
            inference_client=self.client,
            vector_table=self._vector_table,
            query_model=model,
            embedding_model=self.embedding_model,
            limit=limit,
            max_tokens=max_tokens,
            jev_client=self.jev_client,
            env_fallback=False,
            capture_origin=(
                request.headers.get("x-hippo-query-origin")
                if request.headers.get("x-hippo-query-origin") in ("probe", "benchmark")
                else "http"
            ),
        )

        status = 200 if "answer" in result else 502
        return JSONResponse(result, status_code=status)

    @_query_priority
    async def agent_query(self, request: Request) -> JSONResponse:
        """Compact agent query: bounded answer + evidence packets + freshness."""
        body = await request.json()
        query = body.get("query", "")
        if not query:
            return JSONResponse({"error": "query is required"}, status_code=400)

        mode = body.get("mode", "known")
        limit = body.get("limit", 10)
        try:
            limit = int(limit)
        except (TypeError, ValueError):  # fmt: skip
            return JSONResponse({"error": "limit must be an integer"}, status_code=400)
        if limit <= 0:
            return JSONResponse({"error": "limit must be greater than 0"}, status_code=400)
        if limit > MAX_QUERY_LIMIT:
            return JSONResponse(
                {"error": f"limit must be <= {MAX_QUERY_LIMIT}"},
                status_code=400,
            )

        req = AgentQueryRequest(
            query=query,
            mode=mode,
            source=body.get("source", ""),
            since=body.get("since", ""),
            project=body.get("project", ""),
            branch=body.get("branch", ""),
            limit=limit,
            include_excluded=bool(body.get("include_excluded", False)),
        )

        query_vec = None
        if mode != "decision_evidence" and self.embedding_model and query:
            try:
                from hippo_brain.embeddings import EMBED_DIM, _pad_or_truncate

                vecs = await self.client.embed([query], model=self.embedding_model)
                query_vec = _pad_or_truncate(vecs[0], EMBED_DIM)
            except Exception as exc:
                logger.warning("agent_query embed failed: %s", exc)

        conn = self._get_conn()
        try:
            result = run_agent_query(conn, req, query_vec)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        finally:
            conn.close()

        return JSONResponse(result)

    @_query_priority
    async def memory_query(self, request: Request) -> JSONResponse:
        """Query current projected Claude auto-memory documents."""
        body = await request.json()
        limit = body.get("limit", 20)
        offset = body.get("offset", 0)
        try:
            limit = resolve_limit(int(limit), default=20)
            offset = int(offset)
        except (TypeError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if offset < 0:
            return JSONResponse({"error": "offset must be >= 0"}, status_code=400)

        req = MemoryQueryRequest(
            query=body.get("query", ""),
            repository=body.get("repository", ""),
            category=body.get("category", ""),
            logical_path=body.get("logical_path", ""),
            document_uuid=body.get("document_uuid", ""),
            since=body.get("since", ""),
            limit=limit,
            offset=offset,
            include_non_queryable=bool(body.get("include_non_queryable", False)),
            include_source_path=bool(body.get("include_source_path", False)),
        )
        conn = self._get_conn()
        try:
            result = query_memory_current(conn, req)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        finally:
            conn.close()
        return JSONResponse(result)

    @_query_priority
    async def memory_history(self, request: Request) -> JSONResponse:
        """Explicit bounded revision history for one auto-memory document."""
        body = await request.json()
        repository = body.get("repository", "")
        logical_path = body.get("logical_path", "")
        document_uuid = body.get("document_uuid", "")
        if not document_uuid and not (repository and logical_path):
            return JSONResponse(
                {"error": "document_uuid or repository+logical_path is required"},
                status_code=400,
            )
        limit = body.get("limit", 50)
        try:
            limit = resolve_limit(int(limit), default=50)
        except (TypeError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

        conn = self._get_conn()
        try:
            result = run_memory_history_query(
                conn,
                repository=repository,
                logical_path=logical_path,
                document_uuid=document_uuid,
                limit=limit,
                include_source_path=bool(body.get("include_source_path", False)),
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        finally:
            conn.close()
        return JSONResponse(result)

    async def control_pause(self, request: Request) -> JSONResponse:
        """Pause the enrichment loop. Idempotent.

        New queries and background inference stop while paused. Existing
        queries, enrichment, classification, and reaper embeddings must drain
        before bench callers can own the inference server slot.
        """
        if not self._paused:
            self._paused = True
            self._paused_at_iso = _dt.datetime.now(tz=_dt.UTC).isoformat()
        in_flight_finished = (
            self._query_inflight == 0
            and not self._enrichment_active
            and not self._classification_active
            and not self._embed_reaper_active
        )
        return JSONResponse(
            {
                "paused_at": self._paused_at_iso,
                "in_flight_finished": in_flight_finished,
                "enrichment_active": self._enrichment_active,
                "classification_active": self._classification_active,
                "query_inflight": self._query_inflight,
            }
        )

    async def control_resume(self, request: Request) -> JSONResponse:
        """Resume the enrichment loop. Idempotent.

        Sets _resume_event so the loop wakes immediately rather than
        waiting out the full poll_interval_secs sleep.
        """
        self._paused = False
        self._paused_at_iso = None
        self._resume_event.set()
        return JSONResponse({"resumed_at": _dt.datetime.now(tz=_dt.UTC).isoformat()})

    async def agent_scorecard(self, request: Request) -> JSONResponse:
        """Per-agent scorecards; the same aggregates as the MCP tool get_agent_scorecard."""
        params = request.query_params
        since = params.get("since", "").strip()
        if since and not _SINCE_RE.fullmatch(since):
            return JSONResponse(
                {"error": "since must be <digits><m|h|d>, for example 30d"}, status_code=400
            )
        conn = self._get_conn()
        try:
            result = agent_scorecards(
                conn,
                params.get("agent", ""),
                since_ms=parse_since(since),
                project=params.get("project", ""),
                model=params.get("model", ""),
            )
        except ScorecardSchemaError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)
        finally:
            conn.close()
        return JSONResponse(result)

    async def openapi_json(self, request: Request) -> JSONResponse:
        """Serve the explicit OpenAPI contract for the Starlette brain API."""
        return JSONResponse(build_openapi_spec())

    def _resolve_model_from_preflight(self, loaded: list[str]) -> bool:
        return self._pick_enrichment_model(loaded)

    def _record_preflight_to_source_health(self, decision) -> None:
        """The watchdog reads consecutive preflight failures from source_health for invariant
        I-12.
        """
        now_ms = int(time.time() * 1000)
        try:
            conn = self._get_conn()
        except Exception as e:
            logger.debug("brain-preflight source_health: get_conn failed: %s", e)
            return
        try:
            if decision.proceed:
                conn.execute(
                    """
                    INSERT INTO source_health (
                        source, last_event_ts, last_success_ts,
                        consecutive_failures, updated_at
                    )
                    VALUES ('brain-preflight', ?1, ?1, 0, ?1)
                    ON CONFLICT(source) DO UPDATE SET
                        last_event_ts        = ?1,
                        last_success_ts      = ?1,
                        consecutive_failures = 0,
                        last_error_msg       = NULL,
                        updated_at           = ?1
                    """,
                    (now_ms,),
                )
            else:
                err_msg = (decision.error or decision.reason or "preflight_failed")[:500]
                conn.execute(
                    """
                    INSERT INTO source_health (
                        source, last_error_ts, last_error_msg,
                        consecutive_failures, updated_at
                    )
                    VALUES ('brain-preflight', ?1, ?2, 1, ?1)
                    ON CONFLICT(source) DO UPDATE SET
                        last_error_ts        = ?1,
                        last_error_msg       = ?2,
                        consecutive_failures = source_health.consecutive_failures + 1,
                        updated_at           = ?1
                    """,
                    (now_ms, err_msg),
                )
            conn.commit()
        except sqlite3.OperationalError as e:
            logger.debug("brain-preflight source_health write skipped: %s", e)
        finally:
            conn.close()

    @property
    def enrichment_profile(self) -> EnrichmentProfile:
        return self.enrichment_profiles[self.enrichment_mode]

    @property
    def item_claim_limit(self) -> int:
        """Rows to claim per cycle from queues where one row is one LLM call.

        Shell and browser rows are grouped into one call, so they keep
        ``max_claim_batch``: a smaller claim would split a group into more nodes.
        Claiming only for free slots keeps a claimed row from outliving its lock
        while it waits. One row is always allowed, so a slot never waits for a claim.
        """
        free_slots = self.enrichment_profile.concurrency - self._running_items
        return min(self.max_claim_batch, max(1, free_slots))

    async def _apply_enrichment_mode(self) -> None:
        mode = read_state(self.data_dir).mode
        if mode == self.enrichment_mode:
            return
        if self._enrichment_cycles:
            await asyncio.wait(self._enrichment_cycles)
        logger.info("enrichment mode: %s -> %s", self.enrichment_mode, mode)
        self.enrichment_mode = mode
        self._enrichment_slots = asyncio.Semaphore(self.enrichment_profile.concurrency)

    async def _run_enrichment_cycle(self, claims, conn) -> None:
        t0 = time.monotonic()
        try:
            await enrich_all_sources(self, claims, conn)
            _hist(_loop_duration, (time.monotonic() - t0) * 1000)
        except Exception as e:
            self.last_error = str(e) or type(e).__name__
            self.last_error_at_ms = int(time.time() * 1000)
            logger.error("enrichment cycle error: %s", e, exc_info=True)
        finally:
            conn.close()

    def _start_enrichment_cycle(self, claims, conn) -> asyncio.Task:
        self._unstarted_items = sum(len(items) for items in claims.values())
        self._claimed_items_started.clear()
        task = asyncio.create_task(self._run_enrichment_cycle(claims, conn))
        self._enrichment_cycles[task] = claims

        def finished(done: asyncio.Task) -> None:
            self._enrichment_cycles.pop(done, None)
            self._enrichment_active = bool(self._enrichment_cycles)

        task.add_done_callback(finished)
        return task

    def _renew_running_claims(self, conn: sqlite3.Connection) -> None:
        now = time.monotonic()
        if now - self._claims_renewed_at < self.lock_timeout_ms / 4000:
            return
        for claims in self._enrichment_cycles.values():
            renew_claims(conn, claims, int(time.time() * 1000))
        self._claims_renewed_at = now

    def _pending_items(self) -> int:
        conn = self._get_conn()
        try:
            return sum(n for _, status, n in _collect_queue_depths(conn) if status == "pending")
        finally:
            conn.close()

    async def _rest(self, busy_secs: float) -> None:
        """Idle in proportion to the last cycle, unless the queue is falling behind."""
        profile = self.enrichment_profile
        deadline = time.monotonic() + busy_secs * profile.rest_ratio
        while (remaining := deadline - time.monotonic()) > 0:
            if self._pending_items() > profile.rest_max_pending:
                return
            await asyncio.sleep(min(remaining, max(0.1, self.poll_interval_secs)))
            if read_state(self.data_dir).mode != self.enrichment_mode:
                return

    def _enrichment_paused(self) -> bool:
        operator_paused = read_state(self.data_dir).paused
        seen = self._operator_paused_seen
        if operator_paused != seen:
            logger.info("operator enrichment pause observed: paused=%s", operator_paused)
            self._operator_paused_seen = operator_paused
            if seen is not None or operator_paused:
                self._reset_preflight_failures()
        return self._paused or operator_paused

    def _reset_preflight_failures(self) -> None:
        """Zero source_health['brain-preflight'] so a pause boundary does not trip I-12."""
        try:
            conn = self._get_conn()
        except Exception as e:
            logger.debug("brain-preflight source_health: get_conn failed: %s", e)
            return
        try:
            conn.execute(
                "UPDATE source_health SET consecutive_failures = 0, updated_at = ?1 "
                "WHERE source = 'brain-preflight'",
                (int(time.time() * 1000),),
            )
            conn.commit()
        except sqlite3.OperationalError as e:
            logger.debug("brain-preflight source_health reset skipped: %s", e)
        finally:
            conn.close()

    def _pick_enrichment_model(self, loaded: list[str]) -> bool:
        embedding_hints = ("embed", "nomic", "modernbert")
        chat_models = [m for m in loaded if not any(h in m.lower() for h in embedding_hints)]

        if not chat_models:
            return False

        if self._preferred_model and self._preferred_model in chat_models:
            if self.enrichment_model != self._preferred_model:
                logger.info("enrichment model restored: %s", self._preferred_model)
                self.enrichment_model = self._preferred_model
            return True

        fallback = chat_models[0]
        if self.enrichment_model != fallback:
            logger.info(
                "enrichment model fallback: %s -> %s (preferred %s not loaded)",
                self.enrichment_model,
                fallback,
                self._preferred_model,
            )
            self.enrichment_model = fallback
        return True

    async def _enrichment_loop(self):
        self.enrichment_running = True
        refill = False
        try:
            while True:
                try:
                    if self._enrichment_paused():
                        refill = False
                        try:
                            await asyncio.wait_for(
                                self._resume_event.wait(),
                                timeout=self.poll_interval_secs,
                            )
                        except TimeoutError:
                            pass
                        self._resume_event.clear()
                        continue
                    if not refill:
                        try:
                            await asyncio.wait_for(
                                self._query_arrived.wait(),
                                timeout=self.poll_interval_secs,
                            )
                        except TimeoutError:
                            pass
                    refill = False

                    while self._query_inflight > 0:
                        logger.debug(
                            "enrichment waiting for %d in-flight queries to drain",
                            self._query_inflight,
                        )
                        await asyncio.sleep(0.1)

                    await self._apply_enrichment_mode()
                    if self._enrichment_paused():
                        continue

                    try:
                        sync_capture_alarms_to_lessons(self.db_path)
                    except Exception:
                        logger.warning(
                            "capture alarm lesson sync failed",
                            exc_info=True,
                        )

                    self._enrichment_active = True
                    try:
                        decision = await preflight_inference(
                            self.client, self._preferred_model or None, allow_fallback=True
                        )
                        self._record_preflight_to_source_health(decision)
                        if not decision.proceed:
                            continue

                        if not self._resolve_model_from_preflight(decision.loaded_models):
                            continue
                        # A pause can arrive during the preflight request.
                        if self._enrichment_paused():
                            continue

                        conn = self._get_conn()
                        try:
                            claims = claim_all_sources(conn, self)
                        except Exception:
                            conn.close()
                            raise
                        if not any(claims.values()):
                            conn.close()
                            continue

                        t0 = time.monotonic()
                        cycle = self._start_enrichment_cycle(claims, conn)
                        if self.enrichment_profile.continuous:
                            started = asyncio.create_task(self._claimed_items_started.wait())
                            try:
                                await asyncio.wait(
                                    {started, cycle}, return_when=asyncio.FIRST_COMPLETED
                                )
                            finally:
                                started.cancel()
                            refill = True
                        else:
                            await asyncio.wait({cycle})
                            busy_secs = time.monotonic() - t0
                    finally:
                        self._enrichment_active = bool(self._enrichment_cycles)
                    if not refill:
                        await self._rest(busy_secs)
                except Exception as e:
                    self.last_error = str(e) or type(e).__name__
                    self.last_error_at_ms = int(time.time() * 1000)
                    logger.error("enrichment loop error: %s", e, exc_info=True)
                    await asyncio.sleep(self.poll_interval_secs)
        finally:
            cycles = list(self._enrichment_cycles)
            for cycle in cycles:
                cycle.cancel()
            await asyncio.gather(*cycles, return_exceptions=True)
            self._enrichment_active = False
            self.enrichment_running = False

    async def _call_llm_with_retries(self, system_prompt, prompt, source_label, model):
        prompt = index_text(prompt)
        last_err: Exception = RuntimeError("no attempts made")
        for attempt in range(3):
            try:
                messages = [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": prompt},
                ]
                if attempt > 0:
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                "Your previous response was not valid JSON. "
                                "Output ONLY a JSON object, no explanation or markdown."
                            ),
                        }
                    )
                raw = await self.client.chat(
                    messages=messages,
                    model=model,
                )
                logger.debug(
                    "LLM raw response (%d chars): %s",
                    len(raw or ""),
                    repr(raw)[:200],
                )
                result = parse_enrichment_response(raw)
                return result
            except Exception as e:
                last_err = e
                logger.warning(
                    "%s enrichment attempt %d failed: %s",
                    source_label,
                    attempt + 1,
                    e,
                    exc_info=True,
                )
        raise last_err

    def _record_success(self):
        self.last_success_at_ms = int(time.time() * 1000)
        self.last_error = None
        self.last_error_at_ms = None

    def _record_error(self, e):
        err_msg = str(e) or type(e).__name__
        self.last_error = err_msg
        self.last_error_at_ms = int(time.time() * 1000)
        return err_msg

    def _log_enrichment_failure(self, queue_name: str, stage: str, e: Exception, **fields) -> None:
        """R-22 specifies the queue, claim age, model, stage and exception fields in the failure
        log.
        """
        exc_type = type(e).__name__
        msg_fields = {
            "queue_name": queue_name,
            "stage": stage,
            "exception_type": exc_type,
            "enrichment_model": self.enrichment_model,
            **fields,
        }
        logger.error(
            "enrichment failed %s",
            " ".join(f"{k}={v!r}" for k, v in msg_fields.items()),
            exc_info=True,
            extra=msg_fields,
        )

    async def _enrich_bounded(self, enrich_one, items):
        """Run ``enrich_one`` over ``items``, sharing one concurrency limit across sources.

        Every item finishes before an error is raised, so no claimed row is
        left without an attempt.
        """

        async def run(item):
            async with self._enrichment_slots:
                self._unstarted_items -= 1
                if self._unstarted_items <= 0:
                    self._claimed_items_started.set()
                self._running_items += 1
                try:
                    await enrich_one(item)
                finally:
                    self._running_items -= 1

        results = await asyncio.gather(*(run(item) for item in items), return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result

    async def _enrich_shell_batches(self, chunks, claim_conn):
        if not chunks:
            return
        embed_tasks = []

        async def enrich_one(events):
            # Preflight can change the model while this item runs.
            model = self.enrichment_model
            event_ids = [e["id"] for e in events]
            logger.info("claimed %d events: %s", len(event_ids), event_ids)
            _add(_events_claimed, len(event_ids), source="shell")

            browser_context = ""
            browser_event_ids = []
            try:
                start_ts = min(e["timestamp"] for e in events)
                end_ts = max(e["timestamp"] for e in events)
                correlated = get_correlated_browser_events(claim_conn, start_ts, end_ts)
                browser_context = format_browser_context_for_shell_prompt(correlated)
                if browser_context:
                    browser_event_ids = [event["id"] for event in correlated]
            except Exception as e:
                logger.debug("browser correlation skipped: %s", e)

            prompt = build_enrichment_prompt(events, browser_context=browser_context)
            logger.info("calling inference server (prompt len: %d chars)", len(prompt))

            tracer = _get_tracer()
            span = (
                tracer.start_as_current_span(
                    "enrichment.shell",
                    attributes={
                        "hippo.event_count": len(event_ids),
                        "hippo.model": model,
                    },
                )
                if tracer
                else nullcontext()
            )
            batch_start_ms = int(time.time() * 1000)
            with span:
                try:
                    result = await self._call_llm_with_retries(
                        SYSTEM_PROMPT, prompt, "shell", model
                    )
                    conn = self._get_conn()
                    try:
                        node_id = write_knowledge_node(
                            conn,
                            result,
                            event_ids,
                            model,
                            browser_event_ids=browser_event_ids,
                        )
                    finally:
                        conn.close()
                    _add(_nodes_created, source="shell")
                    self._record_success()
                    logger.info("enriched %d events -> node %d", len(event_ids), node_id)

                    if self.embedding_model:
                        node_dict = {
                            "id": node_id,
                            "session_id": events[0].get("session_id", 0),
                            "captured_at": int(time.time() * 1000),
                            "commands_raw": " ; ".join(e.get("command", "") for e in events),
                            "cwd": events[0].get("cwd", ""),
                            "git_branch": events[0].get("git_branch", ""),
                            "git_repo": "",
                            "outcome": result.outcome,
                            "tags": result.tags,
                            "key_decisions": result.key_decisions,
                            "problems_encountered": result.problems_encountered,
                            "entities": result.entities
                            if isinstance(result.entities, dict)
                            else {},
                            "embed_text": result.embed_text,
                            "summary": result.summary,
                            "enrichment_model": model,
                        }
                        embed_tasks.append(
                            asyncio.create_task(self._embed_node(node_id, node_dict, "shell"))
                        )
                except Exception as e:
                    _add(_enrichment_failures, source="shell")
                    err_msg = self._record_error(e)
                    self._log_enrichment_failure(
                        "enrichment_queue",
                        "shell.chat",
                        e,
                        enrichment_model=model,
                        claim_count=len(event_ids),
                        claim_age_ms=int(time.time() * 1000) - batch_start_ms,
                    )
                    retry_conn = self._get_conn()
                    try:
                        mark_queue_failed(retry_conn, event_ids, err_msg)
                    finally:
                        retry_conn.close()

        await self._enrich_bounded(enrich_one, chunks)
        if embed_tasks:
            await asyncio.gather(*embed_tasks, return_exceptions=True)

    async def _enrich_claude_batches(self, batches):
        if not batches:
            return
        embed_tasks = []

        async def enrich_one(segments):
            # Preflight can change the model while this item runs.
            model = self.enrichment_model
            segment_ids = [s["id"] for s in segments]
            source_label = _source_label_for_claude_segments(segments)
            prompt = "\n---\n\n".join(s["summary_text"] for s in segments)
            logger.info("claimed %d %s segments: %s", len(segment_ids), source_label, segment_ids)
            _add(_events_claimed, len(segment_ids), source=source_label)

            tracer = _get_tracer()
            span = (
                tracer.start_as_current_span(
                    f"enrichment.{source_label}",
                    attributes={
                        "hippo.event_count": len(segment_ids),
                        "hippo.model": model,
                    },
                )
                if tracer
                else nullcontext()
            )
            batch_start_ms = int(time.time() * 1000)
            with span:
                try:
                    result = await self._call_llm_with_retries(
                        CLAUDE_SYSTEM_PROMPT, prompt, source_label, model
                    )
                    conn = self._get_conn()
                    try:
                        node_id = write_claude_knowledge_node(
                            conn,
                            result,
                            segment_ids,
                            model,
                            content_hashes=[s.get("content_hash") for s in segments],
                        )
                    finally:
                        conn.close()
                    if node_id is None:
                        return
                    _add(_nodes_created, source=source_label)
                    self._record_success()
                    logger.info(
                        "enriched %d %s segments -> node %d",
                        len(segment_ids),
                        source_label,
                        node_id,
                    )

                    if self.embedding_model:
                        import json as _json

                        all_tools = []
                        for s in segments:
                            try:
                                tools = _json.loads(s.get("tool_calls_json", "[]"))
                                all_tools.extend(f"{t['name']}: {t['summary']}" for t in tools)
                            except (_json.JSONDecodeError, KeyError):  # fmt: skip
                                pass
                        node_dict = {
                            "id": node_id,
                            "session_id": 0,
                            "captured_at": int(time.time() * 1000),
                            "commands_raw": " ; ".join(all_tools[:50]),
                            "cwd": segments[0].get("cwd", ""),
                            "git_branch": segments[0].get("git_branch", ""),
                            "git_repo": "",
                            "outcome": result.outcome,
                            "tags": result.tags,
                            "key_decisions": result.key_decisions,
                            "problems_encountered": result.problems_encountered,
                            "entities": result.entities
                            if isinstance(result.entities, dict)
                            else {},
                            "embed_text": result.embed_text,
                            "summary": result.summary,
                            "enrichment_model": model,
                        }
                        embed_tasks.append(
                            asyncio.create_task(self._embed_node(node_id, node_dict, source_label))
                        )
                except Exception as e:
                    _add(_enrichment_failures, source=source_label)
                    err_msg = self._record_error(e)
                    self._log_enrichment_failure(
                        "agentic_enrichment_queue",
                        f"{source_label}.chat",
                        e,
                        enrichment_model=model,
                        claim_count=len(segment_ids),
                        claim_age_ms=int(time.time() * 1000) - batch_start_ms,
                    )
                    retry_conn = self._get_conn()
                    try:
                        mark_claude_queue_failed(
                            retry_conn,
                            segment_ids,
                            err_msg,
                            content_hashes=[s.get("content_hash") for s in segments],
                        )
                    finally:
                        retry_conn.close()

        await self._enrich_bounded(enrich_one, batches)
        if embed_tasks:
            await asyncio.gather(*embed_tasks, return_exceptions=True)

    async def _enrich_browser_batches(self, batches):
        if not batches:
            return
        embed_tasks = []

        async def enrich_one(events):
            # Preflight can change the model while this item runs.
            model = self.enrichment_model
            event_ids = [e["id"] for e in events]
            logger.info("claimed %d browser events: %s", len(event_ids), event_ids)
            _add(_events_claimed, len(event_ids), source="browser")
            prompt = build_browser_enrichment_prompt(events)

            tracer = _get_tracer()
            span = (
                tracer.start_as_current_span(
                    "enrichment.browser",
                    attributes={
                        "hippo.event_count": len(event_ids),
                        "hippo.model": model,
                    },
                )
                if tracer
                else nullcontext()
            )
            batch_start_ms = int(time.time() * 1000)
            with span:
                try:
                    result = await self._call_llm_with_retries(
                        BROWSER_SYSTEM_PROMPT, prompt, "browser", model
                    )
                    conn = self._get_conn()
                    try:
                        node_id = write_browser_knowledge_node(conn, result, event_ids, model)
                    finally:
                        conn.close()
                    _add(_nodes_created, source="browser")
                    self._record_success()
                    if node_id is None:
                        logger.info(
                            "browser events (%d) linked to existing node via content dedup",
                            len(event_ids),
                        )
                    else:
                        logger.info(
                            "enriched %d browser events -> node %d",
                            len(event_ids),
                            node_id,
                        )

                    if node_id is not None and self.embedding_model:
                        node_dict = {
                            "id": node_id,
                            "session_id": 0,
                            "captured_at": int(time.time() * 1000),
                            "commands_raw": " ; ".join(e.get("url", "") for e in events),
                            "cwd": "",
                            "git_branch": "",
                            "git_repo": "",
                            "outcome": result.outcome,
                            "tags": result.tags,
                            "key_decisions": result.key_decisions,
                            "problems_encountered": result.problems_encountered,
                            "entities": result.entities
                            if isinstance(result.entities, dict)
                            else {},
                            "embed_text": result.embed_text,
                            "summary": result.summary,
                            "enrichment_model": model,
                        }
                        embed_tasks.append(
                            asyncio.create_task(self._embed_node(node_id, node_dict, "browser"))
                        )
                except Exception as e:
                    _add(_enrichment_failures, source="browser")
                    err_msg = self._record_error(e)
                    self._log_enrichment_failure(
                        "browser_enrichment_queue",
                        "browser.chat",
                        e,
                        enrichment_model=model,
                        claim_count=len(event_ids),
                        claim_age_ms=int(time.time() * 1000) - batch_start_ms,
                    )
                    retry_conn = self._get_conn()
                    try:
                        mark_browser_queue_failed(retry_conn, event_ids, err_msg)
                    finally:
                        retry_conn.close()

        await self._enrich_bounded(enrich_one, batches)
        if embed_tasks:
            await asyncio.gather(*embed_tasks, return_exceptions=True)

    async def _enrich_workflow_runs(self, run_ids: list[int]):
        if not run_ids:
            return
        query_model = self.query_model or self.enrichment_model
        embed_tasks = []

        async def enrich_one(run_id):
            logger.info("enriching workflow run %d", run_id)
            _add(_events_claimed, 1, source="workflow")

            tracer = _get_tracer()
            span = (
                tracer.start_as_current_span(
                    "enrichment.workflow",
                    attributes={
                        "hippo.run_id": run_id,
                        "hippo.model": query_model,
                    },
                )
                if tracer
                else nullcontext()
            )
            batch_start_ms = int(time.time() * 1000)
            with span:
                try:
                    result = await enrich_one_async(
                        self.db_path,
                        run_id=run_id,
                        inference=self.client,
                        query_model=query_model,
                    )
                    _add(_nodes_created, source="workflow")
                    self._record_success()
                    logger.info("enriched workflow run %d -> knowledge node", run_id)
                    if result is not None and self.embedding_model:
                        node_id, node_dict = result
                        embed_tasks.append(
                            asyncio.create_task(self._embed_node(node_id, node_dict, "workflow"))
                        )
                except Exception as e:
                    _add(_enrichment_failures, source="workflow")
                    err_msg = self._record_error(e)
                    self._log_enrichment_failure(
                        "workflow_enrichment_queue",
                        "workflow.enrich",
                        e,
                        enrichment_model=query_model,
                        claim_count=1,
                        run_id=run_id,
                        claim_age_ms=int(time.time() * 1000) - batch_start_ms,
                    )
                    retry_conn = self._get_conn()
                    try:
                        mark_workflow_queue_failed(retry_conn, run_id, err_msg)
                    finally:
                        retry_conn.close()

        await self._enrich_bounded(enrich_one, run_ids)
        if embed_tasks:
            await asyncio.gather(*embed_tasks, return_exceptions=True)

    async def _enrich_memory_claims(self, claims):
        if not claims:
            return
        embed_tasks: list[asyncio.Task[Any]] = []

        async def enrich_one(claim):
            # Preflight can change the model while this item runs.
            model = self.enrichment_model
            revision_id = claim.revision_id
            tracer = _get_tracer()
            span = (
                tracer.start_as_current_span(
                    "enrichment.claude-auto-memory",
                    attributes={
                        "hippo.revision_id": revision_id,
                        "hippo.model": model,
                    },
                )
                if tracer
                else nullcontext()
            )
            batch_start_ms = int(time.time() * 1000)
            with span:
                try:
                    result = await self._call_llm_with_retries(
                        MEMORY_ENRICHMENT_SYSTEM_PROMPT,
                        build_memory_enrichment_prompt(claim),
                        "claude-auto-memory",
                        model,
                    )
                    conn = self._get_conn()
                    try:
                        node_id = write_memory_knowledge_node(
                            conn,
                            result,
                            revision_id,
                            model,
                        )
                    finally:
                        conn.close()
                    self._record_success()
                    if node_id is None:
                        logger.info(
                            "auto-memory revision %d superseded before enrichment finished; "
                            "stale result discarded",
                            revision_id,
                        )
                        return
                    _add(_nodes_created, source="claude-auto-memory")
                    logger.info("enriched auto-memory revision %d -> node %d", revision_id, node_id)

                    if self.embedding_model:
                        embed_tasks.append(
                            asyncio.create_task(
                                self._embed_node(
                                    node_id,
                                    embed_dict_from_result(node_id, result.embed_text),
                                    "claude-auto-memory",
                                )
                            )
                        )
                except Exception as e:
                    _add(_enrichment_failures, source="claude-auto-memory")
                    err_msg = self._record_error(e)
                    self._log_enrichment_failure(
                        "memory_enrichment_queue",
                        "claude-auto-memory.chat",
                        e,
                        enrichment_model=model,
                        claim_count=1,
                        claim_age_ms=int(time.time() * 1000) - batch_start_ms,
                    )
                    retry_conn = self._get_conn()
                    try:
                        mark_memory_enrichment_failed(retry_conn, revision_id, err_msg)
                    finally:
                        retry_conn.close()

        await self._enrich_bounded(enrich_one, claims)
        if embed_tasks:
            await asyncio.gather(*embed_tasks, return_exceptions=True)

    async def _enrich_opencode_batches(self, batches):
        if not batches:
            return
        embed_tasks = []

        async def enrich_one(segments):
            # Preflight can change the model while this item runs.
            model = self.enrichment_model
            segment_ids = [s["id"] for s in segments]
            prompt = build_opencode_enrichment_prompt(segments)
            logger.info("claimed %d opencode segments: %s", len(segment_ids), segment_ids)
            _add(_events_claimed, len(segment_ids), source="opencode")

            tracer = _get_tracer()
            span = (
                tracer.start_as_current_span(
                    "enrichment.opencode",
                    attributes={
                        "hippo.event_count": len(segment_ids),
                        "hippo.model": model,
                    },
                )
                if tracer
                else nullcontext()
            )
            batch_start_ms = int(time.time() * 1000)
            with span:
                try:
                    result = await self._call_llm_with_retries(
                        OPENCODE_ENRICHMENT_PROMPT, prompt, "opencode", model
                    )
                    conn = self._get_conn()
                    try:
                        node_id = write_opencode_knowledge_node(
                            conn,
                            result,
                            segment_ids,
                            model,
                            content_hashes=[s.get("content_hash") for s in segments],
                        )
                    finally:
                        conn.close()
                    if node_id is None:
                        return
                    _add(_nodes_created, source="opencode")
                    self._record_success()
                    logger.info(
                        "enriched %d opencode segments -> node %d",
                        len(segment_ids),
                        node_id,
                    )

                    if self.embedding_model:
                        node_dict = {
                            "id": node_id,
                            "session_id": 0,
                            "captured_at": int(time.time() * 1000),
                            "commands_raw": "",
                            "cwd": segments[0].get("cwd", ""),
                            "git_branch": "",
                            "git_repo": "",
                            "outcome": result.outcome,
                            "tags": result.tags,
                            "key_decisions": result.key_decisions,
                            "problems_encountered": result.problems_encountered,
                            "entities": result.entities
                            if isinstance(result.entities, dict)
                            else {},
                            "embed_text": result.embed_text,
                            "summary": result.summary,
                            "enrichment_model": model,
                        }
                        embed_tasks.append(
                            asyncio.create_task(self._embed_node(node_id, node_dict, "opencode"))
                        )
                except Exception as e:
                    _add(_enrichment_failures, source="opencode")
                    err_msg = self._record_error(e)
                    self._log_enrichment_failure(
                        "agentic_enrichment_queue",
                        "opencode.chat",
                        e,
                        enrichment_model=model,
                        claim_count=len(segment_ids),
                        claim_age_ms=int(time.time() * 1000) - batch_start_ms,
                    )
                    retry_conn = self._get_conn()
                    try:
                        mark_opencode_queue_failed(
                            retry_conn,
                            segment_ids,
                            err_msg,
                            content_hashes=[s.get("content_hash") for s in segments],
                        )
                    finally:
                        retry_conn.close()

        await self._enrich_bounded(enrich_one, batches)
        if embed_tasks:
            await asyncio.gather(*embed_tasks, return_exceptions=True)

    async def _embed_node(self, node_id, node_dict, source_label):
        try:
            await embed_knowledge_node(
                self.client,
                self._vector_table,
                node_dict,
                embed_model=self.embedding_model,
            )
            logger.info("embedded %s node %d into vector store", source_label, node_id)
        except Exception as e:
            logger.error(
                "%s embedding failed for node %d: %s",
                source_label,
                node_id,
                e,
                exc_info=True,
            )

    async def _reaper_loop(self):
        while True:
            await asyncio.sleep(self.poll_interval_secs)
            try:
                conn = self._get_conn()
                try:
                    self._renew_running_claims(conn)
                    reap_stale_locks(conn, lock_timeout_ms=self.lock_timeout_ms)
                finally:
                    conn.close()
            except Exception as e:
                logger.warning("reaper loop error: %s", e, exc_info=True)

    async def _embed_reaper_tick(self):
        if self._paused:
            return
        now_ms = int(time.time() * 1000)
        cutoff = now_ms - self.embed_orphan_stale_secs * 1000
        conn = self._get_conn()
        try:
            rows = conn.execute(
                "SELECT id, embed_text FROM knowledge_nodes "
                "WHERE created_at < ? "
                "AND id NOT IN (SELECT rowid FROM knowledge_vectors_rowids) "
                "ORDER BY created_at LIMIT ?",
                (cutoff, self.embed_reaper_batch_size),
            ).fetchall()
        except sqlite3.OperationalError as e:
            if "no such table" not in str(e):
                raise
            return
        finally:
            conn.close()
        if not rows:
            return
        for node_id, embed_text in rows:
            if self._paused:
                break
            self._embed_reaper_active = True
            try:
                await self._embed_node(
                    node_id,
                    {"id": node_id, "embed_text": embed_text, "commands_raw": ""},
                    "reaper",
                )
            except Exception:
                logger.warning("embed reaper: re-embed failed for node %d", node_id, exc_info=True)
            finally:
                self._embed_reaper_active = False
        logger.info("embed reaper: swept %d orphaned node(s)", len(rows))

    async def _embed_reaper_loop(self):
        while True:
            await asyncio.sleep(self.embed_reaper_interval_secs)
            try:
                await self._embed_reaper_tick()
            except Exception as e:
                logger.warning("embed reaper loop error: %s", e, exc_info=True)

    async def _eval_linkage_loop(self):
        from hippo_brain import eval_linkage

        while True:
            await asyncio.sleep(eval_linkage.INTERVAL_SECS)
            if self._paused:
                continue
            try:
                await asyncio.to_thread(
                    eval_linkage.run_once,
                    Path(self.db_path),
                    Path(self.data_dir) / eval_linkage.NOTES_FILE,
                    gh_pr_lookup=self.eval_linkage_gh_pr_lookup,
                )
            except Exception as e:
                logger.warning("eval linkage loop error: %s", e, exc_info=True)

    async def _classification_loop(self):
        self.classification_status["running"] = True
        try:
            while True:
                if not self._paused and self._query_inflight == 0:
                    self._classification_active = True
                    try:
                        result = await self._classification_worker.process_batch(limit=2)
                        self.classification_status.update(result)
                        self.classification_status["last_error"] = None
                    except Exception as exc:
                        self.classification_status["last_error"] = type(exc).__name__
                        logger.warning("classification batch failed (%s)", type(exc).__name__)
                    finally:
                        self._classification_active = False
                await asyncio.sleep(max(0.1, self.poll_interval_secs))
        finally:
            self.classification_status["running"] = False

    def use_jev_key(self, key: str) -> None:
        """Build the brain's own Jev client, for classification and /ask, from the startup key."""
        if not (self.classification_enabled or self.jev_reranks):
            return
        from hippo_brain.jev import JevClient

        try:
            self.jev_client = JevClient(key)
        except (ValueError, RuntimeError) as exc:
            self.classification_status["last_error"] = type(exc).__name__
            logger.warning("Jev unavailable (%s)", type(exc).__name__)

    def start_enrichment(self):
        self._enrichment_task = asyncio.create_task(self._enrichment_loop())
        self._reaper_task = asyncio.create_task(self._reaper_loop())
        self._embed_reaper_task = asyncio.create_task(self._embed_reaper_loop())
        self._eval_linkage_task = asyncio.create_task(self._eval_linkage_loop())
        if self.classification_enabled and self.jev_client is not None:
            from hippo_brain.classification import ClassificationWorker, schema_ready

            try:
                conn = self._get_conn()
                try:
                    ready = schema_ready(conn)
                finally:
                    conn.close()
            except sqlite3.Error, RuntimeError:
                ready = False
            if ready:
                self._classification_worker = ClassificationWorker(
                    self.db_path, self.jev_client, recipe=self.classification_recipe
                )
                self._classification_task = asyncio.create_task(self._classification_loop())
            else:
                self.classification_status["last_error"] = "classification schema unavailable"
                logger.warning("classification disabled: schema unavailable")

    async def stop_enrichment(self):
        tasks = [
            t
            for t in (
                self._enrichment_task,
                self._reaper_task,
                self._embed_reaper_task,
                self._eval_linkage_task,
                self._classification_task,
            )
            if t is not None
        ]
        for t in tasks:
            t.cancel()
        try:
            outcomes = await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            self._enrichment_task = None
            self._reaper_task = None
            self._embed_reaper_task = None
            self._eval_linkage_task = None
            self._classification_task = None
            client, self.jev_client = self.jev_client, None
            if client is not None:
                await client.aclose()
        for outcome in outcomes:
            if isinstance(outcome, Exception):
                raise outcome

    def close(self) -> None:
        """Release the long-lived vector-store connection owned by this server."""
        vector_db = self._vector_db
        self._vector_db = None
        self._vector_table = None
        if vector_db is not None:
            vector_db.close()

    def get_routes(self) -> list[Route]:
        return [
            Route("/health", self.health, methods=["GET"]),
            Route("/sessions", self.list_sessions, methods=["GET"]),
            Route("/events", self.list_events, methods=["GET"]),
            Route("/knowledge", self.list_knowledge, methods=["GET"]),
            Route("/knowledge/{id:int}", self.get_knowledge, methods=["GET"]),
            Route("/query", self.query, methods=["POST"]),
            Route("/ask", self.ask, methods=["POST"]),
            Route("/agent/query", self.agent_query, methods=["POST"]),
            Route("/memory/query", self.memory_query, methods=["POST"]),
            Route("/memory/history", self.memory_history, methods=["POST"]),
            Route("/control/pause", self.control_pause, methods=["POST"]),
            Route("/control/resume", self.control_resume, methods=["POST"]),
            Route("/agents/scorecard", self.agent_scorecard, methods=["GET"]),
            Route("/openapi.json", self.openapi_json, methods=["GET"]),
        ]


_OP_FALLBACKS = ("/opt/homebrew/bin/op", "/usr/local/bin/op")
_OP_READ_TIMEOUT_SECONDS = 10.0


def _op_read(ref: str) -> str:
    op_bin = shutil.which("op") or next(
        (path for path in _OP_FALLBACKS if os.access(path, os.X_OK)), None
    )
    if op_bin is None:
        logger.warning("Jev key unavailable: op not found for the foreground brain")
        return ""
    try:
        result = subprocess.run(
            [op_bin, "read", ref],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=_OP_READ_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("Jev key unavailable: op read failed (%s)", type(exc).__name__)
        return ""
    # Shell command substitution removes trailing newlines from op output.
    key = result.stdout.decode("utf-8", "surrogateescape").rstrip("\n")
    if result.returncode != 0 or not key:
        logger.warning("Jev key unavailable: op read failed (exit %d)", result.returncode)
        return ""
    return key


def _jev_credential(op_ref: object = "") -> tuple[str, str]:
    from hippo_brain.jev import op_reference

    if os.environ.get("HIPPO_BRAIN_WRAPPED") == "1":
        try:
            wrapped_ref = op_reference(os.environ.get("HIPPO_TYPESAFE_KEY_REF", ""))
        except ValueError:
            logger.warning("Jev key unavailable: HIPPO_TYPESAFE_KEY_REF is malformed")
            return "", ""
        return os.environ.get("TYPESAFE_API_KEY", ""), wrapped_ref
    try:
        op_ref = op_reference(op_ref)
    except ValueError:
        logger.warning("Jev key unavailable: typesafe_api_key_op_ref is malformed")
        return "", ""
    if op_ref == "":
        return os.environ.get("TYPESAFE_API_KEY", ""), ""
    key = _op_read(op_ref)
    return (key, op_ref) if key else ("", "")


def _start_jev(server: "BrainServer", op_ref: object):
    from hippo_brain.jev import valid_api_key

    if not (server.classification_enabled or server.jev_reranks):
        return "", None
    key, ref = _jev_credential(op_ref)
    if key and not valid_api_key(key):
        logger.warning(
            "Jev key unavailable: the key must be non-empty and contain only ASCII characters "
            "0x21 to 0x7E; Jev is off and no key is served"
        )
        key, ref = "", ""
    return key, start_key_server(server.data_dir, key if server.jev_reranks else "", ref)


def create_app(
    db_path: str = "",
    data_dir: str = "",
    inference_base_url: str = "http://127.0.0.1:42069/v1",
    inference_timeout_secs: float = 300.0,
    enrichment_model: str = "",
    embedding_model: str = "",
    query_model: str = "",
    poll_interval_secs: int = 5,
    enrichment_batch_size: int = 30,
    session_stale_secs: int = 120,
    max_claim_batch: int = DEFAULT_MAX_CLAIM_BATCH,
    enrichment_profiles: dict[str, EnrichmentProfile] | None = None,
    lock_timeout_ms: int = DEFAULT_LOCK_TIMEOUT_MS,
    long_dwell_bypass_ms: int = 120_000,
    embed_reaper_interval_secs: int = 300,
    embed_reaper_batch_size: int = 50,
    embed_orphan_stale_secs: int = 900,
    classification_enabled: bool = False,
    classification_recipe_path: str | None = None,
    eval_linkage_gh_pr_lookup: bool = False,
    typesafe_api_key_op_ref: object = "",
) -> Starlette:
    server = BrainServer(
        db_path=db_path,
        data_dir=data_dir,
        inference_base_url=inference_base_url,
        inference_timeout_secs=inference_timeout_secs,
        enrichment_model=enrichment_model,
        embedding_model=embedding_model,
        query_model=query_model,
        poll_interval_secs=poll_interval_secs,
        enrichment_batch_size=enrichment_batch_size,
        session_stale_secs=session_stale_secs,
        max_claim_batch=max_claim_batch,
        enrichment_profiles=enrichment_profiles,
        lock_timeout_ms=lock_timeout_ms,
        long_dwell_bypass_ms=long_dwell_bypass_ms,
        embed_reaper_interval_secs=embed_reaper_interval_secs,
        embed_reaper_batch_size=embed_reaper_batch_size,
        embed_orphan_stale_secs=embed_orphan_stale_secs,
        classification_enabled=classification_enabled,
        classification_recipe_path=classification_recipe_path,
        eval_linkage_gh_pr_lookup=eval_linkage_gh_pr_lookup,
    )

    if _meter:
        _resolved_db_path = server.db_path

        def _observe_queue_depths(callback_options):
            try:
                conn = sqlite3.connect(f"file:{_resolved_db_path}?mode=ro", uri=True)
                try:
                    conn.execute("PRAGMA secure_delete=ON")
                    for source, status, count in _collect_queue_depths(conn):
                        yield otel_metrics.Observation(count, {"source": source, "status": status})
                finally:
                    conn.close()
            except Exception:
                pass

        import opentelemetry.metrics as otel_metrics

        _meter.create_observable_gauge(
            "hippo.brain.enrichment.queue_depth",
            callbacks=[_observe_queue_depths],
            description="Enrichment queue sizes",
        )

        def _observe_classification_depths(callback_options):
            try:
                conn = sqlite3.connect(f"file:{_resolved_db_path}?mode=ro", uri=True)
                try:
                    conn.execute("PRAGMA secure_delete=ON")
                    for status, count in _collect_classification_depths(conn):
                        yield otel_metrics.Observation(count, {"status": status})
                finally:
                    conn.close()
            except Exception:
                pass

        _meter.create_observable_gauge(
            "hippo.brain.classification.queue_depth",
            callbacks=[_observe_classification_depths],
            description="Classification rows by status",
        )

    @asynccontextmanager
    async def lifespan(_app: Starlette):
        starting = asyncio.ensure_future(
            asyncio.to_thread(_start_jev, server, typesafe_api_key_op_ref)
        )
        try:
            key, key_server = await asyncio.shield(starting)
        except asyncio.CancelledError:
            # Cancelling asyncio.to_thread leaves the worker running. It can still open the key
            # socket.
            _, started = await starting
            if started is not None:
                await asyncio.to_thread(started.close)
            raise
        try:
            server.use_jev_key(key)
            server.start_enrichment()
            yield
        finally:
            try:
                await server.stop_enrichment()
            finally:
                try:
                    server.close()
                finally:
                    if key_server is not None:
                        await asyncio.to_thread(key_server.close)

    app = Starlette(
        routes=server.get_routes(),
        lifespan=lifespan,
        middleware=[Middleware(BaseHTTPMiddleware, dispatch=_require_local_http)],
    )
    return app
