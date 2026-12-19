"""The A/A noise summary reads a cohort output directory. No Codex or model run."""

import json
import math

import pytest

from hippo_brain.bench import agent_benefit_aa_noise as noise


def cohort(tmp_path, runs):
    """An output directory with one record per run and a request budget journal. runs maps
    a run id to (phase, seconds, [(total, output, input, cached), ...]) and, optionally, the
    native terminal, which is "completed" by default."""
    budget = tmp_path / "request-budget"
    budget.mkdir()
    sequence = request = 0

    def event(body):
        nonlocal sequence
        (budget / f"{sequence:06d}.json").write_text(json.dumps(body))
        sequence += 1

    for run_id, (phase, seconds, usages, *terminal) in runs.items():
        task, slot = run_id.rsplit("-", 1)
        record = {
            "run_id": run_id,
            "task_id": task.split("-r")[0],
            "slot": slot,
            "phase": phase,
            "started_at_ms": 1_000,
            "ended_at_ms": 1_000 + seconds * 1000,
            "unstarted_reason": None,
            "check": {"exit_code": 0},
            "native": {"terminal": terminal[0] if terminal else "completed"},
            "request_transport": {"completed": True},
        }
        (tmp_path / f"{run_id}.run.json").write_text(json.dumps(record))
        for total, output, input_tokens, cached in usages:
            request += 1
            event({"event": "request_reserved", "request": request, "run_id": run_id})
            usage = {
                "total_tokens": total,
                "output_tokens": output,
                "input_tokens": input_tokens,
                "cached_tokens": cached,
            }
            event({"event": "request_settled", "request": request, "usage": usage})
    return tmp_path


def test_pairs_sum_the_requests_of_each_run_and_skip_canaries(tmp_path):
    out = cohort(
        tmp_path,
        {
            "canary-a": ("canary", 5, [(10, 1, 9, 0)]),
            "canary-b": ("canary", 5, [(10, 1, 9, 0)]),
            "task-r1-a": ("cohort", 10, [(100, 10, 90, 40), (200, 20, 180, 100)]),
            "task-r1-b": ("cohort", 20, [(600, 60, 540, 300)]),
            "task-r2-b": ("cohort", 30, [(400, 40, 360, 0)]),
            "task-r2-a": ("cohort", 30, [(100, 10, 90, 0)]),
        },
    )
    result = noise.summary(out)
    assert result["pairs"] == 2 and result["pass_disagreements"] == 0
    assert result["per_pair"]["task-r1"] == {
        "seconds": [10, 20],
        "requests": [2, 1],
        "total_tokens": [300, 600],
        "output_tokens": [30, 60],
        "uncached_input_tokens": [130, 240],
    }
    tokens = result["metrics"]["total_tokens"]
    logs = [math.log(2), math.log(4)]
    assert tokens["sd_log_ratio"] == round(abs(logs[1] - logs[0]) / math.sqrt(2), 3)
    assert tokens["max_abs_ratio"] == 4.0


def test_pairs_needed_matches_the_normal_formula():
    assert noise.pairs_needed(0.264, 0.2) == 11
    assert noise.pairs_needed(0.974, 0.2) == 150


def test_a_run_without_its_other_slot_is_not_a_pair(tmp_path):
    out = cohort(tmp_path, {"task-r1-a": ("cohort", 10, [(100, 10, 90, 0)])})
    assert noise.summary(out)["pairs"] == 0


def test_the_cli_refuses_an_effect_outside_zero_and_one(tmp_path):
    with pytest.raises(SystemExit):
        noise.main([str(tmp_path), "--effect", "1.5"])


def test_a_receipt_without_a_cached_count_makes_only_uncached_input_unknown(tmp_path):
    out = cohort(
        tmp_path,
        {
            "task-r1-a": ("cohort", 10, [(100, 10, 90, None)]),
            "task-r1-b": ("cohort", 20, [(200, 20, 180, 50)]),
        },
    )
    result = noise.summary(out)
    assert result["per_pair"]["task-r1"]["uncached_input_tokens"] == [None, 130]
    assert result["per_pair"]["task-r1"]["total_tokens"] == [100, 200]
    assert result["metrics"]["uncached_input_tokens"] == {"pairs": 0}


def test_an_unstarted_run_has_no_seconds_and_no_pair(tmp_path):
    out = cohort(
        tmp_path,
        {
            "task-r1-a": ("cohort", 10, [(100, 10, 90, 0)]),
            "task-r1-b": ("cohort", 20, [(200, 20, 180, 0)]),
        },
    )
    unstarted = {
        "run_id": "task-r2-a",
        "task_id": "task",
        "slot": "a",
        "phase": "cohort",
        "started_at_ms": None,
        "ended_at_ms": None,
        "unstarted_reason": "run_did_not_complete",
        "check": {"status": "not_run"},
    }
    (out / "task-r2-a.run.json").write_text(json.dumps(unstarted))
    records = noise.run_metrics(out)
    assert records["task-r2-a"]["seconds"] is None
    assert noise.summary(out)["pairs"] == 1


def test_a_reservation_without_a_receipt_makes_the_run_tokens_unknown(tmp_path):
    out = cohort(
        tmp_path,
        {
            "task-r1-a": ("cohort", 10, [(100, 10, 90, 0)]),
            "task-r1-b": ("cohort", 20, [(200, 20, 180, 0)]),
        },
    )
    budget = out / "request-budget"
    reserved = {"event": "request_reserved", "request": 99, "run_id": "task-r1-a"}
    (budget / "000099.json").write_text(json.dumps(reserved))
    pair = noise.summary(out)["per_pair"]["task-r1"]
    assert pair["requests"] == [2, 1]
    assert pair["total_tokens"] == [None, 200]
    assert pair["output_tokens"] == [None, 20]


def test_a_check_without_a_judgment_is_no_pass_disagreement(tmp_path):
    out = cohort(
        tmp_path,
        {
            "task-r1-a": ("cohort", 10, [(100, 10, 90, 0)]),
            "task-r1-b": ("cohort", 20, [(200, 20, 180, 0)]),
        },
    )
    record = json.loads((out / "task-r1-b.run.json").read_text())
    record["check"] = {"exit_code": 2}
    (out / "task-r1-b.run.json").write_text(json.dumps(record))
    assert noise.summary(out)["pass_disagreements"] == 0
    assert noise.run_metrics(out)["task-r1-b"]["passed"] is None


def test_a_pair_counts_only_when_both_runs_completed(tmp_path):
    out = cohort(
        tmp_path,
        {
            "task-r1-a": ("cohort", 300, [(100, 10, 90, 0)]),
            "task-r1-b": ("cohort", 320, [(110, 10, 100, 0)]),
            "task-r2-a": ("cohort", 310, [(100, 10, 90, 0)]),
            "task-r2-b": ("cohort", 330, [(120, 10, 110, 0)]),
            "task-r3-a": ("cohort", 300, [(100, 10, 90, 0)]),
            "task-r3-b": ("cohort", 1200, [(900, 90, 810, 0)], "timeout"),
        },
    )
    timed_out = out / "task-r3-b.run.json"
    timed_out.write_text(
        json.dumps(json.loads(timed_out.read_text()) | {"check": {"exit_code": 1}})
    )
    result = noise.summary(out)
    assert result["pairs"] == 2
    assert "task-r3" not in result["per_pair"]
    assert result["metrics"]["seconds"]["pairs"] == 2
    # The timed out run failed and its pair passed: an A/A outcome difference.
    assert result["pass_disagreements"] == 1
