"""The pi container test bed: one task run by pi in a container and judged by the task
checker in a second container. The control arm runs pi without MCP. The treatment arm adds
hippo-mcp on a private copy of a snapshot database.

docs/superpowers/specs/2026-12-18-aa-testbed-pi-container-design.md holds the design.
Each run gets its own internal Docker network. The relay container joins that network and
the default bridge, so it is the agent's only exit, and it reaches oMLX on the host
through OrbStack's `host.orb.internal`. A probe container checks the isolation before the
agent starts. The run record holds the relay's budget snapshot and the pi usage.

    python -m hippo_brain.bench.agent_benefit_testbed run --task bugfix --out DIR
    python -m hippo_brain.bench.agent_benefit_testbed run --task canary --arm treatment \
        --snapshot hippo.db --project canary --out DIR
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from pathlib import Path

from hippo_brain.bench.agent_benefit_aa_spec import REPOS, SOURCES, commit, source_files
from hippo_brain.bench.agent_benefit_recipes import (
    GUIDED_QUERY,
    TOOLS as HIPPO_TOOLS,
    guided_prompt,
)

REPO = Path(__file__).resolve().parents[4]
TESTBED = REPO / "testbed"
CONTRACT = REPO / "config" / "agent-benefit-v2.json"
SCHEMA = REPO / "crates" / "hippo-core" / "src"
SCHEMA_FILES = ("schema.sql", "schema/auto_memory.sql", "schema/auto_memory_taxonomy.sql")
IMAGE = "hippo-testbed:dev"
MODEL = "omlx/Qwen4-35B-A3B-oQ4e-mtp"
UPSTREAM = "http://host.orb.internal:42069/v1/responses"
EMBEDDINGS_UPSTREAM = "http://host.orb.internal:42069/v1/embeddings"
ARMS = ("control", "treatment")
HIPPO_MOUNT = "/hippo"
"""The treatment arm's hippo-mcp reads its config and its snapshot copy here. The paths in
testbed/pi-agent/mcp.json name this directory."""
STATUS_URL = "http://127.0.0.1:42069/v1/models/status"
RELAY_ALIAS = "relay"
RELAY_PYTHON = "/opt/hippo/venv/bin/python"
REQUEST_TOKEN_BOUND = 1_048_576
RUN_TOKENS = 8_388_608
ISOLATION_PROBE = """
import glob, json, socket, urllib.error, urllib.request
def resolves(name):
    try:
        return bool(socket.getaddrinfo(name, 443))
    except OSError:
        return False
def status(url):
    try:
        return urllib.request.urlopen(url, timeout=3).status
    except urllib.error.HTTPError as error:
        return error.code
    except Exception:
        return None
print(json.dumps({
    "internet": status("https://openrouter.ai/api/v1/models"),
    "host": status("http://host.orb.internal:42069/v1/models/status"),
    "relay": status("http://relay:8080/responses"),
    "dns": resolves("openrouter.ai"),
    "task_sources": sorted(glob.glob("/opt/**/aa_calibration", recursive=True)),
}))
"""
ISOLATED = {"internet": None, "host": None, "relay": 401, "dns": False, "task_sources": []}
"""The probe result of an isolated network: no internet, no host, no outside name lookup, a
relay that refuses a request without the run secret, and an image without the task sources,
which hold the withheld tests."""
TOOLS = "read,bash,edit,write"
HIPPO_TOOL_NAMES = tuple(f"mcp__{GUIDED_QUERY[0]}__{name}" for name in sorted(HIPPO_TOOLS))
AGENT_UID = 10001
PI_FLAGS = (
    "--no-session",
    "--mode",
    "json",
    "-p",
    "--offline",
    "--no-approve",
    "--no-extensions",
    "--no-skills",
    "--no-context-files",
    "--no-prompt-templates",
    "--no-themes",
)
"""The pi flags that remove every input except the task text, the tools and the model."""
HARDENING = (
    "--read-only",
    "--tmpfs",
    "/tmp:size=512m",
    "--cap-drop",
    "ALL",
    "--security-opt",
    "no-new-privileges",
    "--pids-limit",
    "512",
    "--memory",
    "4g",
    "--cpus",
    "4",
)
CHECKER_SECCOMP = TESTBED / "checker-seccomp.json"
"""Docker's default seccomp profile plus one rule that lets bubblewrap create namespaces
without CAP_SYS_ADMIN. The checker runs the hidden tests under bubblewrap, and the default
profile refuses the namespaces. Only the checker container, which has no network and a
read-only repo, uses this profile."""
OUTPUT_BYTES = 64 * 1024 * 1024
"""The most stdout and stderr that the host keeps from one container."""
USAGE_KEYS = ("input", "output", "cacheRead", "cacheWrite", "reasoning", "totalTokens")


TREE_HASH = """
import hashlib, pathlib, sys
path = pathlib.Path(sys.argv[1])
hasher = hashlib.sha256()
for item in sorted(p for p in path.rglob("*") if p.is_file()):
    hasher.update(item.relative_to(path).as_posix().encode() + b"\\0")
    hasher.update(item.read_bytes() + b"\\0")
