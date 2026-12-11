"""Reject inconsistent native event shapes without returning their contents."""

import pytest

from tests.test_native_context import capture, project


@pytest.mark.parametrize("case", ["blocks", "parent", "content", "result", "tool"])
def test_inconsistent_native_event_is_rejected(case):
    value = capture()
    event = value["events"][0]
    if case == "blocks":
        event["blocks"].append(dict(event["blocks"][0]))
    elif case == "parent":
        event["parent_id"] = "missing"
        event["parent_known"] = False
    elif case == "content":
        event["role"] = "toolResult"
    elif case == "result":
        event["tool_call_id"] = "call-1"
    else:
        event["blocks"] = [
            {
                "index": 0,
                "kind": "tool_call",
                "name": "read",
                "call_id": "call-1",
                "summary": "authored command data",
            }
        ]
    with pytest.raises(ValueError, match="^invalid captured Pi context$"):
        project(value)
