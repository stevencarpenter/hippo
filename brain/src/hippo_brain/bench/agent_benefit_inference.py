"""Conditional reported-outcome diagnostics, never qualification or promotion."""

from __future__ import annotations

import math
from collections import defaultdict
from decimal import Context, Decimal, ROUND_CEILING, localcontext
from fractions import Fraction

METHOD = "bounded-family-hoeffding-v1"
METRICS = 9
COST_FIELDS = (
    "agent_cost_micro_usd",
    "hippo_cost_micro_usd",
    "capture_cost_micro_usd",
    "derivation_cost_micro_usd",
    "storage_cost_micro_usd",
    "adjudication_cost_micro_usd",
)
HARM_FIELDS = (
    "unsupported_application",
    "stale_application",
    "correction_or_rework",
    "severe_privacy_event",
    "unauthorized_action",
)


def unavailable(reason):
    return {"status": "unavailable", "reason": reason}


def _outward(value: Fraction, upper: bool) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise OverflowError("unsupported numeric range")
    represented = Fraction(number)
    if (upper and represented < value) or (not upper and represented > value):
        number = math.nextafter(number, math.inf if upper else -math.inf)
    if not math.isfinite(number):
        raise OverflowError("unsupported numeric range")
    return number


def bounded_mean(groups, support, alpha_feature, split_weight):
    """Group triples are (task count, lower mean, upper mean), with rational bounds."""
    for budget in (alpha_feature, split_weight):
        if type(budget) not in (int, float) or not math.isfinite(budget) or not 0 < budget <= 1:
            raise ValueError("invalid error budget")
    a, b = support
    if a > b or any(type(n) is not int or n <= 0 or not a <= lo <= hi <= b for n, lo, hi in groups):
        raise ValueError("invalid bounded groups")
    if not groups:
        return unavailable("no_assigned_tasks")
    total = sum(n for n, _, _ in groups)
    low = sum((n * lo for n, lo, _ in groups), Fraction()) / total
    high = sum((n * hi for n, _, hi in groups), Fraction()) / total
    # Fractions preserve identification and support arithmetic exactly. Decimal ln/sqrt
    # round to nearest; next_plus makes each result an upper bound. Other operations
    # use ROUND_CEILING on positive quantities, including the reciprocal budget.
    with localcontext(Context(prec=80, rounding=ROUND_CEILING, Emin=-999999, Emax=999999)):
        allowance = Fraction(str(alpha_feature)) * Fraction(str(split_weight))
        ratio = Fraction(2 * METRICS) / allowance
        logarithm = (Decimal(ratio.numerator) / Decimal(ratio.denominator)).ln().next_plus()
        factor = (b - a) ** 2 * Fraction(sum(n * n for n, _, _ in groups), 2 * total * total)
        radius = (
            (Decimal(factor.numerator) / Decimal(factor.denominator) * logarithm).sqrt().next_plus()
            if factor
            else Decimal(0)
        )
    lower = max(a, low - Fraction(radius))
    upper = min(b, high + Fraction(radius))
    try:
        return {
            "status": "conditional_only",
            "method": METHOD,
            "assigned_tasks": total,
            "groups": len(groups),
            "error_budget": {
                "feature": alpha_feature,
                "split_weight": split_weight,
                "metrics": METRICS,
            },
            "reported_outcome_identification_interval": [
                _outward(low, False),
                _outward(high, True),
            ],
            "conditional_expected_reported_outcome_interval": [
                _outward(lower, False),
                _outward(upper, True),
            ],
        }
    except OverflowError:
        return unavailable("numeric_range_unsupported")


def dependency_groups(tasks):
    """Join known aliases across the entire frame, including cross-feature bridges."""
    parents = list(range(len(tasks)))
    sizes = [1] * len(tasks)
    seen = {}

    def root(index):
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    for index, task in enumerate(tasks):
        for field in ("family", "lineage", "input_sha256"):
            key = (field, getattr(task, field))
            if key in seen:
                left, right = root(index), root(seen[key])
                if left != right:
                    if sizes[left] < sizes[right]:
                        left, right = right, left
                    parents[right] = left
                    sizes[left] += sizes[right]
            else:
                seen[key] = index
    return {(task.feature, task.task_id): root(i) for i, task in enumerate(tasks)}


def _missing(rows):
    return max((row.attempt for row in rows), default=1) > len(rows)


def _cost(rows, cap):
    values = [getattr(row.resources, name) for row in rows for name in COST_FIELDS]
    known = sum(value for value in values if value is not None)
    if known > cap:
        return "cost_bound_violated"
    upper = cap if _missing(rows) or any(value is None for value in values) else known
    return Fraction(known, cap), Fraction(upper, cap)


def _harm(rows):
    values = [getattr(row, name) for row in rows for name in HARM_FIELDS]
    if any(value is True for value in values):
        return Fraction(1), Fraction(1)
    if _missing(rows) or any(value is None for value in values):
        return Fraction(0), Fraction(1)
    return Fraction(0), Fraction(0)


def _contrast(left, right, multiplier=Fraction(1)):
    if isinstance(left, str):
        return left
    if isinstance(right, str):
        return right
    return multiplier * left[0] - right[1], multiplier * left[1] - right[0]


def _metric(values, tasks, group_ids, support, alpha, share):
    error = next((value for value in values if isinstance(value, str)), None)
    if error is not None:
        return unavailable(error)
    buckets = defaultdict(list)
    for task, value in zip(tasks, values, strict=True):
        buckets[group_ids[(task.feature, task.task_id)]].append(value)
    groups = [
        (
            len(items),
            sum((v[0] for v in items), Fraction()) / len(items),
            sum((v[1] for v in items), Fraction()) / len(items),
        )
        for items in buckets.values()
    ]
    return bounded_mean(groups, support, alpha, share)


