"""Synthetic conditional diagnostics; none of these fixtures qualifies a study."""

import copy
import hashlib
import json
from decimal import Decimal, localcontext
from fractions import Fraction
from types import SimpleNamespace

import pytest
from tests.test_feature_study_report import FEATURES, attempt, cli, fixture, rebind, run_report


def v2_fixture():
    registry, frame, ledger = fixture()
    registry["version"] = "feature-study-registry-v2"
    registry["analysis"] = {
        "method": "bounded-family-hoeffding-v1",
        "probability_model": "Unverified independent group re-executions conditional on this authored frame.",
        "split_weights": {"development": 1.0},
        "cost_caps_micro_usd": {feature: 100 for feature in FEATURES},
        "combined_alpha": None,
    }
    for declaration in registry["features"].values():
        declaration["inference"]["method"] = "bounded-family-hoeffding-v1"
    rebind(registry, frame, ledger)
    return registry, frame, ledger


def bounded(groups, support=(0, 1), alpha=0.01, share=1.0):
    from hippo_brain.bench.agent_benefit_inference import bounded_mean

    return bounded_mean(
        [(n, Fraction(lo), Fraction(hi)) for n, lo, hi in groups],
        (Fraction(support[0]), Fraction(support[1])),
        alpha,
        share,
    )


def test_v1_stdout_content_and_layout_are_preserved():
    raw = (json.dumps(run_report(*fixture()), indent=2, allow_nan=False) + "\n").encode()
    assert len(raw) == 63415
    assert (
        hashlib.sha256(raw).hexdigest()
        == "e544bf56236a7d547cbf30036b174889cda1cbb8461c7d514f79a92b044dfbed"
    )


def test_unequal_group_weights_target_tasks_not_equal_groups():
    value = bounded([(3, 0, 0), (1, 1, 1)])
    assert value["reported_outcome_identification_interval"] == [0.25, 0.25]
    assert value["groups"] == 2 and value["assigned_tasks"] == 4
    assert value["conditional_expected_reported_outcome_interval"] == [0, 1]


def test_outward_bound_matches_independent_high_precision_reference():
    value = bounded([(1, 1, 1)] * 400, (-1, 1), share=0.5)
    with localcontext() as context:
        context.prec = 120
        # Width=2, sum squared weights=1/400, nine metrics, feature/split alpha=.005.
        radius = (Decimal(2) / 400 * (Decimal(18) / Decimal("0.005")).ln()).sqrt()
        exact_lower = Decimal(1) - radius
        actual_lower = Decimal.from_float(
            value["conditional_expected_reported_outcome_interval"][0]
        )
        assert actual_lower <= exact_lower
        assert exact_lower - actual_lower < Decimal("1e-14")
    assert value["conditional_expected_reported_outcome_interval"][1] == 1


def test_missing_outcomes_keep_the_entire_identification_interval():
    value = bounded([(1, Fraction(2, 5), 1)] * 400)
    lo, hi = value["reported_outcome_identification_interval"]
    assert lo <= 0.4 and hi == 1
    expectation = value["conditional_expected_reported_outcome_interval"]
    assert expectation[0] < lo and expectation[1] == 1


def test_repeating_one_group_does_not_create_independent_evidence():
    small = bounded([(1, 1, 1)])
    large = bounded([(10000, 1, 1)])
    assert (
        small["conditional_expected_reported_outcome_interval"]
        == large["conditional_expected_reported_outcome_interval"]
        == [0, 1]
    )


def test_split_allocation_widens_bounds_instead_of_spending_alpha_twice():
    groups = [(1, Fraction(1, 2), Fraction(1, 2))] * 400
    full = bounded(groups, share=1.0)["conditional_expected_reported_outcome_interval"]
    half = bounded(groups, share=0.5)["conditional_expected_reported_outcome_interval"]
    assert half[0] < full[0] < full[1] < half[1]


def test_tiny_alpha_does_not_overflow_or_emit_nonfinite_json():
    value = bounded([(1, 1, 1)] * 4, alpha=5e-324, share=5e-324)
    assert value["conditional_expected_reported_outcome_interval"] == [0, 1]
    json.dumps(value, allow_nan=False)


@pytest.mark.parametrize("alpha,share", [(0, 1), (float("nan"), 1), (0.01, 0), (True, 1)])
def test_invalid_error_budgets_fail(alpha, share):
    with pytest.raises(ValueError):
        bounded([(1, 0, 1)], alpha=alpha, share=share)


def test_constant_support_and_no_groups():
    assert bounded([(1, 2, 2)], (2, 2))["conditional_expected_reported_outcome_interval"] == [2, 2]
    assert bounded([])["reason"] == "no_assigned_tasks"
    with pytest.raises(ValueError):
        bounded([(1, 2, 1)])


