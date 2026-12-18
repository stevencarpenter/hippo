"""Phase 1 of the pi container test bed: one A/A task run by pi in a container and judged
by the task checker in a second container.

docs/superpowers/specs/2026-12-18-aa-testbed-pi-container-design.md holds the design.
Each run gets its own internal Docker network. The relay container joins that network and
the default bridge, so it is the agent's only exit, and it reaches oMLX on the host
through OrbStack's `host.orb.internal`. A probe container checks the isolation before the
agent starts. The run record holds the relay's budget snapshot and the pi usage.

    python -m hippo_brain.bench.agent_benefit_testbed run --task bugfix --out DIR
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from pathlib import Path

from hippo_brain.bench.agent_benefit_aa_spec import REPOS, SOURCES, commit

TESTBED = Path(__file__).resolve().parents[4] / "testbed"
IMAGE = "hippo-testbed:dev"
MODEL = "omlx/Qwen4-35B-A3B-oQ4e-mtp"
UPSTREAM = "http://host.orb.internal:42069/v1/responses"
STATUS_URL = "http://127.0.0.1:42069/v1/models/status"
RELAY_ALIAS = "relay"
RELAY_PYTHON = "/opt/hippo/venv/bin/python"
REQUEST_TOKEN_BOUND = 1_048_576
RUN_TOKENS = 8_388_608
ISOLATION_PROBE = """
import json, urllib.error, urllib.request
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
}))
"""
ISOLATED = {"internet": None, "host": None, "relay": 401}
"""The probe result of an isolated network: no internet, no host, and a relay that refuses
a request without the run secret."""
TOOLS = "read,bash,edit,write"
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


def tree_hash(path: Path) -> str:
    """The sha256 of the relative names and bytes of every file under path."""
    hasher = hashlib.sha256()
    for item in sorted(p for p in path.rglob("*") if p.is_file()):
        hasher.update(item.relative_to(path).as_posix().encode() + b"\0")
        hasher.update(item.read_bytes() + b"\0")
    return hasher.hexdigest()


def agent_command(
    image: str,
    name: str,
    network: str,
    root: Path,
    model: str,
    thinking: str,
    tools: str = TOOLS,
) -> list[str]:
    """The docker command of one agent run. The run repo is the only read-write mount, the
    internal network is the only network, and the run secret comes from the environment of
    the docker client, so it is not on a command line."""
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
        f"{root / 'original-task.txt'}:/run/task/original-task.txt:ro",
        image,
        "testbed-pi",
        *PI_FLAGS,
        "--tools",
        tools,
        "--model",
        model,
        "--thinking",
        thinking,
        "@/run/task/original-task.txt",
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
    while process.poll() is None:
        if time.monotonic() - started > seconds:
            stop = "timeout"
        elif over.is_set():
            stop = "output_limit"
        if stop:
            subprocess.run(["docker", "kill", name], capture_output=True, check=False)
            # macOS refuses EPERM when only a zombie is left in the group.
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGKILL)
            break
        over.wait(0.2)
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
        "agent_dir_sha256": tree_hash(TESTBED / "pi-agent"),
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
) -> dict:
    """One agent run behind its own relay, then its check. Writes run.json, events.jsonl,
    the relay budget journal and the logs under out."""
    if task not in REPOS:
        raise ValueError(f"unknown task: {task}")
    root = out.resolve()
    root.mkdir(parents=True)
    files = {name: (SOURCES / task / "repo" / name).read_bytes() for name in REPOS[task]}
    head = commit(root / "repo", files, task)
    shutil.copyfile(SOURCES / task / "original-task.txt", root / "original-task.txt")
    record: dict = {"task": task, "model": model, "thinking": thinking, "head": head}
    record |= identity(image)
    suffix = uuid.uuid4().hex[:12]
    run_id = f"testbed-{task}-{suffix}"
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
                "max_tokens": RUN_TOKENS,
                "max_seconds": int(seconds) + 120,
                "request_token_bound": REQUEST_TOKEN_BOUND,
                "run_id": run_id,
                "upstream": UPSTREAM,
            },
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
        record["agent_exit"], record["agent_stop"], record["agent_seconds"] = _run(
            agent_command(image, agent, network, root, model, thinking),
            agent,
            seconds,
            root / "events.jsonl",
            root / "agent.stderr",
            env=environment,
        )
        record["usage"], record["settled"] = None, False
        if record["agent_stop"] is None:
            try:
                found = events((root / "events.jsonl").read_text(encoding="utf-8"))
                record["usage"], record["settled"] = usage(found), settled(found)
            except (UnicodeDecodeError, ValueError) as error:
                record["event_error"] = repr(error)
        completed = (
            record["agent_exit"] == 0
            and record["settled"]
            and record["usage"] is not None
            and record["usage"]["errors"] == 0
        )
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
    record["passed"] = check_exit == 0 and completed and record["usage_agrees"]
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
    args = parser.parse_args(argv)
    record = run(
        args.task,
        args.out,
        image=args.image,
        model=args.model,
        thinking=args.thinking,
        seconds=args.seconds,
    )
    keys = ("passed", "agent_exit", "usage", "usage_agrees", "agent_seconds", "isolation")
    print(json.dumps({k: record.get(k) for k in keys}))
    return 0 if record["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
