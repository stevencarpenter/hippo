"""Offline feature declarations and all-assignment accounting. No execution or promotion."""

from __future__ import annotations

import json
import math
from collections import Counter, defaultdict
from fractions import Fraction
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from hippo_brain.bench.agent_benefit_inference import conditional_inference, dependency_groups
from hippo_brain.jev import digest

FEATURES = ("investigations", "procedures", "analogues", "reconsideration", "corrections")
ARMS = ("candidate", "current_hippo", "no_hippo")
MAX_INPUT_BYTES = 8_000_000
Hash = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Name = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,119}$")]
Text = Annotated[str, Field(min_length=1, max_length=800, pattern=r"\S")]
Count = Annotated[int, Field(ge=0, le=2**63 - 1)]
Positive = Annotated[int, Field(gt=0, le=2**63 - 1)]
Ratio = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]
Feature = Literal[
    "investigations", "procedures", "analogues", "reconsideration", "corrections", "combined_policy"
]
Arm = Literal["candidate", "current_hippo", "no_hippo"]
Split = Literal["development", "acceptance", "confirmation"]
ExitCode = Annotated[int, Field(ge=-(2**31), le=2**31 - 1)]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class Identity(Input):
    revision: Text
    config_sha256: Hash


class Bindings(Input):
    source_snapshot_sha256: Hash
    derivation_recipe_sha256: Hash
    source_cutoff_ms: Count
    derivation_at_ms: Count
    model: Text
    harness: Text
    evaluator_sha256: Hash


class Thresholds(Input):
    minimum_completion_gain: Ratio
    completion_noninferiority_margin: Ratio
    minimum_resource_saving: Ratio
    maximum_harm_rate: Ratio
    maximum_overhead_ratio: Annotated[float, Field(ge=0, allow_inf_nan=False)]


class Allocation(Input):
    families: Positive
    repetitions: Positive
    per_arm_ms: Positive
    total_ms: Positive
    total_tokens: Positive
    total_cost_micro_usd: Positive
    adjudication_ms: Count
    max_retries: Count
    max_revisions: Count


class Inference(Input):
    method: Text
    minimum_power: Annotated[float, Field(gt=0, le=1, allow_inf_nan=False)]
    maximum_interval_width: Annotated[float, Field(gt=0, le=2, allow_inf_nan=False)]
    resource_metric: Literal["total_cost_micro_usd", "total_tokens", "restricted_completion_ms"]
    missing_outcomes: Literal["bounds"]
    stopping: Literal["fixed_sample"]


class Basis(Input):
    calibration_sha256: Hash
    operating_costs_sha256: Hash
    sizing_sha256: Hash


class Declaration(Input):
    consumer_action: Text | None = None
    applicability: Text | None = None
    population: Text | None = None
    identities: dict[Arm, Identity] | None = None
    route: Literal["quality", "efficiency"] | None = None
    thresholds: Thresholds | None = None
    allocation: Allocation | None = None
    inference: Inference | None = None
    basis: Basis | None = None
    utilization_tasks_per_day: Annotated[float, Field(gt=0, allow_inf_nan=False)] | None = None
    disable_path: Text | None = None

    @model_validator(mode="after")
    def comparators(self):
        if self.identities is not None and set(self.identities) != set(ARMS):
            raise ValueError("all three comparator identities required")
        return self


class Registry(Input):
    version: Literal["feature-study-registry-v1"]
    suite_id: Name
    purpose: Literal["development", "prospective"]
    frozen_at_ms: Count
    bindings: Bindings
    familywise_alpha: dict[str, Ratio] | None = None
    features: dict[str, Declaration | None]
    combined_policy: Declaration | None
    excluded_families: list[Name] = Field(default_factory=list, max_length=20_000)
    excluded_lineages: list[Name] = Field(default_factory=list, max_length=20_000)

    @model_validator(mode="after")
    def scope(self):
        if set(self.features) != set(FEATURES):
            raise ValueError("five feature slots required; use null for undeclared features")
        alpha = self.familywise_alpha
        if alpha is not None and (
            set(alpha) != set(FEATURES)
            or any(value <= 0 for value in alpha.values())
            or math.fsum(alpha.values()) > 0.05
        ):
            raise ValueError("invalid five-feature familywise allocation")
        if (
            not self.bindings.derivation_at_ms
            <= self.bindings.source_cutoff_ms
            <= self.frozen_at_ms
        ):
            raise ValueError("future source or derivation")
        return self


