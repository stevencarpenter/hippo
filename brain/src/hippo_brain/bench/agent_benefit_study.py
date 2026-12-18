"""Versioned study contracts and conservative feasibility gates. No inference."""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass
import hashlib
import json
import math
import re
from datetime import datetime
from pathlib import Path

from hippo_brain.bench.agent_benefit import score
from hippo_brain.bench.agent_benefit_budget import valid_run_id
from hippo_brain.jev import digest


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def load_contract(path: Path) -> dict:
    contract = json.loads(path.read_text())
    require(contract.get("version") == "agent-benefit-v2", "unsupported study contract")
    require(bool(contract.get("owner")), "study owner required")
    start, end = (datetime.fromisoformat(contract["window"][key]) for key in ("start", "end"))
    require(start.tzinfo is not None and end.tzinfo is not None and start < end, "invalid window")
    require(set(contract["studies"]) == {"availability", "guided"}, "separate studies required")
    for name, definition in contract["studies"].items():
        require(definition["select_for_known_history"] is False, "history is not eligibility")
        require(bool(definition["query_policy"]) == (name == "guided"), "invalid lookup policy")
    for phase in ("diagnostic", "development", "acceptance"):
        budget = contract["budgets"][phase]
        for key in (
            "max_pairs",
            "max_runs",
            "per_arm_seconds",
            "total_seconds",
            "max_total_tokens",
            "reviewer_hours",
        ):
            require(type(budget[key]) is int and budget[key] > 0, f"invalid budget: {phase}/{key}")
        require(budget["max_runs"] == 2 * budget["max_pairs"], "budget must include both arms")
    require(
        contract["decision"]
        == {
            "minimum_primary_n": 100,
            "minimum_gain": 0.05,
            "sizing_gain": 0.10,
            "minimum_power": 0.80,
            "confidence": 0.95,
        },
        "v2 retains existing decision rule",
    )
    require(
        contract["accuracy"]
        == {
            "natural_calls": 300,
            "answerable_families": 100,
            "absent_controls": 100,
            "joint_success_lower": 0.90,
            "absent_failure_upper": 0.05,
            "reviewer_kind": "human",
        },
        "v2 retains separate accuracy gate",
    )
    return contract


COHORTS_VERSION = "agent-benefit-cohorts-v1"
LOCAL_ROUTE = "local"
PAID_ROUTES = ("chatgpt_plan", "openai_api", "claude_api", "openrouter")
"""A paid route needs a spend cap in each cohort entry, from per_run_usd and max_total_usd.
There is no default cap, so admission refuses a paid entry without both fields."""


