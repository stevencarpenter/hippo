import sqlite3
import tempfile
from pathlib import Path

import pytest

# Pytest can run this teardown while shutil.rmtree is still patched.
from shutil import rmtree as _rmtree

SCHEMA_PATH = Path(__file__).parent.parent.parent / "crates" / "hippo-core" / "src" / "schema.sql"
AUTO_MEMORY_SCHEMA_PATH = (
    Path(__file__).parent.parent.parent
    / "crates"
    / "hippo-core"
    / "src"
    / "schema"
    / "auto_memory.sql"
)
AUTO_MEMORY_TAXONOMY_SCHEMA_PATH = (
    Path(__file__).parent.parent.parent
    / "crates"
    / "hippo-core"
    / "src"
    / "schema"
    / "auto_memory_taxonomy.sql"
)


@pytest.fixture(autouse=True)
def _private_jev_socket_root():
    """macOS limits AF_UNIX socket paths, and TMPDIR can be too long."""
    from hippo_brain import jev_key_socket

    root = Path(tempfile.mkdtemp(prefix="hs-", dir="/tmp"))
    with pytest.MonkeyPatch.context() as patch:
        patch.delenv("HIPPO_JEV_KEY_SOCKET", raising=False)
        patch.delenv("HIPPO_JEV_RERANK", raising=False)
        patch.setattr(jev_key_socket, "_user_home", lambda: root / "home")
        patch.setattr(jev_key_socket, "_FALLBACK_ROOT", root)
        yield root
    _rmtree(root, ignore_errors=True)


@pytest.fixture
def tmp_db():
    schema = (
        SCHEMA_PATH.read_text()
        + "\n"
        + AUTO_MEMORY_SCHEMA_PATH.read_text()
        + "\n"
        + AUTO_MEMORY_TAXONOMY_SCHEMA_PATH.read_text()
    )
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    db_path = Path(tmp.name)

    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.executescript(schema)
    conn.commit()

    yield conn, db_path

    conn.close()
    db_path.unlink(missing_ok=True)
    db_path.with_suffix(".db-wal").unlink(missing_ok=True)
    db_path.with_suffix(".db-shm").unlink(missing_ok=True)


@pytest.fixture
def mock_inference_response():
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 1700000000,
        "model": "test-model",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": '{"summary": "Ran cargo test", "intent": "testing", "outcome": "success", "entities": {"projects": ["hippo"], "tools": ["cargo"], "files": [], "services": [], "errors": []}, "tags": ["rust", "testing"], "embed_text": "cargo test hippo-core all tests passed"}',
                },
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
    }


FAKE_DOCKER = """
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
state = Path(os.environ["FAKE_DOCKER_STATE"])
scenario = os.environ.get("FAKE_DOCKER_SCENARIO", "").split(",")
with (state / "calls.jsonl").open("a") as handle:
    handle.write(json.dumps(args) + "\\n")


def volume(target):
    for index, arg in enumerate(args):
        if arg == "-v" and args[index + 1].split(":")[1] == target:
            return Path(args[index + 1].split(":")[0])


if args[:2] == ["image", "inspect"]:
    print("sha256:fake")
elif args[0] == "version":
    print("27.0.0")
elif args[0] == "inspect":
    print("true")
elif args[:2] == ["network", "rm"] and "network_rm_fails" in scenario:
    print("network has active endpoints", file=sys.stderr)
    sys.exit(1)
elif args[0] == "stop":
    relay = Path((state / "relay").read_text())
    snapshot = {
        "closed": True,
        "reason": "closed",
        "transport_failure": None,
        "unsettled_reserved_tokens": 0,
        "provider_bound_violated": False,
        "requests_reserved": 1,
        "settled_tokens": 7 if "usage_mismatch" in scenario else 10,
    }
    (relay / "control" / "snapshot.json").write_text(json.dumps(snapshot))
elif args[0] == "run" and "--detach" in args:
    relay = volume("/relay")
    (state / "relay").write_text(str(relay))
    (relay / "control" / "secret").write_text("run-secret")
elif args[0] == "run" and "pi" in args:
    print("0.80.0")
elif args[0] == "run" and "/opt/testbed/pi-agent" in args:
    print("agent-dir-hash")
elif args[0] == "run" and "testbed-pi" in args:
    usage = {"input": 8, "output": 2, "totalTokens": 10}
    message = {"role": "assistant", "usage": usage, "stopReason": "stop"}
    print(json.dumps({"type": "message_end", "message": message}))
    print(json.dumps({"type": "agent_settled", "aborted": False}))
elif args[0] == "run" and "-c" in args:
    probe = {
        "internet": None,
        "host": None,
        "docker_host": None,
        "ip_literal": "exposed" in scenario,
        "relay": 401,
        "dns": False,
        "task_sources": [],
    }
    print(json.dumps(probe))
"""


@pytest.fixture
def fake_docker(tmp_path, monkeypatch):
    """A docker client on PATH that runs nothing. It records each call in calls.jsonl and
    acts out one test bed run. FAKE_DOCKER_SCENARIO names the faults to act out."""
    import os
    import sys

    state = tmp_path / "fake-docker"
    (state / "bin").mkdir(parents=True)
    script = state / "bin" / "docker"
    script.write_text(f"#!{sys.executable}\n" + FAKE_DOCKER)
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{state / 'bin'}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_DOCKER_STATE", str(state))
    return state
