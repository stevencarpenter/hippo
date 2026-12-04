import hashlib
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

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
def harness_home(tmp_path, monkeypatch):
    """The harness's own HOME, with no XDG directory, so the live data dir is under tmp_path."""
    home = tmp_path / "harness-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    return home


@pytest.fixture(autouse=True)
def passwd_home(tmp_path, monkeypatch):
    """The password-database home, which no HOME setting changes; never the real one here."""
    home = tmp_path / "passwd-home"
    home.mkdir()
    entry = SimpleNamespace(pw_dir=str(home))
    monkeypatch.setattr(mcp_context, "pwd", SimpleNamespace(getpwuid=lambda _uid: entry))
    return home


@pytest.fixture(autouse=True)
def sdk_defaults(monkeypatch):
    """The variables the MCP SDK passes to every server, fixed for these tests."""
    defaults = {"HOME": "/harness-home", "PATH": "/usr/bin"}
    monkeypatch.setattr(mcp_context, "get_default_environment", lambda: dict(defaults))
    return defaults


def test_with_the_flag_the_harness_passes_its_key_in_the_merged_env(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "harness-key")
    server = {"command": "hippo-mcp", "env": {"HOME": "/private/home"}}
    env = isolated_server_env(server, JEV, forward_jev_key=True)
    assert env == {
        "HOME": "/private/home",
        "PATH": "/usr/bin",
        "HIPPO_JEV_KEY_SOCKET": "off",
        "TYPESAFE_API_KEY": "harness-key",
    }
    assert server["env"] == {"HOME": "/private/home"}, "the parsed config is not changed"


@pytest.mark.parametrize(
    "retrieval",
    [
        None,
        {"rerank": True, "rerank_backend": "local"},
        {"rerank": True, "rerank_backend": "rules"},
        {"rerank": False, "rerank_backend": "jev"},
    ],
)
def test_without_the_flag_a_replay_without_jev_gets_no_key(monkeypatch, retrieval):
    monkeypatch.setenv("TYPESAFE_API_KEY", "harness-key")
    config = {**REF, **({"retrieval": retrieval} if retrieval is not None else {})}
    env = isolated_server_env({"env": {"HOME": "/h"}}, config)
    assert env == {"HOME": "/h", "PATH": "/usr/bin", "HIPPO_JEV_KEY_SOCKET": "off"}, (
        "a leftover reference is ignored"
    )


@pytest.mark.parametrize("forward", [False, True])
@pytest.mark.parametrize("configured", [None, "", "on", "OFF"])
def test_the_child_never_reads_a_brain_key_socket(monkeypatch, forward, configured):
    """The harness sets HIPPO_JEV_KEY_SOCKET=off over any value in the server config env."""
    monkeypatch.setenv("TYPESAFE_API_KEY", "harness-key")
    server_env = {"HOME": "/h"}
    if configured is not None:
        server_env["HIPPO_JEV_KEY_SOCKET"] = configured
    config = JEV if forward else {}
    env = isolated_server_env({"env": server_env}, config, forward_jev_key=forward)
    assert env["HIPPO_JEV_KEY_SOCKET"] == "off"


@pytest.mark.parametrize("harness_key", ["harness-key", None])
def test_a_jev_config_without_the_flag_is_refused(monkeypatch, harness_key):
    if harness_key is None:
        monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    else:
        monkeypatch.setenv("TYPESAFE_API_KEY", harness_key)
    with pytest.raises(ValueError) as raised:
        isolated_server_env({"env": {"HOME": "/h"}}, JEV)
    assert "--forward-jev-key" in str(raised.value)
    assert "disable Jev reranking in the isolated config" in str(raised.value)


@pytest.mark.parametrize(
    "retrieval",
    [None, {"rerank": True, "rerank_backend": "local"}, {"rerank": False, "rerank_backend": "jev"}],
)
def test_the_flag_without_a_jev_config_is_refused(monkeypatch, retrieval):
    monkeypatch.setenv("TYPESAFE_API_KEY", "harness-key")
    config = {"retrieval": retrieval} if retrieval is not None else {}
    with pytest.raises(ValueError, match="needs an isolated config that enables Jev"):
        isolated_server_env({}, config, forward_jev_key=True)


