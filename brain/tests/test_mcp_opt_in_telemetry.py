"""Opt-in MCP tool metrics, observed through a real client session."""

import ast
import asyncio
import inspect
import sqlite3

import anyio
import pytest
from unittest.mock import MagicMock

from mcp import ClientSession
from mcp.shared.memory import create_client_server_memory_streams
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from hippo_brain import (
    analogue_service,
    analogue_tools,
    investigation_tools,
    investigations,
    procedure_service,
    procedure_tools,
    reconsideration,
    reconsideration_tools,
    reusable_evidence,
)
from hippo_brain import mcp as mcp_module
from hippo_brain.investigation_tools import register_investigation_tools

CHECKPOINT = {"question": "Why does the parser drop tokens", "next_observation": "Read the lexer"}
INSTRUMENTS = ("_tool_calls", "_tool_errors", "_tool_duration", "_result_outcomes", "_result_count")


@pytest.fixture
def reader(monkeypatch):
    reader = InMemoryMetricReader()
    meter = MeterProvider(metric_readers=[reader]).get_meter("test")
    for name in INSTRUMENTS:
        monkeypatch.setattr(mcp_module, name, getattr(mcp_module, name))
    monkeypatch.setattr(mcp_module, "get_meter", lambda: meter)
    mcp_module._init_telemetry_instruments()
    return reader


def points(reader) -> dict:
    data = reader.get_metrics_data()
    found = {}
    for resource in data.resource_metrics if data else ():
        for scope in resource.scope_metrics:
            for metric in scope.metrics:
                for point in metric.data.data_points:
                    key = (metric.name, tuple(sorted(point.attributes.items())))
                    found[key] = getattr(point, "value", None) or point.count
    return found


def count(found, metric, **labels) -> int:
    return found.get(("hippo.brain.mcp." + metric, tuple(sorted(labels.items()))), 0)


def call_all(server, calls):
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
                    results = [await client.call_tool(name, args) for name, args in calls]
                tasks.cancel_scope.cancel()
        return results

    return asyncio.run(run())


def investigation_server(tmp_path, source_class="history"):
    server = mcp_module._ObservedServer("opt-in-telemetry-test")
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    register_investigation_tools(
        server,
        {"enabled": True, "source_class": source_class, "projects": {"fixture": str(repo)}},
        str(tmp_path / "data"),
    )
    return server


def test_hit_empty_and_abstention_are_recorded(tmp_path, reader):
    server = investigation_server(tmp_path)
    saved, resumed, missing = call_all(
        server,
        [
            ("save_investigation", {"project": "fixture", "checkpoint": CHECKPOINT}),
            ("resume_investigation", {"project": "fixture", "query": "parser tokens"}),
            ("resume_investigation", {"project": "fixture", "ref": "checkpoint-" + "0" * 64}),
        ],
    )
    [excluded] = call_all(
        investigation_server(tmp_path, source_class="evaluation"),
        [("resume_investigation", {"project": "fixture", "query": "parser"})],
    )
    assert [item.structured_content["status"] for item in (saved, resumed, missing, excluded)] == [
        "saved",
        "checkpoint",
        "no_checkpoint",
        "abstained",
    ]

    found = points(reader)
    assert count(found, "tool_calls", tool="save_investigation") == 1
    assert count(found, "tool_calls", tool="resume_investigation") == 3
    assert count(found, "tool_duration", tool="resume_investigation") == 3
    assert count(found, "result_outcomes", tool="save_investigation", outcome="hit") == 1
    assert count(found, "result_outcomes", tool="resume_investigation", outcome="hit") == 1
    assert count(found, "result_outcomes", tool="resume_investigation", outcome="empty") == 1
    assert (
        count(
            found,
            "result_outcomes",
            tool="resume_investigation",
            outcome="abstained",
            reason="source_excluded",
        )
        == 1
    )
    assert not any(name.endswith("tool_errors") for name, _ in found)


def test_oversized_response_is_recorded_as_the_abstention_the_client_sees(
    tmp_path, reader, monkeypatch
):
    monkeypatch.setattr(investigation_tools, "MCP_RESULT_BYTES", 10)
    [saved] = call_all(
        investigation_server(tmp_path),
        [("save_investigation", {"project": "fixture", "checkpoint": CHECKPOINT})],
    )
    assert saved.structured_content == {"status": "abstained", "reason": "response_budget_exceeded"}

    found = points(reader)
    labels = {"tool": "save_investigation", "outcome": "abstained"}
    assert count(found, "result_outcomes", **labels, reason="response_budget_exceeded") == 1
    assert count(found, "result_outcomes", tool="save_investigation", outcome="hit") == 0


