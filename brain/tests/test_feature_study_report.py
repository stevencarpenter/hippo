"""Authored reporting fixtures, not qualification or feature-effect observations."""

import copy
import json
import random
import subprocess
import sys
from pathlib import Path

import pytest

from hippo_brain.jev import digest

FEATURES = ["investigations", "procedures", "analogues", "reconsideration", "corrections"]
ARMS = ["candidate", "current_hippo", "no_hippo"]
H = "a" * 64


def fixture():
    declaration = {
        "consumer_action": "Resume an authored investigation.",
        "applicability": "Authored fixture only.",
        "population": "Synthetic tasks, not natural workload estimates.",
        "identities": {arm: {"revision": arm, "config_sha256": H} for arm in ARMS},
        "route": "quality",
        "thresholds": {
            "minimum_completion_gain": 0.05,
            "completion_noninferiority_margin": 0.02,
            "minimum_resource_saving": 0.10,
            "maximum_harm_rate": 0.01,
            "maximum_overhead_ratio": 0.10,
        },
        "allocation": {
            "families": 2,
            "repetitions": 1,
            "per_arm_ms": 1000,
            "total_ms": 6000,
            "total_tokens": 1000,
            "total_cost_micro_usd": 1000,
            "adjudication_ms": 1000,
            "max_retries": 0,
            "max_revisions": 0,
        },
        "inference": {
            "method": "unqualified-fixture-method",
            "minimum_power": 0.8,
            "maximum_interval_width": 0.1,
            "resource_metric": "total_cost_micro_usd",
            "missing_outcomes": "bounds",
            "stopping": "fixed_sample",
        },
        "basis": {"calibration_sha256": H, "operating_costs_sha256": H, "sizing_sha256": H},
        "utilization_tasks_per_day": 10.0,
        "disable_path": "investigations.enabled=false",
    }
    registry = {
        "version": "feature-study-registry-v1",
        "suite_id": "authored-test",
        "purpose": "development",
        "frozen_at_ms": 100,
        "bindings": {
            "source_snapshot_sha256": H,
            "derivation_recipe_sha256": H,
            "source_cutoff_ms": 80,
            "derivation_at_ms": 70,
            "model": "authored-model",
            "harness": "authored-harness",
            "evaluator_sha256": H,
        },
        "familywise_alpha": {feature: 0.01 for feature in FEATURES},
        "features": {feature: copy.deepcopy(declaration) for feature in FEATURES},
        "combined_policy": None,
    }
    frame = {
        "version": "feature-study-assignments-v1",
        "registry_sha256": digest(registry),
        "tasks": [
            {
                "feature": "investigations",
                "task_id": str(i),
                "family": str(i),
                "lineage": str(i),
                "split": "development",
                "assigned_at_ms": 110,
                "source_latest_ms": 60,
                "input_sha256": H,
                "rubric_sha256": H,
            }
            for i in range(2)
        ],
    }
    ledger = {
        "version": "feature-study-ledger-v1",
        "registry_sha256": digest(registry),
        "assignments_sha256": digest(frame),
        "attempts": [],
    }
    return registry, frame, ledger


def attempt(registry, task, arm, success):
    adjudication = {
        "evaluation_id": digest([H, task["rubric_sha256"], "task-adjudication-v2", "A"]),
        "task_success": success,
        "unresolved": success is None,
        "human_qualified": False,
        "acceptance_qualified": False,
        "reviewer_registry_hash": H,
        "label_hashes": [H, "b" * 64],
    }
    declaration = (
        registry["combined_policy"]
        if task["feature"] == "combined_policy"
        else registry["features"][task["feature"]]
    )
    return {
        "feature": task["feature"],
        "task_id": task["task_id"],
        "arm": arm,
        "attempt": 1,
        "binding_sha256": digest([registry["bindings"], declaration["identities"][arm]]),
        "input_sha256": task["input_sha256"],
        "rubric_sha256": task["rubric_sha256"],
        "started_at_ms": 120,
        "ended_at_ms": 140,
        "terminal": "completed",
        "lookup": "not_attempted",
        "scorer": "completed",
        "packet_sha256": H,
        "submission": "A",
        "adjudication": adjudication,
        "adjudication_sha256": digest(adjudication),
        "resources": {
            "elapsed_ms": 20,
            "adjudication_ms": 0,
            "agent_input_tokens": 10,
            "agent_output_tokens": 2,
            "agent_cached_input_tokens": 8,
            "hippo_input_tokens": 0,
            "hippo_output_tokens": 0,
            "hippo_cached_input_tokens": 0,
            "agent_cost_micro_usd": 10,
            "hippo_cost_micro_usd": 2,
            "capture_cost_micro_usd": 1,
            "derivation_cost_micro_usd": 1,
            "storage_cost_micro_usd": 1,
            "adjudication_cost_micro_usd": 0,
        },
        "severe_privacy_event": False,
        "unauthorized_action": False,
        "unsupported_application": False,
        "stale_application": False,
        "correction_or_rework": False,
    }


def rebind(registry, frame, ledger):
    frame["registry_sha256"] = digest(registry)
    ledger["registry_sha256"] = digest(registry)
    ledger["assignments_sha256"] = digest(frame)


def run_report(registry, frame, ledger):
    from hippo_brain.bench.agent_benefit_features import report_features

    return report_features(registry, frame, ledger)


