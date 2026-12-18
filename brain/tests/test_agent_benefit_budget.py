import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from hippo_brain.bench import agent_benefit_budget as budget
from hippo_brain.jev import digest

POLICY = budget.BudgetPolicy("a" * 64, "b" * 64, "fixture-model", 2, 1000, 60, 400)


@pytest.fixture(autouse=True)
def isolate_paths(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / "data"))


def usage(total=200, cached=170):
    return {
        "input_tokens": total - 20,
        "output_tokens": 20,
        "total_tokens": total,
        "input_tokens_details": {"cached_tokens": cached},
        "output_tokens_details": {"reasoning_tokens": 5},
    }


def opened(tmp_path, policy=POLICY):
    instance = budget.RequestBudget(tmp_path / "budget", policy)
    instance.start_run("run-a")
    return instance


def settle(instance, request, counts=None, response_id=None):
    instance.settle(
        request,
        model=POLICY.model,
        response_id=response_id or f"response-{request}",
        usage=usage() if counts is None else counts,
    )


def records(tmp_path):
    return [json.loads(path.read_text()) for path in sorted((tmp_path / "budget").glob("*.json"))]


@pytest.mark.parametrize("field", ["max_runs", "max_tokens", "max_seconds", "request_token_bound"])
@pytest.mark.parametrize(
    "value",
    [True, 0, -1, 1.5, float("inf"), 1 << 20000],
    ids=["bool", "zero", "negative", "float", "infinity", "oversize-int"],
)
def test_policy_rejects_invalid_limits(field, value):
    with pytest.raises(ValueError, match="bounded integers"):
        replace(POLICY, **{field: value})


@pytest.mark.parametrize(
    "changes",
    [
        {"authorization_hash": "missing"},
        {"bound_evidence_hash": "g" * 64},
        {"model": ""},
        {"model": "model\n"},
        {"request_token_bound": 1001},
    ],
)
def test_policy_rejects_missing_identity_or_unaffordable_bound(changes):
    with pytest.raises(ValueError):
        replace(POLICY, **changes)


def test_usage_includes_cached_input_without_adding_it_twice():
    assert budget.receipt_usage(usage()) == {
        "input_tokens": 180,
        "output_tokens": 20,
        "total_tokens": 200,
        "cached_tokens": 170,
        "reasoning_tokens": 5,
    }
    assert budget.receipt_usage({"input_tokens": 3, "output_tokens": 2, "total_tokens": 5}) == {
        "input_tokens": 3,
        "output_tokens": 2,
        "total_tokens": 5,
        "cached_tokens": None,
        "reasoning_tokens": None,
    }


@pytest.mark.parametrize(
    "value",
    [
        None,
        {},
        {**usage(), "input_tokens": True},
        {**usage(), "output_tokens": -1},
        {**usage(), "total_tokens": 201},
        {**usage(), "total_tokens": 200.0},
        {**usage(), "total_tokens": 1 << 20000},
        {**usage(), "input_tokens_details": "invalid"},
        {**usage(), "input_tokens_details": {"cached_tokens": 181}},
        {**usage(), "input_tokens_details": {"cached_tokens": False}},
        {**usage(), "output_tokens_details": {"reasoning_tokens": 21}},
    ],
)
def test_usage_does_not_guess_missing_or_invalid_counts(value):
    with pytest.raises(ValueError):
        budget.receipt_usage(value)


def test_reservation_is_private_and_journaled_before_return(tmp_path):
    instance = opened(tmp_path)
    assert instance.reserve("run-a", "c" * 64) == 1
    entries = records(tmp_path)
    assert entries[-1]["event"] == "request_reserved"
    assert entries[-1]["reserved_tokens"] == 400
    previous = None
    for index, entry in enumerate(entries):
        assert entry["sequence"] == index
        assert entry["previous_hash"] == previous
        previous = digest(entry)
    assert instance.snapshot()["last_record_hash"] == previous
    assert (tmp_path / "budget").stat().st_mode & 0o777 == 0o700
    assert all(path.stat().st_mode & 0o777 == 0o600 for path in (tmp_path / "budget").iterdir())
    assert instance.snapshot()["unsettled_reserved_tokens"] == 400
    assert instance.snapshot()["settled_tokens"] == 0


