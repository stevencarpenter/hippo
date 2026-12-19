"""The pi container test bed commands, without Docker."""

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from hippo_brain.bench import agent_benefit_ledger as ledger
from hippo_brain.bench import agent_benefit_recipes as recipes
from hippo_brain.bench import agent_benefit_testbed as testbed
from hippo_brain.bench import agent_benefit_testbed_cohort as cohort
from hippo_brain.bench import agent_benefit_testbed_fixture as fixture
from hippo_brain.bench.agent_benefit_study import ScheduleEntry

# No test calls the real docker client: a timed out _run sends docker kill.
pytestmark = pytest.mark.usefixtures("fake_docker")


def mounts(command):
    return [command[i + 1] for i, arg in enumerate(command) if arg == "-v"]


def test_agent_container_mounts_only_the_run_repo_read_write(tmp_path):
    command = testbed.agent_command("img", "n", "net", tmp_path, "omlx/m", "low")
    assert mounts(command) == [
        f"{tmp_path / 'repo'}:/work/repo",
        f"{tmp_path / 'prompt.txt'}:/run/task/prompt.txt:ro",
    ]
    for flag in ("--read-only", "--cap-drop", "--pids-limit", "--memory"):
        assert flag in command
    assert command[command.index("--cap-drop") + 1] == "ALL"
    assert "no-new-privileges" in command
    assert "seccomp=unconfined" not in command
    assert command[command.index("--network") + 1] == "net"
    assert command[command.index("-e") + 1] == "HIPPO_RUN_KEY"
    assert not any(arg.startswith("HIPPO_RUN_KEY=") for arg in command)


def test_relay_container_mounts_only_its_own_directory(tmp_path):
    command = testbed.relay_command("img", "r", tmp_path / "relay")
    assert mounts(command) == [f"{tmp_path / 'relay'}:/relay"]
    assert "--network" not in command
    assert command[command.index("img") + 1 :][:3] == [
        testbed.RELAY_PYTHON,
        "-m",
        "hippo_brain.bench.agent_benefit_testbed_relay",
    ]


def test_isolation_probe_runs_on_the_run_network():
    command = testbed.probe_command("img", "p", "net")
    assert command[command.index("--network") + 1] == "net"
    assert mounts(command) == []
    assert testbed.ISOLATED == {
        "internet": None,
        "host": None,
        "docker_host": None,
        "ip_literal": False,
        "relay": 401,
        "dns": False,
        "task_sources": [],
    }


def probe(monkeypatch, capsys, reachable=()):
    """Run the isolation probe on a network without name lookup, where the relay refuses
    the request and only the reachable URLs or addresses answer."""
    import glob
    import socket
    import urllib.error
    import urllib.request

    def lookup(*args, **kwargs):
        raise socket.gaierror("no name lookup")

    def connect(address, timeout=None):
        if address[0] not in reachable:
            raise OSError("unreachable")
        return socket.socket()

    def urlopen(url, timeout=None):
        if url.startswith("http://relay:"):
            raise urllib.error.HTTPError(url, 401, "unauthorized", None, None)
        if any(url.startswith(prefix) for prefix in reachable):
            return type("Response", (), {"status": 200})()
        raise urllib.error.URLError("unreachable")

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(socket, "create_connection", connect)
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(glob, "glob", lambda *args, **kwargs: [])
    exec(testbed.ISOLATION_PROBE, {})
    return json.loads(capsys.readouterr().out)


def test_the_isolation_probe_passes_a_network_without_an_exit(monkeypatch, capsys):
    assert probe(monkeypatch, capsys) == testbed.ISOLATED


@pytest.mark.parametrize("reachable", ["1.1.1.1", "http://host.docker.internal:"])
def test_a_network_that_reaches_out_without_a_name_is_not_isolated(reachable, monkeypatch, capsys):
    assert probe(monkeypatch, capsys, (reachable,)) != testbed.ISOLATED