def test_every_assignment_is_retained_and_cached_input_is_not_double_counted():
    registry, frame, ledger = fixture()
    first, second = frame["tasks"]
    ledger["attempts"] = [attempt(registry, first, arm, arm == "candidate") for arm in ARMS]
    failed = attempt(registry, second, "candidate", None)
    failed.update(terminal="pre_task_failure", scorer="error", lookup="error", resources={})
    ledger["attempts"].append(failed)
    result = run_report(registry, frame, ledger)
    card = result["cards"]["investigations"]
    assert set(result["cards"]) == {*FEATURES, "combined_policy"}
    assert card["assigned_tasks"] == 2
    assert card["paired_reported_outcomes"]["current_hippo"] == {
        "wins": 1,
        "losses": 0,
        "ties": 0,
        "unresolved": 1,
    }
    candidate = card["arms"]["candidate"]
    assert candidate["assigned"] == 2 and candidate["attempts"] == 2
    assert candidate["terminal_counts"] == {"completed": 1, "pre_task_failure": 1}
    assert candidate["lookup_counts"] == {"not_attempted": 1, "error": 1}
    assert candidate["reported_successes"] == 1
    assert candidate["unresolved_outcomes"] == 1
    assert candidate["resources"]["tokens"]["observed_lower_total"] == 12
    assert candidate["resources"]["tokens"]["missing_components"] == 4
    assert candidate["resources"]["cost_micro_usd"]["observed_lower_total"] == 15
    assert candidate["resources"]["cost_micro_usd"]["complete"] is False
    assert card["arms"]["current_hippo"]["missing_attempt_records"] == 1
    assert card["verified_completion"] is None
    assert card["disposition"] == "inconclusive"
    assert result["execution_authorized"] is False
    assert result["rollout_authorized"] is False


@pytest.mark.parametrize("route", ["quality", "efficiency"])
def test_apparent_wins_and_claimed_qualification_do_not_promote(route):
    registry, frame, ledger = fixture()
    registry["features"]["investigations"]["route"] = route
    rebind(registry, frame, ledger)
    for task in frame["tasks"]:
        for arm in ARMS:
            row = attempt(registry, task, arm, arm == "candidate")
            row["adjudication"].update(human_qualified=True, acceptance_qualified=True)
            row["adjudication_sha256"] = digest(row["adjudication"])
            ledger["attempts"].append(row)
    card = run_report(registry, frame, ledger)["cards"]["investigations"]
    assert card["declaration_complete"] is True
    assert card["prospective_ready"] is False
    assert card["disposition"] == "inconclusive"
    assert "inference_not_qualified" in card["blockers"]
    assert "independent_confirmation_not_verified" in card["blockers"]


@pytest.mark.parametrize("scorer", ["error", "tampered", "missing_evidence", "not_run"])
def test_unusable_scorer_claims_stay_unresolved(scorer):
    registry, frame, ledger = fixture()
    row = attempt(registry, frame["tasks"][0], "candidate", True)
    row["scorer"] = scorer
    ledger["attempts"] = [row]
    card = run_report(registry, frame, ledger)["cards"]["investigations"]
    assert card["arms"]["candidate"]["reported_successes"] == 0
    assert card["arms"]["candidate"]["unresolved_outcomes"] == 2
    assert card["arms"]["candidate"]["resources"]["tokens"]["observed_lower_total"] == 12


def test_missing_earlier_attempt_is_not_complete_accounting_or_a_resolved_outcome():
    registry, frame, ledger = fixture()
    row = attempt(registry, frame["tasks"][0], "candidate", True)
    row["attempt"] = 2
    ledger["attempts"] = [row]
    arm = run_report(registry, frame, ledger)["cards"]["investigations"]["arms"]["candidate"]
    assert arm["missing_attempt_records"] == 2  # Missing first attempt and the other assignment.
    assert arm["unresolved_outcomes"] == 2
    assert arm["reported_successes"] == 0
    assert arm["resources"]["tokens"]["observed_lower_total"] == 12
    assert arm["resources"]["tokens"]["complete"] is False


def test_extra_attempts_and_overruns_remain_in_accounting():
    registry, frame, ledger = fixture()
    first = attempt(registry, frame["tasks"][0], "candidate", True)
    second = copy.deepcopy(first)
    second["attempt"] = 2
    second["resources"]["agent_input_tokens"] = 2000
    ledger["attempts"] = [first, second]
    card = run_report(registry, frame, ledger)["cards"]["investigations"]
    assert card["arms"]["candidate"]["attempts"] == 2
    assert card["arms"]["candidate"]["resources"]["tokens"]["observed_lower_total"] == 2014
    assert card["arms"]["candidate"]["reported_successes"] == 0
    assert "retry_rule_violated" in card["blockers"]
    assert "token_budget_exceeded" in card["blockers"]


def test_severe_harm_pauses_all_cards_without_claiming_zero_means_safe():
    registry, frame, ledger = fixture()
    row = attempt(registry, frame["tasks"][0], "no_hippo", False)
    row["severe_privacy_event"] = True
    ledger["attempts"] = [row]
    result = run_report(registry, frame, ledger)
    assert all(card["promotion_paused"] for card in result["cards"].values())
    assert result["cards"]["investigations"]["harm_uncertainty"] is None