class AnalysisPlan(Input):
    method: Literal["bounded-family-hoeffding-v1"]
    probability_model: Text
    split_weights: dict[Split, Ratio]
    cost_caps_micro_usd: dict[Feature, Positive] = Field(default_factory=dict)
    combined_alpha: Ratio | None = None

    @model_validator(mode="after")
    def allocation(self):
        weights = self.split_weights.values()
        if (
            any(value <= 0 for value in weights)
            or sum(Fraction(str(value)) for value in weights) > 1
        ):
            raise ValueError("invalid split allocation")
        if self.combined_alpha is not None and self.combined_alpha <= 0:
            raise ValueError("invalid combined allocation")
        return self


class RegistryV2(Registry):
    version: Literal["feature-study-registry-v2"]
    analysis: AnalysisPlan | None = None

    @model_validator(mode="after")
    def analysis_scope(self):
        if self.analysis is not None:
            allowed = (
                {"development"} if self.purpose == "development" else {"acceptance", "confirmation"}
            )
            if not set(self.analysis.split_weights) <= allowed:
                raise ValueError("analysis split does not match purpose")
            total = sum(Fraction(str(value)) for value in (self.familywise_alpha or {}).values())
            total += Fraction(str(self.analysis.combined_alpha or 0))
            if total > Fraction(1, 20):
                raise ValueError("joint feature allocation exceeds .05")
        return self


class Assignment(Input):
    feature: Feature
    task_id: Name
    family: Name
    lineage: Name
    split: Split
    assigned_at_ms: Count
    source_latest_ms: Count
    input_sha256: Hash
    rubric_sha256: Hash


class Assignments(Input):
    version: Literal["feature-study-assignments-v1"]
    registry_sha256: Hash
    tasks: list[Assignment] = Field(max_length=20_000)


class Adjudication(Input):
    """The existing packet adjudicator's result shape, not a new source of truth."""

    evaluation_id: Hash
    task_success: bool | None
    unresolved: bool
    human_qualified: bool
    acceptance_qualified: bool
    reviewer_registry_hash: Hash
    label_hashes: list[Hash] = Field(min_length=2, max_length=2)

    @model_validator(mode="after")
    def consistent(self):
        if self.unresolved != (self.task_success is None):
            raise ValueError("inconsistent adjudication")
        if self.acceptance_qualified and (not self.human_qualified or self.unresolved):
            raise ValueError("inconsistent qualification claim")
        return self


class ExecutableCheck(Input):
    checker_sha256: Hash
    exit_code: ExitCode | None
    passed: bool | None
    record_sha256: Hash

    @model_validator(mode="after")
    def consistent(self):
        if self.passed is not {0: True, 1: False}.get(self.exit_code):
            raise ValueError("check result does not match exit code")
        return self


class Resources(Input):
    elapsed_ms: Count | None = None
    adjudication_ms: Count | None = None
    agent_input_tokens: Count | None = None
    agent_output_tokens: Count | None = None
    agent_cached_input_tokens: Count | None = None
    hippo_input_tokens: Count | None = None
    hippo_output_tokens: Count | None = None
    hippo_cached_input_tokens: Count | None = None
    agent_cost_micro_usd: Count | None = None
    hippo_cost_micro_usd: Count | None = None
    capture_cost_micro_usd: Count | None = None
    derivation_cost_micro_usd: Count | None = None
    storage_cost_micro_usd: Count | None = None
    adjudication_cost_micro_usd: Count | None = None

    @model_validator(mode="after")
    def cached_subset(self):
        for service in ("agent", "hippo"):
            total = getattr(self, service + "_input_tokens")
            cached = getattr(self, service + "_cached_input_tokens")
            if total is not None and cached is not None and cached > total:
                raise ValueError("cached input is a subset of input")
        return self


