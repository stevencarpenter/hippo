"""Cohort admission with authored inputs. No reservation, native client, listener or inference."""

import json

import pytest

from hippo_brain.bench.agent_benefit_budget import BudgetError, BudgetPolicy, RequestBudget

CAPPED = BudgetPolicy("a" * 64, "b" * 64, "fixture-model", 18, 2_000_000, 3600, 100_000, 111_111)


@pytest.fixture(autouse=True)
def isolate_paths(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / "data"))


def spend(budget, run_id, request_hash, total):
    request = budget.reserve(run_id, request_hash)
    budget.settle(
        request,
        model="fixture-model",
        response_id="response-" + request_hash[:8],
        usage={"input_tokens": total - 10, "output_tokens": 10, "total_tokens": total},
    )


def test_run_token_cap_refuses_a_request_that_could_cross_it(tmp_path):
    budget = RequestBudget(tmp_path / "budget", CAPPED)
    budget.start_run("run-a")
    spend(budget, "run-a", "c" * 64, 11_112)
    with pytest.raises(BudgetError, match="run_token_budget_not_available"):
        budget.reserve("run-a", "d" * 64)
    assert budget.snapshot()["closed"] is True


def test_run_token_cap_starts_again_for_each_run(tmp_path):
    budget = RequestBudget(tmp_path / "budget", CAPPED)
    budget.start_run("run-a")
    spend(budget, "run-a", "c" * 64, 11_112)
    budget.finish_run("run-a", terminal="completed")
    budget.start_run("run-b")
    assert budget.reserve("run-b", "d" * 64) == 2


@pytest.mark.parametrize("value", [True, 0, 99_999, 2_000_001])
def test_run_token_cap_must_hold_one_request_and_fit_the_total(value):
    with pytest.raises(ValueError, match="invalid per-run token limit"):
        BudgetPolicy("a" * 64, "b" * 64, "fixture-model", 18, 2_000_000, 3600, 100_000, value)


def test_uncapped_policy_journal_is_unchanged(tmp_path):
    uncapped = BudgetPolicy("a" * 64, "b" * 64, "fixture-model", 2, 1000, 60, 400)
    RequestBudget(tmp_path / "budget", uncapped)
    opened = json.loads((tmp_path / "budget/000000.json").read_text())
    assert opened["policy"] == {
        "authorization_hash": "a" * 64,
        "bound_evidence_hash": "b" * 64,
        "model": "fixture-model",
        "max_runs": 2,
        "max_tokens": 1000,
        "max_seconds": 60,
        "request_token_bound": 400,
    }
