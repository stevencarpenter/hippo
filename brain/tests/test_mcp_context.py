import json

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


def test_replay_env_turns_the_key_socket_off_over_the_server_config():
    server = {"env": {"HOME": "/isolated", "HIPPO_JEV_KEY_SOCKET": "on"}}
    env = isolated_server_env(server)
    assert env == {"HOME": "/isolated", "HIPPO_JEV_KEY_SOCKET": "off"}
    assert server["env"]["HIPPO_JEV_KEY_SOCKET"] == "on"
    assert isolated_server_env({}) == {"HIPPO_JEV_KEY_SOCKET": "off"}
