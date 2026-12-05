import asyncio
import json

import pytest

from hippo_brain.bench import mcp_context
from hippo_brain.bench.mcp_context import isolated_server_env, response_hits, score_response


def test_wire_formats_and_source_bound_fact_scoring():
    case = {
        "id": "pins",
        "family": "policy",
        "tool": "agent_query",
        "arguments": {"query": "retain exact npm pins"},
        "judgments": {"support": 3, "workflow": 0},
        "facts": [{"id": "pins", "node_ids": ["support"], "any_text": ["retain exact npm pins"]}],
    }
    hits = [
        {"uuid": "workflow", "summary": "retain exact npm pins"},
        {"uuid": "support", "summary": "fixed preferences removed"},
    ]
    for wire in (
        {"structuredContent": {"hits": hits}},
        {"structuredContent": {"result": hits}},
        {"content": [{"type": "text", "text": json.dumps(hit)} for hit in hits]},
    ):
        assert response_hits(wire)[0] == hits
        score = score_response(case, wire, 5)
        assert score["known_support_recall"] == 1
        assert score["known_support_mrr"] == 0.5
        assert score["literal_fact_availability"] == {"pins": False}
    hits[1]["key_decisions"] = ["retain exact npm pins"]
    assert score_response(case, {"structuredContent": {"hits": hits}}, 5)[
        "literal_fact_availability"
    ] == {"pins": True}


def test_unknown_candidates_and_errors_remain_visible():
    case = {"id": "case", "family": "family", "tool": "agent_query", "judgments": {"support": 3}}
    score = score_response(case, {"structuredContent": {"hits": [{"uuid": "unjudged"}]}}, 1)
    assert score["graded"]["unjudged_returned"] == 1
    assert score["graded"]["ndcg_at_5"] is None
    for wire in (
        {"isError": True},
        {"structuredContent": {"error": "failed"}},
        {"content": [{"type": "text", "text": "not JSON context"}]},
        {"structuredContent": {"hits": [{"uuid": "support"}, {"uuid": "support"}]}},
    ):
        assert not score_response(case, wire, 1)["success"]
    duplicates = {"structuredContent": {"hits": [{"uuid": "support"}, {"uuid": "support"}]}}
    assert score_response(case, duplicates, 1)["known_support_recall"] == 1


def test_truncation_marker_does_not_fail_a_response():
    """Search tools end a cut result with a marker entry that is not a hit."""
    hits = [{"uuid": "support", "summary": "x"}]
    marker = {"truncated": True, "omitted_hits": 3, "hint": "..."}
    got, metadata = response_hits({"structuredContent": {"result": [*hits, marker]}})
    assert got == hits
    assert metadata["parsed_context"] is True


_OFF = {"HIPPO_JEV_KEY_SOCKET": "off", "HIPPO_JEV_RERANK": "off"}


def test_replay_env_turns_the_key_socket_and_jev_reranking_off_over_the_server_config():
    server = {"env": {"HOME": "/isolated", "HIPPO_JEV_KEY_SOCKET": "on", "HIPPO_JEV_RERANK": "on"}}
    env = isolated_server_env(server)
    assert env == {"HOME": "/isolated", **_OFF}
    assert server["env"]["HIPPO_JEV_KEY_SOCKET"] == "on"
    assert server["env"]["HIPPO_JEV_RERANK"] == "on"
    assert isolated_server_env({}) == _OFF


def test_replay_env_drops_a_typesafe_key_that_the_server_config_supplies():
    server = {"env": {"HOME": "/isolated", "TYPESAFE_API_KEY": "config-key"}}
    env = isolated_server_env(server)
    assert env == {"HOME": "/isolated", **_OFF}
    assert server["env"]["TYPESAFE_API_KEY"] == "config-key", "the config is not changed"


def test_replay_passes_the_isolated_env_to_the_child(tmp_path, monkeypatch):
    server = {
        "command": "hippo-mcp",
        "args": ["--stdio"],
        "cwd": "/isolated",
        "env": {"HOME": "/isolated", "HIPPO_JEV_KEY_SOCKET": "on", "TYPESAFE_API_KEY": "k"},
    }
    # replay() resolves its paths through external_path, which reads ~/.config/hippo/config.toml:
    # keep that read and the XDG roots inside tmp_path.
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
    manifest = {"cases": [], "source_audit_sha256": "audit"}
    monkeypatch.setattr(
        mcp_context, "load_inputs", lambda *_a: (manifest, server, tmp_path / "hippo.db")
    )
    monkeypatch.setattr(mcp_context, "file_hash", lambda _p: "hash")
    launched = []

    class Launched(Exception):
        pass

    def stdio_client(params, errlog):
        launched.append(params)
        raise Launched

    monkeypatch.setattr(mcp_context, "stdio_client", stdio_client)
    with pytest.raises(Launched):
        asyncio.run(
            mcp_context.replay(
                tmp_path / "config.toml",
                tmp_path / "cases.json",
                tmp_path / "out",
                max_calls=1,
                repeats=1,
                timeout_seconds=5,
            )
        )
    [params] = launched
    assert params.env == isolated_server_env(server)
    assert params.env == {"HOME": "/isolated", **_OFF}
    assert (params.command, params.args, str(params.cwd)) == ("hippo-mcp", ["--stdio"], "/isolated")