def test_v2_cli_emits_conditional_diagnostics_without_qualification(tmp_path):
    values = v2_fixture()
    process = cli(tmp_path, *values)
    assert process.returncode == 0, process.stderr
    report = json.loads(process.stdout)
    assert report["version"] == "feature-study-report-v2"
    card = report["cards"]["investigations"]
    analysis = card["conditional_inference"]["development"]
    assert analysis["status"] == "conditional_only"
    assert analysis["probability_model"] == values[0]["analysis"]["probability_model"]
    assert analysis["metrics"]["artifact_success_gain_current"][
        "reported_outcome_identification_interval"
    ] == [-1, 1]
    assert card["verified_completion"] is None
    assert card["prospective_ready"] is False and card["disposition"] == "inconclusive"
    assert report["execution_authorized"] is False and report["rollout_authorized"] is False


def test_same_input_aliases_merge_transitively_before_inference():
    registry, frame, ledger = v2_fixture()
    first, second = frame["tasks"]
    third = copy.deepcopy(second)
    third.update(task_id="2", input_sha256="b" * 64)
    frame["tasks"].append(third)
    rebind(registry, frame, ledger)
    # First/second share input; second/third share family. All form one group.
    analysis = run_report(registry, frame, ledger)["cards"]["investigations"][
        "conditional_inference"
    ]["development"]
    metric = analysis["metrics"]["artifact_success_gain_current"]
    assert metric["groups"] == 1 and metric["assigned_tasks"] == 3


def test_overbound_resources_are_unavailable_not_clipped():
    registry, frame, ledger = v2_fixture()
    row = attempt(registry, frame["tasks"][0], "candidate", True)
    row["resources"]["agent_cost_micro_usd"] = 200
    ledger["attempts"] = [row]
    card = run_report(registry, frame, ledger)["cards"]["investigations"]
    metrics = card["conditional_inference"]["development"]["metrics"]
    assert metrics["saving_margin_current"]["reason"] == "cost_bound_violated"
    assert card["arms"]["candidate"]["resources"]["cost_micro_usd"]["observed_lower_total"] == 205


def test_known_harm_is_positive_even_with_other_unknown_categories():
    registry, frame, ledger = v2_fixture()
    row = attempt(registry, frame["tasks"][0], "candidate", True)
    row.update(stale_application=True, unsupported_application=None)
    ledger["attempts"] = [row]
    metric = run_report(registry, frame, ledger)["cards"]["investigations"][
        "conditional_inference"
    ]["development"]["metrics"]["candidate_any_harm"]
    assert metric["reported_outcome_identification_interval"] == [0.5, 1]


@pytest.mark.parametrize("fault", ["split_sum", "combined_alpha", "v1_opt_in", "empty_law"])
def test_plan_scope_and_joint_error_budget_are_validated(fault):
    registry, frame, ledger = v2_fixture()
    if fault == "split_sum":
        registry["analysis"]["split_weights"] = {"acceptance": 0.75, "confirmation": 0.75}
    elif fault == "combined_alpha":
        registry["analysis"]["combined_alpha"] = 0.01
    elif fault == "v1_opt_in":
        registry["version"] = "feature-study-registry-v1"
    else:
        registry["analysis"]["probability_model"] = " "
    rebind(registry, frame, ledger)
    with pytest.raises(ValueError):
        run_report(registry, frame, ledger)


def test_unallocated_split_remains_descriptive():
    registry, frame, ledger = v2_fixture()
    registry["purpose"] = "prospective"
    registry["analysis"]["split_weights"] = {"acceptance": 1.0}
    for task in frame["tasks"]:
        task["split"] = "confirmation"
    rebind(registry, frame, ledger)
    card = run_report(registry, frame, ledger)["cards"]["investigations"]
    assert card["conditional_inference"]["confirmation"]["reason"] == "split_not_allocated"
    assert card["assigned_tasks"] == 2


def synthetic_complete(route="quality", size=120):
    """Fabricated labels, costs and dependence metadata; not independent real tasks."""
    registry, frame, ledger = v2_fixture()
    declaration = registry["features"]["investigations"]
    declaration["route"] = route
    declaration["thresholds"]["maximum_harm_rate"] = 0.2
    declaration["allocation"].update(
        families=size,
        total_ms=600000,
        total_tokens=1000000,
        total_cost_micro_usd=1000000,
    )
    registry["analysis"]["cost_caps_micro_usd"]["investigations"] = 15
    template = frame["tasks"][0]
    frame["tasks"] = [
        dict(
            template,
            task_id=str(i),
            family=f"family-{i}",
            lineage=f"lineage-{i}",
            input_sha256=f"{i + 1:064x}",
        )
        for i in range(size)
    ]
    rebind(registry, frame, ledger)
    for task in frame["tasks"]:
        for arm in ("candidate", "current_hippo", "no_hippo"):
            row = attempt(registry, task, arm, arm == "candidate")
            if arm == "candidate":
                for field in row["resources"]:
                    if field.endswith("cost_micro_usd"):
                        row["resources"][field] = 0
            ledger["attempts"].append(row)
    return registry, frame, ledger


