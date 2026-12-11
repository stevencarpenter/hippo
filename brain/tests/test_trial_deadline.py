"""Authored clock/arm fixtures. These do not execute or qualify a native agent."""

import json
from pathlib import Path
import subprocess

import pytest

from hippo_brain.bench import agent_benefit_trial as trial
from hippo_brain.bench.agent_benefit_study import load_contract


@pytest.fixture
def execute(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / "data"))
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.setattr(trial, "verify", lambda *_: None)
    monkeypatch.setattr(trial, "hippo_bench_root", lambda: tmp_path / "bench")
    clock = [100.0]
    monkeypatch.setattr(trial.time, "monotonic", lambda: clock[0])
    for arm in ("control", "treatment"):
        (tmp_path / arm).mkdir()
        (tmp_path / arm / "original-task.txt").write_text("authored request")
    spec = {
        "arm_order": ["control", "treatment"],
        "original_project": "/authored/project",
        "arms": {arm: {"root": str(tmp_path / arm)} for arm in ("control", "treatment")},
        "checker": ["authored-checker", "{repo}"],
        "study_id": "authored-diagnostic",
    }

    def run(
        *,
        per_arm=10,
        total=10,
        arm_seconds=2,
        checker_seconds=1,
        publication_seconds=0,
        verification_seconds=0,
        arm_failure=False,
        checker_exit=0,
        obey_timeout=True,
        reported_elapsed_seconds=None,
        report_preparation_seconds=0,
    ):
        contract = load_contract(Path(__file__).parents[2] / "config/agent-benefit-v2.json")
        contract["budgets"]["diagnostic"].update(per_arm_seconds=per_arm, total_seconds=total)
        arms, checks = [], []

        def verify(*_):
            clock[0] += verification_seconds

        def run_arm(spec, contract, arm, output, seconds, tokens):
            arms.append((arm, seconds))
            clock[0] += arm_seconds
            if arm_failure:
                raise ValueError("authored pre-thread failure")
            return {
                "arm": arm,
                "terminal": "completed",
                "turn_started": True,
                "elapsed_seconds": arm_seconds
                if reported_elapsed_seconds is None
                else reported_elapsed_seconds,
                "usage": {"totalTokens": 1},
                "hippo_calls": []
                if arm == "control"
                else [
                    {
                        "server": "hippo",
                        "tool": "agent_query",
                        "status": "completed",
                        "arguments": trial.query_arguments("authored request", "/authored/project"),
                        "result": {"content": []},
                    }
                ],
                "cleanup_verified": True,
            }

        def check(command, *, capture_output, text, timeout):
            assert capture_output and text
            checks.append(timeout)
            if obey_timeout and checker_seconds > timeout:
                clock[0] += timeout
                raise subprocess.TimeoutExpired(command, timeout)
            clock[0] += checker_seconds
            return subprocess.CompletedProcess(
                command, checker_exit, stdout="authored outcome", stderr=""
            )

        original_write = trial.write_artifact

        def write(path, value):
            original_write(path, value)
            if path.name == "control.result.json":
                clock[0] += publication_seconds

        original_read = Path.read_text

        def read(path, *args, **kwargs):
            text = original_read(path, *args, **kwargs)
            if path.name == "original-task.txt":
                clock[0] += report_preparation_seconds
            return text

        monkeypatch.setattr(trial, "verify", verify)
        monkeypatch.setattr(Path, "read_text", read)
        monkeypatch.setattr(trial, "run_arm", run_arm)
        monkeypatch.setattr(trial.subprocess, "run", check)
        monkeypatch.setattr(trial, "write_artifact", write)
        report = trial.run_pair(spec, contract, tmp_path / "out")
        return arms, checks, report

    return run


def test_checker_uses_remaining_arm_and_pair_time(execute):
    _, checks, _ = execute(per_arm=6, total=10)
    assert checks[0] == pytest.approx(4)


def test_checker_time_reduces_the_next_arm_allowance(execute):
    arms, _, _ = execute(checker_seconds=5)
    assert [seconds for _, seconds in arms] == pytest.approx([10, 3])


def test_checker_does_not_start_after_arm_deadline(execute):
    arms, checks, _ = execute(per_arm=2, total=2)
    assert arms == [("control", 2)]
    assert checks == []


def test_publication_time_cannot_permit_an_exhausted_next_arm(execute):
    arms, _, report = execute(publication_seconds=8)
    assert [arm for arm, _ in arms] == ["control"]
    assert report["unstarted_arms"] == ["treatment"]


def test_within_budget_control_keeps_both_arms(execute):
    arms, checks, report = execute(per_arm=100, total=200, arm_seconds=1)
    assert arms == [("control", 100), ("treatment", 100)]
    assert checks == [30, 30]
    assert all(row["checker_verified"] and row["checker_passed"] for row in report["rows"])
    assert report["model_thread_path_verified"]  # Fabricated successful delivery only.
    assert not report["canary_verified"]
    assert not report["expansion_allowed"]
    assert not report["wall_budget_enforcement_qualified"]
    assert not report["wall_budget_exhausted"]
    assert report["wall_elapsed_seconds"] == 4
    assert report["wall_measurement_scope"] == "run_pair_entry_to_before_report_publication"


