"""Actual MCP client boundary, authored SQLite data and fabricated inference only."""

from contextlib import asynccontextmanager

import anyio
import pytest
from mcp import ClientSession
from mcp.server.mcpserver import MCPServer
from mcp.shared.memory import create_client_server_memory_streams

from hippo_brain.procedure_tools import MCP_RESULT_BYTES, register_procedure_tools
from tests.test_procedure_service import setup as setup
from tests.test_procedures import draft as draft


@asynccontextmanager
async def client_for(server):
    async with create_client_server_memory_streams() as (client_streams, server_streams):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(
                server._lowlevel_server.run,
                *server_streams,
                server._lowlevel_server.create_initialization_options(),
            )
            async with ClientSession(*client_streams) as client:
                await client.initialize()
                yield client
            tasks.cancel_scope.cancel()


@pytest.fixture
def server(setup, monkeypatch):
    from hippo_brain import procedure_tools

    service, db, calls = setup
    monkeypatch.setattr(procedure_tools, "ProcedureService", lambda *args, **kwargs: service)
    server = MCPServer("procedure-fixture")
    register_procedure_tools(
        server, {"enabled": True}, base_url="", model="", connection_factory=None
    )
    return server


@pytest.mark.asyncio
async def test_mcp_propose_bind_round_trip_is_data_only(server, setup, monkeypatch):
    import os
    import subprocess

    def forbidden(*args, **kwargs):
        pytest.fail("procedure tool attempted command execution")

    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(os, "system", forbidden)
    async with client_for(server) as client:
        tools = (await client.list_tools()).tools
        assert {tool.name for tool in tools} == {"propose_procedure", "bind_procedure"}
        for tool in tools:
            assert tool.annotations.read_only_hint
            assert tool.input_schema["properties"]["project"]["enum"] == ["example"]
            assert str(setup[0].projects["example"]) not in str(tool.input_schema)
        proposed = await client.call_tool(
            "propose_procedure",
            {"project": "example", "query": "Check package", "refs": ["shell-1"]},
        )
        assert not proposed.is_error
        value = proposed.structured_content
        assert value["status"] == "procedure_candidate"
        result = await client.call_tool(
            "bind_procedure",
            {
                "project": "example",
                "refs": value["source_refs"],
                "source_snapshot_sha256": value["source_snapshot_sha256"],
                "draft": value["draft"],
                "bindings": {"package": "sample"},
            },
        )
        assert not result.is_error
        assert result.structured_content["bound_argv"] == [["cargo", "test", "-p", "sample"]]
        assert result.structured_content["execution_authorized"] is False
        assert result.structured_content["last_validated_identity"] is None
        assert (
            len(result.model_dump_json(by_alias=True, exclude_none=True).encode())
            <= MCP_RESULT_BYTES
        )
    assert len(setup[2]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["invalid_ref", "extra_fields", "oversize", "secret_query"])
async def test_invalid_mcp_input_is_bounded_and_private(server, setup, case):
    secret = "ghp_" + "A" * 36
    arguments = {"project": "example", "query": "Check package", "refs": ["shell-1"]}
    if case == "invalid_ref":
        arguments["refs"] = [secret]
    elif case == "extra_fields":
        arguments.update({f"private_extra_{n}": secret for n in range(400)})
    elif case == "oversize":
        arguments["query"] = secret * 1000
    else:
        arguments["query"] = secret
    async with client_for(server) as client:
        result = await client.call_tool("propose_procedure", arguments)
    output = result.model_dump_json()
    assert result.is_error
    assert secret not in output
    assert "private_extra_" not in output
    assert len(output.encode()) < 2000
    assert not setup[2]


@pytest.mark.asyncio
async def test_error_does_not_echo_storage_or_provider_exception(server, setup):
    def fail():
        raise RuntimeError("PRIVATE_SOURCE_ERROR_SENTINEL")

    setup[0].connection_factory = fail
    async with client_for(server) as client:
        result = await client.call_tool(
            "propose_procedure",
            {"project": "example", "query": "Check package", "refs": ["shell-1"]},
        )
    assert result.is_error
    assert "PRIVATE_SOURCE_ERROR_SENTINEL" not in result.model_dump_json()


def test_disabled_configuration_does_not_construct_service(monkeypatch):
    from hippo_brain import procedure_tools

    monkeypatch.setattr(
        procedure_tools,
        "ProcedureService",
        lambda *a, **kw: pytest.fail("disabled service initialized"),
    )
    server = MCPServer("disabled-procedures")
    register_procedure_tools(server, {}, base_url="", model="", connection_factory=None)
    assert server._tool_manager.get_tool("propose_procedure") is None
    assert server._tool_manager.get_tool("bind_procedure") is None
    with pytest.raises(ValueError):
        register_procedure_tools(
            server, {"enabled": 0}, base_url="", model="", connection_factory=None
        )


def test_config_loader_preserves_procedure_policy(tmp_path, monkeypatch):
    from hippo_brain.mcp import _load_config

    config = tmp_path / "config"
    (config / "hippo").mkdir(parents=True)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    (config / "hippo/config.toml").write_text(
        '[procedures]\nenabled=true\nsource_class="evaluation"\n[procedures.projects]\nfixture="/configured/root"\n'
    )
    assert _load_config()["procedures"] == {
        "enabled": True,
        "source_class": "evaluation",
        "projects": {"fixture": "/configured/root"},
    }