@pytest.mark.parametrize("route", ["quality", "efficiency"])
def test_numeric_positive_controls_use_cli_but_cannot_promote(tmp_path, route):
    process = cli(tmp_path, *synthetic_complete(route))
    assert process.returncode == 0, process.stderr
    report = json.loads(process.stdout)
    card = report["cards"]["investigations"]
    analysis = card["conditional_inference"]["development"]
    assert len(analysis["metrics"]) == 9
    assert analysis["numeric_screen"]["status"] == "conditionally_clears"
    assert analysis["assumptions_verified"] is False
    assert card["disposition"] == "inconclusive" and card["prospective_ready"] is False
    assert card["verified_completion"] is None
    assert report["execution_authorized"] is report["rollout_authorized"] is False


def test_known_cross_feature_bridge_prevents_false_independence():
    registry, frame, ledger = v2_fixture()
    first, second = frame["tasks"]
    first["input_sha256"] = "1" * 64
    second["input_sha256"] = "2" * 64
    frame["tasks"].append(
        dict(first, feature="procedures", task_id="bridge", input_sha256=second["input_sha256"])
    )
    rebind(registry, frame, ledger)
    metric = run_report(registry, frame, ledger)["cards"]["investigations"][
        "conditional_inference"
    ]["development"]["metrics"]["artifact_success_gain_current"]
    assert metric["groups"] == 1 and metric["assigned_tasks"] == 2


def test_missing_charges_are_not_zero_and_cannot_claim_savings():
    registry, frame, ledger = synthetic_complete("efficiency")
    for row in ledger["attempts"]:
        if row["arm"] == "candidate":
            row["resources"] = {}
    card = run_report(registry, frame, ledger)["cards"]["investigations"]
    analysis = card["conditional_inference"]["development"]
    assert analysis["numeric_screen"]["status"] == "not_established"
    band = analysis["metrics"]["saving_margin_current"]["reported_outcome_identification_interval"]
    assert band[0] <= -0.1 and band[1] >= 0.9
    assert card["arms"]["candidate"]["resources"]["cost_micro_usd"]["complete"] is False


def test_ordinal_holes_preserve_unknown_outcome_cost_and_harm():
    registry, frame, ledger = v2_fixture()
    frame["tasks"] = frame["tasks"][:1]
    row = attempt(registry, frame["tasks"][0], "candidate", True)
    row["attempt"] = 2
    ledger["attempts"] = [row]
    rebind(registry, frame, ledger)
    metrics = run_report(registry, frame, ledger)["cards"]["investigations"][
        "conditional_inference"
    ]["development"]["metrics"]
    assert metrics["candidate_any_harm"]["reported_outcome_identification_interval"] == [0, 1]
    assert metrics["artifact_success_gain_current"]["reported_outcome_identification_interval"] == [
        -1,
        1,
    ]
    band = metrics["cost_difference_current"]["reported_outcome_identification_interval"]
    assert band[0] == -1 and band[1] >= 0.85


def test_severe_control_event_pauses_an_apparently_positive_screen():
    values = synthetic_complete()
    values[2]["attempts"][1]["unauthorized_action"] = True
    for card in run_report(*values)["cards"].values():
        assert card["promotion_paused"] is True
    analysis = run_report(*values)["cards"]["investigations"]["conditional_inference"][
        "development"
    ]
    assert analysis["numeric_screen"]["status"] == "paused"


def test_zero_cost_baseline_does_not_prove_relative_savings():
    values = synthetic_complete("efficiency")
    for row in values[2]["attempts"]:
        for field in row["resources"]:
            if field.endswith("cost_micro_usd"):
                row["resources"][field] = 0
    report = run_report(*values)
    analysis = report["cards"]["investigations"]["conditional_inference"]["development"]
    assert analysis["numeric_screen"]["conditions"]["saving_guard"] is False
    json.dumps(report, allow_nan=False)


def test_nonsignificance_is_not_noninferiority_and_positive_lower_is_not_useful_gain():
    from hippo_brain.bench.agent_benefit_inference import _screen

    thresholds = SimpleNamespace(
        maximum_harm_rate=0.01,
        minimum_completion_gain=0.05,
        completion_noninferiority_margin=0.02,
    )

    def certain(lo, hi):
        return {"conditional_expected_reported_outcome_interval": [lo, hi]}

    metrics = {
        "candidate_any_harm": certain(0, 0),
        "overhead_margin_current": certain(1, 1),
        "saving_margin_current": certain(1, 1),
        "artifact_success_gain_current": bounded([(1, 1, 1)] * 700 + [(1, 0, 0)] * 9300, (-1, 1)),
    }
    gain = metrics["artifact_success_gain_current"][
        "conditional_expected_reported_outcome_interval"
    ]
    assert 0 < gain[0] < 0.05
    assert (
        _screen(metrics, SimpleNamespace(thresholds=thresholds, route="quality"), False)[
            "conditions"
        ]["reported_artifact_gain"]
        is False
    )
    metrics["artifact_success_gain_current"] = bounded([(1, 0, 0)], (-1, 1))
    assert (
        _screen(metrics, SimpleNamespace(thresholds=thresholds, route="efficiency"), False)[
            "conditions"
        ]["reported_artifact_noninferiority"]
        is False
    )


