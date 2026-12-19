"""The test bed cohort runner, with the container runs faked."""

import json
import time

import pytest

from hippo_brain.bench import agent_benefit_aa_noise as noise
from hippo_brain.bench import agent_benefit_aa_spec as aa_spec
from hippo_brain.bench import agent_benefit_testbed as testbed
from hippo_brain.bench import agent_benefit_spend as spend
from hippo_brain.bench import agent_benefit_testbed_cohort as cohort
from hippo_brain.bench.agent_benefit_features import report_features
from hippo_brain.bench.agent_benefit_routes import load_prices
from hippo_brain.bench.agent_benefit_study import load_contract
from hippo_brain.jev import digest

CONTRACT = load_contract(testbed.CONTRACT)


def features(out):
    """The feature report of a cohort output, which validates its ledger against the
    registry and the assignments that the runner wrote before the first run."""
    read = lambda name: json.loads((out / name).read_text())  # noqa: E731
    return report_features(
        read("ledger/registry.json"), read("ledger/assignments.json"), read("ledger.json")
    )


def cohorts(**changes):
    entry = {
        "authorization": "auth-1",
        "approval_status": "approved",
        "route": "local",
        "canary_runs": 2,
        "families": 4,
        "slots": 2,
        "repetitions": 2,
        "max_runs": 18,
        "per_run_seconds": 100,
        "total_seconds": 1800,
        "per_run_tokens": 1000,
        "max_total_tokens": 18000,
        "max_retries": 0,
        "adjudication_ms": 0,
    } | changes
    return {
        "version": "agent-benefit-cohorts-v1",
        "owner": "o",
        "base_contract_sha256": digest(CONTRACT),
        "cohorts": {"aa_calibration": {k: v for k, v in entry.items() if v is not None}},
    }


def test_admission_needs_the_approved_authorization_and_the_local_route():
    assert cohort.admit(cohorts(), CONTRACT, "aa_calibration", "auth-1").max_runs == 18
    with pytest.raises(ValueError, match="authorization"):
        cohort.admit(cohorts(), CONTRACT, "aa_calibration", "auth-2")
    with pytest.raises(ValueError, match="no such cohort kind"):
        cohort.admit(cohorts(), CONTRACT, "feature_trial", "auth-1")
    with pytest.raises(ValueError, match="owner approval"):
        cohort.admit(cohorts(approval_status="pending"), CONTRACT, "aa_calibration", "auth-1")


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"route": "openrouter"}, "per_run_usd and max_total_usd"),
        ({"route": "openrouter", "per_run_usd": 1}, "per_run_usd and max_total_usd"),
        ({"route": "openrouter", "per_run_usd": True, "max_total_usd": 99}, "per_run_usd"),
        ({"route": "openrouter", "per_run_usd": 1, "max_total_usd": 17}, "spend exceeds"),
        ({"route": "local", "per_run_usd": 1, "max_total_usd": 18}, "no spend cap"),
        ({"route": "somewhere"}, "unknown cohort route"),
    ],
)
def test_admission_refuses_a_paid_route_without_both_caps(changes, message):
    with pytest.raises(ValueError, match=message):
        cohort.admit(cohorts(**changes), CONTRACT, "aa_calibration", "auth-1")


TABLE = load_prices()[1]


@pytest.mark.parametrize("route", ["openrouter", "anthropic"])
def test_a_capped_paid_route_needs_the_pinned_price_table(route):
    paid = cohorts(route=route, per_run_usd=0.5, max_total_usd=9, price_table_sha256=TABLE)
    budget = cohort.admit(paid, CONTRACT, "aa_calibration", "auth-1")
    assert (budget.route, budget.per_run_usd, budget.max_total_usd) == (route, 0.5, 9)
    for table in (None, "0" * 64):
        changed = cohorts(route=route, per_run_usd=0.5, max_total_usd=9, price_table_sha256=table)
        with pytest.raises(ValueError, match="another price table"):
            cohort.admit(changed, CONTRACT, "aa_calibration", "auth-1")


