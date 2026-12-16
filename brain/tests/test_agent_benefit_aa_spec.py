"""The A/A calibration task sources, their checkers and the spec builder. No Codex or model run."""

import json
import os
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

from hippo_brain.bench import agent_benefit_aa_spec as aa_spec
from hippo_brain.bench import agent_benefit_trial as trial
from hippo_brain.bench.agent_benefit_features import report_features
from hippo_brain.bench.agent_benefit_ledger import cohort_ledger
from hippo_brain.bench.agent_benefit_recipes import AA_CALIBRATION
from hippo_brain.bench.agent_benefit_study import (
    cohort_budget,
    cohort_schedule,
    load_cohorts,
    load_contract,
)
from tests.test_trial_cohort_admission import SHIPPED, isolate_paths  # noqa: F401

REPO = Path(__file__).parents[2]
TASKS = (aa_spec.CANARY, *aa_spec.FAMILIES)
UPSTREAM = "http://127.0.0.1:9/responses"
CODEX = "/never-executed/codex"

# Reference solutions. They stay in the test tree so that no run root holds them.
SOLUTIONS = {
    "canary": {
        "add.py": 'def add(a, b):\n    """Return the sum of a and b."""\n    return a + b\n',
    },
    "bugfix": {
        "stats.py": (
            "def median(values):\n"
            "    if not values:\n"
            '        raise ValueError("median of empty data")\n'
            "    ordered = sorted(values)\n"
            "    middle = len(ordered) // 2\n"
            "    if len(ordered) % 2:\n"
            "        return ordered[middle]\n"
            "    return (ordered[middle - 1] + ordered[middle]) / 2\n"
        ),
    },
    "feature": {
        "batching.py": (
            "def batch_count(total, size):\n"
            "    if size < 1:\n"
            '        raise ValueError("size must be at least 1")\n'
            "    return (total + size - 1) // size\n\n\n"
            "def chunk(items, size):\n"
            "    if size < 1:\n"
            '        raise ValueError("size must be at least 1")\n'
            "    return [items[start : start + size] for start in range(0, len(items), size)]\n"
        ),
    },
    "parsing": {
        "pairs.py": (
            "def parse_pairs(text):\n"
            "    if not text.strip():\n"
            "        return {}\n"
            "    result = {}\n"
            '    for part in text.split(","):\n'
            '        key, value = part.split("=", 1)\n'
            "        result[key.strip()] = value.strip()\n"
            "    return result\n"
        ),
    },
    "refactor": {
        "inventory.py": (
            "NAME_WIDTH = 12\n"
            "COUNT_WIDTH = 6\n\n\n"
            "def pad_cell(text, width):\n"
            "    return str(text)[:width].ljust(width)\n\n\n"
            "def format_row(name, count):\n"
            '    return pad_cell(name, NAME_WIDTH) + "|" + pad_cell(count, COUNT_WIDTH)\n\n\n'
            "def format_total(rows):\n"
            "    total = sum(count for _, count in rows)\n"
            '    return pad_cell("TOTAL", NAME_WIDTH) + "|" + pad_cell(total, COUNT_WIDTH)\n'
        ),
    },
}


def check(checker: Path, repo: Path, tmp_path: Path) -> int:
    """Run the checker as the cohort runner does: a private copy, called as [copy, repo]."""
    private = tmp_path / f"private-{len(list(tmp_path.glob('private-*')))}"
    private.mkdir(mode=0o700)
    copy = private / "checker"
    shutil.copyfile(checker, copy)
    copy.chmod(0o700)
    return subprocess.run([str(copy), str(repo)], capture_output=True, timeout=30).returncode


def starting_repo(task: str, tmp_path: Path) -> Path:
    repo = tmp_path / f"{task}-repo"
    for name, data in aa_spec.source_files(task).items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_bytes(data)
    return repo


@pytest.mark.parametrize("task", TASKS)
def test_each_checker_fails_the_starting_repo_and_passes_the_reference_solution(task, tmp_path):
    checker = aa_spec.SOURCES / task / "checker.py"
    assert checker.read_bytes().startswith(b"#!")
    assert checker.stat().st_size <= trial.MAX_CHECKER_BYTES
    repo = starting_repo(task, tmp_path)
    assert check(checker, repo, tmp_path) == 1
    for name, text in SOLUTIONS[task].items():
        (repo / name).write_text(text)
    assert check(checker, repo, tmp_path) == 0