class Attempt(Input):
    feature: Feature
    task_id: Name
    arm: Arm
    attempt: Positive
    binding_sha256: Hash
    input_sha256: Hash
    rubric_sha256: Hash
    started_at_ms: Count | None = None
    ended_at_ms: Count | None = None
    terminal: Literal[
        "completed",
        "task_failure",
        "timeout",
        "refused",
        "pre_task_failure",
        "unstarted",
        "cancelled",
    ]
    lookup: Literal["not_attempted", "returned", "no_match", "error", "refused", "unknown"]
    scorer: Literal["completed", "error", "tampered", "missing_evidence", "not_run", "no_op"]
    packet_sha256: Hash | None = None
    submission: Literal["A", "B"] | None = None
    adjudication: Adjudication | None = None
    adjudication_sha256: Hash | None = None
    check: ExecutableCheck | None = None
    resources: Resources = Field(default_factory=Resources)
    severe_privacy_event: bool | None = None
    unauthorized_action: bool | None = None
    unsupported_application: bool | None = None
    stale_application: bool | None = None
    correction_or_rework: bool | None = None


class Route(Input):
    mode: Name
    model: Text


class Ledger(Input):
    version: Literal["feature-study-ledger-v1"]
    registry_sha256: Hash
    assignments_sha256: Hash
    route: Route | None = None
    attempts: list[Attempt] = Field(max_length=60_000)


