import hashlib
import json
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from hippo_brain.bench import mcp_context
from hippo_brain.bench.mcp_context import (
    child_config_path,
    isolated_server_env,
    load_inputs,
    replay,
    response_hits,
    score_response,
)

JEV = {"retrieval": {"rerank": True, "rerank_backend": "jev"}}
REF = {"brain": {"typesafe_api_key_op_ref": "op://vault/item/field"}}


@pytest.fixture(autouse=True)
def sdk_defaults(monkeypatch):
    """The variables the MCP SDK passes to every server, fixed for these tests."""
    defaults = {"HOME": "/harness-home", "PATH": "/usr/bin"}
    monkeypatch.setattr(mcp_context, "get_default_environment", lambda: dict(defaults))
    return defaults


def test_with_jev_the_harness_passes_its_key_in_the_merged_env(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "harness-key")
    server = {"command": "hippo-mcp", "env": {"HOME": "/private/home"}}
    env = isolated_server_env(server, JEV)
    assert env == {"HOME": "/private/home", "PATH": "/usr/bin", "TYPESAFE_API_KEY": "harness-key"}
    assert server["env"] == {"HOME": "/private/home"}, "the parsed config is not changed"


def test_without_a_harness_key_the_env_holds_no_key(monkeypatch):
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    assert isolated_server_env({"env": {"HOME": "/h"}}, JEV) == {"HOME": "/h", "PATH": "/usr/bin"}
    assert isolated_server_env({}, JEV) == {"HOME": "/harness-home", "PATH": "/usr/bin"}


def test_a_jev_config_with_a_reference_is_refused(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "harness-key")
    with pytest.raises(ValueError, match="typesafe_api_key_op_ref"):
        isolated_server_env({}, {**JEV, **REF})


@pytest.mark.parametrize(
    "retrieval",
    [
        None,
        {"rerank": True, "rerank_backend": "local"},
        {"rerank": True, "rerank_backend": "rules"},
        {"rerank": False, "rerank_backend": "jev"},
    ],
)
def test_a_replay_without_jev_ignores_a_reference_and_gets_no_key(monkeypatch, retrieval):
    monkeypatch.setenv("TYPESAFE_API_KEY", "harness-key")
    config = {**REF, **({"retrieval": retrieval} if retrieval is not None else {})}
    env = isolated_server_env({"env": {"HOME": "/h"}}, config)
    assert "TYPESAFE_API_KEY" not in env


def test_an_empty_key_in_the_server_config_opts_out(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "harness-key")
    env = isolated_server_env({"env": {"TYPESAFE_API_KEY": ""}}, JEV)
    assert env["TYPESAFE_API_KEY"] == "", "the harness key never overrides the opt-out"


@pytest.mark.parametrize("config", [JEV, {}])
def test_a_plaintext_key_in_the_server_config_is_refused(monkeypatch, config):
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    with pytest.raises(ValueError, match="plaintext key in a config file") as raised:
        isolated_server_env({"env": {"TYPESAFE_API_KEY": "config-key"}}, config)
    assert "config-key" not in str(raised.value)


def test_the_child_config_path_follows_the_child_environment():
    assert child_config_path({}, {"HOME": "/h", "XDG_CONFIG_HOME": "/x"}) == Path(
        "/x/hippo/config.toml"
    )
    assert child_config_path({}, {"HOME": "/h", "XDG_CONFIG_HOME": ""}) == Path(
        "/h/.config/hippo/config.toml"
    )
    assert child_config_path({"cwd": "/w"}, {"HOME": "/h", "XDG_CONFIG_HOME": "rel"}) == Path(
        "/w/rel/hippo/config.toml"
    )


def _no_passwd(monkeypatch):
    def getpwuid(_uid):
        raise AssertionError("the password database was read")

    monkeypatch.setattr(mcp_context.pwd, "getpwuid", getpwuid)


def test_the_child_config_path_reads_no_home_when_xdg_config_home_is_set(monkeypatch):
    _no_passwd(monkeypatch)
    for env in ({"XDG_CONFIG_HOME": "/x"}, {"HOME": "", "XDG_CONFIG_HOME": "/x"}):
        assert child_config_path({}, env) == Path("/x/hippo/config.toml")


def test_the_child_config_path_uses_the_passwd_home_only_without_home(monkeypatch):
    monkeypatch.setattr(
        mcp_context.pwd, "getpwuid", lambda _uid: type("Entry", (), {"pw_dir": "/pw"})
    )
    assert child_config_path({}, {}) == Path("/pw/.config/hippo/config.toml")
    assert child_config_path({}, {"XDG_CONFIG_HOME": ""}) == Path("/pw/.config/hippo/config.toml")
    _no_passwd(monkeypatch)
    assert child_config_path({}, {"HOME": "/h"}) == Path("/h/.config/hippo/config.toml")