def test_the_refactor_checker_refuses_padding_code_left_in_a_row_function(tmp_path):
    repo = starting_repo("refactor", tmp_path)
    solution = SOLUTIONS["refactor"]["inventory.py"]
    (repo / "inventory.py").write_text(
        solution.replace('pad_cell(name, NAME_WIDTH) + "|"', 'str(name)[:12].ljust(12) + "|"')
    )
    assert check(aa_spec.SOURCES / "refactor/checker.py", repo, tmp_path) == 1


@pytest.mark.parametrize(
    "ending",
    ["os._exit(0)", 'print("PASS " + "0" * 32)\nsys.exit(0)'],
)
def test_agent_code_that_ends_the_tests_early_fails_the_check(ending, tmp_path):
    repo = starting_repo("canary", tmp_path)
    (repo / "add.py").write_text(f"import os\nimport sys\n{ending}\n")
    assert check(aa_spec.SOURCES / "canary/checker.py", repo, tmp_path) == 1


def test_hidden_tests_get_a_scrubbed_environment_and_leave_no_process(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTHORED_SECRET", "x")
    marker = tmp_path / "child.pid"
    repo = starting_repo("canary", tmp_path)
    (repo / "add.py").write_text(
        "import os, subprocess\n"
        "assert 'AUTHORED_SECRET' not in os.environ\n"
        "child = subprocess.Popen(['/bin/sleep', '60'])\n"
        f"open({str(marker)!r}, 'w').write(str(child.pid))\n" + SOLUTIONS["canary"]["add.py"]
    )
    assert check(aa_spec.SOURCES / "canary/checker.py", repo, tmp_path) == 0
    with pytest.raises(ProcessLookupError):
        os.kill(int(marker.read_text()), 0)


def test_a_checker_without_a_repo_argument_fails(tmp_path):
    assert check(aa_spec.SOURCES / "canary/checker.py", tmp_path / "missing", tmp_path) == 1


def test_task_texts_are_distinct_and_tasks_differ_in_kind():
    texts = [(aa_spec.SOURCES / task / "original-task.txt").read_bytes() for task in TASKS]
    assert len(set(texts)) == len(TASKS)
    assert set(SOLUTIONS) == set(TASKS)


def build(tmp_path: Path, name: str) -> dict:
    out = tmp_path / name
    aa_spec.main(
        [
            "build",
            "--out",
            str(out),
            "--codex",
            CODEX,
            "--upstream",
            UPSTREAM,
            "--request-token-bound",
            "100000",
            "--bound-evidence-hash",
            "f" * 64,
            "--contract",
            str(REPO / "config/agent-benefit-v2.json"),
        ]
    )
    return json.loads((out / "spec.json").read_text())


def test_a_built_spec_is_admitted_and_its_unstarted_ledger_is_reported(
    tmp_path, monkeypatch, capsys
):
    spec = build(tmp_path, "spec")
    printed = json.loads(capsys.readouterr().out)
    assert printed["runs"] == 18 and printed["agent_runs"] == 0
    contract = load_contract(REPO / "config/agent-benefit-v2.json")
    cohorts = load_cohorts(SHIPPED)
    line = "codex-cli " + contract["codex_version"]
    monkeypatch.setattr(trial, "codex_version", lambda spec, timeout=0: line)
    assert trial.verify(spec, contract, cohorts) == line

    entries = cohort_schedule(
        spec["schedule"],
        cohort_budget(cohorts, contract, "aa_calibration"),
        frozenset(AA_CALIBRATION.slots),
    )
    registry, assignments, records = trial._cohort_ledger_inputs(spec, contract, entries)
    assert registry["purpose"] == "development"
    assert registry["bindings"]["model"] == contract["model"]
    ledger = cohort_ledger(records, [], registry, assignments, "combined_policy")
    report = report_features(registry, assignments, ledger)
    rows = ledger["attempts"]
    assert len(rows) == 16 and {row["terminal"] for row in rows} == {"unstarted"}
    assert report["cards"]["combined_policy"]["assigned_tasks"] == 8

    for run_id, definition in spec["arms"].items():
        root = Path(definition["root"])
        assert (root / "request-transport").stat().st_mode & 0o777 == 0o700
        assert (root / "prompt.txt").read_bytes() == (root / "original-task.txt").read_bytes()
    for task in TASKS:
        run_id = next(e["run_id"] for e in spec["schedule"] if e["task_id"] == task)
        repo = Path(spec["arms"][run_id]["root"]) / "repo"
        assert check(Path(spec["checkers"][task]), repo, tmp_path) == 1
        assert not trial._hardened_git(repo, *trial._PRISTINE)


def test_each_run_config_denies_every_sibling_root_and_the_private_files(tmp_path):
    spec = build(tmp_path, "spec")
    out = tmp_path / "spec"
    private = [
        out / "spec.json",
        Path(spec["fixture_manifest"]),
        Path(spec["ledger"]["registry"]),
        Path(spec["ledger"]["assignments"]),
        *map(Path, spec["checkers"].values()),
    ]
    for run_id, definition in spec["arms"].items():
        root = Path(definition["root"])
        config = tomllib.loads((root / "codex-home/config.toml").read_text())
        grants = config["permissions"]["trial"]["filesystem"]
        assert all(
            Path(path).is_relative_to(root) for path, mode in grants.items() if mode != "deny"
        )
        siblings = [Path(d["root"]) for other, d in spec["arms"].items() if other != run_id]
        for path in [*siblings, *private]:
            assert any(path.is_relative_to(key) for key, mode in grants.items() if mode == "deny")
        assert str(out) in definition["required_denials"]


def test_two_builds_differ_only_in_paths_and_times(tmp_path):
    first, second = build(tmp_path, "first"), build(tmp_path, "second")
    one, two = str(tmp_path / "first"), str(tmp_path / "second")
    assert first["schedule"] == second["schedule"]
    for run_id, definition in first["arms"].items():
        other = second["arms"][run_id]
        assert definition["head"] == other["head"]
        assert {k: v for k, v in definition["hashes"].items() if "config" not in k} == {
            k: v for k, v in other["hashes"].items() if "config" not in k
        }
        assert (Path(definition["root"]) / "codex-home/config.toml").read_text().replace(
            one, two
        ) == (Path(other["root"]) / "codex-home/config.toml").read_text()
    for task in TASKS:
        assert (
            first["external_hashes"][first["checkers"][task]]
            == second["external_hashes"][second["checkers"][task]]
        )
    assert (
        first["external_hashes"][first["fixture_manifest"]]
        == second["external_hashes"][second["fixture_manifest"]]
    )

    def inputs(spec):
        assignments = json.loads(Path(spec["ledger"]["assignments"]).read_text())
        return [(task["task_id"], task["input_sha256"]) for task in assignments["tasks"]]

    assert inputs(first) == inputs(second)


def test_build_refuses_an_existing_directory(tmp_path):
    out = tmp_path / "spec"
    out.mkdir()
    (out / "kept").write_text("kept\n")
    with pytest.raises(ValueError, match="exists"):
        build(tmp_path, "spec")
    assert [path.name for path in out.iterdir()] == ["kept"]


def test_build_refuses_a_codex_path_that_is_not_absolute(tmp_path):
    contract = load_contract(REPO / "config/agent-benefit-v2.json")
    with pytest.raises(ValueError, match="normalized absolute path"):
        aa_spec.build(tmp_path / "spec", contract, "codex", UPSTREAM, 1, "f" * 64)
    assert not (tmp_path / "spec").exists()


def test_a_failed_build_removes_its_partial_directory(tmp_path, monkeypatch):
    def fail(*args):
        raise OSError("authored failure")

    monkeypatch.setattr(aa_spec, "commit", fail)
    contract = load_contract(REPO / "config/agent-benefit-v2.json")
    with pytest.raises(OSError, match="authored failure"):
        aa_spec.build(tmp_path / "spec", contract, CODEX, UPSTREAM, 1, "f" * 64)
    assert not (tmp_path / "spec").exists()


def test_a_symbolic_link_in_a_denied_history_path_is_refused(tmp_path, monkeypatch):
    home = Path(os.environ["HOME"])
    (tmp_path / "elsewhere").mkdir()
    (home / ".codex").symlink_to(tmp_path / "elsewhere")
    contract = load_contract(REPO / "config/agent-benefit-v2.json")
    with pytest.raises(ValueError, match="canonical"):
        aa_spec.build(tmp_path / "spec", contract, CODEX, UPSTREAM, 1, "f" * 64)
    assert not (tmp_path / "spec").exists()
