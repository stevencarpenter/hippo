"""Compact agent-oriented query API over evidence packets (SNUG-124).

Single entry surface for agent moves: what is known, show evidence, recent
changes, and prior decisions — each returns a bounded answer plus evidence
packets and lightweight source-health freshness hints.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from hippo_brain.conflict_detection import analyze_conflicts, apply_conflict_confidence_caps
from hippo_brain.decision_evidence import NOTICE, NO_MATCH, OVER_BUDGET, decision_hits
from hippo_brain.mcp_queries import MAX_LIMIT, parse_since
from hippo_brain.projects import infer_project
from hippo_brain.retrieval import Filters, SearchResult, search
from hippo_brain.retrieval_eligibility import include_excluded_from_env
from hippo_brain.source_filters import CLAUDE_AUTO_MEMORY_SOURCE
from hippo_brain.source_freshness import aggregate_freshness_from_packets

AGENT_QUERY_MODES = frozenset({"known", "evidence", "recent", "decisions", "decision_evidence"})
AGENT_QUERY_SOURCES = frozenset(
    {"", "shell", "claude", "browser", "workflow", CLAUDE_AUTO_MEMORY_SOURCE}
)

DEFAULT_LIMIT = 10
MAX_ANSWER_CHARS = 2000
MAX_SUMMARY_CHARS = 400
MAX_DETAIL_CHARS = 600
MAX_DETAILS = 5
DECISIONS_CANDIDATE_MULTIPLIER = 3


@dataclass(frozen=True)
class AgentQueryRequest:
    query: str
    mode: str = "known"
    source: str = ""
    since: str = ""
    project: str = ""
    branch: str = ""
    limit: int = DEFAULT_LIMIT
    include_excluded: bool = False


def clamp_limit(limit: int) -> int:
    if limit <= 0:
        return 0
    return min(limit, MAX_LIMIT)


def _truncate(text: str, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    return text[: max(max_len - 1, 1)] + "…"


def _filters_from_request(req: AgentQueryRequest) -> Filters:
    since_ms = parse_since(req.since)
    return Filters(
        project=req.project or None,
        since_ms=since_ms or None,
        source=req.source or None,
        branch=req.branch or None,
        include_excluded=req.include_excluded or include_excluded_from_env(),
    )


def _retrieval_mode(req: AgentQueryRequest) -> str:
    if req.mode == "recent":
        return "recent"
    return "hybrid"


def _compact_hit(result: SearchResult, *, include_decisions: bool) -> dict[str, Any]:
    hit: dict[str, Any] = {
        "uuid": result.uuid,
        "score": result.score,
        "score_semantics": result.score_semantics,
        "summary": _truncate(result.summary or "", MAX_SUMMARY_CHARS),
        "captured_at": result.captured_at,
        "cwd": result.cwd,
        "git_branch": result.git_branch,
        "outcome": result.outcome,
        "evidence": list(result.evidence),
        "confidence": dict(result.confidence) if result.confidence else {},
        "key_decisions": [
            _truncate(d, MAX_DETAIL_CHARS) for d in result.key_decisions[:MAX_DETAILS]
        ],
        "problems_encountered": [
            _truncate(p, MAX_DETAIL_CHARS) for p in result.problems_encountered[:MAX_DETAILS]
        ],
    }
    if include_decisions and result.design_decisions:
        hit["design_decisions"] = list(result.design_decisions)
    return hit


def _compose_known_answer(hits: list[dict[str, Any]]) -> str:
    if not hits:
        return "No matching knowledge found."
    lines = [f"- {_truncate(h.get('summary', ''), 300)}" for h in hits[:5]]
    return _truncate("\n".join(lines), MAX_ANSWER_CHARS)


def _compose_evidence_answer(hits: list[dict[str, Any]]) -> str:
    if not hits:
        return "No evidence found for this query."
    total_packets = sum(len(h.get("evidence") or []) for h in hits)
    return (
        f"Found {len(hits)} knowledge hit(s) with {total_packets} evidence packet(s). "
        "See hits[].evidence for inspectable citations."
    )


def _compose_decisions_answer(hits: list[dict[str, Any]]) -> str:
    if not hits:
        return "No prior design decisions matched this query."
    count = sum(len(h.get("design_decisions") or []) for h in hits)
    return f"Found {len(hits)} knowledge node(s) documenting {count} design decision(s)."


def _compose_answer(mode: str, hits: list[dict[str, Any]]) -> str:
    if mode == "evidence":
        return _compose_evidence_answer(hits)
    if mode == "decisions":
        return _compose_decisions_answer(hits)
    if not hits:
        if mode == "recent":
            return "No recent knowledge matched this topic."
        return "No matching knowledge found."
    return _compose_known_answer(hits)


def refresh_agent_query_response(result: dict[str, Any]) -> None:
    """Rebuild delivery summaries without inventing consistency after evidence is omitted."""
    hits = result["hits"]
    packets = [packet for hit in hits for packet in hit.get("evidence", [])]
    refs = {packet.get("ref") for packet in packets}
    hit_refs = {
        hit.get("uuid"): {packet.get("ref") for packet in hit.get("evidence", [])} for hit in hits
    }
    previous = result.get("conflicts") or {}
    conflicts = [
        conflict
        for conflict in previous.get("conflicts", [])
        if conflict.get("sides")
        and all(
            side.get("uuid") in hit_refs
            and set(side.get("evidence_refs", [])).issubset(hit_refs[side.get("uuid")])
            for side in conflict["sides"]
        )
    ]
    staleness = previous.get("staleness")
    if staleness and not set(staleness.get("evidence_refs", [])).issubset(refs):
        staleness = None
    omitted = (
        previous.get("details_omitted", False)
        or conflicts != previous.get("conflicts", [])
        or staleness != previous.get("staleness")
    )
    messages = [staleness["message"]] if staleness else []
    messages.extend(conflict["message"] for conflict in conflicts)
    if omitted:
        messages.insert(
            0,
            "Conflict or staleness details were omitted to fit the response budget. "
            "Do not infer consistency from the remaining notes.",
        )
    report = {
        **previous,
        "staleness": staleness,
        "conflicts": conflicts,
        "summary": " ".join(messages),
    }
    if omitted:
        report["details_omitted"] = True
    # Keep the earlier risk flag and confidence caps even when its details no longer fit.
    result["conflicts"] = report
    result["freshness"] = aggregate_freshness_from_packets(packets)
    answer = (
        _compose_answer(result["mode"], hits)
        if hits
        else "No complete evidence hit fit within the response budget."
    )
    if report["summary"]:
        answer += f"\n\nConflict/staleness: {report['summary']}"
    result["answer"] = _truncate(answer, MAX_ANSWER_CHARS)


def agent_query_parameters(req: AgentQueryRequest) -> tuple[Filters, int]:
    if req.mode not in AGENT_QUERY_MODES:
        raise ValueError(f"unknown mode: {req.mode!r}")
    if req.mode == "decision_evidence" and (
        not isinstance(req.query, str) or len(req.query) > 1024
    ):
        raise ValueError("decision_evidence query must be text of at most 1024 characters")
    if req.source not in AGENT_QUERY_SOURCES:
        raise ValueError(f"unsupported source filter: {req.source!r}")
    limit = clamp_limit(req.limit)
    fetch_limit = (
        min(limit * DECISIONS_CANDIDATE_MULTIPLIER, MAX_LIMIT) if req.mode == "decisions" else limit
    )
    return _filters_from_request(req), fetch_limit


def run_agent_query(
    conn: sqlite3.Connection,
    req: AgentQueryRequest,
    query_vec: Sequence[float] | None = None,
    *,
    backend=None,
    results: list[SearchResult] | None = None,
) -> dict[str, Any]:
    """Execute a compact agent query and return a bounded response dict."""
    filters, fetch_limit = agent_query_parameters(req)
    limit = clamp_limit(req.limit)
    if limit == 0:
        return {
            "mode": req.mode,
            "query": req.query,
            "answer": "limit must be greater than 0",
            "hits": [],
            "freshness": {},
            "conflicts": {
                "staleness": None,
                "conflicts": [],
                "has_unresolved_conflicts": False,
                "summary": "",
            },
            "limit": 0,
            "truncated": False,
        }

    if req.mode == "decision_evidence" and not filters.project:
        filters = replace(filters, project=infer_project(conn, req.query))
    if results is None:
        results = search(
            conn,
            req.query,
            query_vec,
            filters,
            mode=_retrieval_mode(req),
            limit=fetch_limit,
            backend=backend,
        )
    if req.mode == "decision_evidence":
        hits, truncated = decision_hits(conn, results[:fetch_limit], req.query, filters)
        return {
            "mode": req.mode,
            "query": req.query,
            # An over-budget citation is not evidence that no reply exists.
            "answer": NOTICE if hits else OVER_BUDGET if truncated else NO_MATCH,
            "hits": hits,
            "limit": limit,
            "truncated": truncated,
            "freshness": {},
            "conflicts": {},
        }
    if req.mode == "decisions":
        results = [r for r in results if r.design_decisions]

    truncated = len(results) > limit
    results = results[:limit]
    hits = [_compact_hit(r, include_decisions=True) for r in results]

    conflict_report = analyze_conflicts(hits)
    apply_conflict_confidence_caps(hits, conflict_report)
    for hit in hits:
        if "design_decisions" in hit:
            hit["design_decisions"] = [
                {
                    k: _truncate(str(d[k]), MAX_DETAIL_CHARS)
                    for k in ("considered", "chosen", "reason")
                    if k in d
                }
                for d in hit["design_decisions"][:MAX_DETAILS]
            ]

    all_packets: list[dict[str, Any]] = []
    for hit in hits:
        all_packets.extend(hit.get("evidence") or [])

    answer = _compose_answer(req.mode, hits)
    if conflict_report.get("summary"):
        answer = _truncate(
            f"{answer}\n\nConflict/staleness: {conflict_report['summary']}",
            MAX_ANSWER_CHARS,
        )

    return {
        "mode": req.mode,
        "query": req.query,
        "answer": answer,
        "hits": hits,
        "freshness": aggregate_freshness_from_packets(all_packets),
        "conflicts": conflict_report,
        "limit": limit,
        "truncated": truncated,
    }


def _default_db_path() -> Path:
    return Path.home() / ".local" / "share" / "hippo" / "hippo.db"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="hippo-agent-query",
        description="Compact agent query API (answer + evidence packets).",
    )
    parser.add_argument("query", help="Natural language query")
    parser.add_argument(
        "--mode",
        choices=sorted(AGENT_QUERY_MODES),
        default="known",
        help="known | evidence | recent | decisions | decision_evidence",
    )
    parser.add_argument(
        "--source", default="", help="shell|claude|browser|workflow|claude-auto-memory"
    )
    parser.add_argument("--since", default="", help="Time window like 24h, 7d")
    parser.add_argument("--project", default="")
    parser.add_argument("--branch", default="")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    parser.add_argument("--include-excluded", action="store_true")
    parser.add_argument("--db", type=Path, default=None)
    args = parser.parse_args(argv)

    req = AgentQueryRequest(
        query=args.query,
        mode=args.mode,
        source=args.source,
        since=args.since,
        project=args.project,
        branch=args.branch,
        limit=args.limit,
        include_excluded=args.include_excluded,
    )

    db_path = args.db or _default_db_path()
    if not db_path.exists():
        print(f"database not found: {db_path}", file=sys.stderr)
        return 1

    try:
        from hippo_brain.vector_store import open_conn

        conn = open_conn(str(db_path))
    except ImportError:
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA secure_delete=ON")

    try:
        payload = run_agent_query(conn, req)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        conn.close()

    json.dump(payload, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