@pytest.mark.parametrize("harness_key", [None, ""])
def test_the_flag_without_a_harness_key_is_refused(monkeypatch, harness_key):
    if harness_key is None:
        monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    else:
        monkeypatch.setenv("TYPESAFE_API_KEY", harness_key)
    with pytest.raises(ValueError, match="needs TYPESAFE_API_KEY in the harness environment"):
        isolated_server_env({}, JEV, forward_jev_key=True)


@pytest.mark.parametrize("key", ["secret key", "secret\nkey", "sécret-key", "secret\x7f"])
def test_the_flag_refuses_a_malformed_key_without_quoting_it(monkeypatch, key):
    monkeypatch.setenv("TYPESAFE_API_KEY", key)
    with pytest.raises(ValueError, match="TYPESAFE_API_KEY is malformed") as raised:
        isolated_server_env({}, JEV, forward_jev_key=True)
    assert "secret" not in str(raised.value) and "sécret" not in str(raised.value)


def test_the_flag_with_a_reference_is_refused(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "harness-key")
    with pytest.raises(ValueError, match="sets typesafe_api_key_op_ref"):
        isolated_server_env({}, {**JEV, **REF}, forward_jev_key=True)


@pytest.mark.parametrize("ref", ["   ", "\t", "op://v/i\nf", "op://v/i\rf", "op://\0", 0, False])
def test_the_flag_refuses_a_malformed_reference_as_hippo_mcp_does(monkeypatch, ref):
    """The harness applies jev.op_reference, as hippo-mcp does: a whitespace-only, multi-line or
    non-string reference is malformed, not absent, and the message does not quote it."""
    monkeypatch.setenv("TYPESAFE_API_KEY", "harness-key")
    config = {**JEV, "brain": {"typesafe_api_key_op_ref": ref}}
    with pytest.raises(ValueError, match="malformed typesafe_api_key_op_ref") as raised:
        isolated_server_env({}, config, forward_jev_key=True)
    assert "op://" not in str(raised.value)


def test_the_flag_accepts_an_empty_reference(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "harness-key")
    config = {**JEV, "brain": {"typesafe_api_key_op_ref": ""}}
    env = isolated_server_env({}, config, forward_jev_key=True)
    assert env["TYPESAFE_API_KEY"] == "harness-key"


@pytest.mark.parametrize("value", ["config-key", ""])
@pytest.mark.parametrize("forward", [False, True])
@pytest.mark.parametrize("config", [JEV, {}])
def test_a_typesafe_api_key_in_the_server_config_is_refused(monkeypatch, config, forward, value):
    """The harness owns TYPESAFE_API_KEY: a server config env value, even empty, is refused."""
    monkeypatch.setenv("TYPESAFE_API_KEY", "harness-key")
    with pytest.raises(ValueError, match="server config env sets TYPESAFE_API_KEY") as raised:
        isolated_server_env({"env": {"TYPESAFE_API_KEY": value}}, config, forward_jev_key=forward)
    assert "config-key" not in str(raised.value)


def test_main_passes_the_flag_to_replay(monkeypatch, tmp_path, capsys):
    calls = []

    async def fake_replay(*args, **kwargs):
        calls.append(kwargs["forward_jev_key"])
        return {}

    monkeypatch.setattr(mcp_context, "replay", fake_replay)
    monkeypatch.setattr(mcp_context.os, "umask", lambda _mask: 0o022)
    base = ["mcp_context", "--server-config", "s", "--cases", "c", "--out", str(tmp_path / "o")]
    for argv, expected in ((base, False), ([*base, "--forward-jev-key"], True)):
        monkeypatch.setattr("sys.argv", argv)
        mcp_context.main()
        assert calls[-1] is expected


def test_the_child_config_path_follows_the_child_environment(tmp_path):
    home, xdg = tmp_path / "home", tmp_path / "xdg"
    for base in (home / ".config", xdg):
        (base / "hippo").mkdir(parents=True)
        (base / "hippo/config.toml").write_text("")
    env = {"HOME": str(home), "XDG_CONFIG_HOME": str(xdg)}
    assert child_config_path(env) == xdg / "hippo/config.toml"
    for env in ({"HOME": str(home), "XDG_CONFIG_HOME": ""}, {"HOME": str(home)}):
        assert child_config_path(env) == home / ".config/hippo/config.toml"


@pytest.mark.parametrize(
    "env",
    [{"HOME": "/h", "XDG_CONFIG_HOME": "rel"}, {"HOME": "rel-home"}, {"HOME": "~/home"}, {}],
)
def test_a_relative_child_config_path_is_refused(env):
    with pytest.raises(ValueError, match="is not absolute"):
        child_config_path(env)


