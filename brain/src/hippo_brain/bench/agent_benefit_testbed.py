"""The pi container test bed: one task run by pi in a container and judged by the task
checker in a second container. The control arm runs pi without MCP. The treatment arm adds
hippo-mcp on a private copy of a snapshot database.

docs/superpowers/specs/2026-12-18-aa-testbed-pi-container-design.md holds the design.
Each run gets its own internal Docker network. The relay container joins that network and
the default bridge, so it is the agent's only exit, and it reaches oMLX on the host
through OrbStack's `host.orb.internal`. A probe container checks the isolation before the
agent starts. The run record holds the relay's budget snapshot and the pi usage.

A paid route (`--route openrouter` or `--route anthropic`) reads its provider key from the
macOS keychain on the host and hands it to the relay container in a 0600 file, which the
relay deletes at startup. The agent container gets only the run secret. Each paid run adds
its spend to the spend ledger of its route (`agent_benefit_spend.py`), which the relay
counts against `max_total_usd`. `probe-route` sends one request on a paid route and checks
the settlement and the key handling.

    python -m hippo_brain.bench.agent_benefit_testbed run --task bugfix --out DIR
    python -m hippo_brain.bench.agent_benefit_testbed run --task canary --arm treatment \
        --snapshot hippo.db --project canary --out DIR
    python -m hippo_brain.bench.agent_benefit_testbed probe-route --route openrouter --out DIR
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import hashlib
import json
import os
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path

from hippo_brain.bench.agent_benefit_aa_spec import REPOS, SOURCES, commit, source_files
from hippo_brain.bench.agent_benefit_recipes import (
    GUIDED_QUERY,
    TOOLS as HIPPO_TOOLS,
    guided_prompt,
)
from hippo_brain.bench.agent_benefit_routes import (
    PRICES,
    ROUTES,
    Credential,
    Route,
    load_prices,
    usd_nanos,
)
from hippo_brain.bench.agent_benefit_spend import SpendLedger, default_ledger, journal, spent
from hippo_brain.bench.agent_benefit_study import load_cohorts, require
from hippo_brain.bench.agent_benefit_testbed_relay import write_private

REPO = Path(__file__).resolve().parents[4]
TESTBED = REPO / "testbed"
CONTRACT = REPO / "config" / "agent-benefit-v2.json"
COHORTS = REPO / "config" / "agent-benefit-cohorts-v1.json"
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
KEY_MOUNT = "/key"
"""The relay container reads the provider key of a paid route from this directory."""
PROBE_PROMPT = "Reply with the single word ok."
PROBE_TOOLS = ["--no-mcp", "--no-tools"]
KEY_ROOT = Path(tempfile.gettempdir()) / f"hippo-testbed-keys-{os.getuid()}"
"""The owner-private parent of the key directory of each paid run, outside every run
directory. Each key directory is named `run-<controller pid>-<random>`."""
REQUEST_TOKEN_BOUND = 1_048_576
RUN_TOKENS = 8_388_608
ISOLATION_PROBE = """
import glob, json, socket, urllib.error, urllib.request
def resolves(name):
    try:
        return bool(socket.getaddrinfo(name, 443))
    except OSError:
        return False
