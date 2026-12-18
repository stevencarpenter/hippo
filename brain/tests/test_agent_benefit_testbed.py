"""The pi container test bed commands, without Docker."""

import json
from pathlib import Path

import pytest

from hippo_brain.bench import agent_benefit_testbed as testbed


def mounts(command):
    return [command[i + 1] for i, arg in enumerate(command) if arg == "-v"]


def test_agent_container_mounts_only_the_run_repo_read_write(tmp_path):
    command = testbed.agent_command("img", "n", "net", tmp_path, "omlx/m", "low")
    assert mounts(command) == [
        f"{tmp_path / 'repo'}:/work/repo",
        f"{tmp_path / 'original-task.txt'}:/run/task/original-task.txt:ro",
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
    assert testbed.ISOLATED == {"internet": None, "host": None, "relay": 401}


def test_agent_runs_pi_with_only_the_task_tools_and_model(tmp_path):
    command = testbed.agent_command("img", "n", "net", tmp_path, "omlx/m", "low")
    pi = command[command.index("testbed-pi") + 1 :]
    for flag in testbed.PI_FLAGS:
        assert flag in pi
    assert pi[pi.index("--tools") + 1] == "read,bash,edit,write"
    assert pi[pi.index("--model") + 1] == "omlx/m"
    assert pi[pi.index("--thinking") + 1] == "low"
    assert pi[-1] == "@/run/task/original-task.txt"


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


def test_run_kills_a_container_that_runs_too_long(tmp_path):
    code, stop, _ = testbed._run(
        ["sleep", "30"], "hippo-testbed-none", 0.5, tmp_path / "o", tmp_path / "e"
    )
    assert (code, stop) == (None, "timeout")


def test_run_kills_the_children_of_the_command(tmp_path):
    code, stop, _ = testbed._run(
        ["sh", "-c", "sleep 30; true"], "hippo-testbed-none", 0.5, tmp_path / "o", tmp_path / "e"
    )
    assert (code, stop) == (None, "timeout")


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
