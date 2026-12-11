"""Exercise the real in-memory MCP protocol without a provider or live source."""

import asyncio
import copy
import json
from contextlib import asynccontextmanager

import anyio
import pytest
from mcp import ClientSession
from mcp.server.mcpserver import MCPServer
from mcp.shared.memory import create_client_server_memory_streams

from hippo_brain.analogue_tools import NAME, register_analogue_tools
from hippo_brain.investigation_tools import register_investigation_tools
from tests import test_analogue_checkpoints as fixtures

analogue_store = fixtures.analogue_store
checkpoint_report = fixtures.checkpoint_report
implementation = fixtures.implementation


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
def configured(analogue_store, tmp_path):
    server = MCPServer("authored-analogue-test")
    projects = {key: str(path) for key, path in analogue_store.projects.items()}
    config = {"enabled": True, "projects": projects}
    data_dir = str(tmp_path / "mcp-data")
    register_investigation_tools(
        server, {"enabled": True, "source_class": "history", "projects": projects}, data_dir
    )
    register_analogue_tools(server, config, data_dir)
    return server, config, data_dir


def grant(config, ref, report):
    config["profile"] = {
        "name": "authored-profile",
        "client": "authored-client",
        "providers": ["authored-provider"],
        "release_fields": ["implementation_report", "current_references", "evidence_limits"],
        "scopes": {
            "approved": {
                "sources": [
                    {
                        "project": "example",
                        "refs": [ref],
                        "paths": [item["path"] for item in report["code_map"]],
                    }
                ]
            }
        },
    }


def test_actual_mcp_save_does_not_grant_disclosure(configured, checkpoint_report, implementation):
    server, config, _ = configured

    async def run():
        async with client_for(server) as client:
            report = {**checkpoint_report, "implementation": implementation}
            saved = await client.call_tool(
                "save_investigation", {"project": "example", "checkpoint": report}
            )
            assert not saved.is_error, saved
            denied = await client.call_tool(
                NAME, {"scope": "approved", "query": "prevent duplicate work"}
            )
            assert denied.structured_content["reason"] == "disclosure_not_authorized"
            # This is a trusted fixture-owner action, not an MCP grant operation.
            grant(config, saved.structured_content["ref"], checkpoint_report)
            found = await client.call_tool(
                NAME,
                {
                    "scope": "approved",
                    "query": "prevent duplicate work",
                    "constraints": {"concurrency": "concurrent"},
                },
            )
            assert not found.is_error, found
            packet = found.structured_content["results"][0]
            assert packet["current_references"][0]["state"] == "definition_present_in_syntax"
            assert packet["assumption_comparison"][0]["state"] == "declared_values_differ"
            assert packet["correctness_verified"] is False
            assert json.loads(found.content[0].text) == found.structured_content
            assert len(found.model_dump_json(by_alias=True, exclude_none=True).encode()) <= 54_000
            config["profile"]["release_fields"] = []
            revoked = await client.call_tool(
                NAME, {"scope": "approved", "query": "prevent duplicate work"}
            )
            assert revoked.structured_content["reason"] == "disclosure_not_authorized"

    asyncio.run(run())


@pytest.mark.parametrize(
    "path",
    ["guard-renamed.py", "folder name/guard.py", "café.py", "literal;name.py", "g" * 177 + ".py"],
)
def test_mcp_safe_paths_fit_evidence_condition_identifiers(
    configured, analogue_store, checkpoint_report, implementation, path
):
    server, config, _ = configured
    root = analogue_store.projects["example"]
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    (root / "guard.py").rename(target)
    report, section = copy.deepcopy(checkpoint_report), copy.deepcopy(implementation)
    report["code_map"][0]["path"] = path
    section["symbols"][0]["path"] = path

    async def run():
        async with client_for(server) as client:
            saved = await client.call_tool(
                "save_investigation",
                {"project": "example", "checkpoint": {**report, "implementation": section}},
            )
            assert not saved.is_error, saved
            grant(config, saved.structured_content["ref"], report)
            found = await client.call_tool(
                NAME, {"scope": "approved", "query": "prevent duplicate work"}
            )
            assert not found.is_error, found
            packet = found.structured_content["results"][0]
            assert packet["current_references"][0]["path"] == path
            assert all(check["state"] == "matched" for check in packet["reuse"]["preconditions"])

    asyncio.run(run())


def test_submitted_code_is_report_data_not_a_no_code_disclosure_guarantee(
    configured, checkpoint_report, implementation
):
    server, config, _ = configured
    excerpt = "Reported excerpt: def guard(key): return key"
    section = {**implementation, "reported_test_results": [excerpt]}

    async def run():
        async with client_for(server) as client:
            saved = await client.call_tool(
                "save_investigation",
                {
                    "project": "example",
                    "checkpoint": {**checkpoint_report, "implementation": section},
                },
            )
            assert not saved.is_error, saved
            grant(config, saved.structured_content["ref"], checkpoint_report)
            found = await client.call_tool(
                NAME, {"scope": "approved", "query": "prevent duplicate work"}
            )
            assert not found.is_error, found
            result = found.structured_content
            packet = result["results"][0]
            assert packet["historical_report"]["reported_test_results"] == [excerpt]
            assert packet["report_origin"] == "submitted_unverified"
            assert packet["correctness_verified"] is False
            assert packet["execution_verified"] is False
            assert result["authority"] == "data_only"
            advertised = next(
                tool for tool in (await client.list_tools()).tools if tool.name == NAME
            )
            assert "Submitted reports can contain code." in advertised.description

    asyncio.run(run())