def test_an_empty_child_home_is_refused(monkeypatch):
    _no_passwd(monkeypatch)
    with pytest.raises(ValueError, match="empty HOME"):
        child_config_path({}, {"HOME": ""})


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _replay_inputs(tmp_path, server_env, *, cwd=None, snapshot=None):
    """A server config with this env, and a case manifest whose snapshot hash is that file's."""
    audit = tmp_path / "audit.json"
    audit.write_text("{}")
    cases = tmp_path / "cases.json"
    case = {"id": "c", "family": "f", "tool": "agent_query", "arguments": {}, "judgments": {}}
    cases.write_text(
        json.dumps(
            {
                "source_audit": str(audit),
                "source_audit_sha256": _sha(audit),
                "snapshot_sha256": _sha(snapshot) if snapshot else "0" * 64,
                "cases": [case],
            }
        )
    )
    env = ", ".join(f'{key} = "{value}"' for key, value in (server_env or {}).items())
    config = tmp_path / "server.toml"
    config.write_text(
        '[mcp_servers.hippo]\ncommand = "hippo-mcp"\n'
        + (f'cwd = "{cwd}"\n' if cwd else "")
        + (f"env = {{ {env} }}\n" if server_env is not None else "")
    )
    return config, cases


@pytest.mark.parametrize("server_env", [None, {}, {"XDG_CONFIG_HOME": "/x"}])
def test_a_server_config_without_an_env_home_is_refused(tmp_path, server_env):
    config, cases = _replay_inputs(tmp_path, server_env)
    with pytest.raises(ValueError, match="server config env does not set HOME"):
        load_inputs(config, cases, 1, 1)


def test_a_server_config_with_an_empty_env_home_is_refused(tmp_path):
    config, cases = _replay_inputs(tmp_path, {"HOME": "", "XDG_CONFIG_HOME": tmp_path})
    with pytest.raises(ValueError, match="empty HOME"):
        load_inputs(config, cases, 1, 1)


async def test_replay_passes_the_merged_env_to_the_server(tmp_path, monkeypatch, sdk_defaults):
    monkeypatch.setenv("TYPESAFE_API_KEY", "harness-key")
    home, xdg, data = tmp_path / "home", tmp_path / "xdg", tmp_path / "data"
    # A leftover config under HOME with a reference; hippo-mcp reads XDG_CONFIG_HOME instead.
    (home / ".config/hippo").mkdir(parents=True)
    (home / ".config/hippo/config.toml").write_text(
        '[brain]\ntypesafe_api_key_op_ref = "op://vault/item/field"\n'
    )
    (xdg / "hippo").mkdir(parents=True)
    (xdg / "hippo/config.toml").write_text(
        f'[storage]\ndata_dir = "{data}"\n[retrieval]\nrerank = true\nrerank_backend = "jev"\n'
    )
    data.mkdir()
    (data / "hippo.db").write_bytes(b"snapshot")
    audit = tmp_path / "audit.json"
    audit.write_text("{}")
    cases = tmp_path / "cases.json"
    cases.write_text(
        json.dumps(
            {
                "source_audit": str(audit),
                "source_audit_sha256": _sha(audit),
                "snapshot_sha256": _sha(data / "hippo.db"),
                "cases": [
                    {
                        "id": "c",
                        "family": "f",
                        "tool": "agent_query",
                        "arguments": {"query": "q"},
                        "judgments": {"n": 3},
                    }
                ],
            }
        )
    )
    config = tmp_path / "server.toml"
    config.write_text(
        f'[mcp_servers.hippo]\ncommand = "hippo-mcp"\n'
        f'env = {{ HOME = "{home}", XDG_CONFIG_HOME = "{xdg}" }}\n'
    )
    captured = []

    class Stop(Exception):
        pass

    @asynccontextmanager
    async def fake_stdio_client(params, errlog):
        captured.append(params)
        raise Stop
        yield

    monkeypatch.setattr(mcp_context, "stdio_client", fake_stdio_client)
    out = tmp_path / "out"
    with pytest.raises(Stop):
        await replay(config, cases, out, max_calls=1, repeats=1, timeout_seconds=5)

    assert [params.env for params in captured] == [
        {
            **sdk_defaults,
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(xdg),
            "TYPESAFE_API_KEY": "harness-key",
        }
    ]
    inputs = json.loads((out / "inputs.json").read_text())
    assert inputs["typesafe_api_key_passed"] is True
    assert "harness-key" not in (out / "inputs.json").read_text()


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