def _usd(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    return math.isfinite(value) and value > 0


_AUTHORIZATION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
_LIMITS = (
    "canary_runs",
    "families",
    "slots",
    "repetitions",
    "max_runs",
    "per_run_seconds",
    "total_seconds",
    "per_run_tokens",
    "max_total_tokens",
)


@dataclass(frozen=True)
class CohortBudget:
    """Approved limits of one cohort. Retries and adjudication time are always zero."""

    authorization: str
    canary_runs: int
    families: int
    slots: int
    repetitions: int
    max_runs: int
    per_run_seconds: int
    total_seconds: int
    per_run_tokens: int
    max_total_tokens: int
    route: str = "local"
    per_run_usd: float | None = None
    max_total_usd: float | None = None


@dataclass(frozen=True)
class ScheduleEntry:
    """One element of a cohort spec's `schedule`, which lists the runs in launch order."""

    run_id: str
    phase: str
    task_id: str
    slot: str

    def __post_init__(self) -> None:
        require(
            all(isinstance(value, str) for value in vars(self).values()),
            "schedule entry fields must be strings",
        )
        require(valid_run_id(self.run_id), "run id is not a budget run identity")


def parse_json(text: str) -> object:
    try:
        return json.loads(text)
    except RecursionError:
        raise ValueError("JSON nests too deeply") from None


def read_json(path: Path) -> object:
    return parse_json(path.read_text())


def load_cohorts(path: Path) -> dict:
    cohorts = read_json(path)
    require(
        isinstance(cohorts, dict) and cohorts.get("version") == COHORTS_VERSION,
        "unsupported cohort contract",
    )
    require(isinstance(cohorts.get("cohorts"), dict), "cohort contract requires cohorts")
    return cohorts


def load_fixture_manifest(path: Path, expected_hash: object) -> frozenset[str]:
    """The task ids of an authored fixture manifest, each listed once.

    One read gives both the hashed bytes and the parsed JSON.
    """
    return fixture_manifest_tasks(path.read_bytes(), expected_hash)


def fixture_manifest_tasks(data: bytes | None, expected_hash: object) -> frozenset[str]:
    """`load_fixture_manifest` of bytes already read. None, for a file not read, is refused."""
    require(
        data is not None and hashlib.sha256(data).hexdigest() == expected_hash,
        "changed fixture manifest",
    )
    manifest = parse_json(data.decode())
    require(
        isinstance(manifest, dict) and manifest.get("authored") is True,
        "an A/A spec requires a hashed authored fixture manifest",
    )
    tasks = manifest.get("tasks")
    require(
        isinstance(tasks, list)
        and all(isinstance(task, str) for task in tasks)
        and len(set(tasks)) == len(tasks),
        "fixture manifest must list each task once",
    )
    return frozenset(tasks)


def cohort_budget(cohorts: object, contract: dict, name: str) -> CohortBudget:
    """`cohorts` may not come from `load_cohorts`, so its shape is checked here too."""
    require(
        isinstance(cohorts, dict) and isinstance(cohorts.get("cohorts"), dict),
        "cohort contract requires cohorts",
    )
    require(cohorts.get("version") == COHORTS_VERSION, "unsupported cohort contract")
    require(
        cohorts.get("base_contract_sha256") == digest(contract),
        "cohort limits name another study contract",
    )
    entry = cohorts["cohorts"].get(name)
    require(isinstance(entry, dict), "unknown cohort")
    require(entry.get("approval_status") == "approved", "cohort budget requires owner approval")
    authorization = entry.get("authorization")
    require(
        isinstance(authorization, str) and _AUTHORIZATION.fullmatch(authorization) is not None,
        "approved cohort requires an authorization id",
    )
    for key in _LIMITS:
        require(type(entry.get(key)) is int and entry[key] > 0, f"invalid cohort limit: {key}")
    require(
        type(entry.get("max_retries")) is int and entry["max_retries"] == 0,
        "cohort budget admits no retries",
    )
    require(
        type(entry.get("adjudication_ms")) is int and entry["adjudication_ms"] == 0,
        "cohort budget admits no adjudication time",
    )
    route = entry.get("route", LOCAL_ROUTE)
    require(route == LOCAL_ROUTE or route in PAID_ROUTES, "unknown cohort route")
    caps = {key: entry.get(key) for key in ("per_run_usd", "max_total_usd")}
    if route == LOCAL_ROUTE:
        require(caps == dict.fromkeys(caps), "the local route takes no spend cap")
    else:
        require(
            all(map(_usd, caps.values())), "a paid route requires per_run_usd and max_total_usd"
        )
        require(
            entry["max_runs"] * caps["per_run_usd"] <= caps["max_total_usd"],
            "per-run spend exceeds the cohort total",
        )
    budget = CohortBudget(
        authorization, **{key: entry[key] for key in _LIMITS}, route=route, **caps
    )
    require(
        budget.canary_runs + budget.families * budget.slots * budget.repetitions == budget.max_runs,
        "cohort runs must equal canaries plus the balanced schedule",
    )
    require(
        budget.max_runs * budget.per_run_seconds <= budget.total_seconds,
        "per-run seconds exceed the cohort total",
    )
    require(
        budget.max_runs * budget.per_run_tokens <= budget.max_total_tokens,
        "per-run tokens exceed the cohort total",
    )
    require(
        budget.repetitions % budget.slots == 0,
        "repetitions must divide evenly among slot orders",
    )
    return budget


def cohort_schedule(
    schedule: object, budget: CohortBudget, slots: frozenset[str]
) -> tuple[ScheduleEntry, ...]:
    """Canaries first, then each task runs in each slot `repetitions` times.

    A task's cohort entries, in schedule order, form consecutive blocks of one entry
    per slot. Each slot runs first in the same number of blocks.
    """
    require(
        type(schedule) is list and len(schedule) == budget.max_runs,
        "schedule must list every budgeted run",
    )
    try:
        entries = tuple(ScheduleEntry(**entry) for entry in schedule)
    except TypeError:
        raise ValueError("invalid schedule entry") from None
    require(len({entry.run_id for entry in entries}) == len(entries), "schedule repeats a run")
    require(
        len({entry.run_id.casefold() for entry in entries}) == len(entries),
        "run ids must differ in more than letter case",
    )
    require(
        [entry.phase for entry in entries]
        == ["canary"] * budget.canary_runs + ["cohort"] * (budget.max_runs - budget.canary_runs),
        "canaries must run first",
    )
    require(all(entry.slot in slots for entry in entries), "unknown schedule slot")
    cohort = Counter((entry.task_id, entry.slot) for entry in entries if entry.phase == "cohort")
    tasks = {task for task, _ in cohort}
    require(
        len(tasks) == budget.families
        and cohort
        == Counter({(task, slot): budget.repetitions for task in tasks for slot in slots}),
        "unbalanced cohort schedule",
    )
    width = len(slots)
    for task in tasks:
        order = [e.slot for e in entries if e.phase == "cohort" and e.task_id == task]
        blocks = [order[start : start + width] for start in range(0, len(order), width)]
        require(
            all(set(block) == slots for block in blocks),
            "each block of a task must run every slot once",
        )
        require(
            len({sum(block[0] == slot for block in blocks) for slot in slots}) == 1,
            "each slot must run first equally often",
        )
    return entries


def study_identity(contract: dict, study: str, phase: str) -> str:
    require(study in contract["studies"] and phase in contract["budgets"], "unknown study/phase")
    return digest([contract, study, phase])


def report_pairs(
    contract: dict,
    study: str,
    phase: str,
    rows: list[dict],
    frame: list[dict],
    *,
    planned_n: int | None = None,
) -> dict:
    identity = study_identity(contract, study, phase)
    require(
        all(row.get("study_id") == identity for row in [*rows, *frame]),
        "mixed or unfrozen study identities",
    )
    result = score(rows, planned_primary_n=planned_n, frozen_frame=frame)
    if phase != "acceptance":
        result["verdict"] = "inconclusive"
    return {"study_id": identity, "study": study, "phase": phase, **result}


def feasibility(contract: dict, intake: dict) -> dict:
    """An absent observation is unknown, never evidence that a gate passed."""
    reasons = []
    if intake.get("canary_verified") is not True:
        reasons.append("canary_not_verified")
    if intake.get("evaluator_verified") is not True:
        reasons.append("evaluator_not_verified")
    target = contract["budgets"]["development"]["target_pairs"]
    if intake.get("eligible_prospective_families", 0) < target:
        reasons.append("insufficient_prospective_families")
    proposed = intake.get("proposed_acceptance_n")
    if (
        type(proposed) is not int
        or not contract["decision"]["minimum_primary_n"]
        <= proposed
        <= contract["budgets"]["acceptance"]["max_pairs"]
    ):
        reasons.append("acceptance_size_missing_or_outside_budget")
    power = intake.get("sizing_power")
    if type(power) not in (int, float) or not 0.80 <= power <= 1:
        reasons.append("adequate_power_not_established")
    if intake.get("independent_human_reviewers", 0) < 2:
        reasons.append("independent_human_labels_unavailable")
    return {
        "contract_sha256": digest(contract),
        "acceptance_feasible": not reasons,
        "disposition": "ready_to_freeze" if not reasons else "hold_inconclusive",
        "reasons": reasons,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--contract", type=Path)
    parser.add_argument("--intake", type=Path)
    parser.add_argument(
        "--feature-registry",
        type=Path,
        help="Offline reporting only; see docs/research/feature-study-reporting.md",
    )
    parser.add_argument("--assignments", type=Path)
    parser.add_argument("--ledger", type=Path)
    args = parser.parse_args()
    if args.feature_registry:
        if args.contract or args.intake or not args.assignments or not args.ledger:
            parser.error(
                "feature reporting requires assignments and ledger, without legacy options"
            )
        from hippo_brain.bench.agent_benefit_features import load_report_inputs, report_features

        try:
            result = report_features(
                load_report_inputs(args.feature_registry),
                load_report_inputs(args.assignments),
                load_report_inputs(args.ledger),
            )
        except OSError, ValueError, RecursionError:
            parser.error("invalid or inconsistent feature-report inputs")
        print(json.dumps(result, indent=2, allow_nan=False))
        return
    if args.assignments or args.ledger:
        parser.error("assignments and ledger require a feature registry")
    contract = load_contract(args.contract or Path("config/agent-benefit-v2.json"))
    result = (
        feasibility(contract, json.loads(args.intake.read_text()))
        if args.intake
        else {
            "contract_sha256": digest(contract),
            "studies": {
                name: study_identity(contract, name, "development") for name in contract["studies"]
            },
        }
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
