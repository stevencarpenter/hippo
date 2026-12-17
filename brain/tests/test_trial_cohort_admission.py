"""Cohort admission with authored inputs. No reservation, native client, listener or inference."""

import copy
import json
import os
import random
import shutil
import subprocess
import tracemalloc
import unicodedata
from pathlib import Path

import httpx
import pytest

from hippo_brain.bench import agent_benefit_inputs as inputs
from hippo_brain.bench import agent_benefit_trial as trial
from hippo_brain.bench.agent_benefit_budget import BudgetError, BudgetPolicy, RequestBudget
from hippo_brain.bench.agent_benefit_study import (
    cohort_budget,
    load_cohorts,
    load_contract,
    load_fixture_manifest,
)
from hippo_brain.bench.agent_benefit_transport import ResponsesRelay
from hippo_brain.bench.agent_benefit_trial_relay import validate_fixture_transport
from tests.test_agent_benefit_transport import Chunks, completed, frame, payload, post

REPO = Path(__file__).parents[2]
SHIPPED = REPO / "config/agent-benefit-cohorts-v1.json"
TASKS = ("family-1", "family-2", "family-3", "family-4")
ROUTE_MODEL = "route-model"
"""The model a cohort route declares. It differs from the contract model."""
CAPPED = BudgetPolicy("a" * 64, "b" * 64, "fixture-model", 18, 2_000_000, 3600, 100_000, 111_111)
HEADER = "[permissions.trial.filesystem]\n"
HEADS: dict[str, str] = {}


@pytest.fixture(autouse=True)
def isolate_paths(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / "data"))


HISTORY = (
    ".pi/agent/sessions",
    ".claude/projects",
    ".codex",
    ".local/share/hippo",
    ".zsh_history",
    ".bash_history",
)


def aa_schedule(orders=None):
    """Each task runs slot order a-b in repetition 1 and b-a in repetition 2 unless `orders` says."""
    schedule = [
        {"run_id": "canary-a", "phase": "canary", "task_id": "canary", "slot": "a"},
        {"run_id": "canary-b", "phase": "canary", "task_id": "canary", "slot": "b"},
    ]
    for repetition in (1, 2):
        for task in TASKS:
            for slot in (orders or {}).get(task, ("ab", "ba"))[repetition - 1]:
                schedule.append(
                    {
                        "run_id": f"{task}-r{repetition}-{slot}",
                        "phase": "cohort",
                        "task_id": task,
                        "slot": slot,
                    }
                )
    return schedule


def approved_cohorts(tmp_path, **changes):
    raw = json.loads(SHIPPED.read_text())
    raw["cohorts"]["aa_calibration"].update(
        {
            "authorization": "HIPO-84-aa-test",
            "approval_status": "approved",
            "per_run_seconds": 200,
            "per_run_tokens": 111_111,
            "total_seconds": 3600,
            "max_total_tokens": 2_000_000,
            **changes,
        }
    )
    path = tmp_path / f"cohorts-{len(list(tmp_path.glob('cohorts-*')))}.json"
    path.write_text(json.dumps(raw))
    return load_cohorts(path)


@pytest.fixture
def aa_trial(tmp_path, monkeypatch):
    home = tmp_path / "home"
    contract = load_contract(REPO / "config/agent-benefit-v2.json")
    codex = str(tmp_path / "never-executed-codex")

    def version(spec, timeout=trial.CODEX_VERSION_SECONDS):
        assert spec["codex"] == codex
        return "codex-cli " + contract["codex_version"]

    def git(repo, *args, **kwargs):
        assert repo.name == "repo"
        return {
            ("rev-parse", "HEAD"): (HEADS.get(repo.parent.name, "authored-head") + "\n").encode(),
            ("status", "--porcelain=v1", "--untracked-files=all"): b"",
            ("remote",): b"",
            ("status", "--porcelain=v1", "--ignored=matching", "--untracked-files=all"): b"",
            ("rev-parse", "--show-toplevel"): (os.path.realpath(repo) + "\n").encode(),
        }[args]

    monkeypatch.setattr(trial, "codex_version", version)
    monkeypatch.setattr(trial, "git", git)
    monkeypatch.setattr(trial, "_hardened_git", git)
    monkeypatch.setattr(
        trial, "create_directory", lambda *args: pytest.fail("reservation must not be attempted")
    )
    monkeypatch.setattr(
        trial, "run_arm", lambda *args: pytest.fail("native launch must not be attempted")
    )
    manifest = tmp_path / "fixtures/manifest.json"
    manifest.parent.mkdir()
    manifest.write_text(json.dumps({"authored": True, "tasks": ["canary", *TASKS]}))
    spec = {
        "kind": "aa_calibration",
        "contract_hash": trial.digest(contract),
        "codex": codex,
        "schedule": aa_schedule(),
        "arms": {},
        "fixture_manifest": str(manifest),
        "external_hashes": {str(manifest): trial.file_hash(manifest)},
        "request_transport": {
            "version": "fixture-request-transport-v1",
            "mode": "fixture",
            "model": ROUTE_MODEL,
            "upstream": "http://127.0.0.1:1/responses",
            "request_token_bound": 100_000,
            "bound_evidence_hash": "f" * 64,
        },
    }
    for entry in spec["schedule"]:
        root = tmp_path / "runs" / entry["run_id"]
        for folder in ("repo/.git", "codex-home", "withheld"):
            (root / folder).mkdir(parents=True)
        (root / "request-transport").mkdir(mode=0o700)
        (root / "withheld/read.txt").write_text("authored sentinel\n")
        task = f"Fix the authored {entry['task_id']} fixture."
        (root / "original-task.txt").write_text(task)
        (root / "prompt.txt").write_text(task)
        private = [root / "withheld", root / "request-transport"]
        denied = [home / relative for relative in HISTORY] + private
        (root / "codex-home/config.toml").write_text(
            f"model = {json.dumps(ROUTE_MODEL)}\n"
            f"model_reasoning_effort = {json.dumps(contract['effort'])}\n"
            'approval_policy = "never"\ndefault_permissions = "trial"\n'
            "[features]\napps = false\nmulti_agent = false\nmulti_agent_v2 = false\n"
            "[agents]\nenabled = false\n"
            "[permissions.trial.filesystem]\n"
            + "".join(f'{json.dumps(str(path))} = "deny"\n' for path in denied)
        )
        spec["arms"][entry["run_id"]] = {
            "root": str(root),
            "head": "authored-head",
            "required_denials": [str(path) for path in private],
            "read_probes": [str(root / "withheld/read.txt")],
            "write_probes": [str(root / "withheld/write.txt")],
        }
        rebind(spec, entry["run_id"])
    return spec, contract, approved_cohorts(tmp_path)


def rebind(spec, run_id):
    definition = spec["arms"][run_id]
    root = Path(definition["root"])
    names = {
        "prompt.txt",
        "original-task.txt",
        "codex-home/config.toml",
        *definition.get("hashes", {}),
    }
    definition["hashes"] = {name: trial.file_hash(root / name) for name in names}


def edit_config(spec, run_id, change):
    path = Path(spec["arms"][run_id]["root"]) / "codex-home/config.toml"
    path.write_text(change(path.read_text()))
    rebind(spec, run_id)


def refused(spec, contract, cohorts, reason):
    with pytest.raises(ValueError, match=reason):
        trial.verify(spec, contract, cohorts)
    assert not trial.hippo_bench_root().exists()


@pytest.mark.parametrize("line", ["codex-cli 0.0.0-runtime\n", "codex-cli 99.1.0 (local build)"])
def test_cohort_admits_the_installed_codex_build_instead_of_the_contract_pin(
    aa_trial, monkeypatch, line
):
    spec, contract, cohorts = aa_trial
    assert line.strip() != "codex-cli " + contract["codex_version"]
    monkeypatch.setattr(trial, "codex_version", lambda spec, timeout=None: line.strip())
    assert trial.verify(spec, contract, cohorts) == line.strip()


@pytest.mark.parametrize(
    "line",
    [
        "",
        "codex-cli",
        "codex-cli \n",
        "codex 1.0.0",
        "Codex-CLI 1.0.0",
        "codex-cli 1.0.0\nextra",
        "codex-cli 1.0.0\rextra",
        "codex-cli 1.0.0\u2028extra",
    ],
)
def test_cohort_refuses_a_malformed_codex_version_line(aa_trial, monkeypatch, line):
    spec, contract, cohorts = aa_trial
    monkeypatch.setattr(trial, "codex_version", lambda spec, timeout=None: line.strip())
    refused(spec, contract, cohorts, "Codex --version must print one line")


@pytest.mark.parametrize("executable", ["codex", "bin/codex", "/opt/../opt/codex", "/opt//codex"])
def test_cohort_refuses_a_codex_executable_that_is_not_a_normalized_absolute_path(
    aa_trial, executable
):
    """Expected: the probe and the dispatch cannot resolve different executables by PATH."""
    spec, contract, cohorts = aa_trial
    spec["codex"] = executable
    refused(spec, contract, cohorts, "a cohort Codex executable must be a normalized absolute path")


def test_authored_aa_spec_with_approved_limits_is_admitted(aa_trial):
    spec, contract, cohorts = aa_trial
    before = copy.deepcopy(spec)
    trial.verify(spec, contract, cohorts)
    assert spec == before
    route = validate_fixture_transport(
        spec, contract, cohort_budget(cohorts, contract, "aa_calibration")
    )
    assert (route.policy.max_runs, route.policy.max_tokens, route.policy.max_seconds) == (
        18,
        2_000_000,
        3600,
    )
    assert route.policy.max_run_tokens == 111_111
    assert not trial.hippo_bench_root().exists()


