"""Real in-memory MCP calls over authored inputs, without live sources or inference."""

import asyncio
import json

import pytest
from mcp.server.mcpserver import MCPServer

from hippo_brain import reconsideration_tools as adapter
from tests import test_reconsideration as fixtures
from tests.test_analogue_tools import client_for


@pytest.fixture
def server():
    result = MCPServer("authored-conditional-test")
    adapter.register_reconsideration_tools(result, {"enabled": True})
    return result


@pytest.mark.parametrize(
    "value,state,suggested", [("unavailable", "unchanged", False), ("available", "changed", True)]
)
def test_actual_mcp_comparison(server, value, state, suggested):
    async def run():
        async with client_for(server) as client:
            result = await client.call_tool(adapter.NAME, fixtures.request(value))
            assert not result.is_error, result
            body = result.structured_content
            assert json.loads(result.content[0].text) == body
            assert body["candidates"][0]["state"] == state
            assert body["candidates"][0]["review_suggested"] is suggested
            assert body["adoption_authorized"] is False
            assert body["source_identity_verified"] is False
            assert (
                len(result.model_dump_json(by_alias=True, exclude_none=True).encode())
                <= adapter.MCP_RESULT_BYTES
            )

    asyncio.run(run())


def test_missing_facts_and_reported_policy_are_unknown_over_mcp(server):
    async def run():
        async with client_for(server) as client:
            for field in ("missing", "null", "policy"):
                payload = fixtures.request()
                if field == "missing":
                    del payload["current_facts"]
                elif field == "null":
                    payload["current_facts"] = None
                else:
                    payload["records"][0]["objections"][0]["kind"] = "user_policy"
                result = await client.call_tool(adapter.NAME, payload)
                assert not result.is_error, result
                candidate = result.structured_content["candidates"][0]
                assert candidate["state"] == "unknown"
                assert candidate["review_suggested"] is False

    asyncio.run(run())


@pytest.mark.parametrize(
    "case",
    [
        "extra",
        "nested_extra",
        "quote",
        "boolean",
        "long_query",
        "many_records",
        "secret_key",
        "secret_value",
        "unicode_budget",
    ],
)
def test_input_errors_do_not_echo_payload(server, case):
    payload = fixtures.request()
    sentinel = "private-sentinel-7afba"
    if case == "extra":
        payload[sentinel] = "unexpected"
    elif case == "nested_extra":
        payload["records"][0][sentinel] = True
    elif case == "quote":
        payload["records"][0]["evidence"]["text"] = sentinel
    elif case == "boolean":
        payload["current_facts"][0]["value"] = True
    elif case == "long_query":
        payload["query"] = sentinel * 50
    elif case == "many_records":
        payload["records"] *= 4
    elif case == "secret_key":
        payload["ghp_" + "a" * 36] = sentinel
    elif case == "secret_value":
        payload["query"] = "ghp_" + "a" * 36
    else:
        payload["excerpts"] = [
            {"id": "e" + str(i), "ref": "supplied", "text": "界" * 800} for i in range(12)
        ]

    async def run():
        async with client_for(server) as client:
            result = await client.call_tool(adapter.NAME, payload)
            assert result.is_error
            wire = result.model_dump_json(by_alias=True)
            assert sentinel not in wire
            assert "ghp_" + "a" * 36 not in wire
            assert "Invalid or oversized conditional arguments" in wire

    asyncio.run(run())


def test_query_without_a_builtin_secret_signature_is_not_echoed(server):
    payload = fixtures.request()
    sentinel = "sk-" + "a" * 40
    payload["query"] = sentinel

    async def run():
        async with client_for(server) as client:
            result = await client.call_tool(adapter.NAME, payload)
            assert not result.is_error
            assert result.structured_content["status"] == "no_match"
            assert sentinel not in result.model_dump_json()

    asyncio.run(run())


