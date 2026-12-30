from __future__ import annotations

import logging
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from hippo_brain.auto_memory import claim_pending_memories
from hippo_brain.browser_enrichment import claim_pending_browser_events
from hippo_brain.claude_sessions import claim_pending_claude_segments
from hippo_brain.enrichment import claim_pending_events_by_session
from hippo_brain.opencode_sessions import claim_pending_opencode_segments
from hippo_brain.workflow_enrichment import claim_pending_workflow_runs

if TYPE_CHECKING:
    from hippo_brain.server import BrainServer

logger = logging.getLogger("hippo_brain")

ClaimFn = Callable[["sqlite3.Connection", "BrainServer"], list[Any]]
EnrichFn = Callable[["BrainServer", list[Any], "sqlite3.Connection | None"], Awaitable[None]]


@dataclass(frozen=True)
class EnrichmentSource:
    name: str
    claim: ClaimFn
    enrich: EnrichFn
    queue_table: str
    queue_key: str
    # The ``queue_key`` values of one claimed item.
    row_ids: Callable[[Any], list[int]]
    propagate_claim_errors: bool = False


def _dict_ids(rows: list[dict]) -> list[int]:
    return [row["id"] for row in rows]


def _claim_shell(conn: sqlite3.Connection, server: BrainServer) -> list[Any]:
    return claim_pending_events_by_session(
        conn,
        server.enrichment_batch_size,
        "brain-enrichment",
        server.session_stale_secs,
        max_claim_batch=server.max_claim_batch,
        stale_lock_timeout_ms=server.lock_timeout_ms,
    )


def _claim_claude(conn: sqlite3.Connection, server: BrainServer) -> list[Any]:
    return claim_pending_claude_segments(
        conn,
        "brain-enrichment",
        max_claim_batch=server.item_claim_limit,
        stale_lock_timeout_ms=server.lock_timeout_ms,
    )


def _claim_browser(conn: sqlite3.Connection, server: BrainServer) -> list[Any]:
    return claim_pending_browser_events(
        conn,
        "brain-enrichment",
        stale_secs=60,
        max_claim_batch=server.max_claim_batch,
        stale_lock_timeout_ms=server.lock_timeout_ms,
        long_dwell_bypass_ms=server.long_dwell_bypass_ms,
    )


def _claim_workflow(conn: sqlite3.Connection, server: BrainServer) -> list[Any]:
    return claim_pending_workflow_runs(
        conn,
        "brain-enrichment",
        stale_lock_timeout_ms=server.lock_timeout_ms,
        max_claim_batch=server.item_claim_limit,
    )


def _claim_opencode(conn: sqlite3.Connection, server: BrainServer) -> list[Any]:
    return claim_pending_opencode_segments(
        conn,
        "brain-enrichment",
        max_claim_batch=server.item_claim_limit,
        stale_lock_timeout_ms=server.lock_timeout_ms,
    )


def _claim_memory(conn: sqlite3.Connection, server: BrainServer) -> list[Any]:
    return claim_pending_memories(
        conn,
        worker_id="brain-enrichment",
        limit=server.item_claim_limit,
        stale_lock_timeout_ms=server.lock_timeout_ms,
    )


def build_enrichment_sources() -> tuple[EnrichmentSource, ...]:
    return (
        EnrichmentSource(
            "shell",
            _claim_shell,
            lambda s, c, conn: s._enrich_shell_batches(c, conn),
            "enrichment_queue",
            "event_id",
            _dict_ids,
            propagate_claim_errors=True,
        ),
        EnrichmentSource(
            "claude",
            _claim_claude,
            lambda s, c, _conn: s._enrich_claude_batches(c),
            "agentic_enrichment_queue",
            "session_id",
            _dict_ids,
        ),
        EnrichmentSource(
            "browser",
            _claim_browser,
            lambda s, c, _conn: s._enrich_browser_batches(c),
            "browser_enrichment_queue",
            "browser_event_id",
            _dict_ids,
        ),
        EnrichmentSource(
            "workflow",
            _claim_workflow,
            lambda s, c, _conn: s._enrich_workflow_runs(c),
            "workflow_enrichment_queue",
            "run_id",
            lambda run_id: [run_id],
        ),
        EnrichmentSource(
            "opencode",
            _claim_opencode,
            lambda s, c, _conn: s._enrich_opencode_batches(c),
            "agentic_enrichment_queue",
            "session_id",
            _dict_ids,
        ),
        EnrichmentSource(
            "claude-auto-memory",
            _claim_memory,
            lambda s, c, _conn: s._enrich_memory_claims(c),
            "memory_enrichment_queue",
            "revision_id",
            lambda claim: [claim.revision_id],
        ),
    )


ENRICHMENT_SOURCES: tuple[EnrichmentSource, ...] = build_enrichment_sources()


def claim_all_sources(conn: sqlite3.Connection, server: BrainServer) -> dict[str, list[Any]]:
    claims: dict[str, list[Any]] = {}
    for source in ENRICHMENT_SOURCES:
        try:
            claims[source.name] = source.claim(conn, server)
        except Exception as e:
            if source.propagate_claim_errors:
                raise
            if source.name == "claude":
                logger.debug("no claude segments to process: %s", e)
            else:
                logger.warning("%s claim error: %s", source.name, e, exc_info=True)
            claims[source.name] = []
    return claims


def renew_claims(conn: sqlite3.Connection, claims: dict[str, list[Any]], now_ms: int) -> None:
    """Refresh the locks of rows this process still works on.

    Without this a request slower than the lock timeout is claimed again while it runs. A
    crashed brain renews nothing, so its rows still go stale.
    """
    for source in ENRICHMENT_SOURCES:
        rows = [(now_ms, i) for item in claims.get(source.name, []) for i in source.row_ids(item)]
        if rows:
            # Table and column names come from the constants above.
            conn.executemany(
                f"UPDATE {source.queue_table} SET locked_at = ? "
                f"WHERE {source.queue_key} = ? AND status = 'processing'",
                rows,
            )
    conn.commit()


async def enrich_all_sources(
    server: BrainServer,
    claims: dict[str, list[Any]],
    conn: sqlite3.Connection,
) -> None:
    import asyncio

    await asyncio.gather(
        *(source.enrich(server, claims.get(source.name, []), conn) for source in ENRICHMENT_SOURCES)
    )