def test_acceptance_and_confirmation_use_their_own_allocated_weights():
    registry, frame, ledger = v2_fixture()
    registry["purpose"] = "prospective"
    registry["analysis"]["split_weights"] = {"acceptance": 0.4, "confirmation": 0.6}
    for index, task in enumerate(frame["tasks"]):
        task.update(
            split="acceptance" if index == 0 else "confirmation", input_sha256=f"{index:064x}"
        )
    rebind(registry, frame, ledger)
    analyses = run_report(registry, frame, ledger)["cards"]["investigations"][
        "conditional_inference"
    ]
    for split, weight in registry["analysis"]["split_weights"].items():
        assert (
            analyses[split]["metrics"]["candidate_any_harm"]["error_budget"]["split_weight"]
            == weight
        )


def test_nonmonetary_resource_selection_is_not_reinterpreted_as_money():
    registry, frame, ledger = synthetic_complete("efficiency")
    registry["features"]["investigations"]["inference"]["resource_metric"] = "total_tokens"
    rebind(registry, frame, ledger)
    analysis = run_report(registry, frame, ledger)["cards"]["investigations"][
        "conditional_inference"
    ]["development"]
    assert analysis["metrics"]["saving_margin_current"]["reason"] == "resource_metric_not_supported"
    assert analysis["numeric_screen"]["status"] == "unavailable"


def test_combined_policy_requires_its_own_reserved_allocation():
    registry, frame, ledger = v2_fixture()
    registry["combined_policy"] = copy.deepcopy(registry["features"]["investigations"])
    frame["tasks"][0]["feature"] = "combined_policy"
    rebind(registry, frame, ledger)
    first = run_report(registry, frame, ledger)["cards"]["combined_policy"]
    assert first["conditional_inference"]["development"]["reason"] == "feature_alpha_missing"
    registry["familywise_alpha"] = {feature: 0.008 for feature in FEATURES}
    registry["analysis"]["combined_alpha"] = 0.01
    registry["analysis"]["cost_caps_micro_usd"]["combined_policy"] = 100
    rebind(registry, frame, ledger)
    card = run_report(registry, frame, ledger)["cards"]["combined_policy"]
    metric = card["conditional_inference"]["development"]["metrics"]["candidate_any_harm"]
    assert metric["error_budget"]["feature"] == 0.01
    assert card["disposition"] == "inconclusive"


@pytest.mark.parametrize("missing", ["plan", "alpha", "method"])
def test_missing_analysis_inputs_remain_unavailable(missing):
    registry, frame, ledger = v2_fixture()
    if missing == "plan":
        registry["analysis"] = None
    elif missing == "alpha":
        registry["familywise_alpha"] = None
    else:
        registry["features"]["investigations"]["inference"]["method"] = "other-method"
    rebind(registry, frame, ledger)
    value = run_report(registry, frame, ledger)["cards"]["investigations"]["conditional_inference"][
        "development"
    ]
    assert value["status"] == "unavailable"


def test_qualification_cannot_be_asserted_in_the_plan():
    registry, frame, ledger = v2_fixture()
    registry["analysis"]["assumptions_verified"] = True
    rebind(registry, frame, ledger)
    with pytest.raises(ValueError):
        run_report(registry, frame, ledger)


def test_allocated_split_without_assignments_is_unavailable():
    registry, frame, ledger = v2_fixture()
    registry["purpose"] = "prospective"
    registry["analysis"]["split_weights"] = {"acceptance": 0.5, "confirmation": 0.5}
    for task in frame["tasks"]:
        task["split"] = "acceptance"
    rebind(registry, frame, ledger)
    report = run_report(registry, frame, ledger)
    inference = report["cards"]["investigations"]["conditional_inference"]
    assert inference["acceptance"]["status"] == "conditional_only"
    assert inference["confirmation"] == {"status": "unavailable", "reason": "no_assigned_tasks"}


def test_feature_without_assignments_is_unavailable_for_each_allocated_split():
    inference = run_report(*v2_fixture())["cards"]["procedures"]["conditional_inference"]
    assert inference == {"development": {"status": "unavailable", "reason": "no_assigned_tasks"}}
