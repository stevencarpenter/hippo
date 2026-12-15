import ast
import asyncio
import inspect
import sqlite3
from collections import Counter
from typing import Any

import anyio
import pytest
from unittest.mock import MagicMock

from mcp import ClientSession
from mcp.shared.exceptions import MCPError
from mcp.shared.memory import create_client_server_memory_streams
from mcp.types import CallToolResult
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
from tests.test_reconsideration import request as reconsideration_request

CHECKPOINT = {"question": "Why does the parser drop tokens", "next_observation": "Read the lexer"}
INSTRUMENTS = ("_tool_calls", "_tool_errors", "_tool_duration", "_result_outcomes", "_result_count")
SECRET = "private-project-name ghp_" + "A" * 36

OUTCOMES = {
    "saved": "hit",
    "checkpoint": "hit",
    "procedure_candidate": "hit",
    "analogue_candidate": "hit",
    "analogue_candidates": "hit",
    "comparison": "hit",
    "no_checkpoint": "empty",
    "no_analogue": "empty",
    "no_match": "empty",
    "abstained": "abstained",
    "procedure_recheck_required": "abstained",
    "status_added_later": "other",
}
REASONS = (
    "ambiguous_identity",
    "artifact_not_authorized",
    "artifact_unavailable",
    "circular_lineage",
    "declared_file_identity_changed_or_unknown",
    "dependency_budget_exceeded",
    "disclosure_not_authorized",
    "disclosure_policy_or_root_changed",
    "expired_or_future_checkpoint",
    "future_evidence",
    "input_budget_exceeded",
    "invalid_derivation_order",
    "missing_evidence",
    "missing_lineage",
    "missing_origin",
    "response_budget_exceeded",
    "retracted_evidence",
    "source_changed_during_binding",
    "source_changed_during_derivation",
    "source_changed_or_binding_mismatch",
    "source_changed_or_unavailable",
    "source_excluded",
    "source_not_authorized",
    "source_scope_unavailable",
    "source_unavailable",
    "superseded_evidence",
)
DRAFT = {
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
                    name = metric.name.removeprefix("hippo.brain.mcp.")
                    key = (name, tuple(sorted(point.attributes.items())))
                    found[key] = getattr(point, "value", None) or point.count
    return found


def count(found, metric, **labels) -> int:
    return found.get((metric, tuple(sorted(labels.items()))), 0)


def point(metric, **labels):
    return (metric, tuple(sorted(labels.items())))


def in_session(server, use_client):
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
                    result = await use_client(client)
                tasks.cancel_scope.cancel()
        return result

    return asyncio.run(run())


def call_all(server, calls):
    async def use_client(client):
        return [await client.call_tool(name, args) for name, args in calls]

    return in_session(server, use_client)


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


def echo_server():
    server = mcp_module._ObservedServer("opt-in-telemetry-test")

    def compare_reconsideration(frame: dict[str, Any]) -> dict[str, Any]:
        return frame

    server.add_tool(compare_reconsideration, structured_output=True)
    return server


def _write_config(tmp_path, enabled: bool) -> None:
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    path = tmp_path / "config" / "hippo" / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    on = "true" if enabled else "false"
    path.write_text(f"""
[inference]
base_url = "http://127.0.0.1:9/v1"
[models]
query = "fixture-model"
[investigations]
enabled = {on}
source_class = "history"
[investigations.projects]
fixture = "{repo}"
[procedures]
enabled = {on}
source_class = "evaluation"
[procedures.projects]
fixture = "{repo}"
[analogues]
enabled = {on}
[analogues.projects]
fixture = "{repo}"
[reconsideration]
enabled = {on}
""")


@pytest.fixture
def real_server(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    state = vars(mcp_module._state).copy()
    _write_config(tmp_path, enabled=True)
    mcp_module._init_state()
    mcp_module._state.inference_client = None
    yield mcp_module.mcp
    _write_config(tmp_path, enabled=False)
    mcp_module._init_state()
    vars(mcp_module._state).update(state)


def test_each_opt_in_tool_is_observed_once_per_call(real_server, reader):
    no_match = reconsideration_request()
    no_match["query"] = "zebra quokka"
    rejected_comparison = reconsideration_request()
    rejected_comparison["unexpected"] = 1
    bind = {
        "project": "fixture",
        "refs": ["shell-1"],
        "source_snapshot_sha256": "0" * 64,
        "draft": DRAFT,
        "bindings": {"package": "sample"},
    }
    propose = {"project": "fixture", "query": "Check package", "refs": ["shell-1"]}
    find = {"scope": "approved", "query": "prevent duplicate work"}
    calls = [
        ("save_investigation", {"project": "fixture", "checkpoint": CHECKPOINT}, ("hit",)),
        ("save_investigation", {"project": "fixture", "checkpoint": CHECKPOINT, "x": 1}, None),
        ("resume_investigation", {"project": "fixture", "query": "parser tokens"}, ("hit",)),
        (
            "resume_investigation",
            {"project": "fixture", "ref": "checkpoint-" + "0" * 64},
            ("empty",),
        ),
        ("resume_investigation", {"project": "fixture", "ref": "not-a-reference"}, None),
        ("propose_procedure", propose, ("abstained", "source_excluded")),
        ("propose_procedure", {"project": "fixture"}, None),
        ("bind_procedure", bind, ("abstained", "source_excluded")),
        ("bind_procedure", {"project": "fixture"}, None),
        ("find_implementation_analogues", find, ("abstained", "disclosure_not_authorized")),
        ("find_implementation_analogues", {**find, "unexpected": 1}, None),
        ("compare_reconsideration", reconsideration_request(), ("hit",)),
        ("compare_reconsideration", no_match, ("empty",)),
        ("compare_reconsideration", rejected_comparison, None),
    ]
    results = call_all(real_server, [(name, args) for name, args, _ in calls])
    assert [result.is_error for result in results] == [want is None for *_, want in calls]

    expected = Counter()
    for tool, _, want in calls:
        expected[point("tool_calls", tool=tool)] += 1
        if want is None:
            expected[point("tool_errors", tool=tool)] += 1
            continue
        expected[point("tool_duration", tool=tool)] += 1
        outcome = {"outcome": want[0], **({"reason": want[1]} if len(want) > 1 else {})}
        expected[point("result_outcomes", tool=tool, **outcome)] += 1
    assert points(reader) == dict(expected)


@pytest.mark.parametrize(("status", "outcome"), OUTCOMES.items())
def test_status_outcome_table(reader, status, outcome):
    frame = {"status": status, "reason": "source_excluded"}
    [result] = call_all(echo_server(), [("compare_reconsideration", {"frame": frame})])
    assert result.structured_content == frame

    labels = {
        "outcome": outcome,
        **({"reason": "source_excluded"} if outcome == "abstained" else {}),
    }
    tool = "compare_reconsideration"
    assert points(reader) == {
        point("tool_calls", tool=tool): 1,
        point("tool_duration", tool=tool): 1,
        point("result_outcomes", tool=tool, **labels): 1,
    }


def test_only_allowlisted_reasons_become_labels(reader):
    rejected = [
        {"status": "abstained", "reason": "reason_added_later"},
        {"status": "abstained", "reason": ["source_excluded"]},
        {"status": "abstained", "reason": 7},
        {"status": "abstained", "reason": SECRET},
        {"status": "abstained"},
    ]
    frames = [{"status": "abstained", "reason": reason} for reason in REASONS] + rejected
    results = call_all(echo_server(), [("compare_reconsideration", {"frame": f}) for f in frames])
    assert [result.structured_content for result in results] == frames

    found = points(reader)
    outcomes = {key: value for key, value in found.items() if key[0] == "result_outcomes"}
    tool = "compare_reconsideration"
    assert outcomes == {
        **{
            point("result_outcomes", tool=tool, outcome="abstained", reason=reason): 1
            for reason in REASONS
        },
        point("result_outcomes", tool=tool, outcome="abstained", reason="other"): len(rejected),
    }
    assert SECRET not in repr(found)


def test_unclassifiable_results_reach_the_client_as_other(reader):
    server = echo_server()

    def save_investigation(text: str) -> str:
        return text

    server.add_tool(save_investigation, structured_output=False)
    frames = [{"status": ["saved"]}, {"status": 1}, {"status": None}, {"note": "no status"}]
    results = call_all(
        server,
        [("compare_reconsideration", {"frame": frame}) for frame in frames]
        + [("save_investigation", {"text": "plain text"})],
    )
    assert [result.structured_content for result in results[:-1]] == frames
    assert results[-1].structured_content is None
    assert results[-1].content[0].text == "plain text"
    assert not any(result.is_error for result in results)

    found = points(reader)
    assert count(found, "result_outcomes", tool="compare_reconsideration", outcome="other") == 4
    assert count(found, "result_outcomes", tool="save_investigation", outcome="other") == 1
    assert not any(key[0] == "tool_errors" for key in found)


def test_a_non_dict_frame_is_other_at_the_server_boundary(reader):
    server = mcp_module._ObservedServer("opt-in-telemetry-test")
    frame = CallToolResult.model_construct(content=[], structured_content=["saved"])

    def resume_investigation() -> CallToolResult:
        return frame

    server.add_tool(resume_investigation)
    assert asyncio.run(server.call_tool("resume_investigation", {})) is frame
    found = points(reader)
    assert count(found, "result_outcomes", tool="resume_investigation", outcome="other") == 1


def test_failed_and_cancelled_calls_record_one_error_and_no_outcome(reader):
    server = mcp_module._ObservedServer("opt-in-telemetry-test")
    started = []

    def save_investigation() -> dict[str, str]:
        raise RuntimeError("backend failed")

    async def resume_investigation() -> dict[str, str]:
        started.append(True)
        await anyio.sleep_forever()
        return {"status": "checkpoint"}

    server.add_tool(save_investigation, structured_output=True)
    server.add_tool(resume_investigation, structured_output=True)

    async def use_client(client):
        failed = await client.call_tool("save_investigation", {})
        with pytest.raises(MCPError):
            await client.call_tool("resume_investigation", {}, read_timeout_seconds=0.2)
        return failed

    assert in_session(server, use_client).is_error

    async def cancel_directly():
        call = asyncio.create_task(server.call_tool("resume_investigation", {}))
        async with asyncio.timeout(5):
            while len(started) < 2:
                await asyncio.sleep(0)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call

    asyncio.run(cancel_directly())
    assert points(reader) == {
        point("tool_calls", tool="save_investigation"): 1,
        point("tool_errors", tool="save_investigation"): 1,
        point("tool_calls", tool="resume_investigation"): 2,
        point("tool_errors", tool="resume_investigation"): 2,
    }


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


def test_registered_tools_only_are_observed(reader):
    server = mcp_module._ObservedServer("opt-in-telemetry-test")
    [unknown] = call_all(
        server, [("save_investigation", {"project": "fixture", "checkpoint": CHECKPOINT})]
    )
    assert unknown.is_error
    assert points(reader) == {}


def test_tools_that_record_their_own_metrics_are_counted_once(
    tmp_db, tmp_path, reader, monkeypatch
):
    _, db_path = tmp_db
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.delenv("HIPPO_QUERY_CAPTURE", raising=False)
    monkeypatch.setattr(mcp_module, "capture_query", lambda *args, **kwargs: None)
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


AGENT_QUERY_SUCCESS = ("tool_calls", "tool_duration", "result_count", ("result_outcomes", "empty"))
AGENT_QUERY_FAILURE = ("tool_calls", "tool_errors", "result_count", ("result_outcomes", "degraded"))


@pytest.mark.parametrize(
    ("arguments", "budget", "label", "recorded"),
    [
        ({"mode": "known"}, None, "known", AGENT_QUERY_SUCCESS),
        ({"mode": "recent", "source": "unknown"}, None, "recent", AGENT_QUERY_FAILURE),
        ({"mode": SECRET}, None, "invalid", AGENT_QUERY_FAILURE),
        ({"mode": "known"}, 1, "known", AGENT_QUERY_FAILURE),
    ],
    ids=["success", "rejected-parameters", "invalid-mode", "response-budget"],
)
def test_agent_query_labels_every_exit_path_with_its_mode(
    reader, monkeypatch, arguments, budget, label, recorded
):
    from hippo_brain import retrieval

    monkeypatch.setattr(retrieval, "search", MagicMock(return_value=[]))
    monkeypatch.setattr(mcp_module, "_open_retrieval_conn", lambda: sqlite3.connect(":memory:"))
    monkeypatch.setattr(mcp_module, "capture_query", lambda *args, **kwargs: None)
    monkeypatch.setattr(mcp_module, "capture_decision", lambda *args, **kwargs: None)
    monkeypatch.setattr(mcp_module._state, "inference_client", None)
    monkeypatch.setattr(mcp_module._state, "classification_enabled", False)
    if budget is not None:
        monkeypatch.setattr(mcp_module, "RESULT_BUDGET_CHARS", budget)

    [result] = call_all(mcp_module.mcp, [("agent_query", {"query": "cargo", **arguments})])
    assert ("error" in result.structured_content) == (recorded is AGENT_QUERY_FAILURE)

    expected = set()
    for entry in recorded:
        metric, *outcome = (entry,) if isinstance(entry, str) else entry
        labels = {"tool": "agent_query", "mode": label}
        expected.add(point(metric, **labels, **({"outcome": outcome[0]} if outcome else {})))
    assert set(points(reader)) == expected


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