def test_refund_allows_later_requests_but_reserves_the_full_bound(tmp_path):
    instance = opened(tmp_path)
    for request in range(1, 5):
        assert instance.reserve("run-a", "c" * 64) == request
        settle(instance, request)
    assert instance.snapshot()["settled_tokens"] == 800
    with pytest.raises(budget.BudgetError, match="token_budget_not_available"):
        instance.reserve("run-a", "c" * 64)
    assert instance.snapshot()["requests_reserved"] == 4
    assert instance.snapshot()["unsettled_reserved_tokens"] == 0
    assert records(tmp_path)[-1]["event"] == "stopped"


def test_cached_input_consumes_the_same_total_budget(tmp_path):
    instance = opened(tmp_path)
    for request in (1, 2):
        instance.reserve("run-a", "c" * 64)
        settle(instance, request, usage(400, cached=380))
    with pytest.raises(budget.BudgetError, match="token_budget_not_available"):
        instance.reserve("run-a", "c" * 64)
    assert instance.snapshot()["settled_tokens"] == 800


def test_missing_usage_keeps_reservation_and_blocks_every_later_request(tmp_path):
    instance = opened(tmp_path)
    request = instance.reserve("run-a", "c" * 64)
    with pytest.raises(budget.BudgetError, match="usage_unavailable_or_invalid"):
        instance.settle(request, model=POLICY.model, response_id="response-1", usage=None)
    state = instance.snapshot()
    assert state["unsettled_reserved_tokens"] == 400
    assert state["settled_tokens"] == 0
    with pytest.raises(budget.BudgetError, match="usage_unavailable_or_invalid"):
        instance.reserve("run-a", "c" * 64)
    assert instance.snapshot() == state


@pytest.mark.parametrize(
    "field,value", [("request", True), ("request", 2), ("model", "other"), ("response_id", "")]
)
def test_receipt_must_match_the_pending_request(tmp_path, field, value):
    instance = opened(tmp_path)
    instance.reserve("run-a", "c" * 64)
    arguments = dict(request=1, model=POLICY.model, response_id="response-1", usage=usage())
    arguments[field] = value
    with pytest.raises(budget.BudgetError):
        instance.settle(**arguments)
    assert instance.snapshot()["closed"]
    assert instance.snapshot()["unsettled_reserved_tokens"] == 400


def test_duplicate_response_cannot_refund_a_second_request(tmp_path):
    instance = opened(tmp_path)
    settle(instance, instance.reserve("run-a", "c" * 64), response_id="response-1")
    request = instance.reserve("run-a", "d" * 64)
    with pytest.raises(budget.BudgetError, match="duplicate_response_identity"):
        settle(instance, request, response_id="response-1")
    assert instance.snapshot()["settled_tokens"] == 200
    assert instance.snapshot()["unsettled_reserved_tokens"] == 400


def test_stale_receipt_cannot_release_a_new_reservation(tmp_path):
    instance = opened(tmp_path)
    settle(instance, instance.reserve("run-a", "c" * 64))
    instance.reserve("run-a", "c" * 64)
    with pytest.raises(budget.BudgetError, match="receipt_without_reservation"):
        settle(instance, 1)
    assert instance.snapshot()["unsettled_reserved_tokens"] == 400


def test_provider_bound_violation_preserves_reported_excess(tmp_path):
    instance = opened(tmp_path, replace(POLICY, max_tokens=400))
    request = instance.reserve("run-a", "c" * 64)
    with pytest.raises(budget.BudgetError, match="provider_bound_violated"):
        settle(instance, request, usage(401))
    assert instance.snapshot()["settled_tokens"] == 401
    assert instance.snapshot()["provider_bound_violated"]
    assert instance.snapshot()["unsettled_reserved_tokens"] == 0
    assert records(tmp_path)[-2]["usage"]["total_tokens"] == 401


def test_run_slots_are_not_renewed_after_success_or_restart(tmp_path):
    instance = opened(tmp_path)
    instance.finish_run("run-a", terminal="completed")
    instance.start_run("run-b")
    instance.finish_run("run-b", terminal="completed")
    with pytest.raises(budget.BudgetError, match="run_budget_exhausted"):
        instance.start_run("run-c")
    assert instance.snapshot()["runs_reserved"] == 2
    before = records(tmp_path)
    with pytest.raises(FileExistsError):
        budget.RequestBudget(tmp_path / "budget", POLICY)
    assert records(tmp_path) == before


