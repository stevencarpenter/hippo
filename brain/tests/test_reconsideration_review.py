"""Counterexamples from the implementing parent's direct source audit."""

import asyncio
import copy

import pytest
from mcp.server.mcpserver import MCPServer

from hippo_brain.reconsideration_tools import NAME, register_reconsideration_tools
from tests import test_reconsideration as fixtures
from tests.test_analogue_tools import client_for


def historical_claims(second_value):
    payload = fixtures.request()
    other = copy.deepcopy(payload["records"][0]["objections"][0])
    other["id"] = "second_objection"
    other["condition"]["recorded_value"] = second_value
    statement = f"The batch API is {second_value}."
    payload["excerpts"][0]["text"] += " " + statement
    other["rationale"] = fixtures.quote("history", statement)
    payload["records"][0]["objections"].append(other)
    return payload


def check(result, second_value):
    packet = result["candidates"][0]
    if second_value == "limited":
        assert packet["state"] == "unknown"
        assert packet["review_suggested"] is False
        assert all(
            item["reason"] == "conflicting_historical_claims" for item in packet["objections"]
        )
    else:
        assert packet["state"] == "changed"
        assert packet["review_suggested"] is True
    assert len(packet["historical_record"]["objections"]) == 2
    assert (
        packet["historical_record"]["objections"][1]["condition"]["recorded_value"] == second_value
    )


@pytest.mark.parametrize("second_value", ["limited", "unavailable"])
def test_conflicting_historical_values_core(second_value):
    check(fixtures.compare(historical_claims(second_value)), second_value)


@pytest.mark.parametrize("second_value", ["limited", "unavailable"])
def test_conflicting_historical_values_mcp(second_value):
    server = MCPServer("authored-history-conflict-test")
    register_reconsideration_tools(server, {"enabled": True})

    async def run():
        async with client_for(server) as client:
            result = await client.call_tool(NAME, historical_claims(second_value))
            assert not result.is_error, result
            check(result.structured_content, second_value)

    asyncio.run(run())