def test_a_missing_child_config_is_refused(tmp_path):
    with pytest.raises(ValueError, match="no isolated config at") as raised:
        child_config_path({"HOME": str(tmp_path)})
    assert str(tmp_path / ".config/hippo/config.toml") in str(raised.value)


@pytest.mark.parametrize(
    "storage",
    [
        {},
        {"data_dir": "~/data"},
        {"data_dir": "~"},
        {"data_dir": "~user/data"},
        {"data_dir": "/data/~/x"},
        {"data_dir": "rel-data"},
        {"data_dir": "./data"},
        {"data_dir": ""},
        {"data_dir": 7},
    ],
)
def test_a_data_dir_that_is_not_absolute_and_literal_is_refused(storage):
    config = Path("/iso/hippo/config.toml")
    with pytest.raises(ValueError, match="absolute path with no ~ component") as raised:
        mcp_context.child_data_dir(config, {"storage": storage})
    assert str(config) in str(raised.value)


def test_an_absolute_data_dir_is_used_as_written():
    config = {"storage": {"data_dir": "/iso/data"}}
    assert mcp_context.child_data_dir(Path("/c"), config) == Path("/iso/data")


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


def _database(directory, content):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "hippo.db").write_bytes(content)
    return directory / "hippo.db"


def _child_config(home, body):
    (home / ".config/hippo").mkdir(parents=True, exist_ok=True)
    (home / ".config/hippo/config.toml").write_text(body)


def test_the_snapshot_check_hashes_the_database_the_child_config_names(tmp_path, monkeypatch):
    harness, child = tmp_path / "harness", tmp_path / "child"
    monkeypatch.setenv("HOME", str(harness))
    _child_config(harness, f'[storage]\ndata_dir = "{harness / "data"}"\n')
    harness_db = _database(harness / "data", b"harness snapshot")
    child_db = _database(child / "data", b"child snapshot")
    _child_config(child, f'[storage]\ndata_dir = "{child / "data"}"\n')

    config, cases = _replay_inputs(tmp_path, {"HOME": child}, snapshot=child_db)
    _, _, database = load_inputs(config, cases, 1, 1)
    assert database == child_db.resolve()

    config, cases = _replay_inputs(tmp_path, {"HOME": child}, snapshot=harness_db)
    with pytest.raises(ValueError, match="changed server snapshot"):
        load_inputs(config, cases, 1, 1)


@pytest.mark.parametrize(
    "body", ["", '[storage]\ndata_dir = "~/data"\n', '[storage]\ndata_dir = "rel"\n']
)
def test_a_replay_without_an_absolute_data_dir_is_refused(tmp_path, monkeypatch, body):
    child = tmp_path / "child"
    monkeypatch.chdir(tmp_path)
    _child_config(child, body)
    # Databases at the places hippo-mcp would default to or expand to; none is hashed.
    for directory in (child / ".local/share/hippo", child / "data", tmp_path / "rel"):
        _database(directory, b"snapshot")
    config, cases = _replay_inputs(tmp_path, {"HOME": child}, cwd=tmp_path)
    with pytest.raises(ValueError, match="absolute path with no ~ component"):
        load_inputs(config, cases, 1, 1)


@pytest.mark.parametrize("live", ["home-default", "xdg-data", "home-config", "xdg-config"])
def test_a_replay_of_the_live_data_dir_is_refused_before_hashing(
    tmp_path, monkeypatch, harness_home, live
):
    """The live data dir follows the harness's config and data rules; the refusal comes before
    the database hash, so the live database is never read."""
    if live == "home-default":
        shared = harness_home / ".local/share/hippo"
    elif live == "xdg-data":
        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
        shared = tmp_path / "xdg-data/hippo"
    else:
        shared = tmp_path / "live-data"
        base = harness_home / ".config"
        if live == "xdg-config":
            base = tmp_path / "xdg-config"
            monkeypatch.setenv("XDG_CONFIG_HOME", str(base))
            # A leftover HOME config naming another directory is not the live config.
            _child_config(harness_home, f'[storage]\ndata_dir = "{tmp_path / "other"}"\n')
        (base / "hippo").mkdir(parents=True, exist_ok=True)
        (base / "hippo/config.toml").write_text(f'[storage]\ndata_dir = "{shared}"\n')
    database = _database(shared, b"live")
    child = tmp_path / "child"
    _child_config(child, f'[storage]\ndata_dir = "{shared}"\n')
    hashed, real_hash = [], mcp_context.file_hash
    monkeypatch.setattr(
        mcp_context, "file_hash", lambda path: hashed.append(path) or real_hash(path)
    )
    config, cases = _replay_inputs(tmp_path, {"HOME": child})
    with pytest.raises(ValueError, match="live data directory"):
        load_inputs(config, cases, 1, 1)
    assert all(Path(path).resolve() != database.resolve() for path in hashed)