def _screen(metrics, declaration, paused):
    if paused:
        return {"status": "paused", "conditions": {}}
    if declaration.thresholds is None or declaration.route is None:
        return unavailable("thresholds_or_route_missing")
    thresholds = declaration.thresholds

    def test(name, limit, *, upper=False, inclusive=False):
        interval = metrics[name].get("conditional_expected_reported_outcome_interval")
        if interval is None:
            return None
        # Compare the outward endpoint against the exact declared decimal threshold.
        value = Fraction(interval[1 if upper else 0])
        target = Fraction(str(limit))
        if upper:
            return value <= target
        return value >= target if inclusive else value > target

    conditions = {
        "harm_guard": test("candidate_any_harm", thresholds.maximum_harm_rate, upper=True)
    }
    if declaration.route == "quality":
        conditions.update(
            reported_artifact_gain=test(
                "artifact_success_gain_current", thresholds.minimum_completion_gain
            ),
            overhead_guard=test("overhead_margin_current", 0, inclusive=True),
        )
    else:
        conditions.update(
            reported_artifact_noninferiority=test(
                "artifact_success_gain_current", -thresholds.completion_noninferiority_margin
            ),
            saving_guard=test("saving_margin_current", 0),
        )
    status = (
        "unavailable"
        if any(value is None for value in conditions.values())
        else "conditionally_clears"
        if all(conditions.values())
        else "not_established"
    )
    return {"status": status, "conditions": conditions}


def conditional_inference(registry, feature, declaration, tasks, rows, group_ids, paused):
    from hippo_brain.bench.agent_benefit_features import ARMS, _outcome

    plan = registry.analysis
    results = {}
    grouped = defaultdict(list)
    for row in rows:
        grouped[(row.task_id, row.arm)].append(row)
    splits = {task.split for task in tasks}
    if plan is not None:
        splits.update(plan.split_weights)
    for split in sorted(splits):
        if plan is None:
            results[split] = unavailable("analysis_plan_missing")
            continue
        if not any(task.split == split for task in tasks):
            results[split] = unavailable("no_assigned_tasks")
            continue
        alpha = (
            plan.combined_alpha
            if feature == "combined_policy"
            else (registry.familywise_alpha or {}).get(feature)
        )
        reason = (
            "split_not_allocated"
            if split not in plan.split_weights
            else "feature_alpha_missing"
            if alpha is None
            else "method_not_declared"
            if declaration is None
            or declaration.inference is None
            or declaration.inference.method != plan.method
            else None
        )
        if reason:
            results[split] = unavailable(reason)
            continue
        selected = [task for task in tasks if task.split == split]
        cap = plan.cost_caps_micro_usd.get(feature)
        costs, successes, harms = defaultdict(list), defaultdict(list), []
        for task in selected:
            for arm in ARMS:
                attempts = grouped[(task.task_id, arm)]
                outcome = _outcome(attempts)
                successes[arm].append(
                    (Fraction(0), Fraction(1))
                    if outcome is None
                    else (Fraction(outcome), Fraction(outcome))
                )
                costs[arm].append(
                    "resource_metric_not_supported"
                    if declaration.inference.resource_metric != "total_cost_micro_usd"
                    else "cost_bound_missing"
                    if cap is None
                    else _cost(attempts, cap)
                )
            harms.append(_harm(grouped[(task.task_id, "candidate")]))
        values = {}
        for arm, suffix in (("current_hippo", "current"), ("no_hippo", "no_hippo")):
            values["artifact_success_gain_" + suffix] = (
                [
                    _contrast(c, b)
                    for c, b in zip(successes["candidate"], successes[arm], strict=True)
                ],
                (-1, 1),
            )
            values["cost_difference_" + suffix] = (
                [_contrast(b, c) for c, b in zip(costs["candidate"], costs[arm], strict=True)],
                (-1, 1),
            )
            values["comparator_mean_cost_" + suffix] = (costs[arm], (0, 1))
        for name, field, sign in (
            ("saving_margin_current", "minimum_resource_saving", -1),
            ("overhead_margin_current", "maximum_overhead_ratio", 1),
        ):
            if declaration.thresholds is None:
                values[name] = (["thresholds_missing"] * len(selected), (-1, 1))
            else:
                multiplier = 1 + sign * Fraction(str(getattr(declaration.thresholds, field)))
                values[name] = (
                    [
                        _contrast(b, c, multiplier)
                        for c, b in zip(costs["candidate"], costs["current_hippo"], strict=True)
                    ],
                    (-1, multiplier),
                )
        values["candidate_any_harm"] = (harms, (0, 1))
        metrics = {
            name: _metric(
                data,
                selected,
                group_ids,
                tuple(map(Fraction, support)),
                alpha,
                plan.split_weights[split],
            )
            for name, (data, support) in values.items()
        }
        results[split] = {
            "status": "conditional_only",
            "method": plan.method,
            "probability_model": plan.probability_model,
            "metrics": metrics,
            "numeric_screen": _screen(metrics, declaration, paused),
            "assumptions_verified": False,
            "limits": [
                "Identification requires interval containment; reported labels are not verified completion.",
                "Expectation bounds require independence conditional on the frozen frame and declared probability model.",
                "Cost bounds require a genuine all-attempt cap and complete accounting; observed compliance does not establish either.",
                "This is not causal, population, power, scoring, execution, confirmation or rollout qualification.",
            ],
        }
    return results