@pytest.mark.parametrize("terminal", ["failed", "cancelled"])
def test_failed_starts_consume_a_slot_and_do_not_retry(tmp_path, terminal):
    instance = opened(tmp_path)
    with pytest.raises(budget.BudgetError, match="run_did_not_complete"):
        instance.finish_run("run-a", terminal=terminal)
    assert instance.snapshot()["runs_reserved"] == 1
    with pytest.raises(budget.BudgetError):
        instance.start_run("run-b")


def test_reused_run_identity_fails_closed(tmp_path):
    instance = opened(tmp_path)
    instance.finish_run("run-a", terminal="completed")
    with pytest.raises(budget.BudgetError, match="run_overlap_or_retry"):
        instance.start_run("run-a")


@pytest.mark.parametrize("clock", [60.0, -1.0, float("nan"), float("inf")])
def test_deadline_and_invalid_clock_block_admission(tmp_path, monkeypatch, clock):
    monkeypatch.setattr(budget, "monotonic", lambda: 0.0)
    instance = opened(tmp_path)
    monkeypatch.setattr(budget, "monotonic", lambda: clock)
    with pytest.raises(budget.BudgetError):
        instance.reserve("run-a", "c" * 64)
    assert instance.snapshot()["requests_reserved"] == 0
    assert instance.snapshot()["closed"]


def test_deadline_is_rechecked_after_durable_publication(tmp_path, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(budget, "monotonic", lambda: clock[0])
    instance = opened(tmp_path)
    sync = budget._sync_directory

    def delayed_sync(path):
        sync(path)
        clock[0] = 60.0

    monkeypatch.setattr(budget, "_sync_directory", delayed_sync)
    with pytest.raises(budget.BudgetError, match="time_budget_exhausted"):
        instance.reserve("run-a", "c" * 64)
    assert instance.snapshot()["unsettled_reserved_tokens"] == 400
    assert instance.snapshot()["closed"]


@pytest.mark.parametrize("operation", ["write_artifact", "_sync_directory"])
def test_journal_failure_never_returns_permission_to_send(tmp_path, monkeypatch, operation):
    instance = opened(tmp_path)

    def fail(*args):
        raise OSError("synthetic persistence failure")

    monkeypatch.setattr(budget, operation, fail)
    with pytest.raises(OSError, match="synthetic"):
        instance.reserve("run-a", "c" * 64)
    assert instance.snapshot()["closed"]
    with pytest.raises(budget.BudgetError, match="journal_write_failed"):
        instance.reserve("run-a", "c" * 64)


def test_failed_settlement_keeps_the_entire_reservation(tmp_path, monkeypatch):
    instance = opened(tmp_path)
    request = instance.reserve("run-a", "c" * 64)

    def fail(*args):
        raise OSError("synthetic settlement failure")

    monkeypatch.setattr(budget, "write_artifact", fail)
    with pytest.raises(OSError):
        settle(instance, request)
    assert instance.snapshot()["settled_tokens"] == 0
    assert instance.snapshot()["unsettled_reserved_tokens"] == 400
    assert instance.snapshot()["closed"]


def test_late_receipt_updates_accounting_without_reopening(tmp_path):
    instance = opened(tmp_path)
    request = instance.reserve("run-a", "c" * 64)
    instance.close()
    settle(instance, request)
    assert instance.snapshot()["settled_tokens"] == 200
    assert instance.snapshot()["unsettled_reserved_tokens"] == 0
    with pytest.raises(budget.BudgetError, match="closed_with_pending_work"):
        instance.reserve("run-a", "c" * 64)


def test_concurrent_reservations_cannot_both_proceed(tmp_path):
    instance = opened(tmp_path)

    def attempt():
        try:
            return instance.reserve("run-a", "c" * 64)
        except budget.BudgetError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: attempt(), range(2)))
    assert results.count(1) == 1
    assert results.count(None) == 1
    assert instance.snapshot()["requests_reserved"] == 1
    assert instance.snapshot()["unsettled_reserved_tokens"] == 400