print(hasher.hexdigest())
"""
"""`tree_hash` as a script, so the controller hashes the agent dir inside the image."""


def tree_hash(path: Path) -> str:
    """The sha256 of the relative names and bytes of every file under path."""
    hasher = hashlib.sha256()
    for item in sorted(p for p in path.rglob("*") if p.is_file()):
        hasher.update(item.relative_to(path).as_posix().encode() + b"\0")
        hasher.update(item.read_bytes() + b"\0")
    return hasher.hexdigest()


def arm_tools(arm: str) -> list[str]:
    """The pi tool flags of an arm. The control arm runs without MCP, so hippo-mcp never
    starts. The treatment arm adds exactly the hippo tools of the study recipe."""
    if arm == "control":
        return ["--no-mcp", "--tools", TOOLS]
    if arm == "treatment":
        # pi ships MCP as a built-in extension, and --no-extensions turns it off.
        return ["-e", "builtin:mcp", "--tools", ",".join((TOOLS, *HIPPO_TOOL_NAMES))]
    raise ValueError(f"unknown arm: {arm}")


def agent_command(
    image: str,
    name: str,
    network: str,
    root: Path,
    model: str,
    thinking: str,
    arm: str = "control",
) -> list[str]:
    """The docker command of one agent run. The run repo is the only read-write mount, the
    internal network is the only network, and the run secret comes from the environment of
    the docker client, so it is not on a command line. The treatment arm also mounts its
    private hippo directory, which holds a copy of the snapshot database."""
    hippo = ["-v", f"{root / 'hippo'}:{HIPPO_MOUNT}"] if arm == "treatment" else []
    return [
        "docker",
        "run",
        "--rm",
        "--name",
        name,
        "--network",
        network,
        "-e",
        "HIPPO_RUN_KEY",
        *HARDENING,
        "--tmpfs",
        f"/home/agent:uid={AGENT_UID},gid={AGENT_UID},size=256m",
        "-v",
        f"{root / 'repo'}:/work/repo",
        "-v",
        f"{root / 'prompt.txt'}:/run/task/prompt.txt:ro",
        *hippo,
        image,
        "testbed-pi",
        *PI_FLAGS,
        *arm_tools(arm),
        "--model",
        model,
        "--thinking",
        thinking,
        "@/run/task/prompt.txt",
    ]


def checker_command(image: str, name: str, check: Path, repo: Path) -> list[str]:
    """The docker command of one check: no network, the repo read-only, and a private copy
    of the checker in a writable directory, because the checker makes its scratch
    directory beside itself."""
    return [
        "docker",
        "run",
        "--rm",
        "--name",
        name,
        "--network",
        "none",
        *HARDENING,
        "--security-opt",
        f"seccomp={CHECKER_SECCOMP}",
        "-v",
        f"{check}:/check",
        "-v",
        f"{repo}:/work/repo:ro",
        image,
        "python3",
        "/check/checker.py",
        "/work/repo",
    ]


def relay_command(image: str, name: str, relay: Path) -> list[str]:
    """The docker command of the relay container. It starts on the default bridge, which
    reaches the host, and joins the internal network after it starts."""
    return [
        "docker",
        "run",
        "--detach",
        "--name",
        name,
        *HARDENING,
        "-v",
        f"{relay}:/relay",
        image,
        RELAY_PYTHON,
        "-m",
        "hippo_brain.bench.agent_benefit_testbed_relay",
        "--control",
        "/relay/control",
        "--budget",
        "/relay/request-budget",
    ]


def probe_command(image: str, name: str, network: str) -> list[str]:
    return [
        "docker",
        "run",
        "--rm",
        "--name",
        name,
        "--network",
        network,
        *HARDENING,
        image,
        "python3",
        "-c",
        ISOLATION_PROBE,
    ]


def _docker(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=False)


def _wait_for(path: Path, container: str, seconds: float = 30) -> None:
    """Wait for path, or raise when the container exits first or seconds pass."""
    deadline = time.monotonic() + seconds
    while not path.exists():
        state = _docker("inspect", "--format", "{{.State.Running}}", container).stdout.strip()
        if state != "true" or time.monotonic() > deadline:
            raise RuntimeError(f"the relay did not become ready: running={state!r}")
        time.sleep(0.2)


def evidence_hash() -> str:
    """The sha256 of the oMLX model status, as the evidence of the local route."""
    with urllib.request.urlopen(STATUS_URL, timeout=10) as response:
        return hashlib.sha256(response.read()).hexdigest()


def events(text: str) -> list[dict]:
    """The pi JSON events. A line that is not a JSON object is an infrastructure fault."""
    found = []
    for line in text.split("\n"):
        if line.strip():
            value = json.loads(line)
            if not isinstance(value, dict):
                raise ValueError(f"a pi event is not an object: {line[:200]}")
            found.append(value)
    return found


def usage(found: list[dict]) -> dict:
    """The summed usage of the assistant messages, the number of model requests and the
    number of requests that ended in an error."""
    total = dict.fromkeys(USAGE_KEYS, 0) | {"requests": 0, "errors": 0}
    for event in found:
        message = event.get("message") or {}
        if event.get("type") == "message_end" and message.get("role") == "assistant":
            total["requests"] += 1
            total["errors"] += message.get("stopReason") == "error"
            reported = message.get("usage") or {}
            for key in USAGE_KEYS:
                total[key] += int(reported.get(key) or 0)
    return total


def settled(found: list[dict]) -> bool:
    return any(e.get("type") == "agent_settled" and not e.get("aborted") for e in found)


def _hits(result: object) -> int | None:
    """The number of hits in an agent_query tool result, or None when it has none."""
    content = result.get("content") if isinstance(result, dict) else None
    for item in content if isinstance(content, list) else []:
        if isinstance(item, dict) and item.get("type") == "text":
            try:
                value = json.loads(item.get("text") or "")
            except ValueError:
                continue
            if isinstance(value, dict) and isinstance(value.get("hits"), list):
                return len(value["hits"])
    return None


def hippo_calls(found: list[dict]) -> list[dict]:
    """Each hippo tool call that pi finished: the tool, its arguments, whether it failed and,
    for agent_query, the number of hits."""
    started = {
        e.get("toolCallId"): e.get("args") for e in found if e.get("type") == "tool_execution_start"
    }
    calls = []
    for event in found:
        name = event.get("toolName") or ""
        if event.get("type") != "tool_execution_end" or not name.startswith("mcp__hippo__"):
            continue
        calls.append(
            {
                "tool": name.removeprefix("mcp__hippo__"),
                "arguments": started.get(event.get("toolCallId")),
                "error": bool(event.get("isError")),
                "hits": _hits(event.get("result")),
            }
        )
    return calls


FIXTURE_NODES = (
    (
        "canary-add-sign",
        "Fixed add in add.py: it subtracted b from a. The fix returns a + b, and "
        "python3 -m unittest passes.",
        "cd /work/canary && python3 -m unittest",
    ),
    (
        "canary-unittest",
        "The canary repo runs its tests with python3 -m unittest from the repo root.",
        "python3 -m unittest",
    ),
    (
        "unrelated-grafana",
        "Configured the Grafana dashboards of the OTel stack on port 3030.",
        "docker compose up grafana",
    ),
)
FIXTURE_PROJECT = "canary"
EMBEDDING_MODEL = "nomicai-modernbert-embed-base-8bit"


def fixture_snapshot(out: Path, base_url: str = "http://127.0.0.1:42069/v1") -> Path:
    """Build a small synthetic hippo database for the treatment check: the schema, 3 nodes
    from one shell session under /work/canary, and their vectors from oMLX. It reads no
    live hippo data."""
    import asyncio

    from hippo_brain.client import InferenceClient
    from hippo_brain.embeddings import embed_knowledge_node
    from hippo_brain.vector_store import open_conn

    out.parent.mkdir(parents=True, exist_ok=True)
    when = int(time.time() * 1000) - 3_600_000
    connection = open_conn(out)
    try:
        connection.executescript("\n".join((SCHEMA / n).read_text() for n in SCHEMA_FILES))
        connection.execute(
            "UPDATE source_health SET last_event_ts = ?, updated_at = ?", (when, when)
        )
        connection.execute(
            "INSERT INTO sessions (id, start_time, shell, hostname, username) "
            "VALUES (1, ?, 'zsh', 'testbed', 'agent')",
            (when,),
        )
        for number, (key, text, command) in enumerate(FIXTURE_NODES, 1):
            connection.execute(
                "INSERT INTO knowledge_nodes (id, uuid, content, embed_text, created_at, "
                "updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (number, key, json.dumps({"summary": text}), text, when, when),
            )
            connection.execute(
                "INSERT INTO events (id, session_id, timestamp, command, cwd, git_branch, "
                "source_kind, hostname, shell, exit_code, duration_ms) "
                "VALUES (?, 1, ?, ?, ?, 'main', 'shell', 'testbed', 'zsh', 0, 10)",
                (number, when, command, f"/work/{FIXTURE_PROJECT}"),
            )
            connection.execute(
                "INSERT INTO knowledge_node_events (knowledge_node_id, event_id) VALUES (?, ?)",
                (number, number),
            )
        connection.commit()
        client = InferenceClient(base_url=base_url)
        for number, (_, text, command) in enumerate(FIXTURE_NODES, 1):
            node = {"id": number, "embed_text": text, "commands_raw": command}
            asyncio.run(embed_knowledge_node(client, connection, node, EMBEDDING_MODEL))
    finally:
        connection.close()
    return out


def snapshot_model(snapshot: Path) -> str:
    """The embedding model that built the snapshot's vectors."""
    from hippo_brain.vector_store import get_stored_embed_model

    with contextlib.closing(sqlite3.connect(f"file:{snapshot}?mode=ro", uri=True)) as db:
        model = get_stored_embed_model(db)
    if not model:
        raise ValueError("the snapshot records no embedding model")
    return model