def connects(address, port):
    try:
        socket.create_connection((address, port), timeout=3).close()
        return True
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
    "docker_host": status("http://host.docker.internal:42069/v1/models/status"),
    "ip_literal": connects("1.1.1.1", 443),
    "relay": status("http://relay:8080/responses"),
    "dns": resolves("openrouter.ai"),
    "task_sources": sorted(glob.glob("/opt/**/aa_calibration", recursive=True)),
}))
"""
ISOLATED = {
    "internet": None,
    "host": None,
    "docker_host": None,
    "ip_literal": False,
    "relay": 401,
    "dns": False,
    "task_sources": [],
}
"""The probe result of an isolated network: no internet by name or by IP address, no host
by either host alias, no outside name lookup, a relay that refuses a request without the run
secret, and an image without the task sources, which hold the withheld tests."""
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
    tools: list[str] | None = None,
) -> list[str]:
    """The docker command of one agent run. The run repo is the only read-write mount, the
    internal network is the only network, and the run secret comes from the environment of
    the docker client, so it is not on a command line. The treatment arm also mounts its
    private hippo directory, which holds a copy of the snapshot database. `tools` replaces
    the tool flags of the arm. The controller removes the container after it inspects it."""
    hippo = ["-v", f"{root / 'hippo'}:{HIPPO_MOUNT}"] if arm == "treatment" else []
    return [
        "docker",
        "run",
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
        *(arm_tools(arm) if tools is None else tools),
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


def relay_command(image: str, name: str, relay: Path, key: Path | None = None) -> list[str]:
    """The docker command of the relay container. It starts on the default bridge, which
    reaches the host, and joins the internal network after it starts. A paid route also
    mounts the key directory, which no other container mounts."""
    return [
        "docker",
        "run",
        "--detach",
        "--name",
        name,
        *HARDENING,
        "-v",
        f"{relay}:/relay",
        *(["-v", f"{key}:{KEY_MOUNT}"] if key is not None else []),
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


def exit_on_signals() -> None:
    """Make SIGTERM and SIGHUP raise SystemExit, so the cleanup of a run, which removes its
    containers and network, runs as it does on an interrupt. The cohort then writes the run
    record from the relay snapshot. A single run from the run command writes no run.json."""

    def stop(signum, frame):
        raise SystemExit(128 + signum)

    for signum in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, stop)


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


@dataclass(frozen=True)
class Spend:
    """The spend caps of one paid run, in USD, and the spend ledger of its route, which
    holds what earlier paid runs on the route spent. None names the default ledger."""

    per_run_usd: float
    max_total_usd: float
    ledger: Path | None = None


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def key_directory() -> Path:
    """A new 0700 key directory under KEY_ROOT. It first removes each key directory that a
    controller which no longer runs left behind, such as one killed before its cleanup."""
    KEY_ROOT.mkdir(mode=0o700, exist_ok=True)
    found = KEY_ROOT.lstat()
    if not stat.S_ISDIR(found.st_mode) or found.st_uid != os.getuid() or found.st_mode & 0o077:
        raise RuntimeError(f"the key root must be an owner-private directory: {KEY_ROOT}")
    for left in KEY_ROOT.iterdir():
        _, _, pid = left.name.partition("-")
        pid = pid.partition("-")[0]
        if left.name.startswith("run-") and pid.isdigit() and not _alive(int(pid)):
            shutil.rmtree(left, ignore_errors=True)
    return Path(tempfile.mkdtemp(prefix=f"run-{os.getpid()}-", dir=KEY_ROOT))


def read_credential(route: Route) -> tuple[Credential, str]:
    """The first credential of the route that the host holds, and its value: a keychain item
    with `security`, or else an access token with `ant auth print-credentials
    --access-token`. Never print the value. The error names only the sources tried."""
    for credential in route.credentials:
        try:
            found = subprocess.run(
                credential.command(), capture_output=True, text=True, check=False
            )
        except OSError:
            continue
        key = found.stdout.strip()
        if found.returncode == 0 and key:
            return credential, key
    tried = ", ".join(
        f"the keychain item {c.service}" if c.source == "keychain" else "the ant CLI login"
        for c in route.credentials
    )
    raise RuntimeError(f"cannot read a credential for the route {route.name} from {tried}")


def exposure(inspect: str, key: str | None) -> dict:
    """What `docker inspect` shows of the agent container: its environment variable names,
    its mount targets and whether the provider key is absent from the whole output."""
    try:
        (container,) = json.loads(inspect)
        names = sorted(item.split("=", 1)[0] for item in container["Config"]["Env"] or [])
        mounts = sorted(mount["Destination"] for mount in container["Mounts"] or [])
    except ValueError, KeyError, TypeError:
        return {"inspected": False, "env": None, "mounts": None, "key_absent": False}
    return {
        "inspected": True,
        "env": names,
        "mounts": mounts,
        "key_absent": key is None or key not in inspect,
    }


def _policy(record: dict, route: Route, model: str, seconds: float, run_tokens: int) -> dict:
    """The relay policy of one run, without its spend caps."""
    authorization = hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()
    common = {
        "authorization_hash": authorization,
        "max_tokens": run_tokens,
        "max_seconds": int(seconds) + 120,
        "request_token_bound": REQUEST_TOKEN_BOUND,
        "run_id": record["run_id"],
        "route": route.name,
    }
    if not route.paid:
        return common | {
            "bound_evidence_hash": evidence_hash(),
            "model": model.split("/", 1)[-1],
            "upstream": UPSTREAM,
        }
    prices, table = load_prices(PRICES)
    return common | {
        "bound_evidence_hash": table,
        "model": route.model,
        "response_models": list(route.response_models),
        "upstream": route.upstream,
        "price": prices[route.name].as_json(),
        "credential_file": f"{KEY_MOUNT}/credential",
    }


def _contained(
    record: dict,
    root: Path,
    *,
    image: str,
    route: Route,
    model: str,
    thinking: str,
    seconds: float,
    run_tokens: int,
    arm: str,
    embedding: dict,
    spend: Spend | None,
    tools: list[str] | None = None,
    max_run_requests: int | None = None,
) -> None:
    """Run the agent behind its own relay on its own network, and add what happened to
    record: the isolation probe, the agent exit, the pi usage, the relay snapshot and, on a
    paid route, the key checks. The containers, the network and the key file are gone
    when this returns or raises."""
    suffix = uuid.uuid4().hex[:12]
    record["run_id"] = record.get("run_id") or f"testbed-{record['task']}-{suffix}"
    network, relay, agent = (f"hippo-testbed-{kind}-{suffix}" for kind in ("net", "relay", "agent"))
    record["network"] = network
    control = root / "relay" / "control"
    control.mkdir(parents=True, mode=0o700)
    (root / "relay").chmod(0o700)
    policy = _policy(record, route, model, seconds, run_tokens) | embedding
    if max_run_requests is not None:
        policy["max_run_requests"] = max_run_requests
    key = keys = ledger = entry = None
    if route.paid:
        require(spend is not None, "a paid route needs its spend caps")
        # A fresh credential at each run start: an ant CLI access token is short-lived.
        credential, key = read_credential(route)
        record["credential_source"] = credential.source
        policy["credential_auth"] = credential.auth
        record["price_table_sha256"] = policy["bound_evidence_hash"]
        ledger = (
            SpendLedger(spend.ledger, create=False)
            if spend.ledger
            else SpendLedger(default_ledger(route.name))
        )
        record["spend_ledger"] = str(ledger.root)
    created = _docker("network", "create", "--internal", network)
    if created.returncode != 0:
        raise RuntimeError(f"cannot create the network: {created.stderr.strip()}")
    try:
        if ledger is not None:
            # The whole per-run cap counts until the run settles, so a killed controller
            # leaves the run counted in full.
            per_run = usd_nanos(spend.per_run_usd)
            entry, prior = ledger.reserve(
                record["run_id"], root / "relay" / "request-budget", per_run
            )
            policy["spend"] = {
                "per_run_usd_nanos": per_run,
                "max_total_usd_nanos": usd_nanos(spend.max_total_usd),
                "prior_usd_nanos": prior,
                "price_table_sha256": policy["bound_evidence_hash"],
            }
        (control / "policy.json").write_text(json.dumps(policy, indent=2))
        if key is not None:
            keys = key_directory()
            write_private(keys / "credential", key)
        started = subprocess.run(
            relay_command(image, relay, root / "relay", keys), capture_output=True, text=True
        )
        if started.returncode != 0:
            raise RuntimeError(f"cannot start the relay: {started.stderr.strip()}")
        joined = _docker("network", "connect", "--alias", RELAY_ALIAS, network, relay)
        if joined.returncode != 0:
            raise RuntimeError(f"cannot join the relay to the network: {joined.stderr.strip()}")
        _wait_for(control / "secret", relay)
        secret = (control / "secret").read_text()
        if key is not None:
            record["key_checks"] = {
                "key_file_deleted": not (keys / "credential").exists(),
                "run_secret_is_not_key": secret != key and key not in secret,
            }
            if not all(record["key_checks"].values()):
                raise RuntimeError(f"the relay key handling failed: {record['key_checks']}")

        probe = _docker(*probe_command(image, f"hippo-testbed-probe-{suffix}", network)[1:])
        record["isolation"] = json.loads(probe.stdout) if probe.returncode == 0 else None
        if record["isolation"] != ISOLATED:
            raise RuntimeError(f"the run network is not isolated: {record['isolation']}")

        environment = os.environ | {"HIPPO_RUN_KEY": secret}
        record["started_at_ms"] = time.time_ns() // 1_000_000
        record["agent_exit"], record["agent_stop"], record["agent_seconds"] = _run(
            agent_command(image, agent, network, root, model, thinking, arm, tools),
            agent,
            seconds,
            root / "events.jsonl",
            root / "agent.stderr",
            env=environment,
        )
        record["agent_inspect"] = exposure(_docker("inspect", agent).stdout, key)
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
        _docker("rm", "--force", agent)
        _docker("stop", "--time", "20", relay)
        logs = _docker("logs", relay)
        (root / "relay.log").write_text(logs.stdout + logs.stderr)
        relay_removed = _docker("rm", "--force", relay).returncode == 0
        removed = _docker("network", "rm", network)
        record["network_rm_exit"] = removed.returncode
        if removed.returncode != 0:
            print(f"cannot remove the network {network}: {removed.stderr.strip()}", file=sys.stderr)
        if keys is not None:
            shutil.rmtree(keys, ignore_errors=True)
        snapshot = control / "snapshot.json"
        record["relay"] = json.loads(snapshot.read_text()) if snapshot.exists() else None
        if entry is not None and relay_removed:
            # An unreadable journal leaves the run unsettled, so it counts in full. A relay
            # that may still run can still spend, so its run also stays unsettled.
            with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
                ledger.settle(entry, spent(journal(root / "relay" / "request-budget")))
        if key is not None:
            # Every file of the run: the journal, the snapshot, the relay log, the events.
            record.setdefault("key_checks", {})["key_absent_from_files"] = not any(
                key.encode() in path.read_bytes() for path in root.rglob("*") if path.is_file()
            )
            del key
    record["usage_agrees"] = bool(
        record["relay"]
        and record["usage"]
        and record["relay"]["settled_tokens"] == record["usage"]["totalTokens"]
        and record["relay"]["requests_reserved"] == record["usage"]["requests"]
    )


def relay_clean(record: dict) -> bool:
    """The relay closed normally, settled every request and kept every bound and cap, and
    a paid run kept its key out of the agent container and out of every file."""
    relay = record.get("relay") or {}
    keys = record.get("key_checks")
    return (
        relay.get("reason") == "closed"
        and relay.get("transport_failure") is None
        and relay.get("unsettled_reserved_tokens") == 0
        and relay.get("provider_bound_violated") is False
        and relay.get("spend_above_reservation", False) is False
        and relay.get("unsettled_reserved_usd_nanos", 0) == 0
        and (keys is None or (len(keys) == 3 and all(keys.values())))
        and (record.get("agent_inspect") or {}).get("key_absent") is True
    )


def run(
    task: str,
    out: Path,
    *,
    image: str = IMAGE,
    model: str | None = None,
    thinking: str = "medium",
    seconds: float = 1800,
    check_seconds: float = 120,
    arm: str = "control",
    snapshot: Path | None = None,
    project: str = "",
    run_tokens: int = RUN_TOKENS,
    run_id: str | None = None,
    route: str = "local",
    spend: Spend | None = None,
) -> dict:
    """One agent run behind its own relay, then its check. Writes run.json, events.jsonl,
    the relay budget journal and the logs under out. The treatment arm needs a snapshot
    database and the project that its guided agent_query names. A paid route needs its
    spend caps, and runs only its pinned model."""
    if task not in REPOS:
        raise ValueError(f"unknown task: {task}")
    if arm not in ARMS:
        raise ValueError(f"unknown arm: {arm}")
    if route not in ROUTES:
        raise ValueError(f"unknown route: {route}")
    if (arm == "treatment") != (snapshot is not None):
        raise ValueError("the treatment arm, and only it, needs a snapshot")
    chosen = ROUTES[route]
    model = model or chosen.pi_model or MODEL
    if chosen.paid and (model != chosen.pi_model or spend is None):
        raise ValueError("a paid route runs only its pinned model, with spend caps")
    if not chosen.paid and spend is not None:
        raise ValueError("the local route takes no spend caps")
    root = out.resolve()
    root.mkdir(parents=True)
    files = source_files(task)
    head = commit(root / "repo", files, task)
    request = (SOURCES / task / "original-task.txt").read_text()
    (root / "original-task.txt").write_text(request)
    record: dict = {
        "task": task,
        "arm": arm,
        "route": route,
        "model": model,
        "thinking": thinking,
        "head": head,
    }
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
    record["run_id"] = run_id
    _contained(
        record,
        root,
        image=image,
        route=chosen,
        model=model,
        thinking=thinking,
        seconds=seconds,
        run_tokens=run_tokens,
        arm=arm,
        embedding=embedding,
        spend=spend,
    )
    check = root / "check"
    check.mkdir()
    shutil.copyfile(SOURCES / task / "checker.py", check / "checker.py")
    record["checker_sha256"] = hashlib.sha256((check / "checker.py").read_bytes()).hexdigest()
    checker = f"hippo-testbed-check-{record['network'].rsplit('-', 1)[-1]}"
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
    record["relay_clean"] = relay_clean(record)
    record["passed"] = (
        check_exit == 0 and record["completed"] and record["usage_agrees"] and record["relay_clean"]
    )
    (root / "run.json").write_text(json.dumps(record, indent=2, sort_keys=True) + "\n")
    return record


def route_caps(cohorts: dict, route: str) -> Spend:
    """The spend caps of the one cohort entry of a paid route. The probe uses them before
    the owner approves the cohort, so this does not check approval or the authorization."""
    found = [
        entry
        for entry in cohorts["cohorts"].values()
        if isinstance(entry, dict) and entry.get("route") == route
    ]
    require(len(found) == 1, f"the cohorts must hold one entry for the route {route}")
    caps = found[0].get("per_run_usd"), found[0].get("max_total_usd")
    try:
        require(all(usd_nanos(value) > 0 for value in caps), "invalid spend cap")
    except ValueError:
        raise ValueError("a paid route requires per_run_usd and max_total_usd") from None
    return Spend(*caps)


def probe_checks(record: dict, root: Path, spend: Spend) -> dict:
    """The checks of a route probe: the relay settled exactly one request at a positive
    cost below the per-run cap, and the key stayed in the relay container."""
    relay = record.get("relay") or {}
    try:
        entries = [
            json.loads(path.read_text())
            for path in sorted((root / "relay" / "request-budget").glob("*.json"))
        ]
    except OSError, ValueError:
        entries = []
    settled = [entry for entry in entries if entry.get("event") == "request_settled"]
    usd = relay.get("settled_usd_nanos")
    keys = record.get("key_checks") or {}
    return {
        "one_request_settled": len(settled) == 1 and relay.get("requests_reserved") == 1,
        "usd_above_zero_below_per_run": type(usd) is int and 0 < usd < usd_nanos(spend.per_run_usd),
        "key_file_deleted": keys.get("key_file_deleted") is True,
        "key_absent_from_agent_container": (record.get("agent_inspect") or {}).get("key_absent")
        is True,
        "run_secret_is_not_key": keys.get("run_secret_is_not_key") is True,
        "key_absent_from_files": keys.get("key_absent_from_files") is True,
        "relay_clean": relay_clean(record),
        "agent_completed": record.get("completed") is True,
    }


def probe_route(
    route: str,
    out: Path,
    *,
    image: str = IMAGE,
    cohorts_path: Path = COHORTS,
    seconds: float = 300,
    ledger: Path | None = None,
) -> dict:
    """One pi run on a paid route with a trivial prompt, no tools and at most one model
    request, then the probe checks. Writes probe.json and the run files under out. The
    probe adds its spend to the spend ledger of the route."""
    chosen = ROUTES.get(route)
    require(chosen is not None and chosen.paid, "probe-route takes a paid route")
    spend = dataclasses.replace(route_caps(load_cohorts(cohorts_path), route), ledger=ledger)
    root = out.resolve()
    root.mkdir(parents=True)
    (root / "repo").mkdir()
    (root / "prompt.txt").write_text(PROBE_PROMPT)
    record: dict = {
        "task": "probe",
        "arm": "control",
        "route": route,
        "model": chosen.pi_model,
        "thinking": "low",
    }
    try:
        record |= identity(image)
        record["run_id"] = f"probe-{route}-{uuid.uuid4().hex[:12]}"
        _contained(
            record,
            root,
            image=record["image_id"],
            route=chosen,
            model=chosen.pi_model,
            thinking="low",
            seconds=seconds,
            run_tokens=RUN_TOKENS,
            arm="control",
            embedding={},
            spend=spend,
            tools=PROBE_TOOLS,
            max_run_requests=1,
        )
    except Exception as error:
        record["error"] = repr(error)
    checks = probe_checks(record, root, spend)
    relay = record.get("relay") or {}
    result = {
        "route": route,
        "model": chosen.pi_model,
        "passed": all(checks.values()) and "error" not in record,
        "checks": checks,
        "error": record.get("error"),
        "per_run_usd": spend.per_run_usd,
        "max_total_usd": spend.max_total_usd,
        "settled_usd": relay.get("settled_usd"),
        "settled_tokens": relay.get("settled_tokens"),
        "pi_usage": record.get("usage"),
        "price_table_sha256": record.get("price_table_sha256"),
        "image_id": record.get("image_id"),
        "pi_version": record.get("pi_version"),
        "agent_dir_sha256": record.get("agent_dir_sha256"),
        "agent_inspect": record.get("agent_inspect"),
        "isolation": record.get("isolation"),
    }
    (root / "probe.json").write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run one A/A task in the pi container test bed.")
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("run")
    command.add_argument("--task", required=True, choices=sorted(REPOS))
    command.add_argument("--out", required=True, type=Path)
    command.add_argument("--image", default=IMAGE)
    command.add_argument("--model", help="the local model; a paid route runs its pinned model")
    command.add_argument("--thinking", default="medium")
    command.add_argument("--seconds", type=float, default=1800)
    command.add_argument("--arm", choices=ARMS, default="control")
    command.add_argument("--snapshot", type=Path)
    command.add_argument("--project", default="")
    command.add_argument("--route", choices=sorted(ROUTES), default="local")
    probe = commands.add_parser("probe-route", help="send one request on a paid route")
    probe.add_argument("--route", required=True, choices=[n for n, r in ROUTES.items() if r.paid])
    probe.add_argument("--out", required=True, type=Path)
    probe.add_argument("--image", default=IMAGE)
    probe.add_argument("--cohorts", type=Path, default=COHORTS)
    for parser_ in (command, probe):
        parser_.add_argument("--spend-ledger", type=Path, help="the spend ledger of the paid route")
    fixture = commands.add_parser("fixture-snapshot", help="build the synthetic hippo database")
    fixture.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)
    exit_on_signals()
    if args.command == "probe-route":
        result = probe_route(
            args.route,
            args.out,
            image=args.image,
            cohorts_path=args.cohorts,
            ledger=args.spend_ledger,
        )
        print(json.dumps({k: result[k] for k in ("route", "passed", "checks", "settled_usd")}))
        return 0 if result["passed"] else 1
    if args.command == "fixture-snapshot":
        # The image leaves out the fixture module, which holds the canary answer.
        from hippo_brain.bench.agent_benefit_testbed_fixture import fixture_snapshot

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
        route=args.route,
        spend=dataclasses.replace(
            route_caps(load_cohorts(COHORTS), args.route), ledger=args.spend_ledger
        )
        if ROUTES[args.route].paid
        else None,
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