def test_a_child_data_dir_that_aliases_the_live_one_is_refused(tmp_path, harness_home):
    live = harness_home / ".local/share/hippo"
    _database(live, b"live")
    alias = tmp_path / "alias"
    alias.symlink_to(live)
    child = tmp_path / "child"
    _child_config(child, f'[storage]\ndata_dir = "{alias}"\n')
    config, cases = _replay_inputs(tmp_path, {"HOME": child})
    with pytest.raises(ValueError, match="live data directory"):
        load_inputs(config, cases, 1, 1)


def _hash_spy(monkeypatch):
    hashed, real_hash = [], mcp_context.file_hash
    monkeypatch.setattr(
        mcp_context, "file_hash", lambda path: hashed.append(path) or real_hash(path)
    )
    return hashed


@pytest.mark.parametrize("link", ["hard", "symlink"])
@pytest.mark.parametrize("home", ["harness", "passwd"])
def test_a_child_database_that_links_to_the_live_file_is_refused_before_hashing(
    tmp_path, monkeypatch, harness_home, passwd_home, link, home
):
    """A separate child data_dir whose hippo.db is the live file, through a hard link or a
    symlink, is refused by st_dev and st_ino before any hash reads it."""
    root = harness_home if home == "harness" else passwd_home
    live = _database(root / ".local/share/hippo", b"live")
    child_data = tmp_path / "child-data"
    child_data.mkdir()
    if link == "hard":
        os.link(live, child_data / "hippo.db")
    else:
        (child_data / "hippo.db").symlink_to(live)
    child = tmp_path / "child"
    _child_config(child, f'[storage]\ndata_dir = "{child_data}"\n')
    hashed = _hash_spy(monkeypatch)
    config, cases = _replay_inputs(tmp_path, {"HOME": child}, snapshot=live)
    with pytest.raises(ValueError, match="is the live database"):
        load_inputs(config, cases, 1, 1)
    assert all(Path(path).resolve() != live.resolve() for path in hashed)
    assert all(Path(path).name != "hippo.db" for path in hashed)


