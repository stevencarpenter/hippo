"""Phase 1 of the pi container test bed: one A/A task run by pi in a container and judged
by the task checker in a second container.

docs/superpowers/specs/2026-12-18-aa-testbed-pi-container-design.md holds the design.
Phase 1 has no relay: the agent container reaches oMLX on the host through OrbStack's
`host.orb.internal`, and the run record takes its usage from the pi JSON events.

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
import uuid
from pathlib import Path

from hippo_brain.bench.agent_benefit_aa_spec import REPOS, SOURCES, commit

TESTBED = Path(__file__).resolve().parents[4] / "testbed"
IMAGE = "hippo-testbed:dev"
MODEL = "omlx/Qwen4-35B-A3B-oQ4e-mtp"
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
    image: str, name: str, root: Path, model: str, thinking: str, tools: str = TOOLS
) -> list[str]:
    """The docker command of one agent run. The run repo is the only read-write mount."""
    return [
        "docker",
        "run",
        "--rm",
        "--name",
        name,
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
    """The summed usage of the assistant messages and the number of model requests."""
    total = dict.fromkeys(USAGE_KEYS, 0) | {"requests": 0}
    for event in found:
        message = event.get("message") or {}
        if event.get("type") == "message_end" and message.get("role") == "assistant":
            total["requests"] += 1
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
    """One agent run and its check. Writes run.json, events.jsonl and the logs under out."""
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

    agent = f"hippo-testbed-agent-{suffix}"
    record["agent_exit"], record["agent_stop"], record["agent_seconds"] = _run(
        agent_command(image, agent, root, model, thinking),
        agent,
        seconds,
        root / "events.jsonl",
        root / "agent.stderr",
    )
    record["usage"], record["settled"] = None, False
    if record["agent_stop"] is None:
        try:
            found = events((root / "events.jsonl").read_text(encoding="utf-8"))
            record["usage"], record["settled"] = usage(found), settled(found)
        except (UnicodeDecodeError, ValueError) as error:
            record["event_error"] = repr(error)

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
    record["passed"] = check_exit == 0 and record["agent_exit"] == 0 and record["settled"]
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
    print(json.dumps({k: record[k] for k in ("passed", "agent_exit", "usage", "agent_seconds")}))
    return 0 if record["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