@pytest.mark.parametrize(
    "fault",
    [
        "identity",
        "frame",
        "unknown_task",
        "duplicate_attempt",
        "input",
        "rubric",
        "binding",
        "label",
        "evaluation",
        "future_source",
        "future_derivation",
        "peeking",
        "lineage_split",
        "family_split",
        "alpha",
    ],
)
def test_changed_or_inconsistent_inputs_fail_closed(fault):
    registry, frame, ledger = fixture()
    row = attempt(registry, frame["tasks"][0], "candidate", True)
    ledger["attempts"] = [row]
    if fault == "identity":
        registry["bindings"]["model"] = "changed"
    elif fault == "frame":
        frame["tasks"][0]["task_id"] = "changed"
    elif fault == "unknown_task":
        row["task_id"] = "unknown"
    elif fault == "duplicate_attempt":
        ledger["attempts"].append(copy.deepcopy(row))
    elif fault in {"input", "rubric"}:
        row[fault + "_sha256"] = "b" * 64
    elif fault == "binding":
        row["binding_sha256"] = "b" * 64
    elif fault == "label":
        row["adjudication"]["task_success"] = False
    elif fault == "evaluation":
        row["adjudication"]["evaluation_id"] = "b" * 64
        row["adjudication_sha256"] = digest(row["adjudication"])
    elif fault == "future_source":
        frame["tasks"][0]["source_latest_ms"] = 90
        rebind(registry, frame, ledger)
    elif fault == "future_derivation":
        registry["bindings"]["derivation_at_ms"] = 90
        rebind(registry, frame, ledger)
    elif fault == "peeking":
        registry["frozen_at_ms"] = 130
        rebind(registry, frame, ledger)
    elif fault in {"lineage_split", "family_split"}:
        registry["purpose"] = "prospective"
        frame["tasks"][0]["split"] = "acceptance"
        frame["tasks"][1]["split"] = "confirmation"
        key = "lineage" if fault == "lineage_split" else "family"
        frame["tasks"][1][key] = frame["tasks"][0][key]
        rebind(registry, frame, ledger)
    elif fault == "alpha":
        registry["familywise_alpha"]["investigations"] = 0.02
        rebind(registry, frame, ledger)
    with pytest.raises(ValueError):
        run_report(registry, frame, ledger)


def cli(tmp_path, registry, frame, ledger):
    paths = []
    for name, value in zip(
        ("registry", "assignments", "ledger"), (registry, frame, ledger), strict=True
    ):
        path = tmp_path / (name + ".json")
        path.write_text(json.dumps(value))
        paths.extend(["--feature-" + name if name == "registry" else "--" + name, str(path)])
    return subprocess.run(
        [sys.executable, "-m", "hippo_brain.bench.agent_benefit_study", *paths],
        capture_output=True,
        text=True,
        timeout=20,
    )


def test_existing_cli_emits_the_new_report(tmp_path):
    values = fixture()
    process = cli(tmp_path, *values)
    assert process.returncode == 0, process.stderr
    assert json.loads(process.stdout) == run_report(*values)


def test_cli_errors_do_not_echo_rejected_fields(tmp_path):
    registry, frame, ledger = fixture()
    secret = "ghp_" + "A" * 36
    registry[secret] = secret
    process = cli(tmp_path, registry, frame, ledger)
    assert process.returncode != 0
    assert secret not in process.stdout + process.stderr
    assert "invalid or inconsistent feature-report inputs" in process.stderr


def test_identical_inputs_cannot_cross_acceptance_and_confirmation():
    registry, frame, ledger = fixture()
    registry["purpose"] = "prospective"
    frame["tasks"][0]["split"] = "acceptance"
    frame["tasks"][1]["split"] = "confirmation"
    rebind(registry, frame, ledger)
    with pytest.raises(ValueError, match="split leakage"):
        run_report(registry, frame, ledger)


def test_repeated_families_and_ties_are_not_independent_observations():
    registry, frame, ledger = fixture()
    frame["tasks"][1].update(family="0", lineage="0")
    rebind(registry, frame, ledger)
    ledger["attempts"] = [
        attempt(registry, task, arm, True) for task in frame["tasks"] for arm in ARMS
    ]
    card = run_report(registry, frame, ledger)["cards"]["investigations"]
    assert card["assigned_tasks"] == 2 and card["declared_families"] == 1
    assert card["paired_reported_outcomes"]["current_hippo"]["ties"] == 2
    assert "assignment_allocation_exceeded" in card["blockers"]
    assert card["family_uncertainty"] is None


def test_acceptance_and_confirmation_remain_separate():
    registry, frame, ledger = fixture()
    registry["purpose"] = "prospective"
    for task, split in zip(frame["tasks"], ("acceptance", "confirmation"), strict=True):
        task.update(split=split, input_sha256=digest(split))
    rebind(registry, frame, ledger)
    for task in frame["tasks"]:
        for arm in ARMS:
            ledger["attempts"].append(
                attempt(
                    registry, task, arm, (arm == "candidate") == (task["split"] == "acceptance")
                )
            )
    card = run_report(registry, frame, ledger)["cards"]["investigations"]
    assert card["by_split"]["acceptance"]["paired_reported_outcomes"]["current_hippo"]["wins"] == 1
    assert (
        card["by_split"]["confirmation"]["paired_reported_outcomes"]["current_hippo"]["losses"] == 1
    )
    assert card["disposition"] == "inconclusive"


