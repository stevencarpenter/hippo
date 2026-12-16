"""The cohort ledger writer over authored run records and journals. No runner, relay or inference."""

import copy
import json
import math
import random

import pytest

from hippo_brain.bench.agent_benefit_features import report_features
from hippo_brain.bench.agent_benefit_ledger import cohort_ledger, completed
from hippo_brain.bench import agent_benefit_trial as trial
from hippo_brain.bench.claim_packets import write_artifact
from hippo_brain.jev import digest
from tests.test_trial_cohort_admission import TASKS, aa_schedule

FEATURES = ("investigations", "procedures", "analogues", "reconsideration", "corrections")
CHECKER = "c" * 64
NO_HIPPO = {"revision": "authored-no-hippo", "config_sha256": "a" * 64}
ROUTE = {"mode": "fixture", "model": "authored-model"}


def aa_registry():
    return {
        "version": "feature-study-registry-v1",
        "suite_id": "authored-aa",
        "purpose": "development",
        "frozen_at_ms": 100,
        "bindings": {
            "source_snapshot_sha256": "a" * 64,
            "derivation_recipe_sha256": "a" * 64,
            "source_cutoff_ms": 80,
            "derivation_at_ms": 70,
            "model": "authored-model",
            "harness": "authored-harness",
            "evaluator_sha256": "a" * 64,
        },
        "features": dict.fromkeys(FEATURES),
        "combined_policy": {
            "identities": {
                "candidate": NO_HIPPO,
                "no_hippo": NO_HIPPO,
                "current_hippo": {"revision": "authored-current", "config_sha256": "b" * 64},
            }
        },
    }


def identities(task):
    return digest(["authored input", task]), digest(["authored rubric", task])


def aa_assignments(registry, assigned_at_ms=110):
    return {
        "version": "feature-study-assignments-v1",
        "registry_sha256": digest(registry),
        "tasks": [
            {
                "feature": "combined_policy",
                "task_id": f"{task}-r{repetition}",
                "family": task,
                "lineage": task,
                "split": "development",
                "assigned_at_ms": assigned_at_ms,
                "source_latest_ms": 60,
                "input_sha256": identities(task)[0],
                "rubric_sha256": identities(task)[1],
            }
            for task in TASKS
            for repetition in (1, 2)
        ],
    }


def native(terminal="completed", **changes):
    return {
        "arm": "authored",
        "terminal": terminal,
        "turn_started": terminal != "pre_thread_failure",
        "usage": {"totalTokens": 10},
        "hippo_calls": [],
        "elapsed_seconds": 1.25,
        **changes,
    }


def executed(exit_code):
    return {"status": "executed", "checker_sha256": CHECKER, "exit_code": exit_code}


def record(entry, run=None, check=None, transport=True):
    """A started record's relay record counts no reserved request unless `reserve` sets it."""
    started = run is not None
    return {
        **entry,
        "route": ROUTE,
        "input_sha256": identities(entry["task_id"])[0],
        "rubric_sha256": identities(entry["task_id"])[1],
        "started_at_ms": 200 if started else None,
        "ended_at_ms": 250 if started else None,
        "native": run,
        "request_transport": {"completed": transport, "requests_reserved": 0} if started else None,
        "check": check or {"status": "not_run", "checker_sha256": CHECKER, "exit_code": None},
    }


def receipts(run_ids, usage=None):
    journal = []
    for request, run_id in enumerate(run_ids, 1):
        journal.append({"event": "request_reserved", "request": request, "run_id": run_id})
        journal.append(
            {
                "event": "request_settled",
                "request": request,
                "usage": usage
                or {
                    "input_tokens": 8,
                    "output_tokens": 2,
                    "total_tokens": 10,
                    "cached_tokens": 3,
                    "reasoning_tokens": None,
                },
            }
        )
    return journal


def completed_cohort():
    return [record(entry, native(), executed(0)) for entry in aa_schedule()]


