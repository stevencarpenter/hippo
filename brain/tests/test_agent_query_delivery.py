"""Check the response an agent receives after MCP size limits are applied."""

import asyncio
import json
import sqlite3

import pytest

from hippo_brain.mcp import RESULT_BUDGET_CHARS, _state, agent_query
from hippo_brain.retrieval import SearchResult


def result(index, *, packets=2, excerpt_chars=8000, outcome=None):
    return SearchResult(
        uuid=f"node-{index}",
        score=0.9,
        summary=f"FINDING_{index}: inspect the authored parser fixture.",
        embed_text="",
        outcome=outcome,
        tags=[],
        cwd="/authored/repo",
        git_branch="main",
        captured_at=1000 + index,
        design_decisions=[{"chosen": f"choice-{index}", "reason": "authored note"}],
        evidence=[
            {"ref": f"shell-{index * 100 + packet + 1}", "excerpt": "x" * excerpt_chars}
            for packet in range(packets)
        ],
        confidence={"level": "high", "score": 0.9},
    )


def query(monkeypatch, results, *, mode="known", text="authored parser"):
    async def search(*args, **kwargs):
        return results, {}

    monkeypatch.setattr("hippo_brain.mcp._search_context", search)
    monkeypatch.setattr("hippo_brain.mcp._open_retrieval_conn", lambda: sqlite3.connect(":memory:"))
    monkeypatch.setattr(_state, "inference_client", None)
    return asyncio.run(agent_query(text, mode=mode))


def assert_bounded(response):
    assert (
        len(json.dumps(response, separators=(",", ":"), ensure_ascii=False)) <= RESULT_BUDGET_CHARS
    )


@pytest.mark.parametrize("mode", ["known", "recent", "evidence", "decisions"])
def test_answer_describes_only_returned_hits(monkeypatch, mode):
    response = query(monkeypatch, [result(0), result(1)], mode=mode)
    assert_bounded(response)
    assert response["truncated"] is True
    assert [hit["uuid"] for hit in response["hits"]] == ["node-0"]
    if mode in {"known", "recent"}:
        assert "FINDING_0" in response["answer"]
        assert "FINDING_1" not in response["answer"]
    elif mode == "evidence":
        assert "1 knowledge hit(s) with 2 evidence packet(s)" in response["answer"]
    else:
        assert "1 knowledge node(s) documenting 1 design decision(s)" in response["answer"]


def test_packet_count_describes_only_returned_packets(monkeypatch):
    response = query(monkeypatch, [result(0, packets=100, excerpt_chars=500)], mode="evidence")
    assert_bounded(response)
    [hit] = response["hits"]
    count = len(hit["evidence"])
    assert 0 < count < 100
    assert hit["evidence_total"] == 100
    assert f"1 knowledge hit(s) with {count} evidence packet(s)" in response["answer"]


def test_omitted_conflict_details_do_not_return_hidden_claims_or_erase_warning(monkeypatch):
    response = query(monkeypatch, [result(0, outcome="success"), result(1, outcome="failure")])
    assert_bounded(response)
    assert [hit["uuid"] for hit in response["hits"]] == ["node-0"]
    assert "FINDING_1" not in json.dumps(response)
    assert response["conflicts"]["has_unresolved_conflicts"] is True
    assert response["conflicts"]["details_omitted"] is True
    assert response["conflicts"]["conflicts"] == []
    assert "omitted" in response["answer"].lower()
    assert response["hits"][0]["confidence"]["level"] == "medium"


def test_no_complete_packet_fits_is_not_reported_as_no_history(monkeypatch):
    response = query(monkeypatch, [result(0, packets=1, excerpt_chars=RESULT_BUDGET_CHARS * 2)])
    assert_bounded(response)
    assert response["truncated"] is True
    assert response["hits"] == []
    assert "FINDING_0" not in response["answer"]
    assert "response budget" in response["answer"]
    assert "No matching knowledge found" not in response["answer"]


def test_oversized_response_metadata_returns_bounded_error(monkeypatch):
    response = query(monkeypatch, [], text="q" * RESULT_BUDGET_CHARS)
    assert_bounded(response)
    assert "error" in response and "response budget" in response["error"]


def test_aggregate_freshness_contains_only_returned_sources(monkeypatch):
    retained, omitted = result(0), result(1)
    for packet in retained.evidence:
        packet["freshness"] = {"source": "shell", "status": "fresh"}
    for packet in omitted.evidence:
        packet["freshness"] = {"source": "claude", "status": "stale"}
    response = query(monkeypatch, [retained, omitted])
    assert_bounded(response)
    assert [hit["uuid"] for hit in response["hits"]] == ["node-0"]
    assert response["freshness"] == {"shell": {"source": "shell", "status": "fresh"}}


def test_staleness_warning_survives_multiple_bounding_iterations(monkeypatch):
    rows = [result(index) for index in range(3)]
    for row in rows:
        for packet in row.evidence:
            packet["freshness"] = {"source": "shell", "status": "stale"}
    response = query(monkeypatch, rows)
    assert_bounded(response)
    assert [hit["uuid"] for hit in response["hits"]] == ["node-0"]
    assert "FINDING_1" not in json.dumps(response) and "FINDING_2" not in json.dumps(response)
    assert response["conflicts"]["details_omitted"] is True
    assert "staleness details were omitted" in response["answer"]
    assert response["hits"][0]["confidence"]["level"] == "medium"
    assert response["freshness"]["shell"]["status"] == "stale"


@pytest.mark.parametrize("text", ["引用😀", 'quote" slash\\ newline\n'])
def test_exact_cap_and_one_character_over_use_serialized_character_count(monkeypatch, text):
    rows = [result(0, excerpt_chars=10), result(1, excerpt_chars=10)]
    for row in rows:
        row.summary += text
        row.evidence[0]["excerpt"] = text
    baseline = query(monkeypatch, rows, text=text)
    size = len(json.dumps(baseline, separators=(",", ":"), ensure_ascii=False))
    monkeypatch.setattr("hippo_brain.mcp.RESULT_BUDGET_CHARS", size)
    assert query(monkeypatch, rows, text=text) == baseline
    monkeypatch.setattr("hippo_brain.mcp.RESULT_BUDGET_CHARS", size - 1)
    bounded = query(monkeypatch, rows, text=text)
    assert len(json.dumps(bounded, separators=(",", ":"), ensure_ascii=False)) <= size - 1
    assert bounded["truncated"] is True and len(bounded["hits"]) == 1
    assert "FINDING_1" not in bounded["answer"]


@pytest.mark.parametrize("mode", ["known", "recent", "evidence", "decisions"])
def test_small_response_keeps_its_existing_answer(monkeypatch, mode):
    response = query(
        monkeypatch, [result(0, excerpt_chars=10), result(1, excerpt_chars=10)], mode=mode
    )
    assert_bounded(response)
    assert response["truncated"] is False
    assert len(response["hits"]) == 2
    if mode in {"known", "recent"}:
        assert "FINDING_0" in response["answer"] and "FINDING_1" in response["answer"]
    elif mode == "evidence":
        assert "2 knowledge hit(s) with 4 evidence packet(s)" in response["answer"]
    else:
        assert "2 knowledge node(s) documenting 2 design decision(s)" in response["answer"]