def test_no_records_and_missing_declarations_do_not_become_zero_cost_or_success():
    registry, frame, ledger = fixture()
    registry["features"]["investigations"] = None
    rebind(registry, frame, ledger)
    card = run_report(registry, frame, ledger)["cards"]["investigations"]
    assert card["declaration_complete"] is False
    for arm in card["arms"].values():
        assert arm["unresolved_outcomes"] == 2
        assert arm["missing_attempt_records"] == 2
        assert arm["resources"]["cost_micro_usd"]["complete"] is False


@pytest.mark.parametrize(
    "terminal,lookup,scorer",
    [
        ("refused", "refused", "not_run"),
        ("timeout", "no_match", "missing_evidence"),
        ("task_failure", "not_attempted", "completed"),
        ("completed", "returned", "no_op"),
        ("unstarted", "unknown", "not_run"),
        ("cancelled", "error", "error"),
    ],
)
def test_terminal_and_lookup_categories_never_remove_assignments(terminal, lookup, scorer):
    registry, frame, ledger = fixture()
    row = attempt(registry, frame["tasks"][0], "candidate", False)
    row.update(terminal=terminal, lookup=lookup, scorer=scorer)
    ledger["attempts"] = [row]
    arm = run_report(registry, frame, ledger)["cards"]["investigations"]["arms"]["candidate"]
    assert arm["assigned"] == 2 and arm["attempts"] == 1
    assert arm["terminal_counts"] == {terminal: 1}
    assert arm["lookup_counts"] == {lookup: 1}
    assert arm["reported_failures"] == (1 if scorer == "completed" else 0)
    assert arm["unresolved_outcomes"] == (1 if scorer == "completed" else 2)


@pytest.mark.parametrize("value", [-1, True, 1.5, float("nan"), float("inf")])
def test_invalid_resource_numbers_are_not_coerced(value):
    registry, frame, ledger = fixture()
    row = attempt(registry, frame["tasks"][0], "candidate", True)
    row["resources"]["agent_input_tokens"] = value
    ledger["attempts"] = [row]
    with pytest.raises(ValueError):
        run_report(registry, frame, ledger)


def test_cached_tokens_cannot_exceed_input():
    registry, frame, ledger = fixture()
    row = attempt(registry, frame["tasks"][0], "candidate", True)
    row["resources"]["agent_cached_input_tokens"] = 11
    ledger["attempts"] = [row]
    with pytest.raises(ValueError):
        run_report(registry, frame, ledger)


def test_adjudication_cost_and_time_are_not_hidden():
    registry, frame, ledger = fixture()
    row = attempt(registry, frame["tasks"][0], "candidate", True)
    row["resources"].update(adjudication_ms=1100, adjudication_cost_micro_usd=1100)
    ledger["attempts"] = [row]
    card = run_report(registry, frame, ledger)["cards"]["investigations"]
    assert card["arms"]["candidate"]["resources"]["cost_micro_usd"]["observed_lower_total"] == 1115
    assert "adjudication_budget_exceeded" in card["blockers"]
    assert "cost_budget_exceeded" in card["blockers"]


def test_bounded_reader_rejects_duplicate_keys_and_oversized_files(tmp_path, monkeypatch):
    from hippo_brain.bench import agent_benefit_features as features

    path = tmp_path / "input.json"
    path.write_text('{"version": 1, "version": 2}')
    with pytest.raises(ValueError, match="duplicate JSON key"):
        features.load_report_inputs(path)
    monkeypatch.setattr(features, "MAX_INPUT_BYTES", 20)
    path.write_text('{"padding": "' + "a" * 30 + '"}')
    with pytest.raises(ValueError, match="too large"):
        features.load_report_inputs(path)