def test_agent_runs_pi_with_only_the_task_tools_and_model(tmp_path):
    command = testbed.agent_command("img", "n", "net", tmp_path, "omlx/m", "low")
    pi = command[command.index("testbed-pi") + 1 :]
    for flag in testbed.PI_FLAGS:
        assert flag in pi
    assert pi[pi.index("--tools") + 1] == "read,bash,edit,write"
    assert "--no-mcp" in pi
    assert "builtin:mcp" not in pi
    assert pi[pi.index("--model") + 1] == "omlx/m"
    assert pi[pi.index("--thinking") + 1] == "low"
    assert pi[-1] == "@/run/task/prompt.txt"


def test_treatment_adds_the_hippo_mount_and_exactly_the_recipe_tools(tmp_path):
    command = testbed.agent_command("img", "n", "net", tmp_path, "omlx/m", "low", "treatment")
    assert mounts(command)[-1] == f"{tmp_path / 'hippo'}:/hippo"
    pi = command[command.index("testbed-pi") + 1 :]
    assert "--no-mcp" not in pi
    assert pi[pi.index("-e") + 1] == "builtin:mcp"
    tools = pi[pi.index("--tools") + 1].split(",")
    assert tools[:4] == ["read", "bash", "edit", "write"]
    assert {t.removeprefix("mcp__hippo__") for t in tools[4:]} == set(recipes.TOOLS)
    with pytest.raises(ValueError):
        testbed.arm_tools("other")


def test_mcp_config_points_hippo_at_the_mount_and_turns_off_jev():
    config = json.loads((testbed.TESTBED / "pi-agent" / "mcp.json").read_text())
    assert set(config["mcpServers"]) == {"hippo"}
    hippo = config["mcpServers"]["hippo"]
    assert hippo["command"] == "/opt/hippo/venv/bin/hippo-mcp"
    assert hippo["exposure"] == "direct"
    assert hippo["env"]["XDG_CONFIG_HOME"].startswith(testbed.HIPPO_MOUNT + "/")
    assert hippo["env"]["XDG_DATA_HOME"].startswith(testbed.HIPPO_MOUNT + "/")
    assert hippo["env"]["HIPPO_JEV_RERANK"] == "off"
    assert hippo["env"]["TYPESAFE_API_KEY"] == ""


def test_guided_prompt_binds_the_request_policy_and_exact_arguments():
    contract = json.loads(testbed.CONTRACT.read_text())
    prompt = recipes.guided_prompt(contract, "Fix add.", "canary")
    policy = contract["studies"]["guided"]["query_policy"]
    arguments = {"limit": 5, "mode": "evidence", "project": "canary", "query": "Fix add."}
    assert prompt == (
        "Fix add.\n\n"
        + policy
        + "\nUse exactly these agent_query arguments (do not append these instructions):\n"
        + json.dumps(arguments, sort_keys=True)
        + "\n"
    )
    assert recipes.query_arguments("x" * 2000, "p")["query"] == "x" * 1000
    with pytest.raises(ValueError):
        recipes.query_arguments(" ", "canary")


def test_hippo_calls_report_the_tool_arguments_and_hits():
    result = {"content": [{"type": "text", "text": json.dumps({"hits": [1, 2, 3]})}]}
    found = [
        {"type": "tool_execution_start", "toolCallId": "1", "toolName": "bash", "args": {}},
        {"type": "tool_execution_end", "toolCallId": "1", "toolName": "bash", "result": {}},
        {
            "type": "tool_execution_start",
            "toolCallId": "2",
            "toolName": "mcp__hippo__agent_query",
            "args": {"query": "q"},
        },
        {
            "type": "tool_execution_end",
            "toolCallId": "2",
            "toolName": "mcp__hippo__agent_query",
            "result": result,
            "isError": False,
        },
        {
            "type": "tool_execution_end",
            "toolCallId": "3",
            "toolName": "mcp__hippo__ask",
            "result": {"content": [{"type": "text", "text": "not json"}]},
            "isError": True,
        },
    ]
    assert testbed.hippo_calls(found) == [
        {"tool": "agent_query", "arguments": {"query": "q"}, "error": False, "hits": 3},
        {"tool": "ask", "arguments": None, "error": True, "hits": None},
    ]