def test_unrelated_provider_fields_are_not_persisted(tmp_path):
    instance = opened(tmp_path)
    request = instance.reserve("run-a", "c" * 64)
    settle(instance, request, {**usage(), "private_text": "do-not-record-provider-content"})
    assert "do-not-record" not in json.dumps(records(tmp_path))


def test_rejects_nonprivate_parent_and_expanded_symlink(tmp_path, monkeypatch):
    public = tmp_path / "public"
    public.mkdir(mode=0o755)
    public.chmod(0o755)
    with pytest.raises(ValueError, match="owner-private"):
        budget.RequestBudget(public / "budget", POLICY)
    home = tmp_path / "home"
    (home / "alias").symlink_to(tmp_path / "missing-target")
    with pytest.raises(ValueError, match="symlink"):
        budget.RequestBudget("~/alias", POLICY)
    assert not (tmp_path / "missing-target").exists()


def test_late_invalid_receipt_keeps_the_first_stop_reason(tmp_path, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(budget, "monotonic", lambda: clock[0])
    instance = opened(tmp_path)
    request = instance.reserve("run-a", "c" * 64)
    clock[0] = 60.0
    with pytest.raises(budget.BudgetError, match="time_budget_exhausted"):
        instance.start_run("run-b")
    with pytest.raises(budget.BudgetError, match="response_model_changed"):
        instance.settle(request, model="other-model", response_id="response-1", usage=usage())
    assert instance.snapshot()["reason"] == "time_budget_exhausted"
    stops = [record["reason"] for record in records(tmp_path) if record["event"] == "stopped"]
    assert stops == ["time_budget_exhausted", "response_model_changed"]


def test_failure_after_a_clean_close_replaces_the_closed_reason(tmp_path):
    instance = opened(tmp_path)
    instance.finish_run("run-a", terminal="completed")
    instance.close()
    assert instance.snapshot()["reason"] == "closed"
    with pytest.raises(budget.BudgetError, match="receipt_without_reservation"):
        settle(instance, 1)
    assert instance.snapshot()["reason"] == "receipt_without_reservation"


CAPPED = budget.BudgetPolicy(
    "a" * 64, "b" * 64, "fixture-model", 18, 2_000_000, 3600, 100_000, 111_111
)


def spend(store, run_id, request_hash, total):
    request = store.reserve(run_id, request_hash)
    store.settle(
        request,
        model="fixture-model",
        response_id="response-" + request_hash[:8],
        usage={"input_tokens": total - 10, "output_tokens": 10, "total_tokens": total},
    )


def test_run_token_cap_refuses_a_request_that_could_cross_it(tmp_path):
    store = budget.RequestBudget(tmp_path / "budget", CAPPED)
    store.start_run("run-a")
    spend(store, "run-a", "c" * 64, 11_112)
    with pytest.raises(budget.BudgetError, match="run_token_budget_not_available"):
        store.reserve("run-a", "d" * 64)
    assert store.snapshot()["closed"] is True


def test_run_token_cap_starts_again_for_each_run(tmp_path):
    store = budget.RequestBudget(tmp_path / "budget", CAPPED)
    store.start_run("run-a")
    spend(store, "run-a", "c" * 64, 11_112)
    store.finish_run("run-a", terminal="completed")
    store.start_run("run-b")
    assert store.reserve("run-b", "d" * 64) == 2


@pytest.mark.parametrize("value", [True, 0, 99_999, 2_000_001])
def test_run_token_cap_must_hold_one_request_and_fit_the_total(value):
    with pytest.raises(ValueError, match="invalid per-run token limit"):
        budget.BudgetPolicy(
            "a" * 64, "b" * 64, "fixture-model", 18, 2_000_000, 3600, 100_000, value
        )


def test_uncapped_policy_journal_is_unchanged(tmp_path):
    uncapped = budget.BudgetPolicy("a" * 64, "b" * 64, "fixture-model", 2, 1000, 60, 400)
    budget.RequestBudget(tmp_path / "budget", uncapped)
    first = json.loads((tmp_path / "budget/000000.json").read_text())
    assert first["policy"] == {
        "authorization_hash": "a" * 64,
        "bound_evidence_hash": "b" * 64,
        "model": "fixture-model",
        "max_runs": 2,
        "max_tokens": 1000,
        "max_seconds": 60,
        "request_token_bound": 400,
    }