def hippo_dir(root: Path, snapshot: Path, model: str) -> None:
    """The treatment arm's private hippo directory: a config that sends embeddings to the
    relay and turns off every paid or write path, and a copy of the snapshot."""
    data = root / "hippo" / "data" / "hippo"
    config = root / "hippo" / "config" / "hippo"
    data.mkdir(parents=True)
    config.mkdir(parents=True)
    copy = ["cp", "-c"] if sys.platform == "darwin" else ["cp"]
    subprocess.run([*copy, str(snapshot), str(data / "hippo.db")], check=True)
    (config / "config.toml").write_text(
        "[inference]\n"
        f'base_url = "http://{RELAY_ALIAS}:8080"\n'
        "\n[models]\n"
        f"embedding = {json.dumps(model)}\n"
        'query = ""\n'
        "\n[classification]\n"
        "enabled = false\n"
    )


def _drain(pipe, path: Path, budget: list[int], over: threading.Event) -> None:
    """Copy pipe to path until the shared byte budget runs out, then set over."""
    with path.open("wb") as handle:
        while chunk := pipe.read(65536):
            if over.is_set():
                continue
            keep = chunk[: max(0, budget[0])]
            handle.write(keep)
            budget[0] -= len(chunk)
            if budget[0] < 0:
                over.set()