def reserve(records, counts):
    """Set the reserved request count of the relay record of each run in `counts`."""
    for item in records:
        if item["run_id"] in counts:
            item["request_transport"]["requests_reserved"] = counts[item["run_id"]]
    return records


def write(records, journal=()):
    registry = aa_registry()
    assignments = aa_assignments(registry)
    ledger = cohort_ledger(records, list(journal), registry, assignments, "combined_policy")
    return ledger, report_features(registry, assignments, ledger)


def row_of(ledger, task_id, arm):
    (row,) = [r for r in ledger["attempts"] if r["task_id"] == task_id and r["arm"] == arm]
    return row


def one_row(run, check=None):
    """Replace the first cohort entry (family-1, repetition 1, slot a) and return its row."""
    records = completed_cohort()
    records[2] = record(records[2], run, check or records[2]["check"])
    ledger, _ = write(records)
    return row_of(ledger, "family-1-r1", "no_hippo")


def test_one_row_per_cohort_entry_and_none_for_canaries():
    ledger, report = write(completed_cohort())
    assert len(ledger["attempts"]) == 16
    assert {(r["task_id"], r["arm"]) for r in ledger["attempts"]} == {
        (f"{task}-r{repetition}", arm)
        for task in TASKS
        for repetition in (1, 2)
        for arm in ("no_hippo", "candidate")
    }
    assert not any(r["task_id"].startswith("canary") for r in ledger["attempts"])
    assert {r["feature"] for r in ledger["attempts"]} == {"combined_policy"}
    assert {r["attempt"] for r in ledger["attempts"]} == {1}
    assert report["cards"]["combined_policy"]["assigned_tasks"] == 8


def test_the_ledger_names_the_request_route_of_its_records():
    ledger, report = write(completed_cohort())
    assert ledger["route"] == ROUTE
    assert report["ledger_sha256"] == digest(ledger)


@pytest.mark.parametrize("field", ["mode", "model"])
def test_records_of_two_request_routes_give_no_ledger(field):
    records = completed_cohort()
    records[5]["route"] = {**ROUTE, field: "another"}
    with pytest.raises(ValueError, match="one request route and model"):
        write(records)


def test_slot_a_is_no_hippo_and_slot_b_is_candidate_in_each_repetition():
    ledger, _ = write(completed_cohort())
    by_run = {}
    for entry, row in zip(
        [e for e in aa_schedule() if e["phase"] == "cohort"], ledger["attempts"], strict=True
    ):
        by_run[entry["run_id"]] = (row["task_id"], row["arm"])
    assert by_run["family-1-r1-a"] == ("family-1-r1", "no_hippo")
    assert by_run["family-1-r1-b"] == ("family-1-r1", "candidate")
    assert by_run["family-3-r2-b"] == ("family-3-r2", "candidate")
    assert by_run["family-3-r2-a"] == ("family-3-r2", "no_hippo")


def test_unstarted_entries_still_get_one_row_each():
    records = [record(entry) for entry in aa_schedule()]
    ledger, report = write(records)
    assert len(ledger["attempts"]) == 16
    assert {r["terminal"] for r in ledger["attempts"]} == {"unstarted"}
    assert {r["scorer"] for r in ledger["attempts"]} == {"not_run"}
    assert {r["lookup"] for r in ledger["attempts"]} == {"not_attempted"}
    assert all(r["check"] is None for r in ledger["attempts"])
    assert all(r["started_at_ms"] is r["ended_at_ms"] is None for r in ledger["attempts"])
    assert all(r["resources"]["elapsed_ms"] == 0 for r in ledger["attempts"])
    arms = report["cards"]["combined_policy"]["arms"]
    assert arms["no_hippo"]["terminal_counts"] == {"unstarted": 8}
    assert arms["candidate"]["terminal_counts"] == {"unstarted": 8}


