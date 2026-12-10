"""MCP boundary regressions: never echo rejected checkpoint input."""

import asyncio
import json

import anyio
import pytest
from mcp import ClientSession
from mcp.server.mcpserver import MCPServer
from mcp.shared.memory import create_client_server_memory_streams

from hippo_brain.investigation_tools import register_investigation_tools


def _invalid_call(tmp_path, checkpoint, *, extra_arguments=None):
    server = MCPServer("checkpoint-validation-test")
    repo = tmp_path / "repo"
    repo.mkdir()
    register_investigation_tools(
        server,
        {"enabled": True, "source_class": "history", "projects": {"fixture": str(repo)}},
        str(tmp_path / "data"),
    )

    async def run():
        async with create_client_server_memory_streams() as (client_streams, server_streams):
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(
                    server._lowlevel_server.run,
                    *server_streams,
                    server._lowlevel_server.create_initialization_options(),
                )
                async with ClientSession(*client_streams) as client:
                    await client.initialize()
                    arguments = {"project": "fixture", "checkpoint": checkpoint}
                    arguments.update(extra_arguments or {})
                    result = await client.call_tool("save_investigation", arguments)
                tasks.cancel_scope.cancel()
        return result

    result = asyncio.run(run())
    assert result.is_error
    assert not (tmp_path / "data" / "investigations").exists()
    return json.dumps(result.model_dump(mode="json"))


def test_invalid_stage_does_not_echo_secret(tmp_path):
    secret = "ghp_" + "A" * 36
    output = _invalid_call(
        tmp_path,
        {
            "question": "Authored parser task",
            "next_observation": "Inspect the parser",
            "diagnostics": [{"description": "An unexecuted check", "reported_stage": secret}],
        },
    )
    assert secret not in output
    assert len(output.encode()) < 2000


def test_many_forbidden_fields_produce_bounded_error(tmp_path):
    checkpoint = {"question": "Authored parser task", "next_observation": "Inspect the parser"}
    checkpoint.update({f"private_extra_field_{index}": "authored" for index in range(400)})
    output = _invalid_call(tmp_path, checkpoint)
    assert "private_extra_field_" not in output
    assert len(output.encode()) < 2000


@pytest.mark.parametrize("location", ["project", "outer_key", "inner_key", "missing", "oversized"])
def test_other_validation_failures_are_content_free(tmp_path, location):
    secret = "ghp_" + "B" * 36
    checkpoint = {"question": "Authored parser task", "next_observation": "Inspect"}
    extra = {}
    if location == "project":
        extra["project"] = {"secret": secret}
    elif location == "outer_key":
        extra[secret] = "unexpected"
    elif location == "inner_key":
        checkpoint[secret] = "unexpected"
    elif location == "missing":
        checkpoint = {"question": secret}
    else:
        checkpoint["question"] = secret * 1000
    output = _invalid_call(tmp_path, checkpoint, extra_arguments=extra)
    assert secret not in output
    assert len(output.encode()) < 2000


@pytest.mark.parametrize("text", ['🦛 "\\\\\n' * 80, '🦛 "\\\\\n' * 5000])
def test_complete_mcp_result_is_bounded_without_partial_content(tmp_path, text):
    from hippo_brain.investigation_tools import MCP_RESULT_BYTES

    repo = tmp_path / "repo"
    repo.mkdir()
    server = MCPServer("checkpoint-wire-boundary")
    register_investigation_tools(
        server,
        {
            "enabled": True,
            "source_class": "history",
            "projects": {"fixture": str(repo)},
        },
        str(tmp_path / "data"),
    )
    metadata = server._tool_manager.get_tool("resume_investigation").fn_metadata
    result = metadata.convert_result({"reported": text, "condition": "retain this whole condition"})
    assert (
        len(result.model_dump_json(by_alias=True, exclude_none=True).encode()) <= MCP_RESULT_BYTES
    )
    if len(text) < 1000:
        assert result.structured_content["reported"] == text
    else:
        assert result.structured_content == {
            "status": "abstained",
            "reason": "response_budget_exceeded",
        }
        assert "retain this whole condition" not in result.model_dump_json()