def fake_embed(monkeypatch):
    from hippo_brain.client import InferenceClient
    from hippo_brain.vector_store import EMBED_DIM

    async def embed(self, texts, model=""):
        return [[1.0] + [0.0] * (EMBED_DIM - 1) for _ in texts]

    monkeypatch.setattr(InferenceClient, "embed", embed)
    return [1.0] + [0.0] * (EMBED_DIM - 1)


def test_fixture_snapshot_answers_the_canary_query(tmp_path, monkeypatch):
    from hippo_brain.agent_query import AgentQueryRequest, run_agent_query
    from hippo_brain.vector_store import open_conn

    vector = fake_embed(monkeypatch)
    snapshot = fixture.fixture_snapshot(tmp_path / "snap" / "hippo.db")
    assert testbed.snapshot_model(snapshot) == fixture.EMBEDDING_MODEL
    request = AgentQueryRequest(
        query="Fix add in add.py", mode="evidence", project=fixture.FIXTURE_PROJECT, limit=5
    )
    connection = open_conn(snapshot)
    try:
        hits = run_agent_query(connection, request, vector)["hits"]
    finally:
        connection.close()
    assert len(hits) == len(fixture.FIXTURE_NODES)


def test_the_image_leaves_out_the_canary_answer():
    lines = [
        line.strip()
        for line in (testbed.TESTBED / "Dockerfile.dockerignore").read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]
    module = Path(fixture.__file__).relative_to(testbed.REPO).as_posix()
    # The last line that matches a path decides it, so the exclusion must follow !brain/src.
    assert lines.index(module) > lines.index("!brain/src")
    answer = fixture.FIXTURE_NODES[0][1]
    sources = (testbed.REPO / "brain" / "src").rglob("*.py")
    assert [p for p in sources if answer[:40] in p.read_text()] == [Path(fixture.__file__)]


def test_the_cli_builds_the_fixture_snapshot(tmp_path, monkeypatch, capsys):
    fake_embed(monkeypatch)
    assert testbed.main(["fixture-snapshot", "--out", str(tmp_path / "hippo.db")]) == 0
    assert testbed.snapshot_model(tmp_path / "hippo.db") == fixture.EMBEDDING_MODEL


def test_hippo_dir_copies_the_snapshot_and_sends_embeddings_to_the_relay(tmp_path, monkeypatch):
    import tomllib

    fake_embed(monkeypatch)
    snapshot = fixture.fixture_snapshot(tmp_path / "snap" / "hippo.db")
    testbed.hippo_dir(tmp_path / "run", snapshot, "m")
    copy = tmp_path / "run" / "hippo" / "data" / "hippo" / "hippo.db"
    assert copy.read_bytes() == snapshot.read_bytes()
    config = tomllib.loads(
        (tmp_path / "run" / "hippo" / "config" / "hippo" / "config.toml").read_text()
    )
    assert config == {
        "inference": {"base_url": "http://relay:8080"},
        "models": {"embedding": "m", "query": ""},
        "classification": {"enabled": False},
    }


def test_snapshot_without_vectors_is_refused(tmp_path):
    from hippo_brain.vector_store import open_conn

    empty = tmp_path / "empty.db"
    connection = open_conn(empty)
    try:
        connection.executescript(
            "\n".join((fixture.SCHEMA / n).read_text() for n in fixture.SCHEMA_FILES)
        )
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(ValueError, match="records no embedding model"):
        testbed.snapshot_model(empty)