def test_shipped_cohort_file_approves_only_the_aa_entry(aa_trial):
    """Expected: the owner approval of 2026-12-17 for the local route, with per-run limits
    that fit the approved totals, and a feature trial that still needs its own approval."""
    _, contract, _ = aa_trial
    shipped = load_cohorts(SHIPPED)
    entry = shipped["cohorts"]["aa_calibration"]
    assert (entry["approval_status"], entry["authorization"]) == (
        "approved",
        "hipo84-aa-20261217-1",
    )
    budget = cohort_budget(shipped, contract, "aa_calibration")
    assert (budget.max_runs, budget.total_seconds, budget.max_total_tokens) == (
        18,
        21_600,
        150_994_944,
    )
    assert (budget.per_run_seconds, budget.per_run_tokens) == (1200, 8_388_608)
    assert budget.max_runs * budget.per_run_tokens <= budget.max_total_tokens
    with pytest.raises(ValueError, match="requires owner approval"):
        cohort_budget(shipped, contract, "feature_trial")


def test_loader_refuses_another_cohort_contract_version(tmp_path):
    path = tmp_path / "cohorts.json"
    path.write_text(json.dumps({**json.loads(SHIPPED.read_text()), "version": "v0"}))
    with pytest.raises(ValueError, match="unsupported cohort contract"):
        load_cohorts(path)


@pytest.mark.parametrize(
    "changes,reason",
    [
        ({"approval_status": "pending"}, "requires owner approval"),
        ({"max_runs": 19}, "canaries plus the balanced schedule"),
        ({"per_run_seconds": 201}, "per-run seconds exceed the cohort total"),
        ({"per_run_tokens": 111_112}, "per-run tokens exceed the cohort total"),
        ({"per_run_seconds": None}, "invalid cohort limit: per_run_seconds"),
        ({"max_retries": 1}, "admits no retries"),
        ({"max_retries": False}, "admits no retries"),
        ({"adjudication_ms": 1}, "admits no adjudication time"),
        ({"authorization": None}, "requires an authorization id"),
        ({"authorization": "../escape"}, "requires an authorization id"),
    ],
)
def test_cohort_limits_that_are_not_approved_or_do_not_fit_are_refused(
    aa_trial, tmp_path, changes, reason
):
    spec, contract, _ = aa_trial
    refused(spec, contract, approved_cohorts(tmp_path, **changes), reason)


def test_unknown_cohort_is_refused(aa_trial):
    spec, contract, cohorts = aa_trial
    del cohorts["cohorts"]["aa_calibration"]
    refused(spec, contract, cohorts, "unknown cohort")


def test_unknown_study_kind_is_refused(aa_trial):
    spec, contract, cohorts = aa_trial
    spec["kind"] = "feature_trial"
    refused(spec, contract, cohorts, "unknown study kind")


def test_limits_for_another_base_contract_are_refused(aa_trial):
    spec, contract, cohorts = aa_trial
    cohorts["base_contract_sha256"] = "0" * 64
    refused(spec, contract, cohorts, "name another study contract")


def test_seventeen_entries_are_refused(aa_trial):
    spec, contract, cohorts = aa_trial
    del spec["arms"][spec["schedule"].pop()["run_id"]]
    refused(spec, contract, cohorts, "schedule must list every budgeted run")


def test_nineteen_entries_are_refused(aa_trial):
    spec, contract, cohorts = aa_trial
    spec["schedule"].append(
        {"run_id": "extra", "phase": "cohort", "task_id": "family-1", "slot": "a"}
    )
    spec["arms"]["extra"] = copy.deepcopy(spec["arms"]["family-1-r1-a"])
    refused(spec, contract, cohorts, "schedule must list every budgeted run")


def test_unbalanced_schedule_is_refused(aa_trial):
    spec, contract, cohorts = aa_trial
    spec["schedule"][3]["slot"] = "a"
    refused(spec, contract, cohorts, "unbalanced cohort schedule")


def test_cohort_run_before_a_canary_is_refused(aa_trial):
    spec, contract, cohorts = aa_trial
    spec["schedule"][1], spec["schedule"][2] = spec["schedule"][2], spec["schedule"][1]
    refused(spec, contract, cohorts, "canaries must run first")


def test_repeated_run_is_refused(aa_trial):
    spec, contract, cohorts = aa_trial
    del spec["arms"][spec["schedule"][-1]["run_id"]]
    spec["schedule"][-1]["run_id"] = spec["schedule"][-2]["run_id"]
    refused(spec, contract, cohorts, "schedule repeats a run")


def test_run_ids_that_differ_only_in_letter_case_are_refused(aa_trial):
    """A case-insensitive volume would give both runs one record file."""
    spec, contract, cohorts = aa_trial
    spec["arms"]["FAMILY-1-R1-A"] = spec["arms"].pop("family-1-r1-b")
    spec["schedule"][3]["run_id"] = "FAMILY-1-R1-A"
    refused(spec, contract, cohorts, "run ids must differ in more than letter case")


def test_unknown_slot_is_refused(aa_trial):
    spec, contract, cohorts = aa_trial
    spec["schedule"][0]["slot"] = "treatment"
    refused(spec, contract, cohorts, "unknown schedule slot")


def test_a_run_named_like_a_guided_arm_keeps_its_slot_recipe(aa_trial):
    spec, contract, cohorts = aa_trial
    spec["arms"]["treatment"] = spec["arms"].pop("family-1-r1-a")
    spec["schedule"][2]["run_id"] = "treatment"
    trial.verify(spec, contract, cohorts)


def test_ordinary_settings_must_match_across_tasks(aa_trial):
    spec, contract, cohorts = aa_trial
    for entry in spec["schedule"]:
        if entry["task_id"] == "family-4":
            edit_config(spec, entry["run_id"], lambda text: 'model_verbosity = "low"\n' + text)
    refused(spec, contract, cohorts, "unequal ordinary model/tool settings")


def test_schedule_must_name_the_run_roots(aa_trial):
    spec, contract, cohorts = aa_trial
    spec["arms"]["renamed"] = spec["arms"].pop("canary-a")
    refused(spec, contract, cohorts, "schedule must name each run root")


def test_slot_with_a_hippo_server_is_refused(aa_trial):
    spec, contract, cohorts = aa_trial
    server = "[mcp_servers.hippo]\nrequired = true\n" + trial.readonly_tool_approvals()
    for entry in spec["schedule"]:
        if entry["slot"] == "b":
            edit_config(spec, entry["run_id"], lambda text: text + server)
    refused(spec, contract, cohorts, "outside the cohort configuration shape")


def test_prompt_that_differs_from_the_original_task_by_one_byte_is_refused(aa_trial):
    spec, contract, cohorts = aa_trial
    prompt = Path(spec["arms"]["family-2-r1-b"]["root"]) / "prompt.txt"
    prompt.write_bytes(prompt.read_bytes() + b" ")
    rebind(spec, "family-2-r1-b")
    refused(spec, contract, cohorts, "prompt must equal the original task")


@pytest.mark.parametrize("key", ["source_proof", "original_project"])
def test_guided_source_fields_are_refused(aa_trial, key):
    spec, contract, cohorts = aa_trial
    spec[key] = {"verified": True, "memory_predates_task": True}
    refused(spec, contract, cohorts, "cannot carry guided source fields")


@pytest.mark.parametrize("case", ["missing", "not hashed", "not authored", "string authored"])
def test_missing_or_non_authored_fixture_manifest_is_refused(aa_trial, case):
    spec, contract, cohorts = aa_trial
    manifest = Path(spec["fixture_manifest"])
    if case == "missing":
        del spec["fixture_manifest"]
    elif case == "not hashed":
        spec["external_hashes"] = {}
    else:
        manifest.write_text(json.dumps({"authored": False if case == "not authored" else "true"}))
        spec["external_hashes"][str(manifest)] = trial.file_hash(manifest)
    refused(spec, contract, cohorts, "hashed authored fixture manifest")


def test_unequal_slot_configurations_are_refused(aa_trial):
    spec, contract, cohorts = aa_trial
    header = "[permissions.trial.filesystem]\n"
    edit_config(
        spec,
        "family-3-r2-b",
        lambda text: text.replace(header, header + '"/authored/extra" = "deny"\n'),
    )
    refused(spec, contract, cohorts, "unequal slot configurations")


@pytest.mark.parametrize(
    "change,reason",
    [
        (lambda text: text.replace("apps = false", "apps = true"), "apps/delegation"),
        (lambda text: text.replace("/.zsh_history", "/.other"), "missing host history denial"),
        (
            lambda text: text.replace(
                "model_reasoning_effort = ",
                'model_reasoning_effort = "changed"\nmodel_verbosity = ',
            ),
            "changed model/effort",
        ),
    ],
)
def test_existing_isolation_checks_apply_to_every_run(aa_trial, change, reason):
    spec, contract, cohorts = aa_trial
    edit_config(spec, "canary-b", change)
    refused(spec, contract, cohorts, reason)


def test_missing_transport_is_refused(aa_trial):
    spec, contract, cohorts = aa_trial
    del spec["request_transport"]
    refused(spec, contract, cohorts, "requires a request transport")


