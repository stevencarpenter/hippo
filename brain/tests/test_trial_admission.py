"""Exercise config admission with authored inputs and mocked native/Git metadata."""

import json
from pathlib import Path

import pytest

from hippo_brain.bench import agent_benefit_trial as trial
from hippo_brain.bench.agent_benefit_study import load_contract


@pytest.fixture
def frozen_trial(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    contract = load_contract(Path(__file__).parents[2] / "config/agent-benefit-v2.json")
    codex = str(tmp_path / "never-executed-codex")

    def version(command, **kwargs):
        assert command == [codex, "--version"]
        return "codex-cli " + contract["codex_version"]

    def git(repo, *args):
        assert repo.name == "repo"
        return {
            ("rev-parse", "HEAD"): b"authored-head\n",
            ("status", "--porcelain=v1", "--untracked-files=all"): b"",
            ("remote",): b"",
        }[args]

    monkeypatch.setattr(trial.subprocess, "check_output", version)
    monkeypatch.setattr(trial, "git", git)
    monkeypatch.setattr(trial, "hippo_bench_root", lambda: tmp_path / "bench")
    monkeypatch.setattr(
        trial, "create_directory", lambda *args: pytest.fail("reservation must not be attempted")
    )
    monkeypatch.setattr(
        trial, "run_arm", lambda *args: pytest.fail("native launch must not be attempted")
    )
    source = {
        "supporting_node_ids": ["authored-source"],
        "history_opportunity": {
            "source_node_id": "authored-source",
            "fact": "Authored fixture fact, not independently established history.",
            "expected_application": "Check the authored fixture.",
            "scored_check": "Authored checker claim, not an executed outcome.",
            "advantage_over_starting_context": "Authored missing-context claim.",
        },
        "verified": True,
        "memory_predates_task": True,
    }
    spec = {
        "contract_hash": trial.digest(contract),
        "study_id": trial.study_identity(contract, "guided", "diagnostic"),
        "role": "diagnostic_only",
        "phase": "diagnostic",
        "source_proof": source,
        "codex": codex,
        "original_project": "/authored-project",
        "arm_order": ["control", "treatment"],
        "arms": {},
        "external_hashes": {},
    }
    for arm in spec["arm_order"]:
        root = tmp_path / arm
        for folder in ("repo", "codex-home", "withheld"):
            (root / folder).mkdir(parents=True)
        (root / "withheld/read.txt").write_text("authored sentinel\n")
        (root / "original-task.txt").write_text("inspect the authored fixture")
        (root / "prompt.txt").write_text(
            trial.guided_prompt(contract, "inspect the authored fixture", "/authored-project")
        )
        config = (
            f"model = {json.dumps(contract['model'])}\n"
            f"model_reasoning_effort = {json.dumps(contract['effort'])}\n"
            'approval_policy = "never"\ndefault_permissions = "trial"\n'
            "[features]\napps = false\nmulti_agent = false\nmulti_agent_v2 = false\n"
            "[agents]\nenabled = false\n"
            "[permissions.trial.filesystem]\n"
        )
        denied = [
            home / relative
            for relative in (
                ".pi/agent/sessions",
                ".claude/projects",
                ".codex",
                ".local/share/hippo",
                ".zsh_history",
                ".bash_history",
            )
        ] + [root / "withheld"]
        config += "".join(f'{json.dumps(str(path))} = "deny"\n' for path in denied)
        if arm == "treatment":
            config += "[mcp_servers.hippo]\nrequired = true\n" + trial.readonly_tool_approvals()
        (root / "codex-home/config.toml").write_text(config)
        spec["arms"][arm] = {
            "root": str(root),
            "head": "authored-head",
            "hashes": {
                name: trial.file_hash(root / name)
                for name in ("prompt.txt", "original-task.txt", "codex-home/config.toml")
            },
            "required_denials": [str(root / "withheld")],
            "read_probes": [str(root / "withheld/read.txt")],
            "write_probes": [str(root / "withheld/write.txt")],
        }
    return spec, contract


def config_path(spec, arm):
    return Path(spec["arms"][arm]["root"]) / "codex-home/config.toml"


def rebind_config(spec, arm):
    spec["arms"][arm]["hashes"]["codex-home/config.toml"] = trial.file_hash(config_path(spec, arm))


def assert_rejected_without_launch(spec, contract, tmp_path, reason):
    before = {arm: config_path(spec, arm).read_bytes() for arm in spec["arm_order"]}
    original_spec = json.dumps(spec, sort_keys=True)
    with pytest.raises(ValueError, match=reason):
        trial.run_pair(spec, contract, tmp_path / "out")
    assert not (tmp_path / "bench").exists()
    assert not (tmp_path / "out").exists()
    assert json.dumps(spec, sort_keys=True) == original_spec
    assert {arm: config_path(spec, arm).read_bytes() for arm in spec["arm_order"]} == before


def test_explicit_all_off_config_passes_admission_without_qualification(frozen_trial):
    spec, contract = frozen_trial
    before = json.dumps(spec, sort_keys=True)
    assert trial.verify(spec, contract) == "codex-cli " + contract["codex_version"]
    assert json.dumps(spec, sort_keys=True) == before


def test_guided_admission_refuses_a_codex_build_other_than_the_contract_pin(
    frozen_trial, monkeypatch
):
    spec, contract = frozen_trial
    monkeypatch.setattr(
        trial.subprocess, "check_output", lambda command, **kwargs: "codex-cli 0.0.0-other\n"
    )
    with pytest.raises(ValueError, match="changed Codex build"):
        trial.verify(spec, contract)


@pytest.mark.parametrize("arm", ["control", "treatment", "both"])
@pytest.mark.parametrize("key", ["apps", "multi_agent", "multi_agent_v2", "enabled"])
@pytest.mark.parametrize("value", [None, True, 0, "false"])
def test_missing_or_nonfalse_disablement_setting_is_rejected(
    frozen_trial, tmp_path, arm, key, value
):
    spec, contract = frozen_trial
    for name in spec["arm_order"] if arm == "both" else (arm,):
        path = config_path(spec, name)
        replacement = "" if value is None else f"{key} = {json.dumps(value)}\n"
        path.write_text(path.read_text().replace(f"{key} = false\n", replacement))
        rebind_config(spec, name)
    assert_rejected_without_launch(spec, contract, tmp_path, "apps/delegation must be disabled")


@pytest.mark.parametrize("arm", ["control", "treatment", "both"])
def test_legacy_only_config_cannot_reserve_or_launch(frozen_trial, tmp_path, arm):
    spec, contract = frozen_trial
    for name in spec["arm_order"] if arm == "both" else (arm,):
        path = config_path(spec, name)
        path.write_text(
            path.read_text()
            .replace("multi_agent_v2 = false\n", "")
            .replace("[agents]\nenabled = false\n", "")
        )
        rebind_config(spec, name)
    assert_rejected_without_launch(spec, contract, tmp_path, "apps/delegation must be disabled")


@pytest.mark.parametrize("section", ["features", "agents"])
@pytest.mark.parametrize("value", [False, 0, "false", []])
def test_disablement_sections_must_be_tables(frozen_trial, tmp_path, section, value):
    spec, contract = frozen_trial
    blocks = {
        "features": "[features]\napps = false\nmulti_agent = false\nmulti_agent_v2 = false\n",
        "agents": "[agents]\nenabled = false\n",
    }
    for arm in spec["arm_order"]:
        path = config_path(spec, arm)
        path.write_text(
            f"{section} = {json.dumps(value)}\n" + path.read_text().replace(blocks[section], "")
        )
        rebind_config(spec, arm)
    assert_rejected_without_launch(spec, contract, tmp_path, "apps/delegation must be disabled")


def test_changed_config_still_fails_its_frozen_identity(frozen_trial, tmp_path):
    spec, contract = frozen_trial
    path = config_path(spec, "control")
    path.write_text(path.read_text().replace("enabled = false\n", "enabled = true\n"))
    assert_rejected_without_launch(spec, contract, tmp_path, "changed frozen arm input")