def test_identities_come_from_the_record_and_the_registry():
    ledger, _ = write(completed_cohort())
    registry = aa_registry()
    row = row_of(ledger, "family-2-r2", "candidate")
    assert row["input_sha256"] == identities("family-2")[0]
    assert row["rubric_sha256"] == identities("family-2")[1]
    assert row["binding_sha256"] == digest([registry["bindings"], NO_HIPPO])
    assert row["started_at_ms"] == 200 and row["ended_at_ms"] == 250
    assert ledger["registry_sha256"] == digest(registry)
    assert ledger["assignments_sha256"] == digest(aa_assignments(registry))


@pytest.mark.parametrize(
    "run,expected",
    [
        (None, "unstarted"),
        (native("completed"), "completed"),
        (native("interrupted"), "cancelled"),
        (native("failed"), "task_failure"),
        (native("task_failure"), "task_failure"),
        (native("timeout"), "timeout"),
        (native("token_budget_exhausted"), "cancelled"),
        (native("transport_closed"), "task_failure"),
        (native("native_outcome_unknown", turn_started=None), "task_failure"),
        (native("pre_thread_failure"), "pre_task_failure"),
        (native("cleanup_failed", terminal_before_cleanup="timeout"), "timeout"),
        (native("cleanup_failed", terminal_before_cleanup="completed"), "task_failure"),
    ],
)
def test_terminal_mapping(run, expected):
    assert one_row(run)["terminal"] == expected


@pytest.mark.parametrize("terminal", ["completed", "timeout"])
def test_a_run_whose_transport_did_not_complete_is_never_a_completed_row(terminal):
    """Expected: a completed turn without a completed transport is a task failure, as the stop rule says."""
    records = completed_cohort()
    records[2] = record(records[2], native(terminal), executed(0), transport=False)
    ledger, _ = write(records)
    expected = {"completed": "task_failure", "timeout": "timeout"}[terminal]
    assert row_of(ledger, "family-1-r1", "no_hippo")["terminal"] == expected
    assert completed(records[2]) is False
    assert completed(record(records[3], native(), executed(0))) is True


@pytest.mark.parametrize(
    "run,check,expected",
    [
        (native(), executed(0), "completed"),
        (native(), executed(1), "completed"),
        (native("timeout"), executed(1), "completed"),
        (native(), executed(2), "error"),
        (native(), executed(-9), "error"),
        (native(), {**executed(None), "failure_type": "TimeoutExpired"}, "error"),
        (native(), {"status": "not_run", "checker_sha256": CHECKER, "exit_code": None}, "not_run"),
        (
            native(),
            {"status": "tampered", "checker_sha256": CHECKER, "exit_code": None},
            "tampered",
        ),
        (native("pre_thread_failure"), executed(0), "not_run"),
        (None, None, "not_run"),
        (
            native(),
            {"status": "failed_to_start", "checker_sha256": CHECKER, "exit_code": None},
            "error",
        ),
    ],
)
def test_scorer_mapping(run, check, expected):
    assert one_row(run, check)["scorer"] == expected


COMPLETED_CALL = {"server": "hippo", "tool": "agent_query", "status": "completed"}


@pytest.mark.parametrize(
    "run,expected",
    [
        (None, "not_attempted"),
        (native(), "not_attempted"),
        (native("pre_thread_failure", hippo_calls=[COMPLETED_CALL]), "not_attempted"),
        (native(hippo_calls=[{**COMPLETED_CALL, "status": "failed"}]), "error"),
        (native(hippo_calls=[{**COMPLETED_CALL, "error": "authored"}]), "error"),
        (native(hippo_calls=[{**COMPLETED_CALL, "status": "failed"}, COMPLETED_CALL]), "unknown"),
        (native("native_outcome_unknown", turn_started=None), "unknown"),
    ],
)
def test_lookup_mapping_never_claims_returned_or_no_match(run, expected):
    assert one_row(run)["lookup"] == expected