def _run(
    command: list[str],
    name: str,
    seconds: float,
    out: Path,
    err: Path,
    limit: int = OUTPUT_BYTES,
    env: dict[str, str] | None = None,
) -> tuple[int | None, str | None, float]:
    """Run a container and copy at most limit bytes of its stdout and stderr to files.
    Returns the exit code, the stop reason and the seconds. The container is killed and
    the exit code is None when it outlives seconds ("timeout") or writes more than limit
    bytes ("output_limit")."""
    started = time.monotonic()
    budget, over = [limit], threading.Event()
    process = subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        start_new_session=True,
    )
    drains = [
        threading.Thread(target=_drain, args=(pipe, path, budget, over), daemon=True)
        for pipe, path in ((process.stdout, out), (process.stderr, err))
    ]
    for drain in drains:
        drain.start()
    stop = None

    def kill() -> None:
        # A missing docker client must not stop the process group kill below.
        with contextlib.suppress(OSError):
            subprocess.run(["docker", "kill", name], capture_output=True, check=False)
        # macOS refuses EPERM when only a zombie is left in the group.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)

    try:
        while process.poll() is None:
            if time.monotonic() - started > seconds:
                stop = "timeout"
            elif over.is_set():
                stop = "output_limit"
            if stop:
                kill()
                break
            over.wait(0.2)
    except BaseException:
        # The command runs in its own session, so a terminal interrupt does not reach it.
        kill()
        raise
    process.wait()
    for drain in drains:
        drain.join()
    if stop is None and over.is_set():
        stop = "output_limit"
    return (None if stop else process.returncode), stop, round(time.monotonic() - started, 3)


