"""Run an approved cohort on the pi container test bed, in schedule order.

Admission reads the cohort entry in `config/agent-benefit-cohorts-v1.json`: it must be
approved, name the given authorization id and use a test bed route. A paid route also needs
`per_run_usd` and `max_total_usd`, and the sha256 of the price table in
`price_table_sha256`. The relay of each run counts the spend of the earlier runs, from their
budget journals, against `max_total_usd`. The authorization runs
once: its reservation directory under the bench root is created before the first run and
never removed. Canaries run first. A canary that does not complete and pass, or a cohort run
that does not complete, ends the cohort, and each later entry keeps an unstarted record. A
failed check of a completed cohort run is a result, not a stop. There is no retry.

The output directory holds `<run_id>.run.json` for each entry, `runs/<run_id>/` with the
test bed files of each started run, `ledger/registry.json` and `ledger/assignments.json`,
written before the first run, and `ledger.json`.

    python -m hippo_brain.bench.agent_benefit_testbed_cohort run \\
        --cohort aa_calibration --authorization ID --out DIR
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
import time
from pathlib import Path

from hippo_brain.bench import agent_benefit_testbed as testbed
from hippo_brain.bench.agent_benefit_aa_spec import (
    FEATURE,
    NOT_RUN,
    SOURCES,
    commit,
    schedule,
    source_files,
)
from hippo_brain.bench.agent_benefit_features import FEATURES
from hippo_brain.bench.agent_benefit_ledger import cohort_ledger, completed
from hippo_brain.bench.agent_benefit_recipes import AA_CALIBRATION, StudyKind
from hippo_brain.bench.agent_benefit_routes import PRICES, ROUTES, load_prices
from hippo_brain.bench.agent_benefit_study import (
    CohortBudget,
    ScheduleEntry,
    cohort_budget,
    cohort_schedule,
    load_cohorts,
    load_contract,
    require,
)
from hippo_brain.bench.paths import hippo_bench_root
from hippo_brain.jev import digest

COHORTS = testbed.COHORTS
KINDS = {
    name: AA_CALIBRATION
    for name in (AA_CALIBRATION.name, "aa_calibration_openrouter", "aa_calibration_anthropic")
}
"""Each cohort name runs one study kind. The paid A/A cohorts run the same kind as the local
one, on another route."""
CHECK_SECONDS = 120
SETUP_SECONDS = 60
"""The most seconds that the check and the relay and network setup of one run add to its
agent time limit."""
BUDGET_STOPS = ("token_budget_not_available", "run_token_budget_not_available")
"""The relay snapshot reasons of a run that the token budget stopped."""
SPEND_STOPS = ("run_spend_not_available", "spend_not_available")
"""The relay snapshot reasons of a run that a spend cap stopped."""


def reservation(budget: CohortBudget) -> Path:
    """Keyed by the authorization id, so no edit to limits or output renews it."""
    return (
        hippo_bench_root()
        / "agent-benefit"
        / ("authorization-" + budget.authorization)
        / "reservation"
    )


def admit(cohorts: dict, contract: dict, name: str, authorization: str) -> CohortBudget:
    """The approved budget of the named cohort, for the given authorization only."""
    require(name in KINDS, "the test bed runs no such cohort kind")
    budget = cohort_budget(cohorts, contract, name)
    require(budget.authorization == authorization, "the authorization is not the approved one")
    require(budget.route in ROUTES, "the test bed does not run this route")
    if ROUTES[budget.route].paid:
        _, table = load_prices(PRICES)
        require(
            cohorts["cohorts"][name].get("price_table_sha256") == table,
            "the cohort names another price table",
        )
    return budget


def spent(entries: list[dict]) -> int:
    """The nano-USD that one run's journal counts as spent: each settled cost, and the whole
    reservation of a request that has no settlement."""
    settled = {e["request"]: e["cost"]["usd_nanos"] for e in entries if e.get("cost")}
    reserved = {
        e["request"]: e.get("reserved_usd_nanos", 0)
        for e in entries
        if e["event"] == "request_reserved"
    }
    return sum(settled.get(request, amount) for request, amount in reserved.items()) + sum(
        amount for request, amount in settled.items() if request not in reserved
    )


def arms(kind: StudyKind) -> dict[str, str]:
    """The test bed arm of each slot: a slot whose recipe names an MCP server is treatment."""
    return {
        slot: "treatment" if recipe.servers else "control" for slot, recipe in kind.slots.items()
    }


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def ledger_inputs(
    model: str, identity: dict, entries: tuple[ScheduleEntry, ...], now_ms: int
) -> tuple[dict, dict]:
    """A development registry for the route `model` and one assignment per task repetition.
    The input hash binds the task text, the prompt and the starting commit, and the rubric
    hash binds the checker bytes, the same way `ledger_record` computes them for a run."""
    tasks = sorted({entry.task_id for entry in entries if entry.phase == "cohort"})
    sources, heads = {}, {}
    with tempfile.TemporaryDirectory() as scratch:
        for task in tasks:
            files = source_files(task)
            heads[task] = commit(Path(scratch) / task, files, task)
            sources[task] = {
                "original-task.txt": _sha256(SOURCES / task / "original-task.txt"),
                "checker.py": _sha256(SOURCES / task / "checker.py"),
                "repo": {name: hashlib.sha256(data).hexdigest() for name, data in files.items()},
            }
    config = {"revision": "aa-calibration-no-hippo", "config_sha256": digest(identity)}
    registry = {
        "version": "feature-study-registry-v1",
        "suite_id": "hipo84-aa-calibration",
        "purpose": "development",
        "frozen_at_ms": now_ms,
        "bindings": {
            "source_snapshot_sha256": digest(sources),
            "derivation_recipe_sha256": digest([vars(entry) for entry in entries]),
            "source_cutoff_ms": now_ms,
            "derivation_at_ms": now_ms,
            "model": model,
            "harness": "pi in the container test bed through agent_benefit_testbed_cohort",
            "evaluator_sha256": digest({t: sources[t]["checker.py"] for t in tasks}),
        },
        "features": dict.fromkeys(FEATURES),
        FEATURE: {
            "identities": {
                "candidate": config,
                "no_hippo": config,
                "current_hippo": {"revision": NOT_RUN, "config_sha256": digest(NOT_RUN)},
            }
        },
    }
    repetitions = len([e for e in entries if e.phase == "cohort" and e.task_id == tasks[0]])
    assignments = {
        "version": "feature-study-assignments-v1",
        "registry_sha256": digest(registry),
        "tasks": [
            {
                "feature": FEATURE,
                "task_id": f"{task}-r{repetition}",
                "family": task,
                "lineage": task,
                "split": "development",
                "assigned_at_ms": now_ms,
                "source_latest_ms": now_ms,
                "input_sha256": digest(
                    [
                        sources[task]["original-task.txt"],
                        sources[task]["original-task.txt"],
                        heads[task],
                    ]
                ),
                "rubric_sha256": digest([sources[task]["checker.py"]]),
            }
            for task in tasks
            for repetition in range(1, repetitions // len(AA_CALIBRATION.slots) + 1)
        ],
    }
    return registry, assignments


def ledger_record(
    entry: ScheduleEntry,
    arm: str,
    model: str,
    result: dict | None,
    planned: tuple[str | None, str | None] = (None, None),
    route: str = "local",
) -> dict:
    """The run record of one schedule entry, in the shape that `cohort_ledger` and
    `agent_benefit_aa_noise` read. `result` is the test bed record, or None when the
    entry did not start. `planned` holds the input and rubric hashes of the entry's
    assignment. A record keeps them when it has no measured hash: an unstarted entry, or a
    run that raised before the controller read its inputs and checker."""
    record = {
        **vars(entry),
        "arm": arm,
        "route": {"mode": f"testbed_{route}", "model": model},
        "unstarted_reason": None,
        "started_at_ms": None,
        "ended_at_ms": None,
        "native": None,
        "request_transport": None,
        "check": {"status": "not_run"},
        "input_sha256": planned[0],
        "rubric_sha256": planned[1],
        "testbed": result,
    }
    if result is None or result.get("started_at_ms") is None:
        return record
    relay = result.get("relay") or {}
    if result.get("completed"):
        terminal = "completed"
    elif relay.get("reason") in BUDGET_STOPS:
        terminal = "token_budget_exhausted"
    elif relay.get("reason") in SPEND_STOPS:
        terminal = "spend_budget_exhausted"
    elif result.get("agent_stop") in ("timeout", "interrupted", "infrastructure_failure"):
        terminal = result["agent_stop"]
    else:
        terminal = "failed"
    root = Path(result["root"])
    record |= {
        "started_at_ms": result["started_at_ms"],
        "ended_at_ms": result["ended_at_ms"],
        "native": {
            "terminal": terminal,
            "turn_started": True,
            "elapsed_seconds": result["agent_seconds"]
            if result.get("agent_seconds") is not None
            else (result["ended_at_ms"] - result["started_at_ms"]) / 1000,
            "hippo_calls": [
                {"status": "completed", "error": call["error"]}
                for call in result.get("hippo_calls") or []
            ],
        },
        "request_transport": {
            "completed": bool(
                relay.get("closed") is True
                and relay.get("reason") == "closed"
                and relay.get("transport_failure") is None
                and relay.get("unsettled_reserved_tokens") == 0
                and relay.get("provider_bound_violated") is False
                and result.get("usage_agrees")
            ),
            "requests_reserved": relay.get("requests_reserved"),
            "settled_tokens": relay.get("settled_tokens"),
        }
        | (
            {"settled_usd_nanos": relay["settled_usd_nanos"]}
            if "settled_usd_nanos" in relay
            else {}
        ),
        "input_sha256": planned[0]
        if result.get("head") is None
        else digest(
            [
                _sha256(root / "original-task.txt"),
                _sha256(root / "prompt.txt"),
                result["head"],
            ]
        ),
        "rubric_sha256": planned[1]
        if result.get("checker_sha256") is None
        else digest([result["checker_sha256"]]),
    }
    check = result.get("check") or {}
    if check.get("exit_code") is not None or check.get("stop") is not None:
        record["check"] = {
            "status": "executed",
            "checker_sha256": result.get("checker_sha256"),
            "exit_code": check.get("exit_code"),
        }
    return record


def failed_run(root: Path, started_ms: int, error: BaseException, failure: str) -> dict:
    """The record of a test bed run that raised. The run counts as started when its relay
    reserved a request, because the model then did work that the ledger must count. A
    journal that cannot be read also counts as started, with unknown usage."""
    failed = {"failure": failure, "infrastructure_error": repr(error)}
    try:
        reserved = any(
            e["event"] == "request_reserved" for e in journal(root / "relay" / "request-budget")
        )
    except OSError, ValueError:
        reserved = True
    if not reserved:
        return failed
    try:
        relay = json.loads((root / "relay" / "control" / "snapshot.json").read_text())
    except OSError, ValueError:
        relay = {}
    return failed | {
        "started_at_ms": started_ms,
        "ended_at_ms": time.time_ns() // 1_000_000,
        "agent_seconds": None,
        "agent_stop": failure,
        "completed": False,
        "relay": relay if isinstance(relay, dict) else {},
    }


def stop_reason(entry: ScheduleEntry, record: dict) -> str | None:
    """Why the cohort stops after this entry, or None."""
    if entry.phase == "canary":
        passed = completed(record) and record["check"].get("exit_code") == 0
        return None if passed else "canary_failed"
    return None if completed(record) else "run_did_not_complete"


def journal(folder: Path) -> list[dict]:
    """The request budget journal of one run, in sequence order. A missing folder is empty."""
    found = []
    for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        value = json.loads(path.read_text())
        require(isinstance(value, dict) and "event" in value, f"bad journal entry: {path}")
        found.append(value)
    return found


def _write(path: Path, value: object) -> None:
    partial = path.with_name(path.name + ".partial")
    partial.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")
    os.replace(partial, path)


def run_cohort(
    name: str,
    authorization: str,
    out: Path,
    *,
    cohorts_path: Path = COHORTS,
    contract_path: Path = testbed.CONTRACT,
    image: str = testbed.IMAGE,
    model: str | None = None,
    thinking: str = "medium",
) -> dict:
    """Admit the named cohort, run it once in schedule order and write its records and
    ledger under the new directory out. A paid route runs its pinned model."""
    contract = load_contract(contract_path)
    budget = admit(load_cohorts(cohorts_path), contract, name, authorization)
    route = ROUTES[budget.route]
    model = model or route.pi_model or testbed.MODEL
    require(not route.paid or model == route.pi_model, "a paid route runs its pinned model")
    kind = KINDS[name]
    slot_arms = arms(kind)
    require(set(slot_arms.values()) == {"control"}, "a treatment slot needs a snapshot")
    entries = cohort_schedule(schedule(), budget, frozenset(kind.slots))
    identity = testbed.identity(image)
    pinned = identity["image_id"]
    frozen = {key: identity[key] for key in ("image_id", "pi_version", "agent_dir_sha256")}
    frozen |= {"pi_flags": list(testbed.PI_FLAGS), "tools": testbed.TOOLS, "thinking": thinking}
    out = out.resolve()
    out.mkdir(mode=0o700)
    mark = reservation(budget)
    mark.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    mark.mkdir(mode=0o700)
    _write(mark / "reservation.json", {"output": str(out), "runs_reserved": budget.max_runs})
    registry, assignments = ledger_inputs(model, frozen, entries, time.time_ns() // 1_000_000)
    (out / "ledger").mkdir()
    _write(out / "ledger" / "registry.json", registry)
    _write(out / "ledger" / "assignments.json", assignments)
    planned = {
        task["task_id"]: (task["input_sha256"], task["rubric_sha256"])
        for task in assignments["tasks"]
    }

    def hashes(entry: ScheduleEntry) -> tuple[str | None, str | None]:
        return planned.get(entry.run_id.rsplit("-", 1)[0], (None, None))

    def spend() -> testbed.Spend | None:
        if not route.paid:
            return None
        prior = sum(
            spent(journal(out / "runs" / r["run_id"] / "relay" / "request-budget")) for r in records
        )
        return testbed.Spend(budget.per_run_usd, budget.max_total_usd, prior)

    deadline = time.monotonic() + budget.total_seconds
    stop: str | None = None
    records: list[dict] = []
    try:
        for entry in entries:
            arm = slot_arms[entry.slot]
            # A run starts only when its whole time limit, its check and its setup fit in
            # what is left of the cohort time, so the cohort never runs past total_seconds.
            # Admission checks only max_runs * per_run_seconds, so a cohort whose runs all
            # use their whole limit can stop here before its last runs.
            needed = budget.per_run_seconds + CHECK_SECONDS + SETUP_SECONDS
            if stop is None and deadline - time.monotonic() < needed:
                stop = "wall_budget_exhausted"
            result = None
            interrupt = None
            if stop is None:
                root = out / "runs" / entry.run_id
                started_ms = time.time_ns() // 1_000_000
                try:
                    result = testbed.run(
                        entry.task_id,
                        root,
                        image=pinned,
                        model=model,
                        thinking=thinking,
                        seconds=budget.per_run_seconds,
                        check_seconds=CHECK_SECONDS,
                        run_tokens=budget.per_run_tokens,
                        run_id=entry.run_id,
                        route=route.name,
                        spend=spend(),
                    )
                except Exception as error:
                    result = failed_run(root, started_ms, error, "infrastructure_failure")
                except BaseException as error:
                    result = failed_run(root, started_ms, error, "interrupted")
                    interrupt = error
                result["root"] = str(root)
            record = ledger_record(entry, arm, model, result, hashes(entry), route.name)
            if result is None:
                record["unstarted_reason"] = stop
            elif result.get("failure"):
                stop = result["failure"]
                if record["native"] is None:
                    record["unstarted_reason"] = stop
            else:
                stop = stop_reason(entry, record)
            records.append(record)
            _write(out / f"{entry.run_id}.run.json", record)
            if interrupt is not None:
                raise interrupt
    finally:
        for entry in entries[len(records) :]:
            record = ledger_record(
                entry, slot_arms[entry.slot], model, None, hashes(entry), route.name
            )
            record["unstarted_reason"] = stop or "interrupted"
            records.append(record)
            _write(out / f"{entry.run_id}.run.json", record)
        journals = {
            r["run_id"]: journal(out / "runs" / r["run_id"] / "relay" / "request-budget")
            for r in records
        }
        ledger = cohort_ledger(records, journals, registry, assignments, FEATURE)
        _write(out / "ledger.json", ledger)
    return {
        "cohort": name,
        "authorization": authorization,
        "stop_reason": stop,
        "runs_started": sum(r["native"] is not None for r in records),
        "runs_passed": sum(bool((r["testbed"] or {}).get("passed")) for r in records),
        "ledger_sha256": digest(ledger),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run an approved cohort on the pi test bed.")
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("run")
    command.add_argument("--cohort", required=True)
    command.add_argument("--authorization", required=True)
    command.add_argument("--out", required=True, type=Path)
    command.add_argument("--cohorts", type=Path, default=COHORTS)
    command.add_argument("--contract", type=Path, default=testbed.CONTRACT)
    command.add_argument("--image", default=testbed.IMAGE)
    command.add_argument("--model", help="the local model; a paid route runs its pinned model")
    command.add_argument("--thinking", default="medium")
    args = parser.parse_args(argv)
    os.umask(0o077)
    testbed.exit_on_signals()
    result = run_cohort(
        args.cohort,
        args.authorization,
        args.out,
        cohorts_path=args.cohorts,
        contract_path=args.contract,
        image=args.image,
        model=args.model,
        thinking=args.thinking,
    )
    print(json.dumps(result, indent=2))
    return 0 if result["stop_reason"] is None else 1


if __name__ == "__main__":
    sys.exit(main())