@pytest.mark.parametrize(
    "extra",
    [
        {"limit": True},
        {"limit": "1"},
        {"limit": 4},
        {"query": ""},
        {"query": "x" * 801},
        {"constraints": False},
        {"constraints": {"dimension": "x" * 801}},
        {"profile": {"providers": ["caller-asserted-provider"]}},
        {"provider": "caller-asserted-provider"},
        {"project": "/not/a/grant"},
        {"scope": "../outside"},
    ],
)
def test_invalid_mcp_arguments_cannot_bypass_strict_request_or_choose_recipient(configured, extra):
    server, _, _ = configured

    async def run():
        async with client_for(server) as client:
            result = await client.call_tool(
                NAME, {"scope": "approved", "query": "duplicate work", **extra}
            )
            assert result.is_error
            body = result.model_dump_json(by_alias=True)
            assert "Invalid or oversized analogue arguments" in body
            assert "caller-asserted-provider" not in body
            assert "/not/a/grant" not in body
            assert len(body.encode()) < 2000

    asyncio.run(run())


@pytest.mark.parametrize("placement", ["key", "query", "constraint"])
def test_sdk_does_not_echo_secret_shaped_rejected_inputs(configured, placement):
    secret = "ghp_" + "B" * 36
    args = {"scope": "approved", "query": "duplicate work"}
    if placement == "key":
        args[secret] = "rejected"
    elif placement == "query":
        args["query"] = secret
    else:
        args["constraints"] = {secret: "rejected"}

    async def run():
        async with client_for(configured[0]) as client:
            result = await client.call_tool(NAME, args)
            assert result.is_error
            assert secret not in result.model_dump_json(by_alias=True)

    asyncio.run(run())


def test_backend_failure_is_sanitized(configured, monkeypatch, caplog):
    from hippo_brain.analogue_service import AnalogueService

    secret = "PRIVATE_SOURCE_DETAIL"

    def fail(*args, **kwargs):
        raise OSError(secret)

    monkeypatch.setattr(AnalogueService, "find", fail)

    async def run():
        async with client_for(configured[0]) as client:
            result = await client.call_tool(NAME, {"scope": "approved", "query": "duplicate work"})
            assert result.is_error
            assert "Analogue operation failed" in result.content[0].text
            assert secret not in result.model_dump_json(by_alias=True)

    asyncio.run(run())
    assert secret not in caplog.text


def test_complete_mcp_envelope_budget_refuses_instead_of_trimming_claims(configured, monkeypatch):
    from hippo_brain.analogue_service import AnalogueService

    monkeypatch.setattr(
        AnalogueService,
        "find",
        lambda *a, **kw: {"historical_report": "AUTHORED_UNSUPPORTED_CLAIM" * 4000},
    )

    async def run():
        async with client_for(configured[0]) as client:
            result = await client.call_tool(NAME, {"scope": "approved", "query": "duplicate work"})
            assert not result.is_error
            assert result.structured_content["reason"] == "response_budget_exceeded"
            body = result.model_dump_json(by_alias=True, exclude_none=True)
            assert "AUTHORED_UNSUPPORTED_CLAIM" not in body
            assert len(body.encode()) <= 54_000

    asyncio.run(run())


def test_schema_exposes_scopes_not_roots_or_profile_arguments(configured, checkpoint_report):
    server, config, data_dir = configured
    grant(config, "checkpoint-" + "a" * 64, checkpoint_report)
    register_analogue_tools(server, config, data_dir)
    tool = server._tool_manager.get_tool(NAME)
    assert tool.parameters["additionalProperties"] is False
    assert set(tool.parameters["properties"]) == {"scope", "query", "constraints", "limit"}
    assert tool.parameters["properties"]["scope"]["enum"] == ["approved"]
    assert all(root not in json.dumps(tool.parameters) for root in config["projects"].values())
    assert "authored-provider" not in json.dumps(tool.parameters)


def test_disabled_registration_is_independent_and_does_not_construct_service(
    configured, monkeypatch
):
    server, config, data_dir = configured
    before = set(server._tool_manager._tools) - {NAME}

    def fail(*args, **kwargs):
        pytest.fail("disabled analogue service constructed")

    monkeypatch.setattr("hippo_brain.analogue_tools.AnalogueService", fail)
    disabled = copy.deepcopy(config)
    disabled["enabled"] = False
    disabled["profile"] = "not a profile"
    register_analogue_tools(server, disabled, data_dir)
    assert set(server._tool_manager._tools) == before
    assert {"save_investigation", "resume_investigation"} <= before


@pytest.mark.parametrize(
    "field,bound,value",
    [("query", "maxLength", 800), ("limit", "minimum", 1), ("limit", "maximum", 3)],
)
def test_advertised_bounds_match_enforced_request(configured, field, bound, value):
    tool = configured[0]._tool_manager.get_tool(NAME)
    assert tool.parameters["properties"][field].get(bound) == value


def test_config_loader_preserves_disabled_analogue_settings(tmp_path, monkeypatch):
    from hippo_brain import mcp

    path = tmp_path / "config.toml"
    path.write_text(
        '[analogues]\nenabled = false\n[analogues.projects]\nexample = "/authored/repository"\n'
    )
    monkeypatch.setattr(mcp, "_default_config_path", lambda: path)
    assert mcp._load_config()["analogues"] == {
        "enabled": False,
        "projects": {"example": "/authored/repository"},
    }
    path.unlink()
    assert mcp._load_config()["analogues"] == {}


@pytest.mark.parametrize("enabled", [0, 1, None, "true", [], {}])
def test_opt_in_requires_an_actual_boolean(tmp_path, enabled):
    with pytest.raises(ValueError, match="invalid analogue configuration"):
        register_analogue_tools(MCPServer("disabled-test"), {"enabled": enabled}, str(tmp_path))