def test_only_the_treatment_arm_takes_a_snapshot(tmp_path):
    with pytest.raises(ValueError):
        testbed.run("canary", tmp_path / "a", arm="treatment")
    with pytest.raises(ValueError):
        testbed.run("canary", tmp_path / "b", snapshot=tmp_path / "s.db")
    with pytest.raises(ValueError):
        testbed.run("canary", tmp_path / "c", arm="other")


def test_checker_container_has_no_network_and_reads_the_repo_only(tmp_path):
    command = testbed.checker_command("img", "n", tmp_path / "check", tmp_path / "repo")
    assert command[command.index("--network") + 1] == "none"
    assert mounts(command) == [f"{tmp_path / 'check'}:/check", f"{tmp_path / 'repo'}:/work/repo:ro"]
    assert command[-3:] == ["python3", "/check/checker.py", "/work/repo"]
    assert f"seccomp={testbed.CHECKER_SECCOMP}" in command
    assert not any("unconfined" in arg for arg in command)


def test_checker_seccomp_adds_only_the_namespace_rule():
    profile = json.loads(testbed.CHECKER_SECCOMP.read_text())
    assert profile["defaultAction"] == "SCMP_ACT_ERRNO"
    assert profile["syscalls"][-1]["names"] == [
        "clone",
        "mount",
        "pivot_root",
        "setns",
        "umount2",
        "unshare",
    ]
    assert "args" not in profile["syscalls"][-1]


def test_run_kills_a_container_that_writes_too_much(tmp_path):
    code, stop, _ = testbed._run(
        ["sh", "-c", "yes"], "hippo-testbed-none", 30, tmp_path / "o", tmp_path / "e", limit=4096
    )
    assert (code, stop) == (None, "output_limit")
    assert (tmp_path / "o").stat().st_size + (tmp_path / "e").stat().st_size <= 4096


def test_run_stops_a_short_burst_over_the_limit(tmp_path):
    code, stop, _ = testbed._run(
        ["head", "-c", "100000", "/dev/zero"], "n", 30, tmp_path / "o", tmp_path / "e", limit=4096
    )
    assert (code, stop) == (None, "output_limit")
    assert (tmp_path / "o").stat().st_size == 4096


