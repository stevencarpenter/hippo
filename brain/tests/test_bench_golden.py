from __future__ import annotations

import json
from pathlib import Path

import pytest

from hippo_brain.bench.downstream_proxy import run_downstream_proxy_pass

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "golden_corpus_v1"


GOLDEN_RANKED_RESULTS: dict[str, list[str]] = {
    "g1": ["shell-001", "shell-002", "browser-004"],
    "g2": ["shell-002", "claude-003", "shell-001"],
    "g3": ["browser-004", "shell-001", "claude-003"],
    "g4": ["browser-004", "claude-003", "shell-001"],
    "g5": ["shell-005", "shell-001", "claude-003"],
    "g6": ["shell-001", "claude-003", "workflow-006"],
    "g7": ["shell-005", "claude-007", "browser-004"],
    "g8": ["shell-001", "claude-003", "shell-002", "browser-004", "browser-008"],
}


def _load_qa() -> list[dict]:
    items: list[dict] = []
    with (FIXTURE_DIR / "qa.jsonl").open() as f:
        for line in f:
            line = line.strip()
            if line:
                items.append(json.loads(line))
    return items


def _stub_search_factory(ranked: dict[str, list[str]]):
    qa = _load_qa()
    by_question = {item["question"]: item["qa_id"] for item in qa}

    def _search(_conn, query, _query_vec, mode=None, limit=10, tuning=None):
        qa_id = by_question[query]
        ids = ranked[qa_id][:limit]
        return [{"event_id": eid} for eid in ids]

    return _search


def test_golden_retrieval_scores() -> None:
    qa = _load_qa()
    expected = json.loads((FIXTURE_DIR / "expected_scores.json").read_text())

    search_fn = _stub_search_factory(GOLDEN_RANKED_RESULTS)
    result = run_downstream_proxy_pass(
        conn=object(),
        qa_items=qa,
        embedding_fn=lambda q: [0.0] * 8,
        search_fn=search_fn,
    )

    assert result["qa_count"] == expected["qa_count"]
    for mode_name in ("hybrid", "semantic", "lexical"):
        actual_mode = result["modes"][mode_name]
        expected_mode = expected["modes"][mode_name]
        for metric in ("hit_at_1", "hit_at_3", "hit_at_5", "hit_at_10", "mrr", "ndcg_at_10"):
            assert actual_mode[metric] == pytest.approx(expected_mode[metric], abs=1e-4), (
                f"{mode_name}.{metric}: got {actual_mode[metric]}, expected {expected_mode[metric]}"
            )


def test_golden_catches_rank_regression() -> None:
    regressed = dict(GOLDEN_RANKED_RESULTS)
    for qa_id in ("g1", "g4", "g5"):
        gold_list = GOLDEN_RANKED_RESULTS[qa_id]
        gold = next(eid for eid in gold_list if eid.endswith(qa_id[1:].zfill(3)))
        regressed[qa_id] = ["decoy-a", "decoy-b", "decoy-c", "decoy-d", gold]

    qa = _load_qa()
    expected = json.loads((FIXTURE_DIR / "expected_scores.json").read_text())
    expected_hit_at_1 = expected["modes"]["hybrid"]["hit_at_1"]
    expected_mrr = expected["modes"]["hybrid"]["mrr"]

    search_fn = _stub_search_factory(regressed)
    result = run_downstream_proxy_pass(
        conn=object(),
        qa_items=qa,
        embedding_fn=lambda q: [0.0] * 8,
        search_fn=search_fn,
    )

    actual_hit_at_1 = result["modes"]["hybrid"]["hit_at_1"]
    actual_mrr = result["modes"]["hybrid"]["mrr"]

    assert (expected_hit_at_1 - actual_hit_at_1) >= 0.30, (
        f"Hit@1 should drop by >=0.30 after rank-flip; got {expected_hit_at_1} -> {actual_hit_at_1}"
    )
    assert (expected_mrr - actual_mrr) >= 0.10, (
        f"MRR should drop by >=0.10 after rank-flip; got {expected_mrr} -> {actual_mrr}"
    )