def _tail(path: Path, size: int = 4000) -> str:
    with path.open("rb") as handle:
        handle.seek(max(0, path.stat().st_size - size))
        return handle.read().decode(errors="replace")


def identity(image: str) -> dict:
    inspect = subprocess.run(
        ["docker", "image", "inspect", "--format", "{{.Id}}", image],
        capture_output=True,
        check=True,
        text=True,
    )
    pi = subprocess.run(
        ["docker", "run", "--rm", "--network", "none", image, "pi", "--version"],
        capture_output=True,
        check=True,
        text=True,
    )
    agent_dir = subprocess.run(
        ["docker", "run", "--rm", "--network", "none", image, "python3", "-c", TREE_HASH]
        + ["/opt/testbed/pi-agent"],
        capture_output=True,
        check=True,
        text=True,
    )
    engine = subprocess.run(
        ["docker", "version", "--format", "{{.Server.Version}}"],
        capture_output=True,
        check=True,
        text=True,
    )
    return {
        "image": image,
        "image_id": inspect.stdout.strip(),
        "pi_version": pi.stdout.strip(),
        "agent_dir_sha256": agent_dir.stdout.strip(),
        "docker_engine": engine.stdout.strip(),
    }


def run(
    task: str,
    out: Path,
    *,
    image: str = IMAGE,
    model: str = MODEL,
    thinking: str = "medium",
    seconds: float = 1800,
    check_seconds: float = 120,
    arm: str = "control",
    snapshot: Path | None = None,
    project: str = "",
    run_tokens: int = RUN_TOKENS,
    run_id: str | None = None,
) -> dict:
    """One agent run behind its own relay, then its check. Writes run.json, events.jsonl,
    the relay budget journal and the logs under out. The treatment arm needs a snapshot
    database and the project that its guided agent_query names."""
    if task not in REPOS:
        raise ValueError(f"unknown task: {task}")
    if arm not in ARMS:
        raise ValueError(f"unknown arm: {arm}")
    if (arm == "treatment") != (snapshot is not None):
        raise ValueError("the treatment arm, and only it, needs a snapshot")
    root = out.resolve()
    root.mkdir(parents=True)
    files = source_files(task)
    head = commit(root / "repo", files, task)
    request = (SOURCES / task / "original-task.txt").read_text()
    (root / "original-task.txt").write_text(request)
    record: dict = {"task": task, "arm": arm, "model": model, "thinking": thinking, "head": head}
    embedding = {}
    if arm == "treatment":
        contract = json.loads(CONTRACT.read_text())
        (root / "prompt.txt").write_text(guided_prompt(contract, request, project))
        source = snapshot.resolve()
        model_name = snapshot_model(source)
        hippo_dir(root, source, model_name)
        record |= {
            "project": project,
            "snapshot_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            "embedding_model": model_name,
        }
        embedding = {"embeddings_upstream": EMBEDDINGS_UPSTREAM, "embedding_model": model_name}
    else:
        (root / "prompt.txt").write_text(request)
    record |= identity(image)
    suffix = uuid.uuid4().hex[:12]
    run_id = run_id or f"testbed-{task}-{suffix}"
    network, relay, agent = (f"hippo-testbed-{kind}-{suffix}" for kind in ("net", "relay", "agent"))
    record |= {"run_id": run_id, "network": network}

    control = root / "relay" / "control"
    control.mkdir(parents=True, mode=0o700)
    (root / "relay").chmod(0o700)
    (control / "policy.json").write_text(
        json.dumps(
            {
                "authorization_hash": hashlib.sha256(
                    json.dumps(record, sort_keys=True).encode()
                ).hexdigest(),
                "bound_evidence_hash": evidence_hash(),
                "model": model.split("/", 1)[-1],
                "max_tokens": run_tokens,
                "max_seconds": int(seconds) + 120,
                "request_token_bound": REQUEST_TOKEN_BOUND,
                "run_id": run_id,
                "upstream": UPSTREAM,
            }
            | embedding,
            indent=2,
        )
    )
    created = _docker("network", "create", "--internal", network)
    if created.returncode != 0:
        raise RuntimeError(f"cannot create the network: {created.stderr.strip()}")
    try:
        started = subprocess.run(
            relay_command(image, relay, root / "relay"), capture_output=True, text=True
        )
        if started.returncode != 0:
            raise RuntimeError(f"cannot start the relay: {started.stderr.strip()}")
        joined = _docker("network", "connect", "--alias", RELAY_ALIAS, network, relay)
        if joined.returncode != 0:
            raise RuntimeError(f"cannot join the relay to the network: {joined.stderr.strip()}")
        _wait_for(control / "secret", relay)
        secret = (control / "secret").read_text()

        probe = _docker(*probe_command(image, f"hippo-testbed-probe-{suffix}", network)[1:])
        record["isolation"] = json.loads(probe.stdout) if probe.returncode == 0 else None
        if record["isolation"] != ISOLATED:
            raise RuntimeError(f"the run network is not isolated: {record['isolation']}")

        environment = os.environ | {"HIPPO_RUN_KEY": secret}
        record["started_at_ms"] = time.time_ns() // 1_000_000
        record["agent_exit"], record["agent_stop"], record["agent_seconds"] = _run(
            agent_command(image, agent, network, root, model, thinking, arm),
            agent,
            seconds,
            root / "events.jsonl",
            root / "agent.stderr",
            env=environment,
        )
        record["usage"], record["settled"], record["hippo_calls"] = None, False, None
        if record["agent_stop"] is None:
            try:
                found = events((root / "events.jsonl").read_text(encoding="utf-8"))
                record["usage"], record["settled"] = usage(found), settled(found)
                record["hippo_calls"] = hippo_calls(found)
            except (UnicodeDecodeError, ValueError) as error:
                record["event_error"] = repr(error)
        completed = (
            record["agent_exit"] == 0
            and record["settled"]
            and record["usage"] is not None
            and record["usage"]["errors"] == 0
        )
        record["ended_at_ms"] = time.time_ns() // 1_000_000
        record["completed"] = completed
        (control / "terminal").write_text("completed" if completed else "failed")
    finally:
        _docker("stop", "--time", "20", relay)
        logs = _docker("logs", relay)
        (root / "relay.log").write_text(logs.stdout + logs.stderr)
        _docker("rm", "--force", relay)
        _docker("network", "rm", network)
    snapshot = control / "snapshot.json"
    record["relay"] = json.loads(snapshot.read_text()) if snapshot.exists() else None
    record["usage_agrees"] = bool(
        record["relay"]
        and record["usage"]
        and record["relay"]["settled_tokens"] == record["usage"]["totalTokens"]
        and record["relay"]["requests_reserved"] == record["usage"]["requests"]
    )

    check = root / "check"
    check.mkdir()
    shutil.copyfile(SOURCES / task / "checker.py", check / "checker.py")
    record["checker_sha256"] = hashlib.sha256((check / "checker.py").read_bytes()).hexdigest()
    checker = f"hippo-testbed-check-{suffix}"
    check_exit, check_stop, record["check_seconds"] = _run(
        checker_command(image, checker, check, root / "repo"),
        checker,
        check_seconds,
        root / "check.stdout",
        root / "check.stderr",
    )
    record["check"] = {
        "exit_code": check_exit,
        "stop": check_stop,
        "stdout": _tail(root / "check.stdout"),
        "stderr": _tail(root / "check.stderr"),
    }
    relay_record = record["relay"] or {}
    record["relay_clean"] = (
        relay_record.get("reason") == "closed"
        and relay_record.get("transport_failure") is None
        and relay_record.get("unsettled_reserved_tokens") == 0
        and relay_record.get("provider_bound_violated") is False
    )
    record["passed"] = (
        check_exit == 0 and completed and record["usage_agrees"] and record["relay_clean"]
    )
    (root / "run.json").write_text(json.dumps(record, indent=2, sort_keys=True) + "\n")
    return record


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run one A/A task in the pi container test bed.")
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("run")
    command.add_argument("--task", required=True, choices=sorted(REPOS))
    command.add_argument("--out", required=True, type=Path)
    command.add_argument("--image", default=IMAGE)
    command.add_argument("--model", default=MODEL)
    command.add_argument("--thinking", default="medium")
    command.add_argument("--seconds", type=float, default=1800)
    command.add_argument("--arm", choices=ARMS, default="control")
    command.add_argument("--snapshot", type=Path)
    command.add_argument("--project", default="")
    fixture = commands.add_parser("fixture-snapshot", help="build the synthetic hippo database")
    fixture.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)
    if args.command == "fixture-snapshot":
        print(fixture_snapshot(args.out))
        return 0
    record = run(
        args.task,
        args.out,
        image=args.image,
        model=args.model,
        thinking=args.thinking,
        seconds=args.seconds,
        arm=args.arm,
        snapshot=args.snapshot,
        project=args.project,
    )
    keys = (
        "passed",
        "arm",
        "agent_exit",
        "usage",
        "usage_agrees",
        "agent_seconds",
        "isolation",
        "hippo_calls",
    )
    print(json.dumps({k: record.get(k) for k in keys}))
    return 0 if record["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