@pytest.mark.parametrize(
    ("name", "route", "per_run", "total"),
    [
        ("aa_calibration_openrouter", "openrouter", 1.11, 20),
        ("aa_calibration_anthropic", "anthropic", 11.11, 200),
    ],
)
def test_the_repository_paid_cohorts_hold_the_owner_caps_and_no_authorization(
    name, route, per_run, total
):
    config = json.loads(cohort.COHORTS.read_text())
    entry = config["cohorts"][name]
    assert (entry["route"], entry["per_run_usd"], entry["max_total_usd"]) == (
        route,
        per_run,
        total,
    )
    assert entry["max_runs"] * entry["per_run_usd"] <= entry["max_total_usd"]
    assert entry["price_table_sha256"] == TABLE
    assert entry["authorization"] is None
    with pytest.raises(ValueError, match="owner approval"):
        cohort.admit(config, CONTRACT, name, "any")
    # Approval alone does not admit it: the entry still has no authorization id.
    entry["approval_status"] = "approved"
    with pytest.raises(ValueError, match="authorization id"):
        cohort.admit(config, CONTRACT, name, "any")
    entry["authorization"] = "auth-paid"
    assert cohort.admit(config, CONTRACT, name, "auth-paid").route == route


def test_the_repository_cohort_is_admitted_for_the_local_route():
    config = json.loads(cohort.COHORTS.read_text())
    name = config["cohorts"]["aa_calibration"]["authorization"]
    budget = cohort.admit(config, CONTRACT, "aa_calibration", name)
    assert budget.route == "local"


def test_both_aa_slots_run_the_control_arm():
    assert cohort.arms(cohort.KINDS["aa_calibration"]) == {"a": "control", "b": "control"}


def fake_run(tmp_path, monkeypatch, outcomes):
    """Replace the container run with one that writes the files a run leaves behind."""
    calls = []

    def run(task, root, **kwargs):
        calls.append((task, kwargs["run_id"], kwargs["seconds"], kwargs["run_tokens"]))
        spends.append((kwargs.get("route"), kwargs.get("spend")))
        outcome = outcomes.get(kwargs["run_id"], "pass")
        root.mkdir(parents=True)
        # The same task text, starting commit and checker as a real run, so the ledger
        # rows match the assignments that the runner wrote before the first run.
        text = (aa_spec.SOURCES / task / "original-task.txt").read_bytes()
        (root / "original-task.txt").write_bytes(text)
        (root / "prompt.txt").write_bytes(text)
        head = aa_spec.commit(root / "repo", aa_spec.source_files(task), task)
        checker = cohort._sha256(aa_spec.SOURCES / task / "checker.py")
        now = time.time_ns() // 1_000_000
        journal = root / "relay" / "request-budget"
        journal.mkdir(parents=True)
        usage = {"input_tokens": 9, "output_tokens": 1, "total_tokens": 10, "cached_tokens": 4}
        reserved = {"event": "request_reserved", "request": 1, "run_id": kwargs["run_id"]}
        settled = {"event": "request_settled", "request": 1, "usage": usage}
        if kwargs.get("spend"):
            reserved["reserved_usd_nanos"] = 900
            settled["cost"] = {"usd_nanos": 700, "table_usd_nanos": 650, "reported_usd_nanos": 700}
        if outcome == "unsettled":
            settled = {"event": "stopped", "reason": "client_disconnected"}
        for number, event in enumerate([reserved, settled]):
            (journal / f"{number:06d}.json").write_text(json.dumps(event))
        relay = {
            "closed": True,
            "reason": "token_budget_not_available" if outcome == "budget" else "closed",
            "transport_failure": "transport_failed" if outcome == "transport_failure" else None,
            "unsettled_reserved_tokens": 0,
            "provider_bound_violated": False,
            "requests_reserved": 1,
            "settled_tokens": 10,
        }
        (root / "relay" / "control").mkdir()
        (root / "relay" / "control" / "snapshot.json").write_text(json.dumps(relay))
        return {
            "head": head,
            "started_at_ms": now,
            "ended_at_ms": now + 2000,
            "agent_seconds": 2.0,
            "agent_stop": None,
            "completed": outcome not in ("incomplete", "budget"),
            "usage_agrees": outcome != "usage_mismatch",
            "passed": outcome == "pass",
            "relay": relay,
            "hippo_calls": [],
            "checker_sha256": checker,
            "check": {"exit_code": 1 if outcome == "fail" else 0, "stop": None},
        }

    spends = []
    monkeypatch.setattr(testbed, "run", run)
    fake_run.spends = spends
    monkeypatch.setattr(
        testbed,
        "identity",
        lambda image: {"image_id": "sha256:i", "pi_version": "1", "agent_dir_sha256": "a"},
    )
    monkeypatch.setattr(cohort, "hippo_bench_root", lambda: tmp_path / "bench")
    config = tmp_path / "cohorts.json"
    config.write_text(json.dumps(cohorts()))
    return calls, config