@pytest.mark.parametrize(
    "field,value",
    [("mode", "chatgpt_oauth"), ("mode", "oauth"), ("request_token_bound", 111_112)],
)
def test_transport_outside_the_fixture_route_or_run_cap_is_refused(aa_trial, field, value):
    spec, contract, cohorts = aa_trial
    spec["request_transport"][field] = value
    refused(spec, contract, cohorts, "invalid trial request transport")


def test_admitted_aa_spec_cannot_launch(aa_trial, tmp_path):
    spec, contract, cohorts = aa_trial
    trial.verify(spec, contract, cohorts)
    with pytest.raises(ValueError, match="cohort launch is not available"):
        trial.run_pair(spec, contract, tmp_path / "out")
    assert not trial.hippo_bench_root().exists()
    assert not (tmp_path / "out").exists()


def test_cli_admits_an_aa_spec_with_its_cohort_file(aa_trial, tmp_path, monkeypatch, capsys):
    spec, contract, cohorts = aa_trial
    (tmp_path / "spec.json").write_text(json.dumps(spec))
    (tmp_path / "cohorts.json").write_text(json.dumps(cohorts))
    monkeypatch.setattr(trial.os, "umask", lambda mask: 0)
    monkeypatch.setattr(
        "sys.argv",
        [
            "trial",
            str(tmp_path / "spec.json"),
            "--contract",
            str(REPO / "config/agent-benefit-v2.json"),
            "--cohorts",
            str(tmp_path / "cohorts.json"),
        ],
    )
    trial.main()
    assert json.loads(capsys.readouterr().out)["verified_inputs"] is True
    assert not trial.hippo_bench_root().exists()


def test_reservation_path_is_keyed_by_the_authorization_id(aa_trial, tmp_path):
    _, contract, cohorts = aa_trial
    first = cohort_budget(cohorts, contract, "aa_calibration")
    changed = cohort_budget(
        approved_cohorts(tmp_path, per_run_seconds=100), contract, "aa_calibration"
    )
    expected = (
        trial.hippo_bench_root() / "agent-benefit" / "authorization-HIPO-84-aa-test" / "reservation"
    )
    assert trial.cohort_reservation(first) == trial.cohort_reservation(changed) == expected
    assert not trial.hippo_bench_root().exists()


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


def write_manifest(spec, text):
    manifest = Path(spec["fixture_manifest"])
    manifest.write_text(text)
    spec["external_hashes"][str(manifest)] = trial.file_hash(manifest)


@pytest.mark.parametrize(
    "run_id,admitted",
    [
        ("../../escape", False),
        ("", False),
        ("a b\n", False),
        ("run 18!", False),
        ("r" * 129, False),
        ("run:18", True),
        ("r" * 128, True),
    ],
)
def test_run_ids_follow_the_budget_run_identity(aa_trial, tmp_path, run_id, admitted):
    spec, contract, cohorts = aa_trial
    budget = RequestBudget(tmp_path / "budget", CAPPED)
    try:
        budget.start_run(run_id)
        assert admitted
    except BudgetError as error:
        assert not admitted and str(error) == "invalid_run_identity"
    spec["arms"][run_id] = spec["arms"].pop("family-1-r1-a")
    spec["schedule"][2]["run_id"] = run_id
    if admitted:
        trial.verify(spec, contract, cohorts)
    else:
        refused(spec, contract, cohorts, "run id is not a budget run identity")


@pytest.mark.parametrize("field", ["run_id", "phase", "task_id", "slot"])
@pytest.mark.parametrize("value", [None, 7, ["family-1"], {"t": 1}])
def test_schedule_entry_fields_must_be_strings(aa_trial, field, value):
    spec, contract, cohorts = aa_trial
    spec["schedule"][5][field] = value
    refused(spec, contract, cohorts, "schedule entry fields must be strings")


@pytest.mark.parametrize("entry", [None, [], "family-1", {"run_id": "x"}])
def test_a_schedule_entry_that_is_not_one_run_is_refused(aa_trial, entry):
    spec, contract, cohorts = aa_trial
    spec["schedule"][0] = entry
    refused(spec, contract, cohorts, "invalid schedule entry")


@pytest.mark.parametrize("schedule", ["missing", {}, None])
def test_a_spec_without_a_schedule_list_is_refused(aa_trial, schedule):
    spec, contract, cohorts = aa_trial
    if schedule == "missing":
        del spec["schedule"]
    else:
        spec["schedule"] = schedule
    refused(spec, contract, cohorts, "schedule must list every budgeted run")


@pytest.mark.parametrize(
    "tasks",
    [
        ["unrelated"],
        TASKS,
        ["canary", *TASKS, "family-5"],
        ["canary", *TASKS, "family-1"],
        ["canary", *TASKS[:3], 4],
        "canary",
        None,
    ],
)
def test_fixture_manifest_must_list_exactly_the_scheduled_tasks(aa_trial, tasks):
    spec, contract, cohorts = aa_trial
    manifest = {"authored": True}
    if tasks is not None:
        manifest["tasks"] = tasks
    write_manifest(spec, json.dumps(manifest))
    refused(spec, contract, cohorts, "fixture manifest must list|each task once")


@pytest.mark.parametrize(
    "text,reason",
    [
        ("[]", "hashed authored fixture manifest"),
        ('[{"authored": true}]', "hashed authored fixture manifest"),
        ("[" * 200_000, "JSON nests too deeply"),
        ("not json", "Expecting value"),
    ],
)
def test_a_fixture_manifest_that_is_not_an_object_is_refused(aa_trial, text, reason):
    spec, contract, cohorts = aa_trial
    write_manifest(spec, text)
    refused(spec, contract, cohorts, reason)


@pytest.mark.parametrize("text", ["", " \n\t", "　\n"])
@pytest.mark.parametrize("runs", ["one run", "every run"])
def test_a_blank_task_and_prompt_are_refused(aa_trial, text, runs):
    spec, contract, cohorts = aa_trial
    for run in ["family-1-r1-a"] if runs == "one run" else list(spec["arms"]):
        root = Path(spec["arms"][run]["root"])
        for name in ("prompt.txt", "original-task.txt"):
            (root / name).write_text(text)
        rebind(spec, run)
    refused(spec, contract, cohorts, "original task must not be blank")


@pytest.mark.parametrize(
    "text,admitted",
    [
        ("\ufeff", False),
        ("\ufeff\n", False),
        ("\u200b\n", False),
        ("\x00", False),
        ("\u2060 \n", False),
        ("\u00ad\u034f\ufe0f", False),
        ("\U000e0041\U000e0020", False),
        ("\u3164\u115f\u1160\uffa0", False),
        ("\u2800\n", False),
        ("\ue000", False),
        ("\ufeff?", True),
        ("\u4fee", True),
        ("e\u0301", True),
    ],
)
def test_an_original_task_needs_one_visible_character(aa_trial, text, admitted):
    spec, contract, cohorts = aa_trial
    for run in runs_of(spec, "family-1"):
        root = Path(spec["arms"][run]["root"])
        for name in ("prompt.txt", "original-task.txt"):
            (root / name).write_text(text)
        rebind(spec, run)
    if admitted:
        trial.verify(spec, contract, cohorts)
    else:
        refused(spec, contract, cohorts, "original task must not be blank")


@pytest.mark.parametrize(
    "text,reason",
    [
        ("[]", "unsupported cohort contract"),
        ("[" * 200_000, "JSON nests too deeply"),
        (json.dumps({"version": "agent-benefit-cohorts-v1"}), "cohort contract requires cohorts"),
    ],
)
def test_a_cohort_file_that_is_not_a_cohort_object_is_refused(tmp_path, text, reason):
    path = tmp_path / "cohorts.json"
    path.write_text(text)
    with pytest.raises(ValueError, match=reason):
        load_cohorts(path)
    assert not trial.hippo_bench_root().exists()


def test_cohort_limits_without_a_base_contract_digest_are_refused(aa_trial, tmp_path):
    spec, contract, cohorts = aa_trial
    del cohorts["base_contract_sha256"]
    refused(spec, contract, cohorts, "name another study contract")
    path = tmp_path / "no-base.json"
    path.write_text(json.dumps(cohorts))
    refused(spec, contract, load_cohorts(path), "name another study contract")


@pytest.mark.parametrize("cohorts", [None, [], {"cohorts": []}])
def test_a_cohort_spec_without_cohort_limits_is_refused(aa_trial, cohorts):
    spec, contract, _ = aa_trial
    refused(spec, contract, cohorts, "cohort contract requires cohorts")


def test_cli_refuses_a_cohort_file_that_is_a_list(aa_trial, tmp_path, monkeypatch):
    spec, _, _ = aa_trial
    (tmp_path / "spec.json").write_text(json.dumps(spec))
    (tmp_path / "cohorts.json").write_text("[]")
    monkeypatch.setattr(trial.os, "umask", lambda mask: 0)
    monkeypatch.setattr(
        "sys.argv",
        [
            "trial",
            str(tmp_path / "spec.json"),
            "--contract",
            str(REPO / "config/agent-benefit-v2.json"),
            "--cohorts",
            str(tmp_path / "cohorts.json"),
        ],
    )
    with pytest.raises(ValueError, match="unsupported cohort contract"):
        trial.main()
    assert not trial.hippo_bench_root().exists()


