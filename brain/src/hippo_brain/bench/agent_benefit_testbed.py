"""Phase 1 of the pi container test bed: one A/A task run by pi in a container and judged
by the task checker in a second container.

docs/superpowers/specs/2026-12-18-aa-testbed-pi-container-design.md holds the design.
Phase 1 has no relay: the agent container reaches oMLX on the host through OrbStack's
`host.orb.internal`, and the run record takes its usage from the pi JSON events.

    python -m hippo_brain.bench.agent_benefit_testbed run --task bugfix --out DIR
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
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
    "/tmp",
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
CHECKER_SANDBOX = ("--security-opt", "seccomp=unconfined", "--security-opt", "apparmor=unconfined")
"""The checker runs the hidden tests under bubblewrap, which needs user namespaces. Docker's
default seccomp profile refuses them, so only the checker container, which has no network
and a read-only repo, runs without that profile."""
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
        f"/home/agent:uid={AGENT_UID},gid={AGENT_UID}",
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
        *CHECKER_SANDBOX,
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


def _run(command: list[str], name: str, seconds: float) -> tuple[int | None, bytes, bytes, float]:
    """The exit code, stdout, stderr and seconds of a container. The exit code is None when
    the container outlived seconds and was killed."""
    started = time.monotonic()
    try:
        done = subprocess.run(command, capture_output=True, timeout=seconds, check=False)
        code, stdout, stderr = done.returncode, done.stdout, done.stderr
    except subprocess.TimeoutExpired as expired:
        subprocess.run(["docker", "kill", name], capture_output=True, check=False)
        code, stdout, stderr = None, expired.stdout or b"", expired.stderr or b""
    return code, stdout, stderr, round(time.monotonic() - started, 3)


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

    agent_exit, stdout, stderr, record["agent_seconds"] = _run(
        agent_command(image, f"hippo-testbed-agent-{suffix}", root, model, thinking),
        f"hippo-testbed-agent-{suffix}",
        seconds,
    )
    (root / "events.jsonl").write_bytes(stdout)
    (root / "agent.stderr").write_bytes(stderr)
    record["agent_exit"] = agent_exit
    try:
        found = events(stdout.decode())
        record["usage"], record["settled"] = usage(found), settled(found)
    except (UnicodeDecodeError, ValueError) as error:
        record["usage"], record["settled"] = None, False
        record["event_error"] = repr(error)

    check = root / "check"
    check.mkdir()
    shutil.copyfile(SOURCES / task / "checker.py", check / "checker.py")
    check_exit, stdout, stderr, record["check_seconds"] = _run(
        checker_command(image, f"hippo-testbed-check-{suffix}", check, root / "repo"),
        f"hippo-testbed-check-{suffix}",
        check_seconds,
    )
    record["check"] = {
        "exit_code": check_exit,
        "stdout": stdout.decode(errors="replace")[-4000:],
        "stderr": stderr.decode(errors="replace")[-4000:],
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
