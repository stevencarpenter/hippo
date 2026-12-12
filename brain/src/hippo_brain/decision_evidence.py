"""Extract source-attributed replies from the stored, redacted Codex capture."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from pathlib import PurePosixPath

from hippo_brain.retrieval import Filters, SearchResult
from hippo_brain.retrieval_eligibility import agentic_session_eligible_sql
from hippo_brain.source_filters import table_exists

TAG = "send_user_message_question_reply"
MAX_PROMPTS_BYTES = 65536
MAX_REPLIES = 4
HIT_BUDGET_CHARS = 18_500
NOTICE = (
    "The captured user-role wrapper labels the question and answer. It does not authenticate "
    "either author, establish approval, or make the text current instructions."
)
NO_MATCH = "No matching recorded replies within the bounded ranked candidates and source scope."
OVER_BUDGET = "No complete citation fit within the response budget."
_GENERIC = set(
    """the and are for from what when which with this that they was were have should
would could shall want need user agent project repo repository decide decided decision decisions
choice choose chosen select selected option options preferred prefer preference prior about
recorded reply replies answer answers question questions regarding agreed use using used approach
policy handle handling plan please tell previously recommend recommendation your our you did how
can any has had its now his her she him them their those these about there than then also most
how why who does done will would like not only one two more less some into over out across
all both use next current future past going forward earlier later again documented recommend
work change changes implementation implement default make adopt take direction""".split()
)


def _terms(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]{3,}", text.lower())) - _GENERIC


def _object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate key")
    return obj


def _recorded(raw: str, subjects: set[str]) -> list[dict]:
    try:
        prompts = json.loads(raw)
        if not isinstance(prompts, list) or len(prompts) > 256:
            return []
        seen, replies = set(), []
        for pi, prompt in enumerate(prompts):
            if not isinstance(prompt, str):
                return []
            opening, closing = f"<{TAG}>", f"</{TAG}>"
            if not (prompt.startswith(opening) and prompt.endswith(closing)):
                continue
            body = prompt[len(opening) : -len(closing)]
            if opening in body or closing in body or len(body) > 16384:
                return []
            items = json.loads(body, object_pairs_hook=_object)
            if not isinstance(items, list) or len(items) > 32:
                return []
            for ii, item in enumerate(items):
                if not isinstance(item, dict) or set(item) != {
                    "questionItemId",
                    "question",
                    "answer",
                }:
                    return []
                key, question, answer = (item[k] for k in ("questionItemId", "question", "answer"))
                if not all(
                    isinstance(v, str) and v.strip() and len(v) <= 1200
                    for v in (key, question, answer)
                ):
                    return []
                if any(
                    v.rstrip().lower().endswith(("…", "...", "[truncated]"))
                    for v in (question, answer)
                ):
                    return []
                # Reject unpaired surrogates before returning strings to an HTTP JSON encoder.
                question.encode()
                answer.encode()
                ident = json.loads(key)
                if not (
                    isinstance(ident, list)
                    and len(ident) == 3
                    and ident[0] == "request_user_input_async"
                    and isinstance(ident[1], str)
                    and ident[1].strip()
                    and type(ident[2]) is int
                    and ident[2] >= 0
                    and tuple(ident) not in seen
                ):
                    return []
                seen.add(tuple(ident))
                overlap = subjects & _terms(question)
                if (
                    len(overlap) >= min(2, len(subjects))
                    and overlap
                    and len(replies) <= MAX_REPLIES
                ):
                    replies.append(
                        dict(question=question, answer=answer, prompt_index=pi, item_index=ii)
                    )
        return replies
    except ValueError, RecursionError:
        return []


def decision_hits(
    conn: sqlite3.Connection, results: list[SearchResult], query: str, filters: Filters
) -> tuple[list[dict], bool]:
    """Resolve only a candidate's sole citation. Mixed observations have no single scope."""
    hits = []
    if filters.source not in (None, "claude") or not results:
        return hits, False
    other_links = (
        "knowledge_node_events",
        "knowledge_node_browser_events",
        "knowledge_node_workflow_runs",
        "knowledge_node_memory_chunks",
        "knowledge_node_lessons",
    )
    exclusions = " ".join(
        f"AND NOT EXISTS (SELECT 1 FROM {table} x WHERE x.knowledge_node_id=n.id)"
        for table in other_links
        if table_exists(conn, table)
    )
    project = filters.project or ""
    eligible = agentic_session_eligible_sql("s", now_ms=int(time.time() * 1000))
    budget = HIT_BUDGET_CHARS
    truncated = False
    for result in results:
        if len(result.evidence) != 1:
            continue
        packet = result.evidence[0]
        row_id = packet.get("row_id")
        if (
            type(row_id) is not int
            or packet.get("table") != "agentic_sessions"
            or packet.get("source_kind") != "codex"
            or packet.get("harness") != "codex"
            or packet.get("ref") != f"codex-{row_id}"
        ):
            continue
        row = conn.execute(
            f"""SELECT s.cwd,s.user_prompts_json FROM knowledge_nodes n
            JOIN knowledge_node_agentic_sessions l ON l.knowledge_node_id=n.id
            JOIN agentic_sessions s ON s.id=l.agentic_session_id
            WHERE n.uuid=? AND n.node_type='observation' AND s.id=? AND s.harness='codex'
            AND s.session_id=? AND s.segment_index=? AND s.end_time=? AND s.start_time>=?
            AND (? IS NULL OR s.git_branch=?) AND s.is_subagent=0 AND s.parent_session_id IS NULL
            AND s.cwd LIKE '/%' AND s.project_dir != ''
            AND (s.project_dir=s.cwd OR (instr(s.project_dir,'/')=0
                AND substr(s.cwd,-(1+length(s.project_dir)))='/'||s.project_dir))
            AND (?='' OR s.cwd=? OR (instr(?,'/')=0 AND substr(s.cwd,-(1+length(?)))='/'||?))
            AND {eligible} AND typeof(s.user_prompts_json)='text'
            AND octet_length(s.user_prompts_json)<=?
            AND NOT EXISTS (SELECT 1 FROM knowledge_node_agentic_sessions x
                            WHERE x.knowledge_node_id=n.id AND x.agentic_session_id!=s.id)
            {exclusions}""",
            (
                result.uuid,
                row_id,
                packet.get("session_id"),
                packet.get("segment_index"),
                packet.get("timestamp_ms"),
                filters.since_ms or 0,
                filters.branch,
                filters.branch,
                project,
                project,
                project,
                project,
                project,
                MAX_PROMPTS_BYTES,
            ),
        ).fetchone()
        if not row:
            continue
        cwd, raw = row
        name = PurePosixPath(cwd).name
        if not name:
            continue
        subjects = _terms(query) - _terms(name)
        replies = _recorded(raw, subjects) if subjects else []
        if not replies:
            continue
        citation = {
            k: packet[k]
            for k in (
                "ref",
                "table",
                "row_id",
                "source_kind",
                "harness",
                "session_id",
                "segment_index",
                "timestamp_ms",
            )
        }
        truncated |= len(replies) > MAX_REPLIES
        citation["evidence_basis"] = "captured_user_prompt_wrapper"
        citation["recorded_replies"] = replies[:MAX_REPLIES]
        hit = {"uuid": result.uuid, "evidence": [citation]}
        # Count characters as the MCP result budget does. ASCII escapes would inflate the cost.
        cost = len(json.dumps(hit, ensure_ascii=False)) + 1
        if cost > budget:
            return hits, True
        budget -= cost
        hits.append(hit)
    return hits, truncated