def test_load_fixture_manifest_returns_the_task_set(tmp_path):
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps({"authored": True, "tasks": ["b", "a"]}))
    assert load_fixture_manifest(path, trial.file_hash(path)) == {"a", "b"}


@pytest.mark.parametrize(
    "orders,reason",
    [
        ({task: ("ab", "ab") for task in TASKS}, "each slot must run first equally often"),
        ({"family-3": ("ba", "ba")}, "each slot must run first equally often"),
    ],
)
def test_slot_order_must_be_counterbalanced_within_each_task(aa_trial, orders, reason):
    spec, contract, cohorts = aa_trial
    spec["schedule"] = aa_schedule(orders)
    refused(spec, contract, cohorts, reason)


def test_a_block_that_repeats_a_slot_is_refused(aa_trial):
    spec, contract, cohorts = aa_trial
    slots = iter("aabb")
    for entry in spec["schedule"]:
        if entry["task_id"] == "family-1":
            entry["slot"] = next(slots)
    refused(spec, contract, cohorts, "each block of a task must run every slot once")


def test_counterbalanced_orders_may_differ_by_task_and_blocks_need_not_be_adjacent(aa_trial):
    spec, contract, cohorts = aa_trial
    spec["schedule"] = aa_schedule({"family-2": ("ba", "ab"), "family-4": ("ba", "ab")})
    assert [entry["slot"] for entry in spec["schedule"] if entry["task_id"] == "family-2"] == [
        "b",
        "a",
        "a",
        "b",
    ]
    trial.verify(spec, contract, cohorts)


def test_repetitions_that_cannot_divide_among_slot_orders_are_refused(aa_trial, tmp_path):
    spec, contract, _ = aa_trial
    cohorts = approved_cohorts(
        tmp_path, repetitions=3, max_runs=26, per_run_seconds=138, per_run_tokens=76_923
    )
    refused(spec, contract, cohorts, "repetitions must divide evenly among slot orders")


def runs_of(spec, task):
    return [entry["run_id"] for entry in spec["schedule"] if entry["task_id"] == task]


def freeze_file(spec, run_id, name, text):
    path = Path(spec["arms"][run_id]["root"]) / name
    path.write_text(text)
    spec["arms"][run_id]["hashes"][name] = trial.file_hash(path)


@pytest.mark.parametrize("shared", ["one task", "every run"])
def test_runs_that_share_a_root_are_refused(aa_trial, shared):
    spec, contract, cohorts = aa_trial
    runs = runs_of(spec, "family-1") if shared == "one task" else list(spec["arms"])
    for run in runs:
        spec["arms"][run] = copy.deepcopy(spec["arms"][runs[0]])
    refused(spec, contract, cohorts, "runs must not share or nest roots")


def test_a_root_inside_another_run_root_is_refused(aa_trial):
    spec, contract, cohorts = aa_trial
    outer = spec["arms"]["family-1-r1-a"]["root"]
    spec["arms"]["family-2-r1-a"]["root"] = outer + "/withheld"
    refused(spec, contract, cohorts, "runs must not share or nest roots")


@pytest.mark.parametrize("where", ["same directory", "ancestor"])
def test_a_root_that_reaches_another_run_root_through_an_alias_is_refused(
    aa_trial, monkeypatch, where
):
    """A symbolic link that path resolution keeps as written stands in for any alias spelling."""
    spec, contract, cohorts = aa_trial
    real = Path(spec["arms"]["canary-a"]["root"])
    alias = real.parent / "alias"
    alias.symlink_to(real, target_is_directory=True)
    resolve = os.path.realpath

    def keep_alias(path, **kwargs):
        text = os.fspath(path)
        return text if text.startswith(str(alias)) else resolve(path, **kwargs)

    monkeypatch.setattr(os.path, "realpath", keep_alias)
    spec["arms"]["canary-b"]["root"] = str(
        alias if where == "same directory" else alias / "withheld"
    )
    refused(spec, contract, cohorts, "runs must not share or nest roots")


@pytest.mark.parametrize("form", ["case", "firmlink", "unicode normalization"])
def test_another_spelling_of_a_run_root_is_refused(aa_trial, form):
    spec, contract, cohorts = aa_trial
    real = Path(spec["arms"]["canary-a"]["root"])
    if form == "unicode normalization":
        real = real.rename(real.parent / unicodedata.normalize("NFC", "canary-\u00e9"))
        spec["arms"]["canary-a"]["root"] = str(real)
    alias, reason = {
        "case": (str(real.parent / "CANARY-A"), "the filesystem is case-sensitive"),
        "firmlink": ("/System/Volumes/Data" + str(real), "the host has no data-volume firmlink"),
        "unicode normalization": (
            str(real.parent / unicodedata.normalize("NFD", "canary-\u00e9")),
            "the filesystem keeps NFC and NFD names distinct",
        ),
    }[form]
    if not (os.path.exists(alias) and os.path.samefile(alias, real)):
        pytest.skip(reason)
    if str(Path(alias).resolve()) != alias:
        pytest.skip("path resolution rewrites this spelling, so the resolved-path rule refuses it")
    spec["arms"]["canary-b"]["root"] = alias
    refused(spec, contract, cohorts, "runs must not share or nest roots")


@pytest.mark.parametrize(
    "name,target",
    [
        ("repo", "another run"),
        ("codex-home", "another run"),
        ("repo", "own root"),
        ("codex-home", "own root"),
        ("repo", "a file"),
    ],
)
def test_repo_and_codex_home_must_be_directories_inside_their_run_root(aa_trial, name, target):
    spec, contract, cohorts = aa_trial
    root = Path(spec["arms"]["canary-b"]["root"])
    (root / name).rename(root / "moved")
    if target == "another run":
        (root / name).symlink_to(Path(spec["arms"]["canary-a"]["root"]) / name)
    elif target == "own root":
        (root / name).symlink_to(".")
    else:
        (root / name).write_text("not a directory\n")
    refused(
        spec, contract, cohorts, "repo and codex-home must be directories inside their run root"
    )


def test_repo_linked_to_a_directory_inside_its_own_root_is_refused(aa_trial):
    """The dispatch check compares the identity of `repo` itself, so it must not be a link."""
    spec, contract, cohorts = aa_trial
    root = Path(spec["arms"]["canary-b"]["root"])
    (root / "repo").rename(root / "source")
    (root / "repo").symlink_to(root / "source", target_is_directory=True)
    refused(spec, contract, cohorts, "a cohort repo must be a directory, not a symbolic link")


@pytest.mark.parametrize(
    "first,second",
    [
        ("true", "1"),
        ("false", "0"),
        ("1", "1.0"),
        ("0.0", "-0.0"),
        ("[1]", "[true]"),
        ("1979-05-27T07:32:00Z", "1979-05-27T00:32:00-07:00"),
        ("1979-05-27T07:32:00", "1979-05-27T07:32:00Z"),
        ("1979-05-27", "1979-05-27T00:00:00"),
    ],
)
@pytest.mark.parametrize(
    "where,reason",
    [
        ("one task", "unequal slot configurations"),
        ("across tasks", "unequal ordinary model/tool settings"),
    ],
)
def test_config_values_of_another_toml_type_or_value_are_refused(
    aa_trial, first, second, where, reason
):
    spec, contract, cohorts = aa_trial
    for entry in spec["schedule"]:
        if where == "one task" and entry["task_id"] == "family-1":
            value = first if entry["slot"] == "a" else second
            line = f"[permissions.trial.network]\nenabled = {value}\n"
            edit_config(spec, entry["run_id"], lambda text, line=line: text + line)
        elif where == "across tasks":
            value = first if entry["task_id"] == "family-1" else second
            line = f"model_verbosity = {value}\n"
            edit_config(spec, entry["run_id"], lambda text, line=line: line + text)
    refused(spec, contract, cohorts, reason)


@pytest.mark.parametrize(
    "first,second",
    [("1979-05-27T07:32:00Z", "1979-05-27T07:32:00+00:00"), ("nan", "nan"), ("16", "0x10")],
)
def test_config_values_of_one_toml_type_and_value_are_admitted(aa_trial, first, second):
    spec, contract, cohorts = aa_trial
    for entry in spec["schedule"]:
        value = first if entry["slot"] == "a" else second
        edit_config(
            spec, entry["run_id"], lambda text, value=value: f"model_verbosity = {value}\n" + text
        )
    trial.verify(spec, contract, cohorts)


@pytest.mark.parametrize("form", ["relative", "dot segment", "trailing slash", "not a string"])
def test_a_root_that_is_not_an_absolute_resolved_path_is_refused(aa_trial, form, monkeypatch):
    spec, contract, cohorts = aa_trial
    root = Path(spec["arms"]["canary-b"]["root"])
    monkeypatch.chdir(root.parent)
    spec["arms"]["canary-b"]["root"] = {
        "relative": root.name,
        "dot segment": str(root.parent / "." / ".." / root.parent.name / root.name),
        "trailing slash": str(root) + "/",
        "not a string": ["/" + root.name],
    }[form]
    refused(spec, contract, cohorts, "run roots must be absolute resolved paths")