@pytest.mark.parametrize(
    "exit_code,passed", [(0, True), (1, False), (2, None), (-15, None), (None, None)]
)
def test_check_records_exit_code_checker_hash_and_record_digest(exit_code, passed):
    check = executed(exit_code)
    row = one_row(native(), check)
    assert row["check"] == {
        "checker_sha256": CHECKER,
        "exit_code": exit_code,
        "passed": passed,
        "record_sha256": digest(check),
    }


@pytest.mark.parametrize("status", ["not_run", "tampered", "failed_to_start"])
def test_a_checker_that_did_not_execute_gives_no_check(status):
    row = one_row(native(), {"status": status, "checker_sha256": CHECKER, "exit_code": None})
    assert row["check"] is None


def test_token_fields_are_relay_receipt_sums_for_the_run():
    records = reserve(completed_cohort(), {"canary-a": 1, "family-1-r1-a": 2, "family-1-r1-b": 1})
    journal = receipts(["canary-a", "family-1-r1-a", "family-1-r1-a", "family-1-r1-b"])
    ledger, _ = write(records, journal)
    two = row_of(ledger, "family-1-r1", "no_hippo")["resources"]
    one = row_of(ledger, "family-1-r1", "candidate")["resources"]
    none = row_of(ledger, "family-2-r1", "no_hippo")["resources"]
    assert (two["agent_input_tokens"], two["agent_output_tokens"]) == (16, 4)
    assert two["agent_cached_input_tokens"] == 6
    assert (one["agent_input_tokens"], one["agent_output_tokens"]) == (8, 2)
    assert one["agent_cached_input_tokens"] == 3
    assert (none["agent_input_tokens"], none["agent_output_tokens"]) == (0, 0)
    assert none["agent_cached_input_tokens"] == 0


def test_an_unsettled_request_makes_the_run_tokens_unknown():
    journal = receipts(["family-1-r1-a"])
    journal.append({"event": "request_reserved", "request": 2, "run_id": "family-1-r1-a"})
    ledger, _ = write(reserve(completed_cohort(), {"family-1-r1-a": 2}), journal)
    resources = row_of(ledger, "family-1-r1", "no_hippo")["resources"]
    assert resources["agent_input_tokens"] is None
    assert resources["agent_output_tokens"] is None
    assert resources["agent_cached_input_tokens"] is None


@pytest.mark.parametrize("reserved", [1, None])
def test_a_journal_that_disagrees_with_the_relay_count_makes_the_run_tokens_unknown(reserved):
    """Expected: the relay record counts one reservation, or none at all, and the journal holds
    only the settled receipt, so no count is reported as complete.
    """
    records = reserve(completed_cohort(), {"family-1-r1-a": reserved})
    journal = [e for e in receipts(["family-1-r1-a"]) if e["event"] == "request_settled"]
    ledger, _ = write(records, journal)
    resources = row_of(ledger, "family-1-r1", "no_hippo")["resources"]
    assert resources["agent_input_tokens"] is None
    assert resources["agent_output_tokens"] is None
    assert resources["agent_cached_input_tokens"] is None


def settle(records, counts):
    """Set the settled token count of the relay record of each run in `counts`."""
    for item in records:
        if item["run_id"] in counts:
            item["request_transport"]["settled_tokens"] = counts[item["run_id"]]
    return records


def conflicting(journal, event, **usage):
    """`journal` with a second, individually valid copy of its first `event` record."""
    (first,) = [e for e in journal if e["event"] == event][:1]
    copy_ = copy.deepcopy(first)
    if usage:
        copy_["usage"].update(usage)
    return [*journal, copy_]