def test_a_cohort_runs_every_entry_and_the_noise_report_reads_it(tmp_path, monkeypatch):
    calls, config = fake_run(tmp_path, monkeypatch, {"bugfix-r1-b": "fail"})
    result = cohort.run_cohort("aa_calibration", "auth-1", tmp_path / "out", cohorts_path=config)
    assert result["stop_reason"] is None
    assert result["runs_started"] == 18 and result["runs_passed"] == 17
    assert [call[1] for call in calls][:3] == ["canary-a", "canary-b", "bugfix-r1-a"]
    assert all(call[3] == 1000 for call in calls)
    ledger = json.loads((tmp_path / "out" / "ledger.json").read_text())
    assert len(ledger["attempts"]) == 16
    assert {a["terminal"] for a in ledger["attempts"]} == {"completed"}
    assert ledger["attempts"][0]["resources"]["agent_input_tokens"] == 9
    assert ledger["route"] == {"mode": "testbed_local", "model": testbed.MODEL}
    summary = noise.summary(tmp_path / "out")
    assert summary["pairs"] == 8
    assert summary["pass_disagreements"] == 1
    assert summary["per_pair"]["bugfix-r1"]["total_tokens"] == [10, 10]
    assert summary["per_pair"]["bugfix-r1"]["uncached_input_tokens"] == [5, 5]
    features(tmp_path / "out")


def test_the_assignments_match_the_run_records(tmp_path, monkeypatch):
    fake_run(tmp_path, monkeypatch, {})
    config = tmp_path / "cohorts.json"
    cohort.run_cohort("aa_calibration", "auth-1", tmp_path / "out", cohorts_path=config)
    assignments = json.loads((tmp_path / "out" / "ledger" / "assignments.json").read_text())
    ledger = json.loads((tmp_path / "out" / "ledger.json").read_text())
    rubric = {a["task_id"]: a["rubric_sha256"] for a in assignments["tasks"]}
    assert sorted(rubric) == sorted({a["task_id"] for a in ledger["attempts"]})
    assert len(assignments["tasks"]) == 8


def test_a_failed_canary_stops_the_cohort(tmp_path, monkeypatch):
    calls, config = fake_run(tmp_path, monkeypatch, {"canary-b": "fail"})
    result = cohort.run_cohort("aa_calibration", "auth-1", tmp_path / "out", cohorts_path=config)
    assert result["stop_reason"] == "canary_failed"
    assert len(calls) == 2
    record = json.loads((tmp_path / "out" / "parsing-r2-b.run.json").read_text())
    assert record["unstarted_reason"] == "canary_failed"
    assert record["native"] is None


def test_an_incomplete_cohort_run_stops_the_cohort(tmp_path, monkeypatch):
    calls, config = fake_run(tmp_path, monkeypatch, {"feature-r1-a": "incomplete"})
    result = cohort.run_cohort("aa_calibration", "auth-1", tmp_path / "out", cohorts_path=config)
    assert result["stop_reason"] == "run_did_not_complete"
    assert calls[-1][1] == "feature-r1-a"
    # The incomplete run's check passed, but the run did not.
    assert result["runs_passed"] == len(calls) - 1
    features(tmp_path / "out")


