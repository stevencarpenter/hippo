"""Equals-sign path regressions on authored temporary sources only."""

import pytest

from hippo_brain.procedures import ProcedureDraft, bind_arguments
from tests.test_procedure_service import setup as setup
from tests.test_procedure_tools import client_for, server as server
from tests.test_procedures import draft as draft


@pytest.mark.parametrize(
    "literal", ["/outside/file=name", "../outside/file=name", "link/file=name"]
)
def test_equals_cannot_hide_a_literal_path_prefix(draft, tmp_path, literal):
    root = tmp_path / "project"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "link").symlink_to(outside, target_is_directory=True)
    draft["steps"][0]["argv"].append(literal)
    with pytest.raises(ValueError):
        parsed = ProcedureDraft.model_validate(draft)
        bind_arguments(parsed, {"package": "sample"}, project_root=root)


@pytest.mark.parametrize("literal", ["--output=result/log", "name=value"])
def test_option_value_positive_control(draft, tmp_path, literal):
    draft["steps"][0]["argv"].append(literal)
    parsed = ProcedureDraft.model_validate(draft)
    assert bind_arguments(parsed, {"package": "sample"}, project_root=tmp_path) == [
        ["cargo", "test", "-p", "sample", literal]
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "literal", ["/outside/file=name", "../outside/file=name", "link/file=name"]
)
async def test_mcp_binding_rejects_hidden_path_without_echo(server, setup, draft, literal):
    service, db, calls = setup
    root = service.projects["example"]
    outside = root.parent / "outside"
    outside.mkdir()
    (root / "link").symlink_to(outside, target_is_directory=True)
    sources = service._read("example", ["shell-1"])
    draft["steps"][0]["argv"].append(literal)
    async with client_for(server) as client:
        result = await client.call_tool(
            "bind_procedure",
            {
                "project": "example",
                "refs": ["shell-1"],
                "source_snapshot_sha256": sources.snapshot_sha256,
                "draft": draft,
                "bindings": {"package": "sample"},
            },
        )
    assert result.is_error
    assert literal not in result.model_dump_json()
    assert len(result.model_dump_json().encode()) < 2000
    assert not calls


@pytest.mark.parametrize("literal", [".git/config", ".GIT/config", "--file=.Git/config"])
def test_git_metadata_literal_is_refused_in_any_case(draft, literal):
    draft["steps"][0]["argv"].append(literal)
    with pytest.raises(ValueError):
        ProcedureDraft.model_validate(draft)


@pytest.mark.parametrize("value", [".git/config", ".GIT/config", "src/.Git/HEAD"])
def test_git_metadata_path_binding_is_refused_in_any_case(draft, tmp_path, value):
    root = tmp_path.resolve()
    draft["parameters"] = [{**draft["parameters"][0], "name": "target", "kind": "relative_path"}]
    draft["steps"][0]["argv"] = ["cat", {"parameter": "target"}]
    parsed = ProcedureDraft.model_validate(draft)
    assert bind_arguments(parsed, {"target": "src/config"}, project_root=root) == [
        ["cat", "src/config"]
    ]
    with pytest.raises(ValueError, match="invalid project-relative procedure path"):
        bind_arguments(parsed, {"target": value}, project_root=root)