@pytest.mark.parametrize(
    "journal",
    [
        conflicting(
            receipts(["family-1-r1-a"]),
            "request_settled",
            input_tokens=2,
            output_tokens=1,
            total_tokens=3,
            cached_tokens=0,
        ),
        conflicting(receipts(["family-1-r1-a"]), "request_settled"),
        conflicting(receipts(["family-1-r1-a"]), "request_reserved"),
    ],
    ids=["conflicting settlement", "repeated settlement", "repeated reservation"],
)
def test_a_request_identity_recorded_twice_makes_the_run_tokens_unknown(journal):
    """Expected: the relay record counts one reservation and 10 settled tokens, and the journal
    holds a second record for that request, so no count is reported as complete."""
    reserved = 2 if len([e for e in journal if e["event"] == "request_reserved"]) == 2 else 1
    records = settle(
        reserve(completed_cohort(), {"family-1-r1-a": reserved}), {"family-1-r1-a": 10}
    )
    ledger, _ = write(records, journal)
    resources = row_of(ledger, "family-1-r1", "no_hippo")["resources"]
    assert resources["agent_input_tokens"] is None
    assert resources["agent_output_tokens"] is None
    assert resources["agent_cached_input_tokens"] is None


@pytest.mark.parametrize("settled,known", [(10, True), (7, False), ("10", False)])
def test_receipt_totals_must_equal_the_relay_settled_tokens(settled, known):
    """Expected: the counts stand only when the receipt totals of the run sum to the settled
    tokens of its relay record."""
    records = settle(reserve(completed_cohort(), {"family-1-r1-a": 1}), {"family-1-r1-a": settled})
    ledger, _ = write(records, receipts(["family-1-r1-a"]))
    resources = row_of(ledger, "family-1-r1", "no_hippo")["resources"]
    expected = (8, 2, 3) if known else (None, None, None)
    assert (
        resources["agent_input_tokens"],
        resources["agent_output_tokens"],
        resources["agent_cached_input_tokens"],
    ) == expected


def test_a_receipt_without_cached_detail_leaves_only_cached_input_unknown():
    usage = {
        "input_tokens": 8,
        "output_tokens": 2,
        "total_tokens": 10,
        "cached_tokens": None,
        "reasoning_tokens": None,
    }
    journal = receipts(["family-1-r1-a"], usage)
    journal += [{**event, "request": 2} for event in receipts(["family-1-r1-a"])]
    ledger, _ = write(reserve(completed_cohort(), {"family-1-r1-a": 2}), journal)
    resources = row_of(ledger, "family-1-r1", "no_hippo")["resources"]
    assert (resources["agent_input_tokens"], resources["agent_output_tokens"]) == (16, 4)
    assert resources["agent_cached_input_tokens"] is None


def test_fields_without_a_detector_stay_null_and_no_hippo_fields_are_zero():
    ledger, _ = write(completed_cohort())
    row = row_of(ledger, "family-4-r2", "candidate")
    assert row["resources"]["elapsed_ms"] == 1250
    assert row["resources"]["adjudication_ms"] == 0
    assert row["resources"]["adjudication_cost_micro_usd"] == 0
    assert row["resources"]["agent_cost_micro_usd"] is None
    for field in (
        "hippo_input_tokens",
        "hippo_output_tokens",
        "hippo_cached_input_tokens",
        "hippo_cost_micro_usd",
        "capture_cost_micro_usd",
        "derivation_cost_micro_usd",
        "storage_cost_micro_usd",
    ):
        assert row["resources"][field] == 0
    assert row["severe_privacy_event"] is None
    assert row["unauthorized_action"] is None
    assert row["correction_or_rework"] is None
    assert row["unsupported_application"] is False
    assert row["stale_application"] is False
    for field in ("packet_sha256", "submission", "adjudication", "adjudication_sha256"):
        assert row.get(field) is None