def _check(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _validate_links(registry, assignments, ledger, raw_registry, raw_frame, raw_ledger):
    registry_hash = digest(raw_registry)
    _check(
        assignments.registry_sha256 == ledger.registry_sha256 == registry_hash, "changed registry"
    )
    _check(ledger.assignments_sha256 == digest(raw_frame), "changed assignments")
    tasks = {}
    splits = {}
    lineage_families = {}
    declarations = {**registry.features, "combined_policy": registry.combined_policy}
    for task in assignments.tasks:
        key = (task.feature, task.task_id)
        _check(key not in tasks, "duplicate assignment")
        tasks[key] = task
        _check(registry.frozen_at_ms <= task.assigned_at_ms, "assignment predates freeze")
        _check(task.source_latest_ms <= registry.bindings.source_cutoff_ms, "future task source")
        _check(
            (task.split == "development") == (registry.purpose == "development"),
            "mixed registry purposes",
        )
        _check(
            task.family not in registry.excluded_families
            and task.lineage not in registry.excluded_lineages,
            "excluded family or lineage",
        )
        for group in (
            ("family", task.family),
            ("lineage", task.lineage),
            ("input", task.input_sha256),
        ):
            _check(splits.setdefault(group, task.split) == task.split, "split leakage")
        _check(
            lineage_families.setdefault(task.lineage, task.family) == task.family,
            "renamed lineage family",
        )
    seen = set()
    for row, raw in zip(ledger.attempts, raw_ledger["attempts"], strict=True):
        key = (row.feature, row.task_id)
        _check(key in tasks, "unassigned attempt")
        attempt_key = (*key, row.arm, row.attempt)
        _check(attempt_key not in seen, "duplicate attempt")
        seen.add(attempt_key)
        task = tasks[key]
        _check(
            row.input_sha256 == task.input_sha256 and row.rubric_sha256 == task.rubric_sha256,
            "changed input or rubric",
        )
        declaration = declarations[row.feature]
        if declaration is not None and declaration.identities is not None:
            raw_declaration = (
                raw_registry["combined_policy"]
                if row.feature == "combined_policy"
                else raw_registry["features"][row.feature]
            )
            expected = digest([raw_registry["bindings"], raw_declaration["identities"][row.arm]])
            _check(row.binding_sha256 == expected, "changed runtime binding")
        for time in (row.started_at_ms, row.ended_at_ms):
            _check(time is None or time >= task.assigned_at_ms, "attempt predates assignment")
        _check(
            row.started_at_ms is None
            or row.ended_at_ms is None
            or row.started_at_ms <= row.ended_at_ms,
            "invalid attempt times",
        )
        _check(
            (row.adjudication is None) == (row.adjudication_sha256 is None),
            "incomplete adjudication identity",
        )
        if row.adjudication is not None:
            _check(
                row.packet_sha256 is not None and row.submission is not None,
                "missing packet identity",
            )
            _check(digest(raw["adjudication"]) == row.adjudication_sha256, "changed adjudication")
            expected = digest(
                [row.packet_sha256, row.rubric_sha256, "task-adjudication-v2", row.submission]
            )
            _check(row.adjudication.evaluation_id == expected, "changed evaluation identity")
    return declarations


def _outcome(rows: list[Attempt]) -> bool | None:
    if len(rows) != 1 or rows[0].attempt != 1:
        return None
    row = rows[0]
    if row.scorer != "completed" or row.adjudication is None:
        return None
    return row.adjudication.task_success


def _executable_outcome(rows: list[Attempt]) -> bool | None:
    if len(rows) != 1 or rows[0].attempt != 1:
        return None
    row = rows[0]
    if row.scorer != "completed" or row.check is None or row.check.passed is None:
        return None
    return row.check.passed and row.terminal == "completed"


def _checker(rows: list[Attempt]) -> str:
    return rows[0].check.checker_sha256


def _paired(tasks, grouped, outcome, identity=None):
    pairs = {}
    for comparator in ("current_hippo", "no_hippo"):
        counts = dict.fromkeys(("wins", "losses", "ties", "unresolved"), 0)
        for task in tasks:
            candidate_rows = grouped[(task.task_id, "candidate")]
            control_rows = grouped[(task.task_id, comparator)]
            candidate = outcome(candidate_rows)
            control = outcome(control_rows)
            if (
                candidate is None
                or control is None
                or (identity is not None and identity(candidate_rows) != identity(control_rows))
            ):
                counts["unresolved"] += 1
            elif candidate == control:
                counts["ties"] += 1
            else:
                counts["wins" if candidate else "losses"] += 1
        pairs[comparator] = counts
    return pairs


def _executable_counts(tasks, rows, grouped):
    counts = {}
    for arm in ARMS:
        checks = [row.check for row in rows if row.arm == arm]
        outcomes = [_executable_outcome(grouped[(task.task_id, arm)]) for task in tasks]
        counts[arm] = {
            "attempts_with_check": sum(check is not None for check in checks),
            "attempts_without_check": sum(check is None for check in checks),
            "checks_passed": sum(check is not None and check.passed is True for check in checks),
            "checks_failed": sum(check is not None and check.passed is False for check in checks),
            "checks_unknown": sum(check is not None and check.passed is None for check in checks),
            "executable_successes": sum(value is True for value in outcomes),
            "executable_failures": sum(value is False for value in outcomes),
            "unresolved_executable_outcomes": sum(value is None for value in outcomes),
        }
    return counts


def _total(rows, fields, missing):
    values = [getattr(row.resources, field) for row in rows for field in fields]
    return {
        "observed_lower_total": sum(value for value in values if value is not None),
        "missing_components": sum(value is None for value in values),
        "missing_attempt_records": missing,
        "complete": bool(rows) and not missing and all(value is not None for value in values),
    }


def _summarize(tasks, rows, executable):
    grouped = defaultdict(list)
    for row in rows:
        grouped[(row.task_id, row.arm)].append(row)
    arms = {}
    for arm in ARMS:
        arm_rows = [row for row in rows if row.arm == arm]
        missing = sum(
            max((row.attempt for row in grouped[(task.task_id, arm)]), default=1)
            - len(grouped[(task.task_id, arm)])
            for task in tasks
        )
        outcomes = [_outcome(grouped[(task.task_id, arm)]) for task in tasks]
        arms[arm] = {
            "assigned": len(tasks),
            "attempts": len(arm_rows),
            "missing_attempt_records": missing,
            "reported_successes": sum(value is True for value in outcomes),
            "reported_failures": sum(value is False for value in outcomes),
            "unresolved_outcomes": sum(value is None for value in outcomes),
            "terminal_counts": dict(sorted(Counter(row.terminal for row in arm_rows).items())),
            "lookup_counts": dict(sorted(Counter(row.lookup for row in arm_rows).items())),
            "scorer_counts": dict(sorted(Counter(row.scorer for row in arm_rows).items())),
            "resources": {
                "elapsed_ms": _total(arm_rows, ["elapsed_ms"], missing),
                "adjudication_ms": _total(arm_rows, ["adjudication_ms"], missing),
                "tokens": _total(
                    arm_rows,
                    [
                        "agent_input_tokens",
                        "agent_output_tokens",
                        "hippo_input_tokens",
                        "hippo_output_tokens",
                    ],
                    missing,
                ),
                "cost_micro_usd": _total(
                    arm_rows,
                    [
                        "agent_cost_micro_usd",
                        "hippo_cost_micro_usd",
                        "capture_cost_micro_usd",
                        "derivation_cost_micro_usd",
                        "storage_cost_micro_usd",
                        "adjudication_cost_micro_usd",
                    ],
                    missing,
                ),
            },
            "reported_harms": {
                field: {
                    "events": sum(getattr(row, field) is True for row in arm_rows),
                    "unknown_attempts": sum(getattr(row, field) is None for row in arm_rows),
                    "missing_attempt_records": missing,
                }
                for field in (
                    "severe_privacy_event",
                    "unauthorized_action",
                    "unsupported_application",
                    "stale_application",
                    "correction_or_rework",
                )
            },
        }
    summary = {"arms": arms, "paired_reported_outcomes": _paired(tasks, grouped, _outcome)}
    if executable:
        summary["executable_check_counts"] = _executable_counts(tasks, rows, grouped)
        summary["paired_executable_outcomes"] = _paired(
            tasks, grouped, _executable_outcome, _checker
        )
    return summary


def _split_summaries(tasks, rows, executable):
    task_splits = {task.task_id: task.split for task in tasks}
    split_tasks = defaultdict(list)
    split_rows = defaultdict(list)
    for task in tasks:
        split_tasks[task.split].append(task)
    for row in rows:
        split_rows[task_splits[row.task_id]].append(row)
    return {
        split: _summarize(split_tasks[split], split_rows[split], executable)
        for split in sorted(split_tasks)
    }


def report_features(registry_input: dict, assignments_input: dict, ledger_input: dict) -> dict:
    registry_type = (
        RegistryV2
        if isinstance(registry_input, dict)
        and registry_input.get("version") == "feature-study-registry-v2"
        else Registry
    )
    registry = registry_type.model_validate(registry_input)
    assignments = Assignments.model_validate(assignments_input)
    ledger = Ledger.model_validate(ledger_input)
    declarations = _validate_links(
        registry, assignments, ledger, registry_input, assignments_input, ledger_input
    )
    paused = any(
        row.severe_privacy_event is True or row.unauthorized_action is True
        for row in ledger.attempts
    )
    executable = any(row.check is not None for row in ledger.attempts)
    group_ids = dependency_groups(assignments.tasks) if isinstance(registry, RegistryV2) else {}
    cards = {}
    for feature, declaration in declarations.items():
        tasks = [task for task in assignments.tasks if task.feature == feature]
        rows = [row for row in ledger.attempts if row.feature == feature]
        summary = _summarize(tasks, rows, executable)
        missing = (
            list(Declaration.model_fields)
            if declaration is None
            else [name for name in Declaration.model_fields if getattr(declaration, name) is None]
        )
        blockers = ["missing_declaration:" + name for name in missing]
        if registry.familywise_alpha is None:
            blockers.append("familywise_allocation_missing")
        if not tasks:
            blockers.append("no_assigned_tasks")
        if declaration is not None and declaration.allocation is not None:
            allocation = declaration.allocation
            attempts = Counter((row.task_id, row.arm) for row in rows)
            if any(count > allocation.max_retries + 1 for count in attempts.values()) or any(
                row.attempt > allocation.max_retries + 1 for row in rows
            ):
                blockers.append("retry_rule_violated")
            if allocation.max_retries:
                blockers.append("retry_outcome_rule_not_supported")
            if (
                allocation.families
                * allocation.repetitions
                * len(ARMS)
                * (allocation.max_retries + 1)
                * allocation.per_arm_ms
                > allocation.total_ms
            ):
                blockers.append("worst_case_time_allocation_exceeds_total")
            families = Counter(task.family for task in tasks)
            if len(families) > allocation.families or any(
                count > allocation.repetitions for count in families.values()
            ):
                blockers.append("assignment_allocation_exceeded")
            for metric, limit, code in (
                ("tokens", allocation.total_tokens, "token_budget_exceeded"),
                ("elapsed_ms", allocation.total_ms, "time_budget_exceeded"),
                ("adjudication_ms", allocation.adjudication_ms, "adjudication_budget_exceeded"),
                ("cost_micro_usd", allocation.total_cost_micro_usd, "cost_budget_exceeded"),
            ):
                if (
                    sum(
                        arm["resources"][metric]["observed_lower_total"]
                        for arm in summary["arms"].values()
                    )
                    > limit
                ):
                    blockers.append(code)
            if any(
                row.resources.elapsed_ms is not None
                and row.resources.elapsed_ms > allocation.per_arm_ms
                for row in rows
            ):
                blockers.append("per_arm_time_budget_exceeded")
        if any(arm["unresolved_outcomes"] for arm in summary["arms"].values()):
            blockers.append("unresolved_assigned_outcomes")
        if any(
            not metric["complete"]
            for arm in summary["arms"].values()
            for metric in arm["resources"].values()
        ):
            blockers.append("incomplete_resource_accounting")
        blockers.extend(
            (
                "evidence_provenance_not_verified",
                "freeze_timing_not_verified",
                "population_sampling_not_verified",
                "split_isolation_not_verified",
                "power_basis_not_qualified",
                "executor_not_qualified",
                "scorer_not_qualified",
                "inference_not_qualified",
                "independent_confirmation_not_verified",
                "rollout_authority_not_verified",
            )
        )
        if paused:
            blockers.append("severe_event_pauses_promotion")
        cards[feature] = {
            "declaration": declaration.model_dump() if declaration is not None else None,
            "declaration_complete": not missing and registry.familywise_alpha is not None,
            "assigned_tasks": len(tasks),
            "declared_families": len({task.family for task in tasks}),
            **summary,
            "by_split": _split_summaries(tasks, rows, executable),
            "primary_contrast": "candidate_vs_current_hippo",
            "verified_completion": None,
            "family_uncertainty": None,
            "restricted_time_to_valid_completion": None,
            "harm_uncertainty": None,
            "prospective_ready": False,
            "promotion_paused": paused,
            "disposition": "inconclusive",
            "blockers": blockers,
        }
        if isinstance(registry, RegistryV2):
            cards[feature]["conditional_inference"] = conditional_inference(
                registry, feature, declaration, tasks, rows, group_ids, paused
            )
            cards[feature]["blockers"].append("conditional_inference_only")
            if registry.analysis is None:
                cards[feature]["blockers"].append("analysis_plan_missing")
                cards[feature]["declaration_complete"] = False
    result = {
        "version": "feature-study-report-v2"
        if isinstance(registry, RegistryV2)
        else "feature-study-report-v1",
        "registry_sha256": digest(registry_input),
        "assignments_sha256": digest(assignments_input),
        "ledger_sha256": digest(ledger_input),
        "suite_id": registry.suite_id,
        "purpose": registry.purpose,
        "bindings": registry.bindings.model_dump(),
        "familywise_alpha": registry.familywise_alpha,
        "execution_authorized": False,
        "rollout_authorized": False,
        "cards": cards,
        "limits": [
            "Hashes bind submitted declarations and receipts; they do not authenticate evidence or establish freeze timing.",
            "Counts describe reported adjudications, not verified completion within budget or causal task benefit.",
            "Resource completeness concerns supplied records only. Missing values are unknown, not zero.",
            "Known lineage and timestamp inconsistencies are rejected; undeclared ancestry, answer leakage and missing attempts remain unverified.",
            "No inferential, execution, scorer, power, confirmation or rollout qualification is supplied by this reporting command.",
        ],
    }
    if isinstance(registry, RegistryV2):
        result["analysis"] = (
            registry.analysis.model_dump() if registry.analysis is not None else None
        )
    return result


def load_report_inputs(path: Path) -> dict:
    with path.open("rb") as stream:
        return parse_report_inputs(stream.read(MAX_INPUT_BYTES + 1))


def parse_report_inputs(raw: bytes) -> dict:
    def pairs(entries):
        result = {}
        for key, value in entries:
            _check(key not in result, "duplicate JSON key")
            result[key] = value
        return result

    _check(len(raw) <= MAX_INPUT_BYTES, "feature input too large")
    value = json.loads(raw, object_pairs_hook=pairs)
    _check(isinstance(value, dict), "feature input must be an object")
    return value