def test_rejected_arguments_and_raising_tools_count_one_call_and_one_error(tmp_path, reader):
    rejected, raised = call_all(
        investigation_server(tmp_path),
        [
            ("save_investigation", {"project": "fixture", "checkpoint": CHECKPOINT, "x": 1}),
            ("resume_investigation", {"project": "fixture", "ref": "not-a-reference"}),
        ],
    )
    assert rejected.is_error and raised.is_error

    found = points(reader)
    for tool in ("save_investigation", "resume_investigation"):
        assert count(found, "tool_calls", tool=tool) == 1
        assert count(found, "tool_errors", tool=tool) == 1
    assert not any(name.endswith("result_outcomes") for name, _ in found)


def test_status_table_edges(reader):
    secret = "private-project-name ghp_" + "A" * 36
    server = mcp_module._ObservedServer("opt-in-telemetry-test")

    def compare_reconsideration(query: str) -> dict[str, str]:
        if query == "new":
            return {"status": "status_added_later"}
        if query == "recheck":
            reason = "declared_file_identity_changed_or_unknown"
            return {"status": "procedure_recheck_required", "reason": reason}
        return {"status": "abstained", "reason": query}

    server.add_tool(compare_reconsideration, structured_output=True)
    call_all(
        server,
        [
            ("compare_reconsideration", {"query": "new"}),
            ("compare_reconsideration", {"query": "recheck"}),
            ("compare_reconsideration", {"query": secret}),
        ],
    )

    found = points(reader)
    tool = {"tool": "compare_reconsideration"}
    assert count(found, "result_outcomes", **tool, outcome="other") == 1
    assert count(found, "result_outcomes", **tool, outcome="abstained", reason="other") == 1
    withheld = {"outcome": "abstained", "reason": "declared_file_identity_changed_or_unknown"}
    assert count(found, "result_outcomes", **tool, **withheld) == 1
    assert secret not in repr(found)


def test_registered_tools_only_are_observed(tmp_path, reader):
    server = mcp_module._ObservedServer("opt-in-telemetry-test")
    [unknown] = call_all(
        server, [("save_investigation", {"project": "fixture", "checkpoint": CHECKPOINT})]
    )
    assert unknown.is_error
    assert points(reader) == {}


def test_tools_that_record_their_own_metrics_are_counted_once(tmp_db, reader, monkeypatch):
    _, db_path = tmp_db
    monkeypatch.setattr(mcp_module._state, "db_path", str(db_path))
    monkeypatch.setattr(mcp_module._state, "inference_client", None)
    call_all(mcp_module.mcp, [("search_knowledge", {"query": "cargo", "mode": "lexical"})] * 2)

    found = points(reader)
    assert count(found, "tool_calls", tool="search_knowledge") == 2


def test_telemetry_off_leaves_results_unchanged(tmp_path, monkeypatch):
    for name in INSTRUMENTS:
        monkeypatch.setattr(mcp_module, name, None)
    saved, missing, rejected = call_all(
        investigation_server(tmp_path),
        [
            ("save_investigation", {"project": "fixture", "checkpoint": CHECKPOINT}),
            ("resume_investigation", {"project": "fixture", "ref": "checkpoint-" + "0" * 64}),
            ("save_investigation", {"project": "fixture", "checkpoint": CHECKPOINT, "x": 1}),
        ],
    )
    assert saved.structured_content["status"] == "saved"
    assert missing.structured_content == {"status": "no_checkpoint"}
    assert rejected.is_error


def _agent_query_metrics(reader, monkeypatch, mode):
    from hippo_brain import retrieval

    monkeypatch.setattr(retrieval, "search", MagicMock(return_value=[]))
    monkeypatch.setattr(mcp_module, "_open_retrieval_conn", lambda: sqlite3.connect(":memory:"))
    monkeypatch.setattr(mcp_module, "capture_query", lambda *args, **kwargs: None)
    monkeypatch.setattr(mcp_module, "capture_decision", lambda *args, **kwargs: None)
    monkeypatch.setattr(mcp_module._state, "inference_client", None)
    monkeypatch.setattr(mcp_module._state, "classification_enabled", False)
    asyncio.run(mcp_module.agent_query("cargo", mode=mode))
    return {
        (name.removeprefix("hippo.brain.mcp."), labels)
        for name, labels in points(reader)
        if dict(labels).get("tool") == "agent_query"
    }


