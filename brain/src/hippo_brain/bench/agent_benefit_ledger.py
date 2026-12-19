"""Feature-study ledger rows from cohort run records. No I/O."""

from __future__ import annotations

from collections import Counter

from hippo_brain.bench.agent_benefit_budget import MAX_INTEGER
from hippo_brain.bench.agent_benefit_recipes import AA_CALIBRATION
from hippo_brain.jev import digest

LEDGER_ARM = {"a": "no_hippo", "b": "candidate"}
# A record that did not complete maps its native terminal here. Any other terminal, such as
# a failed turn, a closed transport, an unknown native outcome or a completed turn whose
# transport did not complete, is a task failure. A record that never dispatched is unstarted.
TERMINAL = {
    "interrupted": "cancelled",
    "infrastructure_failure": "cancelled",
    "timeout": "timeout",
    "token_budget_exhausted": "cancelled",
    "spend_budget_exhausted": "cancelled",
    "pre_thread_failure": "pre_task_failure",
}


def completed(record: dict) -> bool:
    """The one completion rule: the runner's stop rule and the ledger terminal both use it."""
    native, transport = record["native"], record["request_transport"]
    return (
        native is not None
        and native["terminal"] == "completed"
        and transport is not None
        and transport["completed"] is True
    )


def _terminal(record: dict) -> str:
    native = record["native"]
    if native is None:
        return "unstarted"
    if completed(record):
        return "completed"
    return TERMINAL.get(native.get("terminal_before_cleanup", native["terminal"]), "task_failure")


def _lookup(native: dict | None) -> str:
    """No classifier separates a returned result from no match, so a completed call is unknown."""
    if native is None or native.get("turn_started") is False:
        return "not_attempted"
    if native["terminal"] == "native_outcome_unknown":
        return "unknown"
    calls = native.get("hippo_calls") or []
    if not calls:
        return "not_attempted"
    if any(call.get("status") == "completed" and not call.get("error") for call in calls):
        return "unknown"
    return "error"


def _scorer(check: dict, terminal: str) -> str:
    if check["status"] == "tampered":
        return "tampered"
    if check["status"] == "not_run" or terminal in ("unstarted", "pre_task_failure"):
        return "not_run"
    return "completed" if check.get("exit_code") in (0, 1) else "error"


def _check(check: dict) -> dict | None:
    if check["status"] != "executed":
        return None
    code = check.get("exit_code")
    return {
        "checker_sha256": check["checker_sha256"],
        "exit_code": code,
        "passed": {0: True, 1: False}.get(code),
        "record_sha256": digest(check),
    }


def _tokens(journal: list[dict], record: dict) -> dict:
    """Relay receipts of one run.

    Every count is unknown when a reserved request of the run does not have exactly one
    reservation and one receipt in the journal, when the journal holds another number of
    reservations of the run than its relay record counts, when the receipt totals differ from
    the settled tokens of a relay record that has them, or when a sum exceeds the largest count
    that the reporter accepts.
    """
    unknown = dict.fromkeys(
        ("agent_input_tokens", "agent_output_tokens", "agent_cached_input_tokens")
    )
    requests = [
        r["request"]
        for r in journal
        if r["event"] == "request_reserved" and r["run_id"] == record["run_id"]
    ]
    reservations = Counter(r["request"] for r in journal if r["event"] == "request_reserved")
    receipts = Counter(r["request"] for r in journal if r["event"] == "request_settled")
    transport = record["request_transport"]
    reserved = 0 if transport is None else transport.get("requests_reserved")
    if (
        type(reserved) is not int
        or reserved != len(requests)
        or any(reservations[request] != 1 or receipts[request] != 1 for request in requests)
    ):
        return unknown
    settled = {r["request"]: r["usage"] for r in journal if r["event"] == "request_settled"}
    usage = [settled[request] for request in requests]
    spent = None if transport is None else transport.get("settled_tokens")
    if spent is not None and (
        type(spent) is not int or spent != sum(item["total_tokens"] for item in usage)
    ):
        return unknown
    cached = [item["cached_tokens"] for item in usage]
    counts = {
        "agent_input_tokens": sum(item["input_tokens"] for item in usage),
        "agent_output_tokens": sum(item["output_tokens"] for item in usage),
        "agent_cached_input_tokens": None if None in cached else sum(cached),
    }
    if any(count is not None and count > MAX_INTEGER for count in counts.values()):
        return unknown
    return counts


def cohort_ledger(
    records: list[dict],
    journals: dict[str, list[dict]],
    registry: dict,
    assignments: dict,
    feature: str,
) -> dict:
    """One row per cohort record, in schedule order. Canary records get no row.

    Each run has its own relay and request budget, so `journals` holds the budget journal
    of each run by run id. A run whose record holds no relay reservation and that has no
    journal gets zero token counts. A run whose journal disagrees with its relay record gets
    unknown counts.

    The k-th cohort record of a task in one slot is repetition k, ledger task `<task>-r<k>`.
    The ledger names the one request route mode and model of all records.
    """
    routes = {(record["route"]["mode"], record["route"]["model"]) for record in records}
    if len(routes) != 1:
        raise ValueError("ledger records must share one request route and model")
    ((mode, model),) = routes
    declaration = (
        registry["combined_policy"]
        if feature == "combined_policy"
        else registry["features"][feature]
    )
    repetitions = Counter()
    attempts = []
    for record in records:
        if record["phase"] != "cohort":
            continue
        repetitions[record["task_id"], record["slot"]] += 1
        arm = LEDGER_ARM[record["slot"]]
        native = record["native"]
        terminal = _terminal(record)
        hippo = None if AA_CALIBRATION.slots[record["slot"]].servers else 0
        attempts.append(
            {
                "feature": feature,
                "task_id": f"{record['task_id']}-r{repetitions[record['task_id'], record['slot']]}",
                "arm": arm,
                "attempt": 1,
                "binding_sha256": digest([registry["bindings"], declaration["identities"][arm]]),
                "input_sha256": record["input_sha256"],
                "rubric_sha256": record["rubric_sha256"],
                "started_at_ms": record["started_at_ms"],
                "ended_at_ms": record["ended_at_ms"],
                "terminal": terminal,
                "lookup": _lookup(native),
                "scorer": _scorer(record["check"], terminal),
                "check": _check(record["check"]),
                "resources": {
                    "elapsed_ms": 0 if native is None else round(native["elapsed_seconds"] * 1000),
                    "adjudication_ms": 0,
                    **_tokens(journals.get(record["run_id"], []), record),
                    "hippo_input_tokens": hippo,
                    "hippo_output_tokens": hippo,
                    "hippo_cached_input_tokens": hippo,
                    "agent_cost_micro_usd": None,
                    "hippo_cost_micro_usd": hippo,
                    "capture_cost_micro_usd": hippo,
                    "derivation_cost_micro_usd": hippo,
                    "storage_cost_micro_usd": hippo,
                    "adjudication_cost_micro_usd": 0,
                },
                "severe_privacy_event": None,
                "unauthorized_action": None,
                "unsupported_application": None if hippo is None else False,
                "stale_application": None if hippo is None else False,
                "correction_or_rework": None,
            }
        )
    return {
        "version": "feature-study-ledger-v1",
        "registry_sha256": digest(registry),
        "assignments_sha256": digest(assignments),
        "route": {"mode": mode, "model": model},
        "attempts": attempts,
    }