def test_backend_errors_hide_exception_details(server, monkeypatch, caplog):
    def fail(*args, **kwargs):
        raise RuntimeError("private-backend-sentinel /private/example")

    monkeypatch.setattr(adapter, "compare_conditions", fail)

    async def run():
        async with client_for(server) as client:
            result = await client.call_tool(adapter.NAME, fixtures.request())
            assert result.is_error
            assert "Conditional comparison failed" in result.content[0].text
            assert "private-backend-sentinel" not in result.model_dump_json()

    asyncio.run(run())
    assert "private-backend-sentinel" not in caplog.text


def test_complete_mcp_envelope_is_bounded(server, monkeypatch):
    monkeypatch.setattr(adapter, "MCP_RESULT_BYTES", 1000)

    async def run():
        async with client_for(server) as client:
            result = await client.call_tool(adapter.NAME, fixtures.request())
            assert not result.is_error
            assert result.structured_content["reason"] == "response_budget_exceeded"
            assert result.structured_content["adoption_authorized"] is False
            assert "Use batch requests" not in result.model_dump_json()
            assert len(result.model_dump_json(by_alias=True, exclude_none=True).encode()) <= 1000
            assert json.loads(result.content[0].text) == result.structured_content

    asyncio.run(run())


def test_advertised_schema_and_description_match_contract(server):
    async def run():
        async with client_for(server) as client:
            tools = (await client.list_tools()).tools
            assert [tool.name for tool in tools] == [adapter.NAME]
            tool = tools[0]
            schema = tool.input_schema
            assert schema["additionalProperties"] is False
            assert schema["properties"]["query"]["maxLength"] == 800
            assert schema["properties"]["records"]["maxItems"] == 3
            assert schema["properties"]["excerpts"]["maxItems"] == 12
            assert "does not" in tool.description
            assert "References and role labels are unverified" in tool.description
            assert tool.annotations.read_only_hint is True
            assert tool.annotations.destructive_hint is False
            assert tool.annotations.open_world_hint is False

    asyncio.run(run())


def test_registration_is_independent_default_off_and_removable():
    server = MCPServer("authored-disabled-test")
    adapter.register_reconsideration_tools(server, {})
    assert server._tool_manager.get_tool(adapter.NAME) is None
    adapter.register_reconsideration_tools(server, {"enabled": True})
    assert server._tool_manager.get_tool(adapter.NAME) is not None
    adapter.register_reconsideration_tools(server, {"enabled": False})
    assert server._tool_manager.get_tool(adapter.NAME) is None


@pytest.mark.parametrize("config", [None, [], {"enabled": 0}, {"enabled": 1}, {"enabled": "true"}])
def test_enablement_requires_a_boolean(config):
    with pytest.raises(ValueError, match="invalid reconsideration configuration"):
        adapter.register_reconsideration_tools(MCPServer("authored-invalid-test"), config)


def test_loader_preserves_independent_opt_in(tmp_path, monkeypatch):
    from hippo_brain import mcp as module

    path = tmp_path / "config.toml"
    monkeypatch.setattr(module, "_default_config_path", lambda: path)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    assert module._load_config()["reconsideration"] == {}
    path.write_text("[reconsideration]\nenabled=true\n")
    config = module._load_config()
    assert config["reconsideration"] == {"enabled": True}
    assert config["analogues"] == {}
    assert config["procedures"] == {}
    assert config["investigations"] == {}


def test_startup_calls_registration_before_other_initialization(monkeypatch):
    from hippo_brain import mcp as module

    seen = []

    def stop(server, config):
        seen.append(config)
        raise RuntimeError("authored registration stop")

    monkeypatch.setattr(module, "_load_config", lambda: {"reconsideration": {"enabled": True}})
    monkeypatch.setattr(adapter, "register_reconsideration_tools", stop)
    with pytest.raises(RuntimeError, match="authored registration stop"):
        module._init_state()
    assert seen == [{"enabled": True}]