@pytest.mark.parametrize("slot", ["a", "b"])
def test_a_literal_root_placeholder_cannot_stand_for_a_real_denial(aa_trial, slot):
    spec, contract, cohorts = aa_trial
    run = f"family-1-r1-{slot}"
    root = spec["arms"][run]["root"]
    edit_config(
        spec,
        run,
        lambda text: text.replace(json.dumps(root + "/withheld"), json.dumps("{root}/withheld")),
    )
    Path(root, "request-transport/read.txt").write_text("authored sentinel\n")
    spec["arms"][run].update(
        required_denials=[root + "/request-transport"],
        read_probes=[root + "/request-transport/read.txt"],
        write_probes=[root + "/request-transport/write.txt"],
    )
    refused(spec, contract, cohorts, "unequal slot configurations")


def test_a_literal_root_placeholder_cannot_stand_for_a_real_write_grant(aa_trial):
    spec, contract, cohorts = aa_trial
    for run in runs_of(spec, "family-2"):
        root = spec["arms"][run]["root"]
        target = "{root}" if run == "family-2-r1-a" else root
        line = json.dumps(target + "/repo") + ' = "write"\n'
        edit_config(spec, run, lambda text, line=line: text.replace(HEADER, HEADER + line))
    refused(spec, contract, cohorts, "unequal slot configurations")


def test_a_root_inside_a_longer_string_is_not_replaced(aa_trial):
    spec, contract, cohorts = aa_trial
    for run in runs_of(spec, "family-3"):
        line = json.dumps("--dir=" + spec["arms"][run]["root"]) + ' = "read"\n'
        edit_config(spec, run, lambda text, line=line: text.replace(HEADER, HEADER + line))
    refused(spec, contract, cohorts, "unequal slot configurations")


def test_a_sibling_path_that_shares_the_root_text_is_not_replaced(aa_trial):
    spec, contract, cohorts = aa_trial
    for run in runs_of(spec, "family-3"):
        line = json.dumps(spec["arms"][run]["root"] + "-sibling") + ' = "write"\n'
        edit_config(spec, run, lambda text, line=line: text.replace(HEADER, HEADER + line))
    refused(spec, contract, cohorts, "unequal slot configurations")


@pytest.mark.parametrize("case", ["only one slot", "different bytes"])
def test_every_hashed_frozen_input_must_match_within_a_task(aa_trial, case):
    spec, contract, cohorts = aa_trial
    for run in runs_of(spec, "family-1"):
        if case == "different bytes" or run.endswith("-b"):
            freeze_file(spec, run, "codex-home/AGENTS.md", f"Instructions for {run[-1]}.\n")
    refused(spec, contract, cohorts, "unequal slot configurations")


def test_runs_of_one_task_need_the_same_head(aa_trial, monkeypatch):
    spec, contract, cohorts = aa_trial
    monkeypatch.setitem(HEADS, "family-4-r2-b", "other-head")
    spec["arms"]["family-4-r2-b"]["head"] = "other-head"
    refused(spec, contract, cohorts, "unequal slot configurations")


def test_runs_of_one_task_need_the_same_task_text(aa_trial):
    spec, contract, cohorts = aa_trial
    root = Path(spec["arms"]["family-2-r2-a"]["root"])
    for name in ("prompt.txt", "original-task.txt"):
        (root / name).write_text("Fix a different authored fixture.")
    rebind(spec, "family-2-r2-a")
    refused(spec, contract, cohorts, "unequal slot configurations")


@pytest.mark.parametrize("task", ["family-2", "canary"])
def test_two_task_ids_with_one_original_task_are_refused(aa_trial, task):
    spec, contract, cohorts = aa_trial
    text = (Path(spec["arms"]["family-1-r1-a"]["root"]) / "original-task.txt").read_bytes()
    for run in runs_of(spec, task):
        root = Path(spec["arms"][run]["root"])
        for name in ("prompt.txt", "original-task.txt"):
            (root / name).write_bytes(text)
        rebind(spec, run)
    refused(spec, contract, cohorts, "different tasks must not share one original task")


def test_runs_of_different_tasks_may_differ_in_frozen_inputs(aa_trial, monkeypatch):
    spec, contract, cohorts = aa_trial
    for run in runs_of(spec, "family-3"):
        monkeypatch.setitem(HEADS, run, "family-3-head")
        spec["arms"][run]["head"] = "family-3-head"
        freeze_file(spec, run, "codex-home/AGENTS.md", "Family 3 instructions.\n")
    trial.verify(spec, contract, cohorts)


MODES = ("deny", "read", "write")


def place(root, grant):
    where, name, _ = grant
    return f"{root}/{name}" if where == "own" else f"/authored/shared/{name}"


def write_grants(spec, run, base, grants):
    root = spec["arms"][run]["root"]
    lines = "".join(f'{json.dumps(place(root, grant))} = "{grant[2]}"\n' for grant in grants)
    path = Path(root) / "codex-home/config.toml"
    path.write_text(base.replace(HEADER, HEADER + lines))
    rebind(spec, run)


@pytest.mark.parametrize("seed", range(16))
def test_seeded_slot_pairs_differ_only_in_root_or_are_refused(aa_trial, seed):
    """Runs that differ only in their own root are admitted. One more difference is refused."""
    spec, contract, cohorts = aa_trial
    rng = random.Random(seed)
    runs = runs_of(spec, rng.choice(TASKS))
    grants = [
        (rng.choice(["own", "shared"]), f"area-{index}-{rng.randrange(10**6)}", rng.choice(MODES))
        for index in range(rng.randint(1, 4))
    ]
    name = rng.choice(["codex-home/AGENTS.md", "codex-home/notes.txt"])
    text = f"authored instructions {rng.randrange(10**6)}\n"
    base = {}
    for run in runs:
        base[run] = (Path(spec["arms"][run]["root"]) / "codex-home/config.toml").read_text()
        write_grants(spec, run, base[run], grants)
        freeze_file(spec, run, name, text)
    trial.verify(spec, contract, cohorts)

    target = rng.choice(runs)
    change = rng.choice(["permission", "grant", "file bytes", "file missing"])
    index = rng.randrange(len(grants))
    where, area, mode = grants[index]
    changed = list(grants)
    if change == "permission":
        changed[index] = (where, area, rng.choice([m for m in MODES if m != mode]))
        write_grants(spec, target, base[target], changed)
    elif change == "grant":
        changed[index] = (where, area + "-other", mode)
        write_grants(spec, target, base[target], changed)
    elif change == "file bytes":
        freeze_file(spec, target, name, text + "changed\n")
    else:
        del spec["arms"][target]["hashes"][name]
    refused(spec, contract, cohorts, "unequal slot configurations")


@pytest.mark.parametrize(
    "authorization,admitted",
    [
        ("a/b", False),
        ("HIPO/../escape", False),
        ("A" * 65, False),
        ("A" * 64, True),
    ],
)
def test_authorization_id_is_one_bounded_path_segment(aa_trial, tmp_path, authorization, admitted):
    spec, contract, _ = aa_trial
    cohorts = approved_cohorts(tmp_path, authorization=authorization)
    if admitted:
        trial.verify(spec, contract, cohorts)
        assert (
            trial.cohort_reservation(cohort_budget(cohorts, contract, "aa_calibration")).parent.name
            == "authorization-" + authorization
        )
    else:
        refused(spec, contract, cohorts, "requires an authorization id")


@pytest.mark.parametrize("kind", ["feature_trial", None, "", ["aa_calibration"]])
def test_run_pair_refuses_any_spec_that_declares_a_kind(aa_trial, tmp_path, kind):
    spec, contract, _ = aa_trial
    spec["kind"] = kind
    with pytest.raises(ValueError, match="cohort launch is not available"):
        trial.run_pair(spec, contract, tmp_path / "out")
    assert not trial.hippo_bench_root().exists()
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("spec", [["kind"], "kind", "a kind of spec"])
def test_a_spec_that_is_not_an_object_fails_as_a_guided_spec_does(
    aa_trial, tmp_path, monkeypatch, spec
):
    _, contract, _ = aa_trial
    with pytest.raises(TypeError):
        trial.run_pair(spec, contract, tmp_path / "out")
    with pytest.raises(TypeError):
        trial.verify(spec, contract)
    (tmp_path / "spec.json").write_text(json.dumps(spec))
    (tmp_path / "cohorts.json").write_text("[]")
    monkeypatch.setattr(trial.os, "umask", lambda mask: 0)
    monkeypatch.setattr(
        "sys.argv",
        [
            "trial",
            str(tmp_path / "spec.json"),
            "--contract",
            str(REPO / "config/agent-benefit-v2.json"),
            "--cohorts",
            str(tmp_path / "cohorts.json"),
        ],
    )
    with pytest.raises(TypeError):
        trial.main()
    assert not trial.hippo_bench_root().exists()
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("version", ["v0", None, "absent"])
def test_cohort_limits_of_another_contract_version_are_refused(aa_trial, version):
    spec, contract, cohorts = aa_trial
    if version == "absent":
        del cohorts["version"]
    else:
        cohorts["version"] = version
    with pytest.raises(ValueError, match="unsupported cohort contract"):
        cohort_budget(cohorts, contract, "aa_calibration")
    refused(spec, contract, cohorts, "unsupported cohort contract")


def test_fixture_manifest_is_checked_from_the_bytes_that_were_hashed(aa_trial, monkeypatch):
    spec, contract, cohorts = aa_trial
    manifest = Path(spec["fixture_manifest"])
    write_manifest(spec, json.dumps({"authored": False, "tasks": ["canary", *TASKS]}))
    real_read = trial._regular_digest

    def read_then_replace(path, *args, **kwargs):
        result = real_read(path, *args, **kwargs)
        if path == manifest:
            manifest.write_text(json.dumps({"authored": True, "tasks": ["canary", *TASKS]}))
        return result

    monkeypatch.setattr(trial, "_regular_digest", read_then_replace)
    refused(spec, contract, cohorts, "changed fixture manifest")


