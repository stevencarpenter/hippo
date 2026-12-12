"""Authored contract cases, not historical execution or procedure qualification."""

import importlib
from copy import deepcopy

import pytest


@pytest.fixture
def api():
    return importlib.import_module("hippo_brain.procedures")


@pytest.fixture
def draft():
    return {
        "purpose": "Check a selected package",
        "parameters": [{"name": "package", "kind": "token"}],
        "environment": [],
        "capabilities": [],
        "read_only_preflight": [],
        "steps": [
            {
                "description": "Run the package tests",
                "role": "essential",
                "evidence": [{"ref": "shell-1", "quote": "cargo test -p example"}],
                "argv": ["cargo", "test", "-p", {"parameter": "package"}],
                "expected_observations": [],
                "side_effects": [],
            }
        ],
        "stop_conditions": [],
        "recovery": [],
        "unknowns": ["The captured exit does not establish task completion."],
    }


def test_whole_argument_binding_keeps_candidate_unqualified(api, draft, tmp_path):
    parsed = api.ProcedureDraft.model_validate(draft)
    result = api.bind_arguments(parsed, {"package": "example"}, project_root=tmp_path)
    assert result[0] == ["cargo", "test", "-p", "example"]
    assert draft["steps"][0]["argv"][-1] == {"parameter": "package"}


@pytest.mark.parametrize(
    "value",
    ["$(touch marker)", "a;b", "a\nb", "`id`", "--help", "a b", "x|y", "x&&y", "x>file", "${HOME}"],
)
def test_binding_rejects_shell_text_and_option_injection(api, draft, tmp_path, value):
    with pytest.raises(ValueError):
        api.bind_arguments(
            api.ProcedureDraft.model_validate(draft), {"package": value}, project_root=tmp_path
        )
    assert not (tmp_path / "marker").exists()


@pytest.mark.parametrize("bindings", [{}, {"package": "x", "extra": "y"}, {"package": 0}])
def test_binding_requires_exact_declared_parameters(api, draft, tmp_path, bindings):
    with pytest.raises(ValueError):
        api.bind_arguments(
            api.ProcedureDraft.model_validate(draft), bindings, project_root=tmp_path
        )


def test_embedded_template_and_parameter_executable_are_rejected(api, draft):
    for argv in (["cargo", "test-${package}"], [{"parameter": "package"}, "test"]):
        changed = deepcopy(draft)
        changed["steps"][0]["argv"] = argv
        with pytest.raises(ValueError):
            api.ProcedureDraft.model_validate(changed)


def test_unparsed_step_blocks_whole_binding_instead_of_dropping_step(api, draft, tmp_path):
    draft["steps"].append({**deepcopy(draft["steps"][0]), "argv": None})
    with pytest.raises(ValueError):
        api.bind_arguments(
            api.ProcedureDraft.model_validate(draft), {"package": "example"}, project_root=tmp_path
        )


@pytest.mark.parametrize(
    "value", ["/tmp/live", "../live", "a/../../live", "~/.config", ".git/config", "a\\b", "a//b"]
)
def test_relative_path_parameter_cannot_name_host_or_escape_paths(api, draft, tmp_path, value):
    draft["parameters"][0]["kind"] = "relative_path"
    with pytest.raises(ValueError):
        api.bind_arguments(
            api.ProcedureDraft.model_validate(draft), {"package": value}, project_root=tmp_path
        )


def test_relative_path_binding_checks_current_symlink_target(api, draft, tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "link").symlink_to(outside, target_is_directory=True)
    draft["parameters"][0]["kind"] = "relative_path"
    parsed = api.ProcedureDraft.model_validate(draft)
    with pytest.raises(ValueError):
        api.bind_arguments(parsed, {"package": "link/result"}, project_root=root)
    assert (
        api.bind_arguments(parsed, {"package": "new/result"}, project_root=root)[0][-1]
        == "new/result"
    )


def test_secret_bearing_arguments_cannot_be_normalized_into_a_command(api, draft):
    draft["steps"][0]["argv"].append("ghp_" + "A" * 36)
    with pytest.raises(ValueError) as caught:
        api.ProcedureDraft.model_validate(draft)
    assert "ghp_" + "A" * 36 not in str(caught.value)


@pytest.mark.parametrize("claim", ["fixture-validated", "deployment-validated", "approved"])
def test_model_cannot_promote_by_supplying_a_state_label(api, draft, claim):
    draft["validation_state"] = claim
    with pytest.raises(ValueError):
        api.ProcedureDraft.model_validate(draft)