def docker_calls(fake_docker):
    calls = fake_docker / "calls.jsonl"
    return [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []


def test_run_kills_a_container_that_runs_too_long(tmp_path, fake_docker):
    code, stop, _ = testbed._run(
        ["sleep", "30"], "hippo-testbed-none", 0.5, tmp_path / "o", tmp_path / "e"
    )
    assert (code, stop) == (None, "timeout")
    assert docker_calls(fake_docker) == [["kill", "hippo-testbed-none"]]


def gone(pid: int, seconds: float = 5) -> bool:
    """Whether pid ends within seconds. An ended child of init can stay a zombie briefly."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


def kills_the_child(tmp_path, shell):
    child = tmp_path / "child.pid"
    started = time.monotonic()
    code, stop, _ = testbed._run(
        [shell, "-c", f"/bin/sleep 30 & echo $! > {child}; wait"],
        "hippo-testbed-none",
        0.5,
        tmp_path / "o",
        tmp_path / "e",
    )
    assert (code, stop) == (None, "timeout")
    assert time.monotonic() - started < 5
    assert gone(int(child.read_text()))


def test_run_kills_the_children_of_the_command(tmp_path):
    kills_the_child(tmp_path, "sh")


def test_run_returns_the_exit_code(tmp_path):
    code, stop, _ = testbed._run(
        ["sh", "-c", "echo hi; exit 3"], "n", 30, tmp_path / "o", tmp_path / "e"
    )
    assert (code, stop) == (3, None)
    assert (tmp_path / "o").read_text() == "hi\n"


def test_usage_sums_the_assistant_messages_only():
    found = [
        {"type": "message_end", "message": {"role": "user"}},
        {
            "type": "message_end",
            "message": {"role": "assistant", "usage": {"input": 3, "output": 2, "totalTokens": 5}},
        },
        {"type": "message_update", "message": {"role": "assistant", "usage": {"input": 99}}},
        {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "usage": {"input": 1, "cacheRead": 4, "totalTokens": 5},
            },
        },
    ]
    total = testbed.usage(found)
    assert total["requests"] == 2 and total["errors"] == 0
    assert (total["input"], total["output"], total["cacheRead"], total["totalTokens"]) == (
        4,
        2,
        4,
        10,
    )


def test_a_run_settles_only_without_an_abort():
    assert testbed.settled([{"type": "agent_settled", "aborted": False}])
    assert not testbed.settled([{"type": "agent_settled", "aborted": True}])
    assert not testbed.settled([{"type": "agent_end"}])


def test_events_refuse_a_line_that_is_not_an_object():
    assert testbed.events('{"type": "session"}\n\n') == [{"type": "session"}]
    with pytest.raises(ValueError):
        testbed.events("[1]\n")
    with pytest.raises(ValueError):
        testbed.events("not json\n")


def test_tree_hash_changes_with_a_name_or_a_byte(tmp_path):
    (tmp_path / "a").write_text("x")
    first = testbed.tree_hash(tmp_path)
    (tmp_path / "a").write_text("y")
    assert testbed.tree_hash(tmp_path) != first
    (tmp_path / "a").rename(tmp_path / "b")
    (tmp_path / "b").write_text("x")
    assert testbed.tree_hash(tmp_path) != first


def test_the_image_agent_dir_holds_no_credential():
    models = json.loads((testbed.TESTBED / "pi-agent/models.json").read_text())
    for provider in models["providers"].values():
        assert provider["apiKey"] == "$HIPPO_RUN_KEY"
        assert provider["headers"] == {"x-hippo-request-key": "$HIPPO_RUN_KEY"}
        assert provider["baseUrl"] == f"http://{testbed.RELAY_ALIAS}:8080"
    assert not (testbed.TESTBED / "pi-agent/auth.json").exists()
    dockerfile = Path(testbed.TESTBED / "Dockerfile").read_text()
    assert dockerfile.count("FROM ") == dockerfile.count("@sha256:") == 3


def test_usage_counts_requests_that_ended_in_an_error():
    found = [{"type": "message_end", "message": {"role": "assistant", "stopReason": "error"}}]
    assert testbed.usage(found)["errors"] == 1


def test_the_image_tree_hash_script_matches_tree_hash(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "settings.json").write_text("{}")
    (tmp_path / "models.json").write_bytes(b"\x00\xff")
    found = subprocess.run(
        [sys.executable, "-c", testbed.TREE_HASH, str(tmp_path)],
        capture_output=True,
        check=True,
        text=True,
    )
    assert found.stdout.strip() == testbed.tree_hash(tmp_path)


def test_run_kills_the_command_without_a_docker_client(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    kills_the_child(tmp_path, "/bin/sh")


def test_the_agent_shell_ends_each_command_after_a_limit():
    agent_dir = testbed.TESTBED / "pi-agent"
    settings = json.loads((agent_dir / "settings.json").read_text())
    assert settings["shellPath"] == "/opt/testbed/pi-agent/bounded-bash"
    shell = agent_dir / "bounded-bash"
    assert os.access(shell, os.X_OK)
    assert 'exec timeout --kill-after=10 "$COMMAND_SECONDS" /bin/bash "$@"' in shell.read_text()


def test_run_records_an_isolated_run_in_the_shape_the_ledger_reads(tmp_path, monkeypatch):
    monkeypatch.setattr(testbed, "evidence_hash", lambda: "e" * 64)
    record = testbed.run("canary", tmp_path / "run", image="img", seconds=30, check_seconds=30)
    written = json.loads((tmp_path / "run" / "run.json").read_text())
    assert written == record
    assert written["passed"] and written["usage_agrees"] and written["completed"]
    assert written["isolation"] == testbed.ISOLATED
    assert written["network_rm_exit"] == 0
    entry = ScheduleEntry("canary-a", "canary", "canary", "a")
    row = cohort.ledger_record(entry, "control", "m", written | {"root": str(tmp_path / "run")})
    assert ledger.completed(row)
    assert row["check"] == {
        "status": "executed",
        "checker_sha256": written["checker_sha256"],
        "exit_code": 0,
    }
    assert row["request_transport"] == {
        "completed": True,
        "requests_reserved": 1,
        "settled_tokens": 10,
    }


def test_run_refuses_a_network_that_is_not_isolated_and_cleans_up(
    tmp_path, monkeypatch, fake_docker
):
    monkeypatch.setattr(testbed, "evidence_hash", lambda: "e" * 64)
    monkeypatch.setenv("FAKE_DOCKER_SCENARIO", "exposed")
    with pytest.raises(RuntimeError, match="not isolated"):
        testbed.run("canary", tmp_path / "run", image="img", seconds=30, check_seconds=30)
    calls = docker_calls(fake_docker)
    assert not any("testbed-pi" in call for call in calls)
    assert [call[0] for call in calls[-4:]] == ["stop", "logs", "rm", "network"]
    assert calls[-1][:2] == ["network", "rm"]
    assert not (tmp_path / "run" / "run.json").exists()


def test_a_usage_mismatch_is_neither_passed_nor_completed(tmp_path, monkeypatch):
    monkeypatch.setattr(testbed, "evidence_hash", lambda: "e" * 64)
    monkeypatch.setenv("FAKE_DOCKER_SCENARIO", "usage_mismatch")
    testbed.run("canary", tmp_path / "run", image="img", seconds=30, check_seconds=30)
    written = json.loads((tmp_path / "run" / "run.json").read_text())
    assert written["check"]["exit_code"] == 0
    assert not written["usage_agrees"] and not written["passed"]
    entry = ScheduleEntry("canary-a", "canary", "canary", "a")
    row = cohort.ledger_record(entry, "control", "m", written | {"root": str(tmp_path / "run")})
    assert not ledger.completed(row)


def test_run_records_a_network_that_docker_did_not_remove(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(testbed, "evidence_hash", lambda: "e" * 64)
    monkeypatch.setenv("FAKE_DOCKER_SCENARIO", "network_rm_fails")
    record = testbed.run("canary", tmp_path / "run", image="img", seconds=30, check_seconds=30)
    assert record["network_rm_exit"] == 1
    assert "cannot remove the network" in capsys.readouterr().err


SIGNALLED = """
import sys, time
from pathlib import Path
from hippo_brain.bench import agent_benefit_testbed as testbed
from hippo_brain.bench import agent_benefit_testbed_cohort as cohort

marks = Path(sys.argv[2])


def slow(*args, **kwargs):
    try:
        (marks / "started").write_text("")
        time.sleep(60)
    finally:
        (marks / "cleaned").write_text("")


testbed.run = cohort.run_cohort = slow
if sys.argv[1] == "testbed":
    testbed.main(["run", "--task", "canary", "--out", str(marks / "out")])
else:
    cohort.main(["run", "--cohort", "c", "--authorization", "a", "--out", str(marks / "out")])
"""


@pytest.mark.parametrize("entry", ["testbed", "cohort"])
@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
def test_a_terminating_signal_runs_the_cleanup_of_the_cli(entry, signum, tmp_path):
    process = subprocess.Popen([sys.executable, "-c", SIGNALLED, entry, str(tmp_path)])
    try:
        deadline = time.monotonic() + 30
        while not (tmp_path / "started").exists():
            assert process.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
        process.send_signal(signum)
        assert process.wait(timeout=10) == 128 + signum
    finally:
        process.kill()
        process.wait()
    assert (tmp_path / "cleaned").exists()