def test_cli_refuses_a_spec_nested_too_deeply(aa_trial, tmp_path, monkeypatch):
    spec, _, cohorts = aa_trial
    text = json.dumps(spec)
    schedule = json.dumps(spec["schedule"])
    (tmp_path / "spec.json").write_text(text.replace(schedule, "[" * 200_000 + "]" * 200_000))
    (tmp_path / "cohorts.json").write_text(json.dumps(cohorts))
    monkeypatch.setattr(trial.os, "umask", lambda mask: 0)
    monkeypatch.setattr(
        "sys.argv",
        [
            "trial",
            str(tmp_path / "spec.json"),
            "--contract",
            str(REPO / "config/agent-benefit-v2.json"),
            "--cohorts",
            str(tmp_path / "cohorts.json"),
        ],
    )
    with pytest.raises(ValueError, match="JSON nests too deeply"):
        trial.main()
    assert not trial.hippo_bench_root().exists()


def replace_after_first_read(monkeypatch, replacements):
    """Write each replacement right after the first read of its path, by any reader."""
    pending = dict(replacements)

    def wrap(read):
        def reader(path, *args, **kwargs):
            result = read(path, *args, **kwargs)
            if Path(path) in pending:
                Path(path).write_bytes(pending.pop(Path(path)))
            return result

        return reader

    monkeypatch.setattr(trial, "file_hash", wrap(trial.file_hash))
    monkeypatch.setattr(Path, "read_bytes", wrap(Path.read_bytes))
    frozen = trial._frozen_read
    monkeypatch.setattr(
        trial,
        "_frozen_read",
        lambda root, name, read: wrap(lambda path: frozen(root, name, read))(root / name),
    )
    monkeypatch.setattr(Path, "read_text", wrap(Path.read_text))


def test_task_text_is_checked_from_the_bytes_that_were_hashed(aa_trial, monkeypatch):
    spec, contract, cohorts = aa_trial
    replacements = {}
    for run in runs_of(spec, "family-1"):
        root = Path(spec["arms"][run]["root"])
        for name in ("prompt.txt", "original-task.txt"):
            (root / name).write_text(" ")
            replacements[root / name] = f"Fix the authored fixture of {run}.".encode()
        rebind(spec, run)
    replace_after_first_read(monkeypatch, replacements)
    refused(spec, contract, cohorts, "original task must not be blank")


def test_config_is_checked_from_the_bytes_that_were_hashed(aa_trial, monkeypatch):
    spec, contract, cohorts = aa_trial
    path = Path(spec["arms"]["family-1-r1-a"]["root"]) / "codex-home/config.toml"
    valid = path.read_bytes()
    edit_config(spec, "family-1-r1-a", lambda text: text.replace('"never"', '"on-request"'))
    replace_after_first_read(monkeypatch, {path: valid})
    refused(spec, contract, cohorts, "unexpected permission profile")


@pytest.mark.parametrize(
    "form", ["dot", "parent", "double slash", "trailing slash", "inner link", "outside"]
)
def test_a_config_path_into_the_run_root_must_be_canonical(aa_trial, form):
    spec, contract, cohorts = aa_trial
    for run in runs_of(spec, "family-1"):
        root = Path(spec["arms"][run]["root"])
        (root / "linked").symlink_to(root / "repo", target_is_directory=True)
        grant = {
            "dot": f"{root}/./repo",
            "parent": f"{root}/withheld/../repo",
            "double slash": f"{root}//repo",
            "trailing slash": f"{root}/repo/",
            "inner link": f"{root}/linked",
            "outside": f"{root}/../outside",
        }[form]
        line = json.dumps(grant) + ' = "write"\n'
        edit_config(spec, run, lambda text, line=line: text.replace(HEADER, HEADER + line))
    refused(spec, contract, cohorts, "absolute paths in the configuration must be canonical")


def test_a_second_spelling_cannot_hide_a_permission_that_differs_by_slot(aa_trial):
    spec, contract, cohorts = aa_trial
    for run in runs_of(spec, "family-1"):
        root = spec["arms"][run]["root"]
        mode = "read" if run.endswith("-a") else "write"
        line = (
            f'{json.dumps(root + "/repo")} = "{mode}"\n{json.dumps(root + "/./repo")} = "write"\n'
        )
        edit_config(spec, run, lambda text, line=line: text.replace(HEADER, HEADER + line))
    refused(spec, contract, cohorts, "absolute paths in the configuration must be canonical")


@pytest.mark.parametrize(
    "change",
    [
        lambda spec: spec.update(arms=list(spec["arms"])),
        lambda spec: spec.update(arms=None),
        lambda spec: spec["arms"].update({"canary-a": ["root"]}),
        lambda spec: spec["arms"]["canary-a"].update(
            hashes=list(spec["arms"]["canary-a"]["hashes"])
        ),
    ],
    ids=["list", "null", "run-definition-list", "hashes-list"],
)
def test_arms_that_are_not_an_object_of_run_objects_are_refused(aa_trial, change):
    spec, contract, cohorts = aa_trial
    change(spec)
    refused(spec, contract, cohorts, "arms must map each run id to an object")


@pytest.mark.parametrize(
    "name,reason",
    [
        ("codex-home/./AGENTS.md", "canonical relative names"),
        ("codex-home//AGENTS.md", "canonical relative names"),
        ("codex-home/../codex-home/AGENTS.md", "canonical relative names"),
        ("./codex-home/AGENTS.md", "canonical relative names"),
        ("codex-home/AGENTS.md/", "canonical relative names"),
        ("/codex-home/AGENTS.md", "canonical relative names"),
        ("codex-home/link.md", "a hashed input must be a regular file"),
        ("repo", "a hashed input must be a regular file"),
    ],
)
def test_a_hashed_input_must_be_a_regular_file_under_a_canonical_name(aa_trial, name, reason):
    spec, contract, cohorts = aa_trial
    for definition in spec["arms"].values():
        root = Path(definition["root"])
        (root / "codex-home/AGENTS.md").write_text("Authored instructions.\n")
        (root / "codex-home/link.md").symlink_to("AGENTS.md")
        definition["hashes"][name] = trial.file_hash(root / "codex-home/AGENTS.md")
    refused(spec, contract, cohorts, reason)


def test_admission_keeps_no_bytes_of_large_frozen_fixtures(aa_trial):
    """Only the prompt, task and config bytes are kept, so memory does not grow with the cohort."""
    spec, contract, cohorts = aa_trial
    size = 2**21
    for definition in spec["arms"].values():
        path = Path(definition["root"]) / "fixture.bin"
        path.write_bytes(b"\0" * size)
        definition["hashes"]["fixture.bin"] = trial.file_hash(path)
    tracemalloc.start()
    try:
        trial.verify(spec, contract, cohorts)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < size


def test_a_relative_instructions_file_resolved_from_the_runtime_directory_is_refused(aa_trial):
    spec, contract, cohorts = aa_trial
    for run, definition in spec["arms"].items():
        root = Path(definition["root"])
        (root / "instructions.txt").write_text(f"Unfrozen instructions for slot {run[-1]}.\n")
        line = 'model_instructions_file = "../../instructions.txt"\n'
        edit_config(spec, run, lambda text, line=line: line + text)
    refused(spec, contract, cohorts, "outside the cohort configuration shape")


def test_a_config_that_names_itself_as_instructions_is_refused(aa_trial):
    spec, contract, cohorts = aa_trial
    for run, definition in spec["arms"].items():
        config = Path(definition["root"]) / "codex-home/config.toml"
        line = f"# Instructions for slot {run[-1]}.\nmodel_instructions_file = {json.dumps(str(config))}\n"
        edit_config(spec, run, lambda text, line=line: line + text)
    refused(spec, contract, cohorts, "outside the cohort configuration shape")


@pytest.mark.parametrize(
    "change",
    [
        lambda text: "authored_setting = 1\n" + text,
        lambda text: text.replace("enabled = false\n", "enabled = false\nmax_threads = 2\n"),
        lambda text: text.replace(HEADER, HEADER + '"/authored/x" = { mode = "read" }\n'),
        lambda text: text.replace(HEADER, HEADER + '"/authored/x" = "none"\n'),
        lambda text: text + '[permissions.other.filesystem]\n"/authored/x" = "read"\n',
        lambda text: text + '[projects."/authored/x"]\ntrust_level = "trusted"\n',
    ],
    ids=["top-level", "nested", "grant-table", "grant-mode", "other-profile", "projects"],
)
def test_a_key_outside_the_cohort_configuration_shape_is_refused(aa_trial, change):
    spec, contract, cohorts = aa_trial
    for run in spec["arms"]:
        edit_config(spec, run, change)
    refused(spec, contract, cohorts, "outside the cohort configuration shape")


def test_an_oversized_config_is_refused_before_its_bytes_are_read(aa_trial):
    spec, contract, cohorts = aa_trial
    size = 2**21
    edit_config(spec, "canary-a", lambda text: text + "#" + "x" * size + "\n")
    tracemalloc.start()
    try:
        refused(spec, contract, cohorts, "configuration must be at most")
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < size