@pytest.mark.parametrize(
    ("outcome", "terminal"),
    [
        ("usage_mismatch", "task_failure"),
        ("transport_failure", "task_failure"),
        ("budget", "cancelled"),
    ],
)
def test_a_run_without_clean_accounting_stops_the_cohort(tmp_path, monkeypatch, outcome, terminal):
    calls, config = fake_run(tmp_path, monkeypatch, {"bugfix-r1-b": outcome})
    result = cohort.run_cohort("aa_calibration", "auth-1", tmp_path / "out", cohorts_path=config)
    assert result["stop_reason"] == "run_did_not_complete"
    assert calls[-1][1] == "bugfix-r1-b"
    assert result["runs_passed"] == len(calls) - 1
    ledger = json.loads((tmp_path / "out" / "ledger.json").read_text())
    (row,) = [
        row
        for row in ledger["attempts"]
        if row["task_id"] == "bugfix-r1" and row["arm"] == "candidate"
    ]
    assert row["terminal"] == terminal
    features(tmp_path / "out")


def test_an_authorization_runs_once(tmp_path, monkeypatch):
    _, config = fake_run(tmp_path, monkeypatch, {})
    cohort.run_cohort("aa_calibration", "auth-1", tmp_path / "out", cohorts_path=config)
    with pytest.raises(FileExistsError):
        cohort.run_cohort("aa_calibration", "auth-1", tmp_path / "out2", cohorts_path=config)


def test_an_interrupt_leaves_every_record_and_the_ledger(tmp_path, monkeypatch):
    calls, config = fake_run(tmp_path, monkeypatch, {})
    real = testbed.run

    def interrupted(task, root, **kwargs):
        if kwargs["run_id"] == "bugfix-r1-b":
            raise KeyboardInterrupt
        return real(task, root, **kwargs)

    monkeypatch.setattr(testbed, "run", interrupted)
    with pytest.raises(KeyboardInterrupt):
        cohort.run_cohort("aa_calibration", "auth-1", tmp_path / "out", cohorts_path=config)
    assert len(list((tmp_path / "out").glob("*.run.json"))) == 18
    record = json.loads((tmp_path / "out" / "bugfix-r1-b.run.json").read_text())
    assert record["unstarted_reason"] == "interrupted"
    assert (tmp_path / "out" / "ledger.json").exists()


def test_an_infrastructure_error_stops_the_cohort(tmp_path, monkeypatch):
    calls, config = fake_run(tmp_path, monkeypatch, {})

    def broken(task, root, **kwargs):
        raise RuntimeError("the run network is not isolated")

    monkeypatch.setattr(testbed, "run", broken)
    result = cohort.run_cohort("aa_calibration", "auth-1", tmp_path / "out", cohorts_path=config)
    assert result["stop_reason"] == "infrastructure_failure"
    record = json.loads((tmp_path / "out" / "canary-a.run.json").read_text())
    assert "not isolated" in record["testbed"]["infrastructure_error"]


def raising_after_dispatch(monkeypatch, run_id, error):
    """A container run that reserves a model request and then raises."""
    real = testbed.run

    def run(task, root, **kwargs):
        result = real(task, root, **kwargs)
        if kwargs["run_id"] == run_id:
            raise error
        return result

    monkeypatch.setattr(testbed, "run", run)


@pytest.mark.parametrize(
    ("error", "terminal", "stop"),
    [
        (KeyboardInterrupt(), "cancelled", "interrupted"),
        (RuntimeError("x"), "cancelled", "infrastructure_failure"),
    ],
)
def test_a_run_that_raises_after_a_model_request_is_a_started_run(
    tmp_path, monkeypatch, error, terminal, stop
):
    calls, config = fake_run(tmp_path, monkeypatch, {})
    raising_after_dispatch(monkeypatch, "bugfix-r1-b", error)
    if isinstance(error, KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt):
            cohort.run_cohort("aa_calibration", "auth-1", tmp_path / "out", cohorts_path=config)
    else:
        result = cohort.run_cohort(
            "aa_calibration", "auth-1", tmp_path / "out", cohorts_path=config
        )
        assert result["stop_reason"] == stop
    record = json.loads((tmp_path / "out" / "bugfix-r1-b.run.json").read_text())
    assert record["unstarted_reason"] is None
    assert record["native"]["terminal"] == stop
    assert record["started_at_ms"] is not None
    assert record["request_transport"]["requests_reserved"] == 1
    ledger = json.loads((tmp_path / "out" / "ledger.json").read_text())
    (row,) = [
        row
        for row in ledger["attempts"]
        if row["task_id"] == "bugfix-r1" and row["arm"] == "candidate"
    ]
    assert row["terminal"] == terminal
    later = json.loads((tmp_path / "out" / "feature-r1-a.run.json").read_text())
    assert later["unstarted_reason"] == stop and later["native"] is None
    features(tmp_path / "out")