def test_agent_query_labels_a_valid_mode(reader, monkeypatch):
    recorded = _agent_query_metrics(reader, monkeypatch, "known")
    labels = (("mode", "known"), ("tool", "agent_query"))
    assert recorded == {
        ("tool_calls", labels),
        ("tool_duration", labels),
        ("result_count", labels),
        ("result_outcomes", (("mode", "known"), ("outcome", "empty"), ("tool", "agent_query"))),
    }


def test_agent_query_labels_an_unknown_mode_invalid(reader, monkeypatch):
    recorded = _agent_query_metrics(reader, monkeypatch, "private caller text")
    labels = (("mode", "invalid"), ("tool", "agent_query"))
    assert recorded == {
        ("tool_calls", labels),
        ("tool_errors", labels),
        ("result_count", labels),
        (
            "result_outcomes",
            (("mode", "invalid"), ("outcome", "degraded"), ("tool", "agent_query")),
        ),
    }


STATUS_MODULES = (
    investigations,
    investigation_tools,
    procedure_service,
    procedure_tools,
    analogue_service,
    analogue_tools,
    reconsideration,
    reconsideration_tools,
)
ABSTAIN_HELPERS = {"_abstain", "abstain"}


def _strings(node) -> set[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    if isinstance(node, ast.IfExp):
        return _strings(node.body) | _strings(node.orelse)
    return set()


def _subscript_assignment(statement, key):
    if (
        isinstance(statement, ast.Assign)
        and isinstance(target := statement.targets[0], ast.Subscript)
        and _strings(target.slice) == {key}
    ):
        return _strings(statement.value)
    return set()


def _produced(module, *, statuses: bool):
    """Status and abstention-reason literals a module can place in a tool result."""
    tree = ast.parse(inspect.getsource(module))
    functions = {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    sources = {
        node.targets[0].id: node.value.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and isinstance(node.targets[0], ast.Name)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Name)
    }
    found, reasons, unclassified = set(), set(), []
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            fields = {}
            for key, value in zip(node.keys, node.values):
                if key is None and isinstance(value, ast.Call) and value.func.id == "_base":
                    fields["status"] = _strings(value.args[0])
                elif key is not None:
                    fields[key.value] = _strings(value)
            found |= fields.get("status", set())
            if fields.get("status") == {"abstained"}:
                reasons |= fields.get("reason", set())
        elif isinstance(node, ast.Call) and getattr(node.func, "id", None) == "_base":
            found |= _strings(node.args[0])
        elif isinstance(node, ast.Call) and getattr(node.func, "id", None) in ABSTAIN_HELPERS:
            [arg] = node.args
            if isinstance(arg, ast.Name):
                returns = ast.walk(functions[sources[arg.id]])
                reasons |= {
                    r for n in returns if isinstance(n, ast.Return) for r in _strings(n.value)
                }
            elif isinstance(arg, ast.Subscript) and _strings(arg.slice) == {"reason"}:
                continue
            elif _strings(arg):
                reasons |= _strings(arg)
            else:
                unclassified.append(ast.unparse(node))
        for body in (getattr(node, "body", None), getattr(node, "orelse", None)):
            if not isinstance(body, list):
                continue
            for first, second in zip(body, body[1:]):
                status = _subscript_assignment(first, "status")
                found |= status
                if status:
                    reasons |= _subscript_assignment(second, "reason")
    assert not unclassified, unclassified
    return found if statuses else reasons


def test_every_produced_status_and_reason_is_classified():
    statuses = set().union(*(_produced(module, statuses=True) for module in STATUS_MODULES))
    reasons = set().union(
        *(_produced(module, statuses=False) for module in (*STATUS_MODULES, reusable_evidence))
    )
    assert statuses == set(mcp_module._OPT_IN_OUTCOMES)
    assert reasons == mcp_module._ABSTENTION_REASONS