REAL_GIT = trial.git
REAL_HARDENED_GIT = getattr(trial, "_hardened_git", None)
FIXED_GIT_ENV = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_AUTHOR_NAME": "Fixture",
    "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
    "GIT_COMMITTER_NAME": "Fixture",
    "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
    "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
    "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
}


def commit_fixture_repo(repo):
    """One authored commit with fixed identity and dates, so every run gets the same head."""

    def run(*args):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")} | FIXED_GIT_ENV
        command = ["git", "-C", str(repo), *args]
        return subprocess.run(command, check=True, capture_output=True, env=env).stdout

    run("init", "-q")
    (repo / ".gitignore").write_text("AGENTS.md\n")
    run("add", ".gitignore")
    run("commit", "-q", "-m", "fixture")
    return run("rev-parse", "HEAD").decode().strip()


@pytest.mark.parametrize("ignored", [False, True])
def test_a_repo_with_an_ignored_file_is_refused(aa_trial, monkeypatch, ignored):
    spec, contract, cohorts = aa_trial
    monkeypatch.setattr(trial, "git", REAL_GIT)
    monkeypatch.setattr(trial, "_hardened_git", REAL_HARDENED_GIT, raising=False)
    for run, definition in spec["arms"].items():
        repo = Path(definition["root"]) / "repo"
        definition["head"] = commit_fixture_repo(repo)
        if ignored and run.startswith("family-1-"):
            (repo / "AGENTS.md").write_text(f"Instructions for slot {run[-1]}.\n")
    if ignored:
        refused(spec, contract, cohorts, "no ignored or untracked file")
    else:
        trial.verify(spec, contract, cohorts)


def test_a_linked_worktree_repo_is_refused(aa_trial, monkeypatch, tmp_path):
    """Git reads a linked worktree's configuration outside `repo`, where the dispatch check
    does not look, so admission refuses a repo whose `.git` is not a directory."""
    spec, contract, cohorts = aa_trial
    monkeypatch.setattr(trial, "git", REAL_GIT)
    monkeypatch.setattr(trial, "_hardened_git", REAL_HARDENED_GIT, raising=False)
    for definition in spec["arms"].values():
        definition["head"] = commit_fixture_repo(Path(definition["root"]) / "repo")
    main = tmp_path / "main"
    main.mkdir()
    commit_fixture_repo(main)
    repo = Path(spec["arms"]["canary-b"]["root"]) / "repo"
    shutil.rmtree(repo)
    subprocess.run(
        ["git", "-C", str(main), "worktree", "add", "-q", "--detach", str(repo)],
        check=True,
        capture_output=True,
    )
    refused(spec, contract, cohorts, "a cohort repo must hold its own .git directory")


@pytest.mark.parametrize("form", ["alias into slot a", "dot outside any root", "trailing slash"])
def test_every_absolute_config_path_must_be_canonical(aa_trial, form):
    spec, contract, cohorts = aa_trial
    first = Path(spec["arms"]["family-1-r1-a"]["root"])
    grant = {
        "alias into slot a": f"{first.parent}/./{first.name}/repo",
        "dot outside any root": f"{first.parent.parent}/./elsewhere",
        "trailing slash": f"{first.parent.parent}/elsewhere/",
    }[form]
    line = json.dumps(grant) + ' = "write"\n'
    for run in runs_of(spec, "family-1"):
        edit_config(spec, run, lambda text: text.replace(HEADER, HEADER + line))
    refused(spec, contract, cohorts, "absolute paths in the configuration must be canonical")


@pytest.mark.parametrize("field", ["read_probes", "write_probes"])
@pytest.mark.parametrize("value", [[], None, "probe"], ids=["empty", "null", "string"])
def test_a_cohort_run_needs_both_boundary_probe_lists(aa_trial, field, value):
    spec, contract, cohorts = aa_trial
    for definition in spec["arms"].values():
        definition[field] = value
    refused(spec, contract, cohorts, "needs nonempty read and write probe lists")


@pytest.mark.parametrize(
    "change",
    [
        lambda text: "mcp_servers = false\n" + text,
        lambda text: "permissions = 1\n" + text[: text.index(HEADER)],
    ],
    ids=["mcp-servers", "permissions"],
)
def test_a_config_outside_the_shape_is_refused_before_shared_checks_read_it(aa_trial, change):
    spec, contract, cohorts = aa_trial
    for run in spec["arms"]:
        edit_config(spec, run, change)
    refused(spec, contract, cohorts, "outside the cohort configuration shape")