@pytest.mark.parametrize("configured", [None, "~/custom-data", "absolute"])
def test_a_scratch_home_does_not_hide_the_live_data_dir_of_the_passwd_home(
    tmp_path, monkeypatch, harness_home, passwd_home, configured
):
    """The harness runs with a scratch HOME and XDG variables; the live data directory under the
    password-database home, with the default XDG rules, is still refused."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "scratch-config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "scratch-data"))
    if configured is None:
        shared = passwd_home / ".local/share/hippo"
    elif configured == "absolute":
        shared = tmp_path / "live-elsewhere"
        _child_config(passwd_home, f'[storage]\ndata_dir = "{shared}"\n')
    else:
        shared = passwd_home / "custom-data"
        _child_config(passwd_home, f'[storage]\ndata_dir = "{configured}"\n')
    live = _database(shared, b"live")
    assert mcp_context.passwd_data_dir() == shared
    assert mcp_context.live_data_dir() == tmp_path / "scratch-data/hippo"
    child = tmp_path / "child"
    _child_config(child, f'[storage]\ndata_dir = "{shared}"\n')
    hashed = _hash_spy(monkeypatch)
    config, cases = _replay_inputs(tmp_path, {"HOME": child}, snapshot=live)
    with pytest.raises(ValueError, match="live data directory"):
        load_inputs(config, cases, 1, 1)
    assert all(Path(path).resolve() != live.resolve() for path in hashed)


def test_an_isolated_copy_beside_both_live_dirs_is_accepted(tmp_path, harness_home, passwd_home):
    _database(harness_home / ".local/share/hippo", b"live")
    _database(passwd_home / ".local/share/hippo", b"live")
    copy = _database(tmp_path / "copy", b"live")
    child = tmp_path / "child"
    _child_config(child, f'[storage]\ndata_dir = "{copy.parent}"\n')
    config, cases = _replay_inputs(tmp_path, {"HOME": child}, snapshot=copy)
    _, _, database = load_inputs(config, cases, 1, 1)
    assert database == copy.resolve()


def test_the_same_file_compares_device_and_inode(tmp_path):
    first = tmp_path / "a.db"
    first.write_bytes(b"x")
    copy = tmp_path / "b.db"
    copy.write_bytes(b"x")
    os.link(first, tmp_path / "hard.db")
    (tmp_path / "soft.db").symlink_to(first)
    assert mcp_context.same_file(first, tmp_path / "hard.db")
    assert mcp_context.same_file(first, tmp_path / "soft.db")
    assert not mcp_context.same_file(first, copy)
    assert not mcp_context.same_file(first, tmp_path / "missing.db")
    assert not mcp_context.same_file(tmp_path / "missing.db", tmp_path / "missing.db")
    assert not mcp_context.same_file(first, first / "hippo.db")


def test_the_same_directory_compares_device_and_inode(tmp_path):
    first = tmp_path / "Data"
    first.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    assert mcp_context.same_directory(first, tmp_path / "x/../Data")
    assert not mcp_context.same_directory(first, other)
    assert not mcp_context.same_directory(first, tmp_path / "missing")
    assert mcp_context.same_directory(tmp_path / "missing", tmp_path / "missing")
    spelled = tmp_path / "data"
    if spelled.exists():  # a case-insensitive volume, such as the macOS default
        assert mcp_context.same_directory(first, spelled)


def test_an_unparsable_harness_config_is_refused(harness_home):
    _child_config(harness_home, "not toml [")
    with pytest.raises(ValueError, match="cannot parse the harness config"):
        mcp_context.live_data_dir()


def test_a_replay_without_a_child_config_is_refused(tmp_path):
    config, cases = _replay_inputs(tmp_path, {"HOME": tmp_path / "child"})
    with pytest.raises(ValueError, match="no isolated config at"):
        load_inputs(config, cases, 1, 1)


@pytest.mark.parametrize("server_env", [None, {}, {"XDG_CONFIG_HOME": "/x"}])
def test_a_server_config_without_an_env_home_is_refused(tmp_path, server_env):
    config, cases = _replay_inputs(tmp_path, server_env)
    with pytest.raises(ValueError, match="server config env does not set HOME"):
        load_inputs(config, cases, 1, 1)


def test_a_server_config_with_an_empty_env_home_is_refused(tmp_path):
    config, cases = _replay_inputs(tmp_path, {"HOME": "", "XDG_CONFIG_HOME": tmp_path})
    with pytest.raises(ValueError, match="empty HOME"):
        load_inputs(config, cases, 1, 1)


@pytest.mark.parametrize("forward", [True, False])
async def test_replay_passes_the_merged_env_to_the_server(
    tmp_path, monkeypatch, sdk_defaults, forward
):
    monkeypatch.setenv("TYPESAFE_API_KEY", "harness-key")
    home, xdg, data = tmp_path / "home", tmp_path / "xdg", tmp_path / "data"
    # A leftover config under HOME with a reference; hippo-mcp reads XDG_CONFIG_HOME instead.
    (home / ".config/hippo").mkdir(parents=True)
    (home / ".config/hippo/config.toml").write_text(
        '[brain]\ntypesafe_api_key_op_ref = "op://vault/item/field"\n'
    )
    (xdg / "hippo").mkdir(parents=True)
    (xdg / "hippo/config.toml").write_text(
        f'[storage]\ndata_dir = "{data}"\n'
        + ('[retrieval]\nrerank = true\nrerank_backend = "jev"\n' if forward else "")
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
        await replay(
            config,
            cases,
            out,
            max_calls=1,
            repeats=1,
            timeout_seconds=5,
            forward_jev_key=forward,
        )

    assert [params.env for params in captured] == [
        {
            **sdk_defaults,
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(xdg),
            "HIPPO_JEV_KEY_SOCKET": "off",
            **({"TYPESAFE_API_KEY": "harness-key"} if forward else {}),
        }
    ]
    inputs = json.loads((out / "inputs.json").read_text())
    assert inputs["typesafe_api_key_passed"] is forward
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