def test_every_run_starts_from_the_image_id_frozen_at_admission(tmp_path, monkeypatch):
    calls, config = fake_run(tmp_path, monkeypatch, {})
    images = []
    real = testbed.run
    monkeypatch.setattr(
        testbed,
        "run",
        lambda task, root, **kw: images.append(kw["image"]) or real(task, root, **kw),
    )
    cohort.run_cohort("aa_calibration", "auth-1", tmp_path / "out", cohorts_path=config)
    assert images == ["sha256:i"] * 18


def test_a_run_starts_only_when_its_whole_limit_fits_the_cohort_time(tmp_path, monkeypatch):
    needed = 100 + cohort.CHECK_SECONDS + cohort.SETUP_SECONDS
    calls, config = fake_run(tmp_path, monkeypatch, {})
    # The total is 1800 seconds, and each start check sees one more full run gone.
    clock = iter(range(0, 100_000, needed))
    monkeypatch.setattr(cohort.time, "monotonic", lambda: next(clock))
    result = cohort.run_cohort("aa_calibration", "auth-1", tmp_path / "out", cohorts_path=config)
    assert result["stop_reason"] == "wall_budget_exhausted"
    assert [call[2] for call in calls] == [100] * (1800 // needed - 1)
    record = json.loads((tmp_path / "out" / "parsing-r1-a.run.json").read_text())
    assert record["unstarted_reason"] == "wall_budget_exhausted"


def test_each_run_of_a_paid_cohort_adds_to_the_spend_ledger_of_its_route(tmp_path, monkeypatch):
    calls, config = fake_run(tmp_path, monkeypatch, {})
    paid = cohorts(route="openrouter", per_run_usd=1, max_total_usd=18, price_table_sha256=TABLE)
    config.write_text(json.dumps(paid))
    ledger = tmp_path / "ledger"
    ledger.mkdir()
    cohort.run_cohort(
        "aa_calibration", "auth-1", tmp_path / "out", cohorts_path=config, spend_ledger=ledger
    )
    spends = fake_run.spends
    model = "hippo-openrouter/deepseek/deepseek-v4.1-flash-1214"
    assert len(spends) == 18
    # The test bed run counts the ledger, so the cohort and probe-route share one total.
    assert set(spends) == {("openrouter", testbed.Spend(1, 18, ledger))}
    run = json.loads((tmp_path / "out" / "canary-a.run.json").read_text())
    assert run["route"] == {"mode": "testbed_openrouter", "model": model}
    assert run["request_transport"]["settled_tokens"] == 10


def test_a_paid_cohort_refuses_another_model(tmp_path, monkeypatch):
    calls, config = fake_run(tmp_path, monkeypatch, {})
    paid = cohorts(route="anthropic", per_run_usd=1, max_total_usd=18, price_table_sha256=TABLE)
    config.write_text(json.dumps(paid))
    with pytest.raises(ValueError, match="pinned model"):
        cohort.run_cohort(
            "aa_calibration", "auth-1", tmp_path / "out", cohorts_path=config, model="omlx/m"
        )
    assert calls == []


def test_spent_counts_settlements_and_unsettled_reservations():
    journal = [
        {"event": "request_reserved", "request": 1, "reserved_usd_nanos": 50},
        {"event": "request_settled", "request": 1, "cost": {"usd_nanos": 20}},
        {"event": "request_reserved", "request": 2, "reserved_usd_nanos": 40},
        {"event": "stopped", "reason": "client_disconnected"},
    ]
    assert spend.spent(journal) == 60
    assert spend.spent([{"event": "opened"}]) == 0
