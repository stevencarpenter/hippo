from __future__ import annotations

import asyncio
import json
import sqlite3

import pytest

from hippo_brain.agent_query import AgentQueryRequest, run_agent_query
from hippo_brain.retrieval import Filters, search

TAG = "send_user_message_question_reply"
Q = "Which shard cache should retain warm entries?"
A = "  Keep the SQLite shard cache.  "
QUERY = "shard cache"


def item(question=Q, answer=A, ordinal=0):
    return {
        "questionItemId": json.dumps(["request_user_input_async", "c", ordinal]),
        "question": question,
        "answer": answer,
    }


def wrap(*items):
    return f"<{TAG}>" + json.dumps(items) + f"</{TAG}>"


@pytest.fixture
def db(tmp_db):
    conn, _ = tmp_db
    conn.execute(
        "INSERT INTO knowledge_nodes(id,uuid,content,embed_text) VALUES (1,'n',?,?)",
        (json.dumps({"summary": "shard cache", "key_decisions": ["FALSE SECRET"]}), QUERY),
    )
    raw = json.dumps(
        ["UNRELATED PROMPT", wrap(item("What accent color?", "UNRELATED ANSWER", 1), item())]
    )
    conn.execute(
        """INSERT INTO agentic_sessions (id,session_id,harness,segment_index,start_time,end_time,cwd,project_dir,git_branch,summary_text,message_count,user_prompts_json,source_file) VALUES(8,'sess','codex',3,1,2,'/src/sand','sand','main','FALSE SECRET',4,?, '/private/transcript')""",
        (raw,),
    )
    conn.execute("INSERT INTO knowledge_node_agentic_sessions VALUES(1,8)")
    conn.execute(
        "INSERT INTO agentic_sessions(id,session_id,harness,project_dir,cwd,summary_text,start_time,end_time) "
        "VALUES(9,'other','codex','other','/src/other','other subject',1,2)"
    )
    conn.execute(
        "INSERT INTO workflow_runs(id,repo,head_sha,event,status,html_url,raw_json,first_seen_at,last_seen_at) "
        "VALUES(16,'sandbox/sand','sample','push','completed','','{}',1,2)"
    )
    conn.commit()
    return conn


def recall(conn, query=QUERY, results=None, **kwargs):
    return run_agent_query(
        conn, AgentQueryRequest(query, mode="decision_evidence", **kwargs), results=results
    )


def test_only_matching_complete_pair_on_citation(db):
    out = recall(db, project="sand", branch="main", source="claude")
    (hit,) = out["hits"]
    (packet,) = hit["evidence"]
    assert (
        hit["uuid"],
        packet["ref"],
        packet["row_id"],
        packet["session_id"],
        packet["segment_index"],
    ) == ("n", "codex-8", 8, "sess", 3)
    assert packet["evidence_basis"] == "captured_user_prompt_wrapper"
    assert packet["recorded_replies"] == [
        {"question": Q, "answer": A, "prompt_index": 1, "item_index": 1}
    ]
    text = json.dumps(out)
    for forbidden in ("UNRELATED", "FALSE SECRET", "/private", "/src", "source_path"):
        assert forbidden not in text
    assert "user-role" in out["answer"] and "current instructions" in out["answer"]
    assert not recall(db, query="sand decision")["hits"]
    for mode in ("known", "decisions", "recent", "evidence"):
        assert "recorded_replies" not in json.dumps(
            run_agent_query(db, AgentQueryRequest(QUERY, mode=mode))
        )


@pytest.mark.parametrize(
    "mutation",
    [
        "UPDATE agentic_sessions SET probe_tag='probe'",
        "UPDATE agentic_sessions SET is_subagent=1",
        "UPDATE agentic_sessions SET parent_session_id='other'",
        "UPDATE agentic_sessions SET harness='pi'",
        "UPDATE agentic_sessions SET end_time=9999999999999",
        "UPDATE knowledge_nodes SET node_type='synthesis'",
        "UPDATE agentic_sessions SET cwd='/src/elsewhere',project_dir='elsewhere'",
        "UPDATE agentic_sessions SET git_branch='other'",
        "INSERT INTO knowledge_node_workflow_runs VALUES(1,16)",
        "INSERT INTO knowledge_node_agentic_sessions VALUES(1,9)",
        "UPDATE agentic_sessions SET session_id='rewritten'",
        "UPDATE agentic_sessions SET segment_index=1",
        "UPDATE knowledge_nodes SET uuid='rewritten'",
        "UPDATE agentic_sessions SET user_prompts_json=NULL",
    ],
)
def test_rechecks_stored_row_not_just_ranked_citation(db, mutation):
    results = search(db, QUERY, None, Filters())
    assert results
    db.execute(mutation)
    out = recall(db, results=results, project="sand", branch="main", include_excluded=True)
    assert not out["hits"] and "bounded" in out["answer"]