def test_skipped_checker_and_unstarted_arm_remain_explicit(execute, tmp_path):
    _, _, report = execute(per_arm=2, total=2)
    checker = json.loads((tmp_path / "out/control.checker.json").read_text())
    assert checker == {"status": "not_run", "reason": "wall_budget_exhausted"}
    assert report["stop_reason"] == "wall_budget_exhausted"
    assert report["unstarted_arms"] == ["treatment"]
    assert report["rows"][0]["terminal"] == "completed"
    assert not report["rows"][0]["checker_verified"]
    assert not report["model_thread_path_verified"]


def test_admission_time_counts_before_any_arm_starts(execute):
    arms, checks, report = execute(total=2, verification_seconds=3)
    assert not arms and not checks
    assert not report["rows"]
    assert report["unstarted_arms"] == ["control", "treatment"]
    assert report["wall_elapsed_seconds"] == 3
    assert report["wall_budget_exhausted"]


def test_observed_clock_does_not_trust_arm_duration_metadata(execute):
    arms, _, _ = execute(checker_seconds=5, reported_elapsed_seconds=0)
    assert [seconds for _, seconds in arms] == pytest.approx([10, 3])


def test_pre_thread_failure_retains_category_and_observed_duration(execute):
    arms, _, report = execute(arm_failure=True)
    assert len(arms) == 1
    row = report["rows"][0]
    assert row["terminal"] == "pre_thread_failure"
    assert row["turn_started"] is False
    assert row["failure_type"] == "ValueError"
    assert row["elapsed_seconds"] == 2
    assert row["checker_elapsed_seconds"] == 1
    assert row["wall_elapsed_seconds"] == 3
    assert row["wall_measurement_scope"] == "arm_entry_to_before_artifact_publication"
    assert report["stop_reason"] == "arm_or_checker_failed"


@pytest.mark.parametrize("exit_code, expected_arms", [(0, 2), (1, 2), (2, 1)])
def test_checker_failure_and_task_failure_remain_distinct(execute, exit_code, expected_arms):
    arms, _, report = execute(total=100, checker_exit=exit_code)
    assert len(arms) == expected_arms
    assert report["rows"][0]["checker_verified"] is (exit_code in (0, 1))
    assert report["rows"][0]["checker_passed"] is (exit_code == 0)


def test_checker_timeout_preserves_error_and_stops_dispatch(execute, tmp_path):
    arms, checks, report = execute(per_arm=100, total=200, checker_seconds=31)
    assert len(arms) == 1 and checks == [30]
    checker = json.loads((tmp_path / "out/control.checker.json").read_text())
    assert checker == {"status": "checker_error", "failure_type": "TimeoutExpired"}
    assert report["rows"][0]["checker_elapsed_seconds"] == 30
    assert not report["wall_budget_exhausted"]
    assert report["stop_reason"] == "arm_or_checker_failed"


def test_late_checker_success_is_retained_but_cannot_extend_budget(execute, tmp_path):
    arms, _, report = execute(checker_seconds=9, obey_timeout=False)
    assert len(arms) == 1
    assert report["rows"][0]["checker_passed"]
    assert report["wall_budget_exhausted"]
    assert report["wall_elapsed_seconds"] == 11
    assert not report["model_thread_path_verified"]
    checker = json.loads((tmp_path / "out/control.checker.json").read_text())
    assert checker["exit_code"] == 0 and checker["stdout"] == "authored outcome"


def test_result_publication_also_exhausts_the_arm_limit(execute):
    arms, _, report = execute(per_arm=6, total=100, publication_seconds=4)
    assert len(arms) == 1
    assert report["wall_budget_exhausted"]
    assert report["wall_elapsed_seconds"] == 7
    assert not report["rows"][0]["wall_budget_exhausted"]  # Earlier immutable checkpoint.


def test_report_hashing_is_included_in_wall_checkpoint(execute, monkeypatch):
    original_clock = trial.time.monotonic
    original_digest = trial.digest
    delay = [0]
    spec_hash_calls = [0]
    monkeypatch.setattr(trial.time, "monotonic", lambda: original_clock() + delay[0])

    def digest(value):
        result = original_digest(value)
        if value.get("study_id") == "authored-diagnostic":
            spec_hash_calls[0] += 1
            if spec_hash_calls[0] == 3:  # Report hash, after both reservation hashes.
                delay[0] += 5
        return result

    monkeypatch.setattr(trial, "digest", digest)
    arms, _, report = execute()
    assert len(arms) == 2 and spec_hash_calls[0] == 3
    assert report["wall_elapsed_seconds"] == 11
    assert report["wall_budget_exhausted"]
    assert not report["model_thread_path_verified"]


def test_report_preparation_overrun_cannot_verify_a_completed_pair(execute):
    arms, _, report = execute(report_preparation_seconds=5)
    assert len(arms) == 2
    assert all(row["terminal"] == "completed" and row["checker_passed"] for row in report["rows"])
    assert report["wall_budget_exhausted"]
    assert report["wall_elapsed_seconds"] == 11
    assert not report["model_thread_path_verified"]