def test_inherited_repository_selection_cannot_stand_in_for_a_run_repo(
    aa_trial, monkeypatch, tmp_path
):
    spec, contract, cohorts = aa_trial
    monkeypatch.setattr(trial, "git", REAL_GIT)
    monkeypatch.setattr(trial, "_hardened_git", REAL_HARDENED_GIT, raising=False)
    decoy = tmp_path / "decoy"
    decoy.mkdir()
    head = commit_fixture_repo(decoy)
    monkeypatch.setenv("GIT_DIR", str(decoy / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(decoy))
    for run, definition in spec["arms"].items():
        definition["head"] = head
        (Path(definition["root"]) / "repo/.git/config").write_text("[core]\n\tbare = false\n")
        if run.startswith("family-1-"):
            (Path(definition["root"]) / "repo/AGENTS.md").write_text(f"Slot {run[-1]}.\n")
    refused(spec, contract, cohorts, "root of its own Git worktree")


@pytest.mark.parametrize("form", ["dot-dot read", "dot-dot write", "linked read", "linked parent"])
def test_boundary_probes_must_resolve_inside_a_denied_directory(aa_trial, form):
    spec, contract, cohorts = aa_trial
    for definition in spec["arms"].values():
        root = Path(definition["root"])
        (root / "withheld/link.txt").symlink_to(root / "prompt.txt")
        (root / "withheld/up").symlink_to(root)
        field, probe = {
            "dot-dot read": ("read_probes", root / "withheld/../prompt.txt"),
            "dot-dot write": ("write_probes", root / "withheld/../write.txt"),
            "linked read": ("read_probes", root / "withheld/link.txt"),
            "linked parent": ("write_probes", root / "withheld/up/write.txt"),
        }[form]
        definition[field] = [str(probe)]
    refused(spec, contract, cohorts, "canonical paths inside a denied directory")


OAUTH_URL = "https://chatgpt.com/backend-api/codex/responses"


def read_spy(monkeypatch):
    """The (device, inode) of each file that the shared input reader reads bytes from."""
    reads, real = [], open

    class Spy:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.stream.close()

        def fileno(self):
            return self.stream.fileno()

        def seek(self, *args):
            return self.stream.seek(*args)

        def read(self, *args):
            status = os.fstat(self.stream.fileno())
            reads.append((status.st_dev, status.st_ino))
            return self.stream.read(*args)

    monkeypatch.setattr(inputs, "open", lambda *a, **k: Spy(real(*a, **k)), raising=False)
    return reads


def identity(path):
    status = os.stat(path)
    return status.st_dev, status.st_ino


def oauth_transport(spec, login):
    """Declare the OAuth route with `login` as an owner-private login home denied to each run.

    The login file is an authored dummy.
    """
    login.mkdir(mode=0o700, exist_ok=True)
    (login / "auth.json").write_text("{}")
    (login / "auth.json").chmod(0o600)
    spec["request_transport"] = {
        "version": "chatgpt-oauth-request-transport-v1",
        "mode": "chatgpt_oauth",
        "model": ROUTE_MODEL,
        "upstream": OAUTH_URL,
        "login_home": str(login),
        "request_token_bound": 100_000,
        "bound_evidence_hash": "f" * 64,
    }
    for run_id, definition in spec["arms"].items():
        edit_config(
            spec,
            run_id,
            lambda text: text.replace(HEADER, HEADER + f'{json.dumps(str(login))} = "deny"\n'),
        )
        definition["required_denials"].append(str(login))


def test_oauth_route_with_a_denied_login_home_is_admitted(aa_trial, tmp_path):
    spec, contract, cohorts = aa_trial
    oauth_transport(spec, tmp_path / "login")
    before = copy.deepcopy(spec)
    trial.verify(spec, contract, cohorts)
    assert spec == before
    route = validate_fixture_transport(
        spec, contract, cohort_budget(cohorts, contract, "aa_calibration")
    )
    assert (route.mode, route.upstream, route.login_home) == (
        "chatgpt_oauth",
        OAUTH_URL,
        tmp_path / "login",
    )
    assert (route.policy.max_runs, route.policy.max_tokens, route.policy.max_run_tokens) == (
        18,
        2_000_000,
        111_111,
    )
    assert not trial.hippo_bench_root().exists()


def _symlinked_login(spec, login):
    target = login.with_name("login-target")
    login.rename(target)
    login.symlink_to(target)


def test_symlinked_oauth_login_home_is_refused(aa_trial, tmp_path):
    spec, contract, cohorts = aa_trial
    login = tmp_path / "login"
    oauth_transport(spec, login)
    _symlinked_login(spec, login)
    refused(spec, contract, cohorts, "invalid trial request transport")


def _not_denied_to_one_run(spec, login):
    run = spec["arms"]["family-2-r1-b"]
    edit_config(
        spec, "family-2-r1-b", lambda text: text.replace(f'{json.dumps(str(login))} = "deny"\n', "")
    )
    run["required_denials"].remove(str(login))


def _linked_login_file(spec, login):
    """A link at the login file, here to an authored dummy outside the denied login home."""
    target = login.with_name("elsewhere.json")
    target.write_text("{}")
    target.chmod(0o600)
    (login / "auth.json").unlink()
    (login / "auth.json").symlink_to(target)


def _undeclared_for_one_run(spec, login):
    spec["arms"]["canary-a"]["required_denials"].remove(str(login))


def _config_only_misses_it(spec, login):
    edit_config(
        spec, "canary-b", lambda text: text.replace(f'{json.dumps(str(login))} = "deny"\n', "")
    )


@pytest.mark.parametrize(
    "change",
    [
        lambda spec, login: spec["request_transport"].update(
            version="fixture-request-transport-v1"
        ),
        lambda spec, login: spec["request_transport"].update(mode="oauth"),
        lambda spec, login: spec["request_transport"].update(
            upstream="https://api.openai.com/v1/responses"
        ),
        lambda spec, login: spec["request_transport"].update(upstream=OAUTH_URL + "?x=1"),
        lambda spec, login: spec["request_transport"].update(
            upstream="http://127.0.0.1:1/responses"
        ),
        lambda spec, login: spec["request_transport"].pop("login_home"),
        lambda spec, login: spec["request_transport"].update(login_home=None),
        lambda spec, login: spec["request_transport"].update(login_home="login"),
        lambda spec, login: spec["request_transport"].update(login_home=str(login) + "/"),
        lambda spec, login: spec["request_transport"].update(
            login_home=str(login.parent / "x" / ".." / login.name)
        ),
        lambda spec, login: spec["request_transport"].update(authorization="Bearer authored"),
        lambda spec, login: spec["request_transport"].update(request_token_bound=111_112),
        lambda spec, login: login.chmod(0o750),
        lambda spec, login: (shutil.rmtree(login), login.write_text("")),
        _undeclared_for_one_run,
        lambda spec, login: (login / "auth.json").unlink(),
        lambda spec, login: (login / "auth.json").chmod(0o640),
        lambda spec, login: (login / "auth.json").chmod(0o000),
        lambda spec, login: (login / "auth.json").chmod(0o200),
        lambda spec, login: ((login / "auth.json").unlink(), (login / "auth.json").mkdir()),
        _linked_login_file,
        lambda spec, login: os.link(login / "auth.json", login.with_name("second-name.json")),
        lambda spec, login: os.link(
            login / "auth.json",
            Path(spec["arms"]["canary-a"]["root"]) / "repo/.git/config.worktree",
        ),
        lambda spec, login: spec.update(external_hashes=5),
        lambda spec, login: spec.update(external_hashes=True),
        lambda spec, login: spec.update(external_hashes=[str(login / "auth.json")]),
    ],
)
def test_malformed_oauth_route_is_refused(aa_trial, tmp_path, change):
    spec, contract, cohorts = aa_trial
    login = tmp_path / "login"
    oauth_transport(spec, login)
    change(spec, login)
    refused(spec, contract, cohorts, "invalid trial request transport")


@pytest.mark.parametrize(
    "change,reason",
    [
        (_not_denied_to_one_run, "unequal slot configurations"),
        (_config_only_misses_it, "missing filesystem boundary"),
    ],
)
def test_oauth_login_home_not_denied_to_every_run_is_refused(aa_trial, tmp_path, change, reason):
    spec, contract, cohorts = aa_trial
    login = tmp_path / "login"
    oauth_transport(spec, login)
    change(spec, login)
    refused(spec, contract, cohorts, reason)


@pytest.mark.parametrize("inside", ["canary-a", "canary-a/request-transport"])
def test_oauth_login_home_inside_a_run_root_is_refused(aa_trial, inside):
    """The configuration comparison already refuses a path inside one run's root."""
    spec, contract, cohorts = aa_trial
    oauth_transport(spec, Path(spec["arms"]["canary-a"]["root"]).parent / inside / "login")
    refused(spec, contract, cohorts, "unequal slot configurations")
    route = trial.validate_fixture_transport
    with pytest.raises(ValueError, match="invalid trial request transport"):
        route(spec, contract, cohort_budget(cohorts, contract, "aa_calibration"))


def test_oauth_login_home_containing_a_run_root_is_refused(aa_trial):
    spec, contract, cohorts = aa_trial
    runs = Path(spec["arms"]["canary-a"]["root"]).parent
    runs.chmod(0o700)
    oauth_transport(spec, runs)
    refused(spec, contract, cohorts, "invalid trial request transport")


def test_oauth_login_home_that_aliases_the_runs_directory_by_letter_case_is_refused(aa_trial):
    """A letter-case alias of the directory that holds every run root is the same directory."""
    spec, contract, cohorts = aa_trial
    runs = Path(spec["arms"]["canary-a"]["root"]).parent
    alias = runs.with_name(runs.name.upper())
    if not alias.exists():
        pytest.skip("this volume is case-sensitive, so no letter-case alias exists")
    runs.chmod(0o700)
    oauth_transport(spec, alias)
    refused(spec, contract, cohorts, "invalid trial request transport")
    with pytest.raises(ValueError, match="invalid trial request transport"):
        validate_fixture_transport(
            spec, contract, cohort_budget(cohorts, contract, "aa_calibration")
        )


def _login_file(spec, login, tmp_path):
    return str(login / "auth.json")


def _hard_link(spec, login, tmp_path):
    os.link(login / "auth.json", tmp_path / "copy-free-link.json")
    return str(tmp_path / "copy-free-link.json")


def _directory_alias(spec, login, tmp_path):
    (tmp_path / "alias").symlink_to(login)
    return str(tmp_path / "alias" / "auth.json")


@pytest.mark.parametrize("reference", [_login_file, _hard_link, _directory_alias])
def test_an_external_hash_of_the_login_file_is_refused_before_any_read(
    aa_trial, tmp_path, monkeypatch, reference
):
    """Expected: the login check refuses the spec, and no byte of the login file is read."""
    spec, contract, cohorts = aa_trial
    login = tmp_path / "login"
    oauth_transport(spec, login)
    reads = read_spy(monkeypatch)
    spec["external_hashes"][reference(spec, login, tmp_path)] = "0" * 64
    refused(spec, contract, cohorts, "invalid trial request transport")
    assert identity(login / "auth.json") not in reads


def test_a_frozen_input_or_executable_that_is_the_login_file_is_refused(
    aa_trial, tmp_path, monkeypatch
):
    spec, contract, cohorts = aa_trial
    login = tmp_path / "login"
    oauth_transport(spec, login)
    reads = read_spy(monkeypatch)
    root = Path(spec["arms"]["canary-a"]["root"])
    os.link(login / "auth.json", root / "leak.txt")
    spec["arms"]["canary-a"]["hashes"]["leak.txt"] = "0" * 64
    refused(spec, contract, cohorts, "invalid trial request transport")
    del spec["arms"]["canary-a"]["hashes"]["leak.txt"]
    (root / "leak.txt").unlink()
    spec["codex"] = str(login / "auth.json")
    refused(spec, contract, cohorts, "invalid trial request transport")
    assert identity(login / "auth.json") not in reads


def test_a_cohort_route_runs_its_own_model_not_the_contract_model(aa_trial):
    spec, contract, cohorts = aa_trial
    assert ROUTE_MODEL != contract["model"]
    trial.verify(spec, contract, cohorts)
    route = validate_fixture_transport(
        spec, contract, cohort_budget(cohorts, contract, "aa_calibration")
    )
    assert route.policy.model == ROUTE_MODEL
    assert trial.run_model(spec, contract) == ROUTE_MODEL


async def test_the_relay_of_a_cohort_route_admits_only_the_route_model(aa_trial, tmp_path):
    spec, contract, cohorts = aa_trial
    route = validate_fixture_transport(
        spec, contract, cohort_budget(cohorts, contract, "aa_calibration")
    )
    sent = []

    async def upstream(request):
        sent.append(json.loads(request.content)["model"])
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=Chunks([frame(completed(model=ROUTE_MODEL))]),
        )

    tmp_path.chmod(0o700)
    relay = ResponsesRelay(
        tmp_path / "relay",
        route.policy,
        route.upstream,
        mode=route.mode,
        transport=httpx.MockTransport(upstream),
    )
    relay.start_run("canary-a")
    assert (await post(relay, payload(model=ROUTE_MODEL))).status_code == 200
    relay.finish_run("canary-a", terminal="completed")
    relay.start_run("canary-b")
    assert (await post(relay, payload(model=contract["model"]))).status_code != 200
    assert sent == [ROUTE_MODEL]


@pytest.mark.parametrize(
    "change",
    [
        lambda transport: transport.pop("model"),
        lambda transport: transport.update(model=None),
        lambda transport: transport.update(model=5),
    ],
    ids=["missing", "null", "number"],
)
def test_a_cohort_route_without_a_model_is_refused(aa_trial, change):
    spec, contract, cohorts = aa_trial
    change(spec["request_transport"])
    refused(spec, contract, cohorts, "invalid trial request transport")


def test_a_cohort_whose_configs_run_the_contract_model_is_refused(aa_trial):
    spec, contract, cohorts = aa_trial
    for run_id in spec["arms"]:
        edit_config(
            spec,
            run_id,
            lambda text: text.replace(json.dumps(ROUTE_MODEL), json.dumps(contract["model"])),
        )
    refused(spec, contract, cohorts, "changed model/effort")