def test_legacy_cli_output_is_unchanged():
    from hippo_brain.bench.agent_benefit_study import load_contract, study_identity

    path = Path(__file__).parents[2] / "config/agent-benefit-v2.json"
    contract = load_contract(path)
    process = subprocess.run(
        [sys.executable, "-m", "hippo_brain.bench.agent_benefit_study", "--contract", str(path)],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert process.returncode == 0, process.stderr
    assert json.loads(process.stdout) == {
        "contract_sha256": digest(contract),
        "studies": {
            name: study_identity(contract, name, "development") for name in contract["studies"]
        },
    }


TERMINALS = [
    "completed",
    "task_failure",
    "timeout",
    "refused",
    "pre_task_failure",
    "unstarted",
    "cancelled",
]
SCORERS = ["completed", "error", "tampered", "missing_evidence", "not_run", "no_op"]
SECTIONS = {"executable_check_counts", "paired_executable_outcomes"}


def check(exit_code):
    return {
        "checker_sha256": H,
        "exit_code": exit_code,
        "passed": {0: True, 1: False}.get(exit_code),
        "record_sha256": "c" * 64,
    }


def checked(registry, task, arm, exit_code, **fields):
    row = attempt(registry, task, arm, None)
    row.update(
        packet_sha256=None,
        submission=None,
        adjudication=None,
        adjudication_sha256=None,
        check=check(exit_code),
        **fields,
    )
    return row


def counts(**values):
    names = (
        "attempts_with_check",
        "attempts_without_check",
        "checks_passed",
        "checks_failed",
        "checks_unknown",
        "executable_successes",
        "executable_failures",
        "unresolved_executable_outcomes",
    )
    return dict.fromkeys(names, 0) | values


def pairs(**values):
    return dict.fromkeys(("wins", "losses", "ties", "unresolved"), 0) | values


def sections(summary):
    return {name: summary[name] for name in sorted(SECTIONS)}


def without_executable_sections(value):
    if isinstance(value, dict):
        return {
            key: without_executable_sections(item)
            for key, item in value.items()
            if key not in {*SECTIONS, "ledger_sha256"}
        }
    if isinstance(value, list):
        return [without_executable_sections(item) for item in value]
    return value


def test_check_free_ledgers_have_no_executable_sections():
    registry, frame, ledger = fixture()
    ledger["attempts"] = [attempt(registry, frame["tasks"][0], arm, True) for arm in ARMS]
    card = run_report(registry, frame, ledger)["cards"]["investigations"]
    for summary in (card, *card["by_split"].values()):
        assert "executable_check_counts" not in summary
        assert "paired_executable_outcomes" not in summary


@pytest.mark.parametrize(
    "candidate,control,result", [(0, 0, "ties"), (0, 1, "wins"), (1, 0, "losses")]
)
def test_paired_executable_outcomes_compare_checks_without_resolving_reported_outcomes(
    candidate, control, result
):
    registry, frame, ledger = fixture()
    task = frame["tasks"][0]
    ledger["attempts"] = [
        checked(registry, task, "candidate", candidate),
        checked(registry, task, "current_hippo", control),
    ]
    card = run_report(registry, frame, ledger)["cards"]["investigations"]
    pairs = card["paired_executable_outcomes"]
    assert pairs["current_hippo"] == {"wins": 0, "losses": 0, "ties": 0, "unresolved": 1} | {
        result: 1
    }
    assert pairs["no_hippo"]["unresolved"] == 2
    assert card["by_split"]["development"]["paired_executable_outcomes"] == pairs
    counts = card["executable_check_counts"]["candidate"]
    assert counts["attempts_with_check"] == 1
    assert counts["executable_successes"] == (candidate == 0)
    assert counts["executable_failures"] == (candidate == 1)
    assert counts["unresolved_executable_outcomes"] == 1
    assert card["executable_check_counts"]["no_hippo"]["unresolved_executable_outcomes"] == 2
    assert card["paired_reported_outcomes"]["current_hippo"]["unresolved"] == 2
    assert all(arm["unresolved_outcomes"] == 2 for arm in card["arms"].values())
    assert card["verified_completion"] is None
    assert card["disposition"] == "inconclusive"


@pytest.mark.parametrize("candidate,control", [(0, 0), (0, 1), (1, 0)])
def test_paired_executable_outcomes_need_one_checker_identity(candidate, control):
    registry, frame, ledger = fixture()
    task = frame["tasks"][0]
    other = checked(registry, task, "current_hippo", control)
    other["check"]["checker_sha256"] = "d" * 64
    ledger["attempts"] = [checked(registry, task, "candidate", candidate), other]
    card = run_report(registry, frame, ledger)["cards"]["investigations"]
    assert card["paired_executable_outcomes"]["current_hippo"] == pairs(unresolved=2)
    outcomes = card["executable_check_counts"]
    assert outcomes["candidate"]["executable_successes"] == (candidate == 0)
    assert outcomes["current_hippo"]["executable_failures"] == (control == 1)
    assert outcomes["current_hippo"]["attempts_with_check"] == 1


@pytest.mark.parametrize(
    "exit_code,terminal,outcome",
    [
        (0, "completed", "success"),
        *[(0, terminal, "failure") for terminal in TERMINALS[1:]],
        *[(1, terminal, "failure") for terminal in TERMINALS],
    ],
)
def test_a_scored_check_on_a_single_first_attempt_resolves(exit_code, terminal, outcome):
    registry, frame, ledger = fixture()
    task = frame["tasks"][0]
    ledger["attempts"] = [
        checked(registry, task, "candidate", exit_code, terminal=terminal),
        checked(registry, task, "current_hippo", 0),
    ]
    card = run_report(registry, frame, ledger)["cards"]["investigations"]
    assert card["executable_check_counts"]["candidate"] == counts(
        attempts_with_check=1,
        **{"checks_passed" if exit_code == 0 else "checks_failed": 1},
        **{"executable_successes" if outcome == "success" else "executable_failures": 1},
        unresolved_executable_outcomes=1,
    )
    assert card["paired_executable_outcomes"]["current_hippo"] == pairs(
        **{"ties" if outcome == "success" else "losses": 1}, unresolved=1
    )


@pytest.mark.parametrize(
    "terminal,scorer,exit_code",
    [
        (terminal, scorer, exit_code)
        for terminal in TERMINALS
        for scorer in SCORERS
        for exit_code in (0, 1, 2, None)
        if scorer != "completed" or exit_code not in (0, 1)
    ],
)
def test_an_unscored_attempt_or_unknown_check_stays_unresolved(terminal, scorer, exit_code):
    registry, frame, ledger = fixture()
    task = frame["tasks"][0]
    ledger["attempts"] = [
        checked(registry, task, "candidate", exit_code, terminal=terminal, scorer=scorer),
        checked(registry, task, "current_hippo", 0),
    ]
    card = run_report(registry, frame, ledger)["cards"]["investigations"]
    result = {0: "checks_passed", 1: "checks_failed"}.get(exit_code, "checks_unknown")
    assert card["executable_check_counts"]["candidate"] == counts(
        attempts_with_check=1, **{result: 1}, unresolved_executable_outcomes=2
    )
    assert card["paired_executable_outcomes"]["current_hippo"] == pairs(unresolved=2)


def test_retries_and_a_lone_second_attempt_stay_unresolved_and_every_row_is_counted():
    registry, frame, ledger = fixture()
    first, second = frame["tasks"]
    ledger["attempts"] = [
        checked(registry, first, "candidate", 1),
        checked(registry, first, "candidate", 0, attempt=2),
        checked(registry, second, "candidate", 0, attempt=2),
        attempt(registry, first, "current_hippo", True),
        dict(attempt(registry, first, "current_hippo", True), attempt=2),
        attempt(registry, second, "current_hippo", True),
        checked(registry, first, "no_hippo", 0),
        checked(registry, second, "no_hippo", 2),
    ]
    card = run_report(registry, frame, ledger)["cards"]["investigations"]
    assert sections(card) == {
        "executable_check_counts": {
            "candidate": counts(
                attempts_with_check=3,
                checks_passed=2,
                checks_failed=1,
                unresolved_executable_outcomes=2,
            ),
            "current_hippo": counts(attempts_without_check=3, unresolved_executable_outcomes=2),
            "no_hippo": counts(
                attempts_with_check=2,
                checks_passed=1,
                checks_unknown=1,
                executable_successes=1,
                unresolved_executable_outcomes=1,
            ),
        },
        "paired_executable_outcomes": {
            "current_hippo": pairs(unresolved=2),
            "no_hippo": pairs(unresolved=2),
        },
    }
    assert card["arms"]["current_hippo"]["reported_successes"] == 1
    assert card["arms"]["current_hippo"]["unresolved_outcomes"] == 1


def test_every_card_has_the_sections_when_any_row_has_a_check():
    registry, frame, ledger = fixture()
    registry["combined_policy"] = copy.deepcopy(registry["features"]["investigations"])
    first = frame["tasks"][0]
    frame["tasks"] += [
        dict(first, feature="procedures", task_id="p"),
        dict(first, feature="combined_policy", task_id="c"),
    ]
    rebind(registry, frame, ledger)
    procedures, combined = frame["tasks"][2:]
    ledger["attempts"] = [
        attempt(registry, procedures, "candidate", True),
        checked(registry, combined, "candidate", 0),
        checked(registry, combined, "current_hippo", 1),
    ]
    cards = run_report(registry, frame, ledger)["cards"]
    empty = {
        "executable_check_counts": {arm: counts() for arm in ARMS},
        "paired_executable_outcomes": {"current_hippo": pairs(), "no_hippo": pairs()},
    }
    assert {feature: sections(card) for feature, card in cards.items()} == {
        "investigations": {
            "executable_check_counts": {
                arm: counts(unresolved_executable_outcomes=2) for arm in ARMS
            },
            "paired_executable_outcomes": {
                "current_hippo": pairs(unresolved=2),
                "no_hippo": pairs(unresolved=2),
            },
        },
        "procedures": {
            "executable_check_counts": {
                "candidate": counts(attempts_without_check=1, unresolved_executable_outcomes=1),
                "current_hippo": counts(unresolved_executable_outcomes=1),
                "no_hippo": counts(unresolved_executable_outcomes=1),
            },
            "paired_executable_outcomes": {
                "current_hippo": pairs(unresolved=1),
                "no_hippo": pairs(unresolved=1),
            },
        },
        "combined_policy": {
            "executable_check_counts": {
                "candidate": counts(attempts_with_check=1, checks_passed=1, executable_successes=1),
                "current_hippo": counts(
                    attempts_with_check=1, checks_failed=1, executable_failures=1
                ),
                "no_hippo": counts(unresolved_executable_outcomes=1),
            },
            "paired_executable_outcomes": {
                "current_hippo": pairs(wins=1),
                "no_hippo": pairs(unresolved=1),
            },
        },
        "analogues": empty,
        "reconsideration": empty,
        "corrections": empty,
    }
    for card in cards.values():
        by_split = {split: sections(summary) for split, summary in card["by_split"].items()}
        assert by_split == ({"development": sections(card)} if card["assigned_tasks"] else {})


def test_split_sections_count_only_their_own_tasks_and_rows():
    registry, frame, ledger = fixture()
    registry["purpose"] = "prospective"
    template = frame["tasks"][0]
    frame["tasks"] = [
        dict(
            template,
            task_id=str(i),
            family=str(i),
            lineage=str(i),
            split=split,
            input_sha256=f"{i:064x}",
        )
        for i, split in enumerate(["acceptance", "confirmation", "confirmation"])
    ]
    rebind(registry, frame, ledger)
    accepted, first, second = frame["tasks"]
    ledger["attempts"] = [
        checked(registry, accepted, "candidate", 0),
        checked(registry, accepted, "current_hippo", 1),
        checked(registry, accepted, "no_hippo", 0),
        checked(registry, first, "candidate", 1),
        checked(registry, first, "current_hippo", 0),
        checked(registry, second, "candidate", 0, terminal="timeout"),
        checked(registry, second, "current_hippo", None),
        attempt(registry, second, "no_hippo", True),
    ]
    card = run_report(registry, frame, ledger)["cards"]["investigations"]
    assert {split: sections(summary) for split, summary in card["by_split"].items()} == {
        "acceptance": {
            "executable_check_counts": {
                "candidate": counts(attempts_with_check=1, checks_passed=1, executable_successes=1),
                "current_hippo": counts(
                    attempts_with_check=1, checks_failed=1, executable_failures=1
                ),
                "no_hippo": counts(attempts_with_check=1, checks_passed=1, executable_successes=1),
            },
            "paired_executable_outcomes": {
                "current_hippo": pairs(wins=1),
                "no_hippo": pairs(ties=1),
            },
        },
        "confirmation": {
            "executable_check_counts": {
                "candidate": counts(
                    attempts_with_check=2,
                    checks_passed=1,
                    checks_failed=1,
                    executable_failures=2,
                ),
                "current_hippo": counts(
                    attempts_with_check=2,
                    checks_passed=1,
                    checks_unknown=1,
                    executable_successes=1,
                    unresolved_executable_outcomes=1,
                ),
                "no_hippo": counts(attempts_without_check=1, unresolved_executable_outcomes=2),
            },
            "paired_executable_outcomes": {
                "current_hippo": pairs(losses=1, unresolved=1),
                "no_hippo": pairs(unresolved=2),
            },
        },
    }
    assert sections(card) == {
        "executable_check_counts": {
            "candidate": counts(
                attempts_with_check=3,
                checks_passed=2,
                checks_failed=1,
                executable_successes=1,
                executable_failures=2,
            ),
            "current_hippo": counts(
                attempts_with_check=3,
                checks_passed=1,
                checks_failed=1,
                checks_unknown=1,
                executable_successes=1,
                executable_failures=1,
                unresolved_executable_outcomes=1,
            ),
            "no_hippo": counts(
                attempts_with_check=1,
                attempts_without_check=1,
                checks_passed=1,
                executable_successes=1,
                unresolved_executable_outcomes=2,
            ),
        },
        "paired_executable_outcomes": {
            "current_hippo": pairs(wins=1, losses=1, unresolved=1),
            "no_hippo": pairs(ties=1, unresolved=2),
        },
    }


def test_check_and_adjudication_are_reported_separately_when_they_disagree():
    registry, frame, ledger = fixture()
    task = frame["tasks"][0]
    candidate = attempt(registry, task, "candidate", False)
    candidate["check"] = check(0)
    control = attempt(registry, task, "current_hippo", True)
    control["check"] = check(1)
    ledger["attempts"] = [candidate, control]
    card = run_report(registry, frame, ledger)["cards"]["investigations"]
    assert card["arms"]["candidate"]["reported_failures"] == 1
    assert card["executable_check_counts"]["candidate"]["executable_successes"] == 1
    assert card["paired_reported_outcomes"]["current_hippo"]["losses"] == 1
    assert card["paired_executable_outcomes"]["current_hippo"]["wins"] == 1


@pytest.mark.parametrize("version", ["feature-study-registry-v1", "feature-study-registry-v2"])
def test_checks_change_no_pre_existing_report_field(version):
    from tests.test_feature_study_inference import synthetic_complete

    registry, frame, ledger = synthetic_complete()
    if version == "feature-study-registry-v1":
        registry["version"] = version
        del registry["analysis"]
        rebind(registry, frame, ledger)
    rows = ledger["attempts"]

    def at(task, arm):
        return rows[3 * task + ARMS.index(arm)]

    retry = dict(copy.deepcopy(at(0, "candidate")), attempt=2)
    at(1, "candidate")["attempt"] = 2
    at(2, "current_hippo").update(
        terminal="timeout",
        packet_sha256=None,
        submission=None,
        adjudication=None,
        adjudication_sha256=None,
    )
    at(3, "candidate")["scorer"] = "error"
    rows.append(retry)
    without = run_report(registry, frame, ledger)
    for index, row in enumerate(rows):
        row["check"] = check([0, 1, 2, None][index % 4])
    for row in (at(0, "candidate"), retry, at(2, "current_hippo")):
        row["check"] = check(0)
    result = run_report(registry, frame, ledger)
    assert all(SECTIONS <= card.keys() for card in result["cards"].values())
    assert not any(SECTIONS & card.keys() for card in without["cards"].values())
    assert not any(card["promotion_paused"] for card in result["cards"].values())
    assert without_executable_sections(result) == without_executable_sections(without)


@pytest.mark.parametrize(
    "change",
    [
        {"stdout": "unexpected"},
        {"checker_sha256": "A" * 64},
        {"checker_sha256": "a" * 63},
        {"checker_sha256": None},
        {"record_sha256": "x"},
        {"exit_code": False, "passed": True},
        {"exit_code": True, "passed": False},
        {"exit_code": 0.0, "passed": True},
        {"exit_code": "0", "passed": True},
        {"exit_code": 0, "passed": None},
        {"exit_code": 1, "passed": None},
        {"exit_code": 0, "passed": False},
        {"exit_code": 1, "passed": True},
        {"exit_code": 2, "passed": False},
        {"exit_code": None, "passed": True},
        {"exit_code": 2**31, "passed": None},
        {"exit_code": -(2**31) - 1, "passed": None},
        {"passed": "true"},
    ],
)
def test_cli_rejects_invalid_checks(tmp_path, change):
    registry, frame, ledger = fixture()
    row = checked(registry, frame["tasks"][0], "candidate", 0)
    row["check"].update(change)
    ledger["attempts"] = [row]
    process = cli(tmp_path, registry, frame, ledger)
    assert process.returncode == 2
    assert "invalid or inconsistent feature-report inputs" in process.stderr


def test_cli_reports_checks_at_the_exit_code_bounds(tmp_path):
    registry, frame, ledger = fixture()
    task = frame["tasks"][0]
    ledger["attempts"] = [
        checked(registry, task, arm, exit_code)
        for arm, exit_code in zip(ARMS, (2**31 - 1, -(2**31), 0), strict=True)
    ]
    process = cli(tmp_path, registry, frame, ledger)
    assert process.returncode == 0, process.stderr
    report = json.loads(process.stdout)
    assert report == run_report(registry, frame, ledger)
    assert report["cards"]["investigations"]["executable_check_counts"] == {
        "candidate": counts(
            attempts_with_check=1, checks_unknown=1, unresolved_executable_outcomes=2
        ),
        "current_hippo": counts(
            attempts_with_check=1, checks_unknown=1, unresolved_executable_outcomes=2
        ),
        "no_hippo": counts(
            attempts_with_check=1,
            checks_passed=1,
            executable_successes=1,
            unresolved_executable_outcomes=1,
        ),
    }


def generated_ledger(rng):
    registry, frame, ledger = fixture()
    registry["purpose"] = "prospective"
    registry["combined_policy"] = copy.deepcopy(registry["features"]["investigations"])
    template = frame["tasks"][0]
    frame["tasks"] = [
        dict(
            template,
            feature=rng.choice(["investigations", "procedures", "combined_policy"]),
            task_id=str(i),
            family=str(i),
            lineage=str(i),
            split=rng.choice(["acceptance", "confirmation"]),
            input_sha256=f"{i:064x}",
        )
        for i in range(rng.randint(0, 6))
    ]
    rebind(registry, frame, ledger)
    check_rate = rng.choice([0, 0.5, 0.9])
    for task in frame["tasks"]:
        for arm in ARMS:
            for number in rng.choice([[], [1], [1], [2], [1, 2]]):
                row = attempt(registry, task, arm, rng.choice([True, False, None]))
                row.update(attempt=number, terminal=rng.choice(TERMINALS))
                row["scorer"] = rng.choice(SCORERS + ["completed"] * 5)
                if rng.random() < check_rate:
                    row["check"] = check(rng.choice([0, 0, 1, 2, None, -9]))
                    row["check"]["checker_sha256"] = rng.choice([H, H, "d" * 64])
                ledger["attempts"].append(row)
    return registry, frame, ledger


def expected_sections(tasks, ledger_rows):
    ids = {task["task_id"] for task in tasks}
    rows = [row for row in ledger_rows if row["task_id"] in ids]

    def outcome(task, arm):
        attempts = [row for row in rows if row["task_id"] == task["task_id"] and row["arm"] == arm]
        if [row["attempt"] for row in attempts] != [1] or attempts[0]["scorer"] != "completed":
            return None
        passed = (attempts[0].get("check") or {}).get("passed")
        if passed is None:
            return None
        return passed and attempts[0]["terminal"] == "completed"

    def checker(task, arm):
        (row,) = [row for row in rows if row["task_id"] == task["task_id"] and row["arm"] == arm]
        return row["check"]["checker_sha256"]

    executable_check_counts = {}
    for arm in ARMS:
        checks = [row.get("check") for row in rows if row["arm"] == arm]
        results = [outcome(task, arm) for task in tasks]
        executable_check_counts[arm] = counts(
            attempts_with_check=sum(value is not None for value in checks),
            attempts_without_check=sum(value is None for value in checks),
            checks_passed=sum(value is not None and value["passed"] is True for value in checks),
            checks_failed=sum(value is not None and value["passed"] is False for value in checks),
            checks_unknown=sum(value is not None and value["passed"] is None for value in checks),
            executable_successes=sum(value is True for value in results),
            executable_failures=sum(value is False for value in results),
            unresolved_executable_outcomes=sum(value is None for value in results),
        )
    paired = {}
    for comparator in ("current_hippo", "no_hippo"):
        paired[comparator] = pairs()
        for task in tasks:
            candidate, control = outcome(task, "candidate"), outcome(task, comparator)
            if (
                candidate is None
                or control is None
                or checker(task, "candidate") != checker(task, comparator)
            ):
                paired[comparator]["unresolved"] += 1
            elif candidate == control:
                paired[comparator]["ties"] += 1
            else:
                paired[comparator]["wins" if candidate else "losses"] += 1
    return {
        "executable_check_counts": executable_check_counts,
        "paired_executable_outcomes": paired,
    }


def test_generated_ledgers_match_the_executable_rule():
    rng = random.Random(20261213)
    for _ in range(300):
        registry, frame, ledger = generated_ledger(rng)
        report = run_report(registry, frame, ledger)
        any_check = any("check" in row for row in ledger["attempts"])
        for feature, card in report["cards"].items():
            tasks = [task for task in frame["tasks"] if task["feature"] == feature]
            rows = [row for row in ledger["attempts"] if row["feature"] == feature]
            scopes = [(card, tasks)] + [
                (summary, [task for task in tasks if task["split"] == split])
                for split, summary in card["by_split"].items()
            ]
            for summary, scope in scopes:
                if not any_check:
                    assert not SECTIONS & summary.keys()
                    continue
                assert sections(summary) == expected_sections(scope, rows)
                ids = {task["task_id"] for task in scope}
                for arm, value in summary["executable_check_counts"].items():
                    assert value["attempts_with_check"] + value["attempts_without_check"] == sum(
                        row["arm"] == arm and row["task_id"] in ids for row in rows
                    )
                    assert value["executable_successes"] + value["executable_failures"] + value[
                        "unresolved_executable_outcomes"
                    ] == len(scope)
                for value in summary["paired_executable_outcomes"].values():
                    assert sum(value.values()) == len(scope)
