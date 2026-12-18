"""The pi container test bed commands, without Docker."""

import json
from pathlib import Path

import pytest

from hippo_brain.bench import agent_benefit_testbed as testbed


def mounts(command):
    return [command[i + 1] for i, arg in enumerate(command) if arg == "-v"]


def test_agent_container_mounts_only_the_run_repo_read_write(tmp_path):
    command = testbed.agent_command("img", "n", tmp_path, "omlx/m", "low")
    assert mounts(command) == [
        f"{tmp_path / 'repo'}:/work/repo",
        f"{tmp_path / 'original-task.txt'}:/run/task/original-task.txt:ro",
    ]
    for flag in ("--read-only", "--cap-drop", "--pids-limit", "--memory"):
        assert flag in command
    assert command[command.index("--cap-drop") + 1] == "ALL"
    assert "no-new-privileges" in command
    assert "seccomp=unconfined" not in command


def test_agent_runs_pi_with_only_the_task_tools_and_model(tmp_path):
    command = testbed.agent_command("img", "n", tmp_path, "omlx/m", "low")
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
    assert total["requests"] == 2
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
        assert provider["apiKey"] == "local"
        assert provider["baseUrl"].startswith("http://host.orb.internal:")
    assert not (testbed.TESTBED / "pi-agent/auth.json").exists()
    assert Path(testbed.TESTBED / "Dockerfile").read_text().count("@sha256:") == 1