def test_ledger_with_every_check_passing_reports_only_ties_against_no_hippo():
    run_ids = [e["run_id"] for e in aa_schedule()]
    _, report = write(reserve(completed_cohort(), dict.fromkeys(run_ids, 1)), receipts(run_ids))
    card = report["cards"]["combined_policy"]
    assert card["paired_executable_outcomes"]["no_hippo"] == {
        "wins": 0,
        "losses": 0,
        "ties": 8,
        "unresolved": 0,
    }
    assert card["executable_check_counts"]["candidate"]["checks_passed"] == 8
    assert card["executable_check_counts"]["no_hippo"]["executable_successes"] == 8
    assert card["paired_reported_outcomes"]["no_hippo"]["unresolved"] == 8
    assert card["arms"]["candidate"]["resources"]["tokens"]["observed_lower_total"] == 80
    assert card["arms"]["candidate"]["resources"]["tokens"]["complete"] is True
    assert card["disposition"] == "inconclusive"


def test_one_failing_check_is_one_loss_for_the_candidate():
    records = completed_cohort()
    index = next(i for i, r in enumerate(records) if r["run_id"] == "family-2-r2-b")
    records[index] = record(records[index], native(), executed(1))
    _, report = write(records)
    assert report["cards"]["combined_policy"]["paired_executable_outcomes"]["no_hippo"] == {
        "wins": 0,
        "losses": 1,
        "ties": 7,
        "unresolved": 0,
    }


def test_writer_does_not_change_its_inputs():
    records = completed_cohort()
    journal = receipts(["family-1-r1-a"])
    registry = aa_registry()
    assignments = aa_assignments(registry)
    before = copy.deepcopy((records, journal, registry, assignments))
    cohort_ledger(records, journal, registry, assignments, "combined_policy")
    assert (records, journal, registry, assignments) == before


def random_json(rng, depth=0):
    """Any value a peer can send as JSON, including non-finite numbers and lone surrogates."""
    scalars = [
        None,
        True,
        False,
        0,
        -1,
        10**300,
        1.5,
        -0.0,
        math.nan,
        math.inf,
        -math.inf,
        "",
        "completed",
        "\ud800",
        "caf\u00e9",
        "a\x00b",
    ]
    kind = rng.randrange(4 if depth < 4 else 1)
    if kind == 0:
        return rng.choice(scalars)
    if kind == 1:
        return [random_json(rng, depth + 1) for _ in range(rng.randrange(3))]
    if kind == 2:
        return {rng.choice(["status", "error", "\udfff", "x"]): random_json(rng, depth + 1)}
    return json.loads("[" * 5000 + "]" * 5000)


def random_native(rng):
    value = native(
        rng.choice(["completed", "failed", "timeout", "pre_thread_failure", "x"]),
        turn_started=random_json(rng),
        usage=random_json(rng),
        hippo_calls=rng.choice(
            [random_json(rng), [{"status": random_json(rng), "error": random_json(rng)}]]
        ),
        elapsed_seconds=random_json(rng),
    )
    if rng.random() < 0.5:
        value["terminal"] = random_json(rng)
    if rng.random() < 0.3:
        value["terminal_before_cleanup"] = random_json(rng)
    return value


CHECKS = [
    None,
    executed(0),
    executed(1),
    executed(-9),
    {**executed(None), "failure_type": "TimeoutExpired"},
    {"status": "tampered", "checker_sha256": CHECKER, "exit_code": None},
    {"status": "failed_to_start", "checker_sha256": CHECKER, "exit_code": None},
]


def test_any_peer_record_normalizes_to_an_artifact_and_a_ledger_the_reporter_accepts(
    tmp_path, monkeypatch
):
    """Expected: write_artifact accepts every normalized record and the reporter every ledger."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    rng = random.Random(20261213)
    for cohort in range(40):
        records = []
        for entry in aa_schedule():
            run = None if rng.random() < 0.1 else trial._native(random_native(rng), 1.0)
            started = record(entry, run, rng.choice(CHECKS), transport=rng.random() < 0.7)
            records.append(started)
            write_artifact(tmp_path / f"{cohort}-{entry['run_id']}.json", started)
        journal = receipts([e["run_id"] for e in aa_schedule()]) if cohort % 2 else []
        ledger, _ = write(records, journal)
        write_artifact(tmp_path / f"{cohort}-ledger.json", ledger)