@pytest.mark.parametrize(
    "prompt",
    [
        "prefix " + wrap(item()),
        wrap(item()) + "suffix",
        wrap(item())[:-2],
        wrap(item()) + wrap(item()),
        wrap(item(), item()),
        wrap({**item(), "answers": [A]}),
        wrap({**item(), "questionItemId": "bad"}),
        wrap(item(ordinal=True)),
        wrap(item(ordinal=-1)),
        wrap({**item(), "questionItemId": '["other", "c", 0]'}),
        wrap({**item(), "questionItemId": '["request_user_input_async", " ", 0]'}),
        wrap(item(answer="")),
        wrap(item(answer="a" * 1201)),
        wrap(item(answer="I would only approve if…")),
        wrap(item()).replace('"answer":', '"answer":"conflicting", "answer":'),
        wrap(item(question=Q + "\ud800")),
    ],
)
def test_incomplete_or_ambiguous_reply_is_never_evidence(db, prompt):
    db.execute("UPDATE agentic_sessions SET user_prompts_json=?", (json.dumps([prompt]),))
    assert not recall(db)["hits"]


def test_work_and_output_caps(db):
    raw = json.dumps([wrap(*(item(ordinal=n) for n in range(8)))])
    db.execute("UPDATE agentic_sessions SET user_prompts_json=?", (raw,))
    out = recall(db)
    assert out["truncated"]
    packet = out["hits"][0]["evidence"][0]
    assert [r["item_index"] for r in packet["recorded_replies"]] == [0, 1, 2, 3]
    db.execute(
        "UPDATE agentic_sessions SET user_prompts_json=?",
        (json.dumps(["x" * 65536, wrap(item())]),),
    )
    assert not recall(db)["hits"]


def test_mcp_uses_local_ranked_candidates_and_whole_hits(db, tmp_db, monkeypatch):
    from hippo_brain import mcp

    _, path = tmp_db
    monkeypatch.setattr(mcp, "_open_retrieval_conn", lambda: sqlite3.connect(path))
    out = asyncio.run(mcp.agent_query(QUERY, mode="decision_evidence"))
    assert out["hits"] == recall(db)["hits"] and out["hits"]
    monkeypatch.setattr(mcp, "RESULT_BUDGET_CHARS", 350)
    cut = asyncio.run(mcp.agent_query(QUERY, mode="decision_evidence"))
    assert cut["hits"] == [] and cut["truncated"]


def test_http_returns_same_evidence(db, tmp_db):
    from starlette.testclient import TestClient
    from tests.test_server import _make_app

    _, path = tmp_db
    response = TestClient(_make_app(str(path))).post(
        "/agent/query", json={"query": QUERY, "mode": "decision_evidence", "project": "sand"}
    )
    assert response.status_code == 200
    assert response.json() == recall(db, project="sand")
    assert response.json()["hits"]


def test_subject_gate_applies_inside_ranked_candidates_only(db):
    results = search(db, QUERY, None, Filters())
    assert results and not recall(db, results=[])["hits"]
    assert not recall(db, query="SQLite", results=results)["hits"]
    assert not recall(db, query="sand decision", results=results)["hits"]
    assert not recall(db, project="and", results=results)["hits"]
    assert not recall(db, project="/other/sand", results=results)["hits"]
    db.execute(
        "UPDATE agentic_sessions SET user_prompts_json=?",
        (json.dumps([wrap(item()), wrap(item(answer="Maybe later"))]),),
    )
    assert not recall(db, results=results)["hits"]


def _replace_prompts(conn, raw):
    conn.execute("UPDATE agentic_sessions SET user_prompts_json=? WHERE id=8", (raw,))
    conn.commit()


def test_non_ascii_replies_cost_characters_not_ascii_escapes(db):
    from hippo_brain.decision_evidence import NOTICE

    items = [item(Q + " " + "缓" * 900, "保留" * 450, k) for k in range(4)]
    body = json.dumps(items, ensure_ascii=False)
    _replace_prompts(db, json.dumps([f"<{TAG}>{body}</{TAG}>"], ensure_ascii=False))
    out = recall(db)
    assert len(out["hits"][0]["evidence"][0]["recorded_replies"]) == 4
    assert out["answer"] == NOTICE and not out["truncated"]


def test_citation_over_budget_abstains_without_claiming_no_history(db):
    from hippo_brain.decision_evidence import NO_MATCH, OVER_BUDGET

    # A control character serializes as six characters, so four valid replies exceed the budget.
    items = [item(Q + " " + "\x01" * 1100, "\x01" * 1100 + " kept", k) for k in range(4)]
    _replace_prompts(db, json.dumps([wrap(entry) for entry in items]))
    out = recall(db)
    assert (out["hits"], out["truncated"]) == ([], True)
    assert out["answer"] == OVER_BUDGET
    assert out["answer"] != NO_MATCH
