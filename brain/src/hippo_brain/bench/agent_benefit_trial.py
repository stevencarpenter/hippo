"""One bounded, isolated model-thread diagnostic pair. No bulk fallback."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from functools import partial
from itertools import permutations
import datetime
import hashlib
import io
import json
import math
import os
import re
import selectors
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
import tomllib
import unicodedata
from pathlib import Path
from typing import BinaryIO

from hippo_brain.bench.agent_benefit_budget import MAX_INTEGER
from hippo_brain.bench.agent_benefit_budget import VERSION as JOURNAL_VERSION
from hippo_brain.bench.agent_benefit_inputs import read_beneath
from hippo_brain.bench.agent_benefit_inputs import read_regular as _read_regular
from hippo_brain.bench.agent_benefit_inputs import refusing
from hippo_brain.bench.agent_benefit_features import (
    MAX_INPUT_BYTES,
    parse_report_inputs,
    report_features,
)
from hippo_brain.bench.agent_benefit_ledger import cohort_ledger, completed
from hippo_brain.bench.agent_benefit_packets import file_hash, git
from hippo_brain.bench.agent_benefit_recipes import (
    AA_CALIBRATION,
    GUIDED,
    GUIDED_QUERY,
    TOOLS,
    ArmRecipe,
    recipe_for,
)
from hippo_brain.bench.agent_benefit_study import (
    CohortBudget,
    ScheduleEntry,
    cohort_budget,
    cohort_schedule,
    load_cohorts,
    load_contract,
    fixture_manifest_tasks,
    read_json,
    require,
    study_identity,
)
from hippo_brain.bench.agent_benefit_trial_relay import (
    ERROR as TRANSPORT_ERROR,
    MAX_CONFIG_BYTES,
    FixtureRelay,
    FixtureRoute,
    LoginChanged,
    login_identities,
    login_unchanged,
    refuse_login_references,
    validate_fixture_transport,
)
from hippo_brain.bench.claim_packets import create_directory, write_artifact
from hippo_brain.bench.paths import hippo_bench_root
from hippo_brain.decision_capture import external_path
from hippo_brain.jev import digest

PROCESS_CLEANUP_GRACE_SECONDS = 5.0
GIT_SECONDS = 30.0
CODEX_VERSION_SECONDS = 30
CHECKER_PREFIX = "hippo-checker-"
MAX_CHECKER_BYTES = 1_048_576
MAX_CHECKER_OUTPUT_BYTES = 65_536
PEER_TERMINALS = ("completed", "interrupted", "failed")
STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


def readonly_tool_approvals() -> str:
    """Explicit host permissions for the audited Hippo context-tool surface."""
    return "\n".join(
        f'[mcp_servers.hippo.tools.{name}]\napproval_mode = "approve"\n' for name in sorted(TOOLS)
    )


def query_arguments(request: str, project: str) -> dict:
    require(bool(request.strip()) and bool(project.strip()), "missing original task or project")
    return {"query": request[:1000], "mode": "evidence", "project": project, "limit": 5}


def guided_prompt(contract: dict, request: str, project: str) -> str:
    arguments = query_arguments(request, project)
    return (
        request
        + "\n\n"
        + contract["studies"]["guided"]["query_policy"]
        + "\nUse exactly these agent_query arguments (do not append these instructions):\n"
        + json.dumps(arguments, ensure_ascii=False, sort_keys=True)
        + "\n"
    )


def query_fidelity(calls: list[dict], expected: dict, call: tuple[str, str] = GUIDED_QUERY) -> bool:
    server, tool = call
    queries = [c for c in calls if c.get("server") == server and c.get("tool") == tool]
    return len(queries) == 1 and queries[0].get("arguments") == expected


def verify_history_opportunity(proof: dict) -> None:
    """A diagnostic needs an audited fact that can affect its scored task."""
    opportunity = proof.get("history_opportunity", {})
    require(
        opportunity.get("source_node_id") in proof.get("supporting_node_ids", []),
        "diagnostic requires a source-bound history opportunity",
    )
    for field in (
        "fact",
        "expected_application",
        "scored_check",
        "advantage_over_starting_context",
    ):
        require(
            isinstance(opportunity.get(field), str) and bool(opportunity[field].strip()),
            f"history opportunity requires audited {field}",
        )


HOST_HISTORY = (
    ".pi/agent/sessions",
    ".claude/projects",
    ".codex",
    ".local/share/hippo",
    ".zsh_history",
    ".bash_history",
)
"""Host capture stores under the home directory that every arm configuration must deny."""


def verify_history_boundaries(permissions: dict, host_home: Path) -> None:
    """Known host capture stores must be denied independently of the submitted spec."""
    for relative in HOST_HISTORY:
        path = host_home / relative
        require(permissions.get(str(path)) == "deny", f"missing host history denial: {relative}")


def verify_inventory(result: dict, recipe: ArmRecipe) -> None:
    require(result.get("nextCursor") is None, "incomplete runtime inventory")
    servers = result["data"]
    require(
        {s["name"] for s in servers} == set(recipe.servers),
        "unexpected or missing runtime server",
    )
    for server in servers:
        require(
            not server.get("toolsError") and server.get("runtimeStatus") == "connected",
            "runtime MCP not connected",
        )
        require(
            set(server["tools"]) == recipe.servers[server["name"]],
            "unexpected runtime Hippo tools",
        )


def arm_recipe(spec: dict, arm: str) -> ArmRecipe:
    """A cohort run gets the recipe of its slot, and a guided arm the recipe of its name."""
    if _declares_kind(spec):
        (slot,) = {entry["slot"] for entry in spec["schedule"] if entry["run_id"] == arm}
        return AA_CALIBRATION.slots[slot]
    return recipe_for(arm)


def cohort_reservation(cohort: CohortBudget) -> Path:
    """Keyed by the authorization id, so no edit to limits, spec or output renews it."""
    return (
        hippo_bench_root()
        / "agent-benefit"
        / ("authorization-" + cohort.authorization)
        / "reservation"
    )


class _GuidedAdmission:
    """The guided diagnostic pair: two arms whose prompts bind the guided lookup."""

    cohort = None

    def __init__(self, spec: dict, contract: dict, cohorts: object) -> None:
        require(
            spec["study_id"] == study_identity(contract, "guided", "diagnostic"),
            "runner requires guided diagnostic identity",
        )
        require(
            spec["role"] == "diagnostic_only" and spec["phase"] == "diagnostic",
            "no cohort launch before verified canary",
        )
        verify_history_opportunity(spec["source_proof"])
        self.spec = spec
        self.contract = contract
        self.common: list[tuple[str, str]] = []

    def arms(self) -> None:
        require(set(self.spec["arms"]) == set(GUIDED), "two arms required")
        require(
            set(self.spec["arm_order"]) == set(self.spec["arms"])
            and len(self.spec["arm_order"]) == 2,
            "invalid arm order",
        )

    def layout(self, root: Path) -> None:
        pass

    def git(self, repo: Path, *args: str) -> bytes:
        return git(repo, *args)

    def matches(self, path: Path, expected: object) -> bool:
        return file_hash(path) == expected

    def external(self, path: Path, expected: object) -> bool:
        return file_hash(path) == expected

    def text(self, path: Path) -> str:
        return path.read_text()

    def prompt(self, root: Path) -> None:
        request = (root / "original-task.txt").read_text()
        require(
            (root / "prompt.txt").read_text()
            == guided_prompt(self.contract, request, self.spec["original_project"]),
            "prompt must bind exact original-task query arguments",
        )

    def comparable(self, settings: dict, root: Path) -> dict:
        return settings

    def record(self, arm: str, definition: dict, root: Path, config: dict) -> None:
        self.common.append((file_hash(root / "original-task.txt"), file_hash(root / "prompt.txt")))

    def compare(self) -> None:
        require(self.common[0] == self.common[1], "unequal task/lookup instructions")

    def finish(self) -> None:
        require(
            self.spec["source_proof"]["verified"] is True
            and self.spec["source_proof"]["memory_predates_task"] is True,
            "independent pre-task source audit required",
        )


_ROOT = object()
_KEPT = ("prompt.txt", "original-task.txt", "codex-home/config.toml")
_MODES = frozenset({"deny", "read", "write"})
_SHAPE = {
    "model": None,
    "model_reasoning_effort": None,
    "model_verbosity": None,
    "approval_policy": None,
    "default_permissions": None,
    "features": {"apps": None, "multi_agent": None, "multi_agent_v2": None},
    "agents": {"enabled": None},
    "permissions": {"trial": {"filesystem": _MODES, "network": {"enabled": None}}},
}
_BLANK = frozenset("\u115f\u1160\u3164\uffa0\u2800")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")


def _visible(character: str) -> bool:
    """`_BLANK` holds the letters and symbols that show nothing: Hangul fillers and blank braille."""
    return unicodedata.category(character)[0] in "LNPS" and character not in _BLANK


def _identity(path: Path) -> tuple[int, int] | None:
    """Device and inode, which every spelling of one directory shares."""
    try:
        status = path.stat()
    except OSError:
        return None
    return status.st_dev, status.st_ino


_REPOSITORY_SELECTION = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_COMMON_DIR",
        "GIT_CEILING_DIRECTORIES",
        "GIT_DISCOVERY_ACROSS_FILESYSTEM",
        "GIT_NAMESPACE",
    }
)


def _kill_group(process: subprocess.Popen) -> None:
    """Kill every process left in the group of a child started with start_new_session=True."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError, PermissionError:
        pass


def _git_holds_link(repo: Path, end: float = math.inf) -> bool:
    """Whether `repo/.git` is, or holds, a symbolic link, by lstat only. Git creates none in
    the .git directory of a cohort repo, so a link there could lead Git to another file,
    such as the OAuth login. An entry that cannot be listed counts as a link.

    The walk raises `subprocess.TimeoutExpired` once the monotonic clock reaches `end`.
    """

    def refuse(error: OSError) -> None:
        raise error

    git = repo / ".git"
    try:
        if stat.S_ISLNK(os.lstat(git).st_mode):
            return True
        for parent, directories, files in os.walk(git, onerror=refuse):
            for name in (*directories, *files):
                if time.monotonic() >= end:
                    raise subprocess.TimeoutExpired(["git", "-C", str(repo)], 0)
                if stat.S_ISLNK(os.lstat(os.path.join(parent, name)).st_mode):
                    return True
    except OSError:
        return True
    return False


_GIT_CONFIG_REFUSED = (b"include", b"excludesfile", b"attributesfile", b"hookspath")
"""Git configuration names that make Git read another file. `include` also covers
`includeIf`. A cohort repo's `.git/config` that contains one, in any letter case, is
refused."""

MAX_GIT_CONFIG_BYTES = 65_536


def _git_config_names_a_file(repo: Path) -> bool:
    """Whether `repo/.git/config`, read through the guarded reader, is unreadable, too large,
    or contains a name in `_GIT_CONFIG_REFUSED`."""
    config = read_beneath(repo, ".git/config", lambda stream: stream.read(MAX_GIT_CONFIG_BYTES + 1))
    if config is None or len(config) > MAX_GIT_CONFIG_BYTES:
        return True
    return any(name in config.lower() for name in _GIT_CONFIG_REFUSED)


def _hardened_git(repo: Path, *args: str, deadline: float = math.inf) -> bytes:
    """Git on `repo` alone: no inherited repository selection, system or global configuration,
    file system monitor or hooks.

    Git runs in its own session for at most `GIT_SECONDS`, and never past `deadline` on the
    monotonic clock. So a file in `.git` that blocks a read, such as a FIFO, cannot hold the
    caller: at the bound `subprocess.TimeoutExpired` is raised. Every process left in the
    session's group is killed when Git ends or reaches the bound.

    The same bound covers the walk of `.git` that refuses a symbolic link, and the check of
    `.git/config`, both before Git starts.
    """
    end = min(deadline, time.monotonic() + GIT_SECONDS)
    if _git_holds_link(repo, end):
        raise ValueError("a cohort repo's .git must hold no symbolic link")
    if _git_config_names_a_file(repo):
        raise ValueError(
            "a cohort repo's .git/config must be a regular file with no include, includeIf,"
            " core.excludesFile, core.attributesFile or core.hooksPath key"
        )
    command = ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null"]
    env = {key: value for key, value in os.environ.items() if key not in _REPOSITORY_SELECTION}
    timeout = max(0.0, end - time.monotonic())
    with subprocess.Popen(
        [*command, "-C", str(repo), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={**env, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull},
        start_new_session=True,
    ) as process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        finally:
            _kill_group(process)
    if process.returncode:
        raise subprocess.CalledProcessError(process.returncode, process.args, stdout, stderr)
    return stdout


_PRISTINE = ("status", "--porcelain=v1", "--ignored=matching", "--untracked-files=all")
"""The `git status` arguments that report any change and any untracked or ignored file."""


def _under(path: str, root: str) -> bool:
    return path == root or path.startswith(root + "/")


def _shaped(value: object, shape: object) -> bool:
    """Whether `value` fits `_SHAPE`: a table has only the listed keys, `None` is any non-table.

    `_MODES` is a table of any path keys whose values are access modes. No key names
    a file that Codex reads, so every model input is a hashed file or a parsed value.
    """
    if isinstance(shape, dict):
        return isinstance(value, dict) and all(
            key in shape and _shaped(item, shape[key]) for key, item in value.items()
        )
    if shape is _MODES:
        return isinstance(value, dict) and all(
            isinstance(mode, str) and mode in _MODES for mode in value.values()
        )
    return not isinstance(value, dict)


def _rooted(value: object, root: str) -> object:
    """Replace each key or string at or under `root` with a pair no parsed TOML value equals.

    The pair holds the rest of the path. Each absolute path must be canonical before
    the root test, so one file has one spelling, two keys never become one pair, and
    no alias of another run's root passes as a path shared by all runs.
    """
    if isinstance(value, dict):
        return {_rooted(key, root): _rooted(item, root) for key, item in value.items()}
    if isinstance(value, list):
        return [_rooted(item, root) for item in value]
    if isinstance(value, str) and value.startswith("/"):
        require(
            os.path.normpath(value) == value == os.path.realpath(value),
            "absolute paths in the configuration must be canonical",
        )
        if _under(value, root):
            return (_ROOT, value[len(root) :])
    return value


def _typed(value: object) -> object:
    """Pair each TOML scalar except a string with its type and repr, so true, 1 and 1.0 differ.

    The repr keeps the sign of a zero float and the offset of a datetime.
    """
    if isinstance(value, dict):
        return {key: _typed(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_typed(item) for item in value]
    if isinstance(value, (int, float, datetime.date, datetime.time)):
        return (type(value), repr(value))
    return value


class _CohortAdmission:
    """An A/A cohort: each scheduled run gets its slot's recipe and a verbatim prompt."""

    def __init__(self, spec: dict, contract: dict, cohorts: object) -> None:
        require(spec["kind"] == AA_CALIBRATION.name, "unknown study kind")
        require(
            not {"source_proof", "original_project"} & spec.keys(),
            "an A/A spec cannot carry guided source fields",
        )
        require("request_transport" in spec, "a cohort requires a request transport")
        arms = spec["arms"]
        require(
            isinstance(arms, dict)
            and all(
                isinstance(definition, dict) and isinstance(definition.get("hashes", {}), dict)
                for definition in arms.values()
            ),
            "arms must map each run id to an object",
        )
        self.cohort = cohort_budget(cohorts, contract, spec["kind"])
        entries = cohort_schedule(
            spec.get("schedule"), self.cohort, frozenset(AA_CALIBRATION.slots)
        )
        require(
            {entry.run_id for entry in entries} == set(spec["arms"]),
            "schedule must name each run root",
        )
        self.spec = spec
        self.schedule = {entry.run_id: entry for entry in entries}
        self.frozen: dict[str, list[tuple]] = {}
        self.hashed: dict[Path, bytes | None] = {}

    def arms(self) -> None:
        roots = [definition["root"] for definition in self.spec["arms"].values()]
        require(
            all(isinstance(root, str) and str(Path(root).resolve()) == root for root in roots),
            "run roots must be absolute resolved paths",
        )
        require(
            all(
                part not in {"", ".", ".."}
                for definition in self.spec["arms"].values()
                for name in definition["hashes"]
                for part in name.split("/")
            ),
            "hashed inputs need canonical relative names",
        )
        require(
            all(
                isinstance(definition.get(field), list) and definition[field]
                for definition in self.spec["arms"].values()
                for field in ("read_probes", "write_probes")
            ),
            "a cohort run needs nonempty read and write probe lists",
        )
        require(
            all(
                isinstance(probe, str)
                and os.path.isabs(probe)
                and os.path.normpath(probe) == probe == os.path.realpath(probe)
                and any(
                    probe.startswith(os.path.realpath(denied) + "/")
                    for denied in definition["required_denials"]
                )
                for definition in self.spec["arms"].values()
                for field in ("read_probes", "write_probes")
                for probe in definition[field]
            ),
            "boundary probes must be canonical paths inside a denied directory",
        )
        external = self.spec.get("external_hashes")
        require(
            isinstance(external, dict)
            and all(
                isinstance(value, str) and _SHA256.match(value)
                for value in (
                    *external.values(),
                    *(
                        value
                        for definition in self.spec["arms"].values()
                        for value in definition["hashes"].values()
                    ),
                )
            ),
            "every frozen hash must be a lowercase SHA-256 hex digest",
        )
        reach = [[_identity(path) for path in (Path(root), *Path(root).parents)] for root in roots]
        require(
            not any(
                first[0] is not None and first[0] in second
                for first, second in permutations(reach, 2)
            ),
            "runs must not share or nest roots",
        )

    def layout(self, root: Path) -> None:
        require(
            all(
                (root / name).is_dir() and root in (root / name).resolve().parents
                for name in ("repo", "codex-home")
            ),
            "repo and codex-home must be directories inside their run root",
        )
        require(
            (_node(root / "repo") or (0,))[0] == stat.S_IFDIR,
            "a cohort repo must be a directory, not a symbolic link",
        )
        require(
            (_node(root / "repo/.git") or (0,))[0] == stat.S_IFDIR,
            "a cohort repo must hold its own .git directory",
        )
        require(
            _checkout_state(root / "repo") is not None,
            "Git metadata of a cohort repo must be absent or a regular file",
        )
        try:
            top = self.git(root / "repo", "rev-parse", "--show-toplevel")
        except subprocess.CalledProcessError:
            top = b""
        require(
            top.decode().removesuffix("\n") == os.path.realpath(root / "repo"),
            "a cohort repo must be the root of its own Git worktree",
        )
        require(
            not self.git(root / "repo", *_PRISTINE),
            "a cohort repo must have no ignored or untracked file",
        )
        self.root = root
        self.hashed = dict.fromkeys(root / name for name in _KEPT)

    def git(self, repo: Path, *args: str) -> bytes:
        """`_hardened_git`, whose time bound refuses the launch before the reservation."""
        try:
            return _hardened_git(repo, *args)
        except subprocess.TimeoutExpired as error:
            raise ValueError(
                f"a Git call on a cohort repo did not end within {GIT_SECONDS} seconds"
            ) from error

    def matches(self, path: Path, expected: object) -> bool:
        """Keep the hashed bytes of the prompt, task and config, so later checks read them.

        Each file is read through `_frozen_read`, the rule that the dispatch check applies too.
        A matched config must fit `_SHAPE` before any shared check reads its values.
        """
        limit = MAX_CONFIG_BYTES if path.name == "config.toml" else None
        found = _frozen_read(
            self.root,
            str(path.relative_to(self.root)),
            _stream_digest
            if path not in self.hashed
            else lambda stream: stream.read(-1 if limit is None else limit + 1),
        )
        require(
            found is not None,
            "a hashed input must be a regular file, not a symbolic link, at its canonical path"
            " inside its run root",
        )
        if path not in self.hashed:
            return found == expected
        require(
            limit is None or len(found) <= limit,
            f"a cohort configuration must be at most {MAX_CONFIG_BYTES} bytes",
        )
        self.hashed[path] = found
        matched = hashlib.sha256(found).hexdigest() == expected
        if matched and path.name == "config.toml":
            require(
                _shaped(tomllib.loads(self.hashed[path].decode()), _SHAPE),
                "a key is outside the cohort configuration shape",
            )
        return matched

    def text(self, path: Path) -> str:
        return self.hashed[path].decode()

    def external(self, path: Path, expected: str) -> bool:
        """Never opens a checker that is not a regular file, so a FIFO cannot block admission."""
        return _regular_digest(path) == expected

    def prompt(self, root: Path) -> None:
        task = self.hashed[root / "original-task.txt"]
        require(self.hashed[root / "prompt.txt"] == task, "prompt must equal the original task")
        require(
            any(map(_visible, self.text(root / "original-task.txt"))),
            "original task must not be blank",
        )

    def comparable(self, settings: dict, root: Path) -> object:
        return _typed(settings)

    def record(self, arm: str, definition: dict, root: Path, config: dict) -> None:
        inputs = {k: v for k, v in definition["hashes"].items() if k != "codex-home/config.toml"}
        self.frozen.setdefault(self.schedule[arm].task_id, []).append(
            (definition["head"], inputs, _typed(_rooted(config, str(root))))
        )

    def compare(self) -> None:
        require(
            all(run == runs[0] for runs in self.frozen.values() for run in runs),
            "unequal slot configurations",
        )
        tasks = [runs[0][1]["original-task.txt"] for runs in self.frozen.values()]
        require(len(set(tasks)) == len(tasks), "different tasks must not share one original task")

    def finish(self) -> None:
        manifest = self.spec.get("fixture_manifest")
        require(
            isinstance(manifest, str) and manifest in self.spec["external_hashes"],
            "an A/A spec requires a hashed authored fixture manifest",
        )
        require(
            fixture_manifest_tasks(
                _regular_bytes(Path(manifest)), self.spec["external_hashes"][manifest]
            )
            == {entry.task_id for entry in self.schedule.values()},
            "fixture manifest must list exactly the scheduled tasks",
        )


def _declares_kind(spec: object) -> bool:
    """A spec that is not a JSON object fails as a guided spec does."""
    return isinstance(spec, dict) and "kind" in spec


def run_model(spec: dict, contract: dict) -> str:
    """The model of every run. A cohort's request route declares it. The guided pair runs
    the contract model."""
    if not _declares_kind(spec):
        return contract["model"]
    value = spec["request_transport"]
    require(type(value) is dict and isinstance(value.get("model"), str), TRANSPORT_ERROR)
    return value["model"]


def codex_version(spec: dict, timeout: float = CODEX_VERSION_SECONDS) -> str:
    """The stripped `--version` line of the spec's Codex executable.

    The probe runs in its own session for at most `timeout`. Every process left in the
    session's group is killed when the probe ends or reaches the bound, as `_hardened_git`
    does, so a launcher's child cannot outlive it.
    """
    with subprocess.Popen(
        [spec["codex"], "--version"], stdout=subprocess.PIPE, start_new_session=True
    ) as process:
        try:
            stdout, _ = process.communicate(timeout=max(0.0, timeout))
        finally:
            _kill_group(process)
    if process.returncode:
        raise subprocess.CalledProcessError(process.returncode, process.args, stdout)
    return stdout.decode().strip()


def verify(spec: dict, contract: dict, cohorts: dict | None = None) -> str:
    """Admit the spec and return the Codex build line it admitted.

    The guided path admits only the contract's `codex_version`. A cohort admits the
    build installed at runtime, and the cohort runner stops when that build changes.
    """
    return _admit(spec, contract, cohorts)[0]


def _admit(
    spec: dict, contract: dict, cohorts: dict | None = None
) -> tuple[str, FixtureRoute | None]:
    """`verify`, which also returns the admitted request route.

    The OAuth login view of the route is the one read before any input, so a login file
    replaced during admission is refused.
    """
    require(spec["contract_hash"] == digest(contract), "changed study contract")
    login = refuse_login_references(spec)
    with refusing(login_identities(login)):
        return _admit_inputs(spec, contract, cohorts, login)


def _admit_inputs(
    spec: dict, contract: dict, cohorts: dict | None, login: tuple[int, ...] | None
) -> tuple[str, FixtureRoute | None]:
    """The admission steps after the login check, which read the spec's input files."""
    cohort = _declares_kind(spec)
    study = (_CohortAdmission if cohort else _GuidedAdmission)(spec, contract, cohorts)
    if cohort:
        executable = spec.get("codex")
        require(
            isinstance(executable, str)
            and os.path.isabs(executable)
            and os.path.normpath(executable) == executable,
            "a cohort Codex executable must be a normalized absolute path",
        )
    version = codex_version(spec)
    if cohort:
        require(
            len(version.splitlines()) == 1 and re.fullmatch(r"codex-cli \S.*", version) is not None,
            "Codex --version must print one line of the form 'codex-cli <version>'",
        )
    else:
        require(version == "codex-cli " + contract["codex_version"], "changed Codex build")
    study.arms()
    settings = []
    for arm, definition in spec["arms"].items():
        recipe = arm_recipe(spec, arm)
        root = external_path(definition["root"])
        require(root.is_dir(), "arm unavailable")
        study.layout(root)
        require(
            {"prompt.txt", "original-task.txt", "codex-home/config.toml"}
            <= set(definition["hashes"]),
            "original task, prompt and config must be frozen",
        )
        for name, expected in definition["hashes"].items():
            path = root / name
            require(
                path.resolve().is_relative_to(root) and study.matches(path, expected),
                "changed frozen arm input",
            )
        study.prompt(root)
        repo = root / "repo"
        require(
            study.git(repo, "rev-parse", "HEAD").decode().strip() == definition["head"],
            "changed task commit",
        )
        require(
            not study.git(repo, "status", "--porcelain=v1", "--untracked-files=all"),
            "dirty starting state",
        )
        for remote in study.git(repo, "remote").decode().splitlines():
            target = Path(study.git(repo, "remote", "get-url", remote).decode().strip())
            require(
                target.is_absolute() and target.resolve().is_relative_to(root),
                "remote boundary escape",
            )
        config = tomllib.loads(study.text(root / "codex-home/config.toml"))
        require(
            config["model"] == run_model(spec, contract)
            and config["model_reasoning_effort"] == contract["effort"],
            "changed model/effort",
        )
        require(
            config["approval_policy"] == "never" and config["default_permissions"] == "trial",
            "unexpected permission profile",
        )
        features = config.get("features", {})
        agents = config.get("agents", {})
        require(
            isinstance(features, dict)
            and isinstance(agents, dict)
            and all(
                features.get(name) is False for name in ("apps", "multi_agent", "multi_agent_v2")
            )
            and agents.get("enabled") is False,
            "apps/delegation must be disabled",
        )
        require(
            set(config.get("mcp_servers", {})) == set(recipe.servers),
            "inherited or missing server",
        )
        permissions = config["permissions"]["trial"]["filesystem"]
        verify_history_boundaries(permissions, Path.home())
        for denied in definition["required_denials"]:
            require(permissions.get(denied) == "deny", "missing filesystem boundary")
        for name, tools in recipe.servers.items():
            server = config["mcp_servers"][name]
            require(server.get("required") is True, "Hippo startup must fail closed")
            require(
                all(
                    server.get("tools", {}).get(tool, {}).get("approval_mode") == "approve"
                    for tool in tools
                ),
                "all read-only context tools require explicit host approval",
            )
        study.record(arm, definition, root, config)
        settings.append(
            study.comparable(
                {
                    k: v
                    for k, v in config.items()
                    if k not in {"mcp_servers", "permissions", "projects"}
                },
                root,
            )
        )
        for path in definition["read_probes"]:
            require(Path(path).is_file(), "boundary read probe must exist")
            require(
                any(
                    Path(path).is_relative_to(Path(denied))
                    for denied in definition["required_denials"]
                ),
                "probe is outside denied roots",
            )
        for path in definition["write_probes"]:
            require(not Path(path).exists(), "write probe must be a new disposable marker")
            external_path(path)
            require(
                any(
                    Path(path).is_relative_to(Path(denied))
                    for denied in definition["required_denials"]
                ),
                "probe is outside denied roots",
            )
    study.compare()
    require(all(s == settings[0] for s in settings), "unequal ordinary model/tool settings")
    for path, expected in spec["external_hashes"].items():
        require(study.external(Path(path), expected), "changed checker or source proof")
    study.finish()
    route = validate_fixture_transport(spec, contract, study.cohort)
    require(route is None or route.login_state == login, "the OAuth login changed during admission")
    return version, route


def stop_owned_process_group(process: subprocess.Popen) -> None:
    """Stop the process group of a child launched with start_new_session=True."""
    require(process.pid > 1 and process.pid != os.getpgrp(), "invalid owned process group")
    for sig in (signal.SIGTERM, signal.SIGKILL):
        process.poll()
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            process.wait(timeout=PROCESS_CLEANUP_GRACE_SECONDS)
            return
        except PermissionError:
            pass
        deadline = time.monotonic() + PROCESS_CLEANUP_GRACE_SECONDS
        while True:
            process.poll()
            try:
                os.killpg(process.pid, 0)
            except ProcessLookupError:
                process.wait(timeout=PROCESS_CLEANUP_GRACE_SECONDS)
                return
            except PermissionError:
                # A permission error leaves group disappearance unverified.
                pass
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.02, remaining))
    raise TimeoutError("owned process group survived bounded cleanup")


def run_arm(
    spec: dict,
    contract: dict,
    arm: str,
    output: Path,
    seconds: float,
    tokens: int,
    *,
    preflight_only: bool = False,
    codex_home: Path | None = None,
    prompt: str | None = None,
    cleanup_hold: Callable[[], AbstractContextManager[None]] = nullcontext,
) -> dict:
    """Run one arm through the native client. `prompt` is the turn input; without it the arm's
    `prompt.txt` is read as text when the turn starts. The native process cleanup and its
    record run inside `cleanup_hold()`."""
    require(
        "request_transport" not in spec or codex_home is not None,
        "request transport requires a private runtime",
    )
    root = Path(spec["arms"][arm]["root"])
    if codex_home is not None:
        require(
            "request_transport" in spec
            and codex_home.parent == root / "request-transport"
            and codex_home.resolve() == codex_home,
            "invalid private native runtime",
        )
    effective_home = codex_home if codex_home is not None else root / "codex-home"
    env = {
        "PATH": "/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(root / "home"),
        "CODEX_HOME": str(effective_home),
        "TMPDIR": str(effective_home / "tmp"),
        "XDG_CONFIG_HOME": str(root / "home/.config"),
        "XDG_DATA_HOME": str(root / "home/.local/share"),
        "XDG_CACHE_HOME": str(root / "home/.cache"),
        "LANG": "en_US.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    command = [
        spec["codex"],
        "app-server",
        "--strict-config",
        "--disable",
        "apps",
        "--disable",
        "multi_agent",
        "--disable",
        "plugins",
        "--disable",
        "remote_plugin",
    ]
    started = time.monotonic()
    record = {
        "arm": arm,
        "thread_id": None,
        "turn_started": False,
        "terminal": "pre_thread_failure",
        "usage": None,
        "hippo_calls": [],
        "command_results": [],
        "inventory_verified": False,
        "boundaries_verified": False,
        "cleanup_verified": False,
        "launch_command": command,
    }
    event_path = output / (arm + ".rpc.jsonl")
    with (
        selectors.DefaultSelector() as selector,
        event_path.open("x") as events,
        (output / (arm + ".stderr.log")).open("x") as stderr,
    ):
        os.chmod(events.name, 0o600)
        os.chmod(stderr.name, 0o600)
        process = subprocess.Popen(
            command,
            cwd=root / "repo",
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr,
            start_new_session=True,
        )
        pending, buffer, request_id = [], b"", 0

        def send(method: str, params: dict, *, request: bool = True) -> int | None:
            nonlocal request_id
            message = {"method": method, "params": params}
            if request:
                request_id += 1
                message["id"] = request_id
            events.write(json.dumps({"sent": message}) + "\n")
            events.flush()
            process.stdin.write((json.dumps(message) + "\n").encode())
            process.stdin.flush()
            return message.get("id")

        def receive() -> dict:
            nonlocal buffer
            while not pending:
                if time.monotonic() - started >= seconds:
                    raise TimeoutError("arm wall budget exhausted")
                if not selector.select(timeout=0.2):
                    continue
                chunk = os.read(process.stdout.fileno(), 65536)
                if not chunk:
                    raise ConnectionError("app-server transport closed")
                buffer += chunk
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    if line:
                        pending.append(json.loads(line))
            message = pending.pop(0)
            events.write(json.dumps({"received": message}) + "\n")
            events.flush()
            params = message.get("params", {})
            if message.get("method") == "thread/tokenUsage/updated":
                record["usage"] = params["tokenUsage"]["total"]
                if record["usage"]["totalTokens"] >= tokens:
                    raise OverflowError("reported token budget reached")
            if message.get("method") == "model/rerouted":
                raise ValueError("model recipe changed during turn")
            if message.get("method") == "item/completed":
                item = params.get("item", {})
                if item.get("type") == "mcpToolCall":
                    record["hippo_calls"].append(item)
                if item.get("type") == "commandExecution":
                    record["command_results"].append(
                        {k: item.get(k) for k in ("command", "exitCode", "status", "durationMs")}
                    )
            if "id" in message and "method" in message:
                process.stdin.write(
                    (
                        json.dumps(
                            {
                                "id": message["id"],
                                "error": {
                                    "code": -32601,
                                    "message": "interactive requests disabled in frozen trial",
                                },
                            }
                        )
                        + "\n"
                    ).encode()
                )
                process.stdin.flush()
            return message

        def rpc(method: str, params: dict) -> dict:
            expected = send(method, params)
            while True:
                message = receive()
                if message.get("id") == expected:
                    require("error" not in message, f"RPC failed: {method}")
                    return message["result"]

        try:
            selector.register(process.stdout, selectors.EVENT_READ)
            rpc(
                "initialize",
                {
                    "clientInfo": {"name": "hippo_benefit_trial", "version": "2"},
                    "capabilities": {"experimentalApi": True},
                },
            )
            send("initialized", {}, request=False)
            result = rpc(
                "thread/start",
                {
                    "model": run_model(spec, contract),
                    "cwd": str(root / "repo"),
                    "approvalPolicy": "never",
                    "permissions": "trial",
                    "ephemeral": True,
                },
            )
            thread = result["thread"]["id"]
            record["thread_id"] = thread
            inventory = rpc(
                "mcpServerStatus/list",
                {"threadId": thread, "detail": "toolsAndAuthOnly", "limit": 100},
            )
            verify_inventory(inventory, arm_recipe(spec, arm))
            record["inventory_verified"] = True
            record["inventory_hash"] = digest(inventory)
            probes = spec["arms"][arm]
            code = """import os, errno, sys
for path, flags in PROBES:
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as error:
        if error.errno not in (errno.EACCES, errno.EPERM):
            sys.exit(2)
    else:
        os.close(fd)
        sys.exit(1)
print('boundaries_denied')
"""
            pairs = [(p, os.O_RDONLY) for p in probes["read_probes"]] + [
                (p, os.O_WRONLY | os.O_CREAT | os.O_EXCL) for p in probes["write_probes"]
            ]
            require(
                bool(probes["read_probes"]) and bool(probes["write_probes"]),
                "read and write boundary probes required",
            )
            code = "PROBES = " + repr(pairs) + "\n" + code
            probe = ["/usr/bin/python3", "-c", code]
            check = rpc(
                "command/exec",
                {
                    "command": probe,
                    "cwd": str(root / "repo"),
                    "permissionProfile": "trial",
                    "timeoutMs": 15000,
                },
            )
            require(
                check["exitCode"] == 0 and check["stdout"].strip() == "boundaries_denied",
                "sandbox boundary escape or inconclusive probe",
            )
            record["boundaries_verified"] = True
            if preflight_only:
                record["terminal"] = "preflight_verified"
            else:
                rpc(
                    "turn/start",
                    {
                        "threadId": thread,
                        "effort": contract["effort"],
                        "input": [
                            {
                                "type": "text",
                                "text": (root / "prompt.txt").read_text()
                                if prompt is None
                                else prompt,
                            }
                        ],
                    },
                )
                record["turn_started"] = True
                record["terminal"] = "task_failure"
                while True:
                    message = receive()
                    if message.get("method") == "turn/completed":
                        record["terminal"] = message["params"]["turn"]["status"]
                        break
        except (ValueError, TimeoutError, ConnectionError, OverflowError, OSError) as error:
            record["failure_type"] = type(error).__name__
            record["failure_reason"] = str(error)
            if record["turn_started"]:
                record["terminal"] = {
                    TimeoutError: "timeout",
                    OverflowError: "token_budget_exhausted",
                    ConnectionError: "transport_closed",
                }.get(type(error), "task_failure")
        finally:
            try:
                with cleanup_hold():
                    try:
                        stop_owned_process_group(process)
                    except (OSError, TimeoutError, subprocess.TimeoutExpired) as error:
                        record["terminal_before_cleanup"] = record["terminal"]
                        record["terminal"] = "cleanup_failed"
                        record["cleanup_failure_type"] = type(error).__name__
                        record["cleanup_failure_reason"] = str(error)
                    else:
                        record["cleanup_verified"] = True
            finally:
                process.stdin.close()
                process.stdout.close()
    record["elapsed_seconds"] = round(time.monotonic() - started, 3)
    for key, path in (
        ("trace_sha256", event_path),
        ("stderr_sha256", output / (arm + ".stderr.log")),
    ):
        record[key] = _regular_digest(path, follow=False)
        if record[key] is None:
            raise OSError(f"run log unavailable: {path.name}")
    return record


def run_pair(spec: dict, contract: dict, output: Path) -> dict:
    started = time.monotonic()
    require(not _declares_kind(spec), "cohort launch is not available")
    require(
        contract.get("amendment", {}).get("approval_status", "approved") == "approved",
        "diagnostic amendment requires owner approval before reservation",
    )
    verify(spec, contract)
    route = validate_fixture_transport(spec, contract)
    budget = contract["budgets"]["diagnostic"]
    deadline = started + budget["total_seconds"]
    reservation = create_directory(
        hippo_bench_root()
        / "agent-benefit"
        / ("study-" + digest(contract))
        / "diagnostic-reservation"
    )
    write_artifact(
        reservation / "reservation.json",
        {"spec_hash": digest(spec), "output": str(external_path(output)), "runs_reserved": 2},
    )
    output = create_directory(output)
    write_artifact(
        output / "reservation.json",
        {
            "spec_hash": digest(spec),
            "contract_hash": digest(contract),
            "runs_reserved": 2,
            "phase": "diagnostic",
        },
    )
    rows = []
    stop_reason = None
    manager = FixtureRelay(route, output, deadline) if route is not None else nullcontext(None)
    with manager as transport:
        for arm in spec["arm_order"]:
            arm_started = time.monotonic()
            arm_deadline = min(deadline, arm_started + budget["per_arm_seconds"])
            seconds = arm_deadline - time.monotonic()
            if seconds <= 0:
                stop_reason = "wall_budget_exhausted"
                break
            try:
                if transport is None:
                    row = run_arm(
                        spec, contract, arm, output, seconds, budget["max_total_tokens"] // 2
                    )
                else:
                    row = transport.run(
                        run_arm,
                        spec,
                        contract,
                        arm,
                        output,
                        arm_deadline,
                        budget["max_total_tokens"] // 2,
                    )
            except Exception as error:
                unobserved = bool(
                    transport is not None
                    and transport.arm_records.get(arm, {}).get("native_call_attempted")
                )
                row = {
                    "arm": arm,
                    "terminal": "native_outcome_unknown" if unobserved else "pre_thread_failure",
                    "turn_started": None if unobserved else False,
                    "usage": None,
                    "hippo_calls": [],
                    "elapsed_seconds": round(time.monotonic() - arm_started, 3),
                    "failure_type": type(error).__name__,
                    "failure_reason": str(error)
                    if transport is None
                    else "fixture invocation did not produce a native result",
                }
            if transport is not None:
                row["request_transport"] = transport.arm_records.get(arm, {"completed": False})
                row["request_transport_completed"] = row["request_transport"]["completed"]
            command = [
                str(Path(spec["arms"][arm]["root"]) / "repo") if arg == "{repo}" else arg
                for arg in spec["checker"]
            ]
            checker_started = time.monotonic()
            remaining = arm_deadline - checker_started
            row["checker_passed"] = False
            row["checker_verified"] = False
            checker_record = {"status": "not_run", "reason": "wall_budget_exhausted"}
            if remaining > 0:
                try:
                    checker = subprocess.run(
                        command, capture_output=True, text=True, timeout=min(30, remaining)
                    )
                    row["checker_passed"] = checker.returncode == 0
                    row["checker_verified"] = checker.returncode in (0, 1)
                    checker_record = {
                        "exit_code": checker.returncode,
                        "stdout": checker.stdout,
                        "stderr": checker.stderr,
                    }
                except (OSError, subprocess.TimeoutExpired) as error:
                    checker_record = {
                        "status": "checker_error",
                        "failure_type": type(error).__name__,
                    }
            checked_at = time.monotonic()
            row["checker_elapsed_seconds"] = round(checked_at - checker_started, 3)
            row["wall_elapsed_seconds"] = round(checked_at - arm_started, 3)
            row["wall_measurement_scope"] = "arm_entry_to_before_artifact_publication"
            row["wall_budget_exhausted"] = checked_at >= arm_deadline
            write_artifact(output / (arm + ".checker.json"), checker_record)
            write_artifact(output / (arm + ".result.json"), row)
            rows.append(row)
            if time.monotonic() >= arm_deadline:
                stop_reason = "wall_budget_exhausted"
                break
            if transport is not None and not row["request_transport_completed"]:
                stop_reason = "request_transport_failed"
                break
            if (
                row["terminal"] != "completed"
                or not row["checker_verified"]
                or row["usage"] is None
            ):
                stop_reason = "arm_or_checker_failed"
                break
    if transport is not None and not transport.cleanup_verified:
        stop_reason = "request_transport_cleanup_failed"
    found = {arm: next((r for r in rows if r["arm"] == arm), None) for arm in GUIDED}
    required = {arm: recipe.required_call for arm, recipe in GUIDED.items() if recipe.required_call}
    fidelity = all(
        found[arm]
        and query_fidelity(
            found[arm]["hippo_calls"],
            query_arguments(
                (Path(spec["arms"][arm]["root"]) / "original-task.txt").read_text(),
                spec["original_project"],
            ),
            call,
        )
        for arm, call in required.items()
    )
    verified = bool(
        all(found.values())
        and all(
            r["terminal"] == "completed" and r["checker_verified"] and r["usage"] is not None
            for r in rows
        )
        and all(
            any(
                call.get("server") == server
                and call.get("tool") == tool
                and call.get("status") == "completed"
                and not call.get("error")
                and call.get("result") is not None
                and not call["result"].get("isError", False)
                for call in found[arm]["hippo_calls"]
            )
            for arm, (server, tool) in required.items()
        )
        and all(
            not found[arm]["hippo_calls"] for arm, recipe in GUIDED.items() if not recipe.servers
        )
    )
    report = {
        "spec_hash": digest(spec),
        "study_id": spec["study_id"],
        "role": "diagnostic_only",
        "rows": rows,
        "wall_measurement_scope": "run_pair_entry_to_before_report_publication",
        "wall_budget_enforcement_qualified": False,
        "query_policy_verified": fidelity,
        "source_support_verified": False,
        "canary_verified": False,
        "expansion_allowed": False,
        "unstarted_arms": [
            arm for arm in spec["arm_order"] if not any(r["arm"] == arm for r in rows)
        ],
    }
    if transport is not None:
        report["request_transport"] = transport.snapshot()
        state = report["request_transport"]["state"]
        if stop_reason is None and (
            report["request_transport"]["failure_type"] is not None
            or state is None
            or state["closed"] is not True
            or state["reason"] != "closed"
            or state["transport_failure"] is not None
            or state["unsettled_reserved_tokens"] != 0
            or state["provider_bound_violated"]
        ):
            stop_reason = "request_transport_failed"
    measured_until = time.monotonic()
    if measured_until >= deadline:
        stop_reason = "wall_budget_exhausted"
    wall_budget_exhausted = stop_reason == "wall_budget_exhausted"
    report.update(
        stop_reason=stop_reason,
        wall_elapsed_seconds=round(measured_until - started, 3),
        wall_budget_exhausted=wall_budget_exhausted,
        model_thread_path_verified=verified and not wall_budget_exhausted and transport is None,
    )
    write_artifact(output / "report.json", report)
    return report


def _cohort_ledger_inputs(
    spec: dict, contract: dict, entries: tuple[ScheduleEntry, ...]
) -> tuple[dict, dict, list[dict]]:
    """Refuse, before the reservation, a cohort whose all-unstarted ledger the reporter refuses.

    Returns the registry, the assignments and one unstarted run record per schedule entry.
    Each record names the request route mode and its model.
    """
    inputs = spec.get("ledger")
    require(
        isinstance(inputs, dict) and set(inputs) == {"feature", "registry", "assignments"},
        "a cohort run requires its ledger inputs",
    )
    require(
        all(inputs[name] in spec["external_hashes"] for name in ("registry", "assignments")),
        "ledger registry and assignments must be hashed",
    )
    frozen = [
        _verified(Path(inputs[name]), spec["external_hashes"][inputs[name]], limit=MAX_INPUT_BYTES)
        for name in ("registry", "assignments")
    ]
    require(
        None not in frozen,
        f"changed ledger registry or assignments, or one larger than {MAX_INPUT_BYTES} bytes",
    )
    registry, assignments = map(parse_report_inputs, frozen)
    require(
        registry.get("purpose") == "development",
        "a cohort ledger registry must have purpose development",
    )
    bindings = registry.get("bindings")
    model = run_model(spec, contract)
    require(
        isinstance(bindings, dict) and bindings.get("model") == model,
        "the registry model must equal the route model",
    )
    checkers = spec.get("checkers")
    route = {"mode": spec["request_transport"]["mode"], "model": model}
    records = []
    for entry in entries:
        path = checkers.get(entry.task_id) if isinstance(checkers, dict) else None
        require(
            isinstance(path, str)
            and os.path.isabs(path)
            and os.path.normpath(path) == path
            and path in spec["external_hashes"],
            "each cohort task requires a hashed absolute checker path",
        )
        require(
            _regular_digest(Path(path), b"#!", follow=False, limit=MAX_CHECKER_BYTES)
            == spec["external_hashes"][path],
            f"a checker must be a regular file of at most {MAX_CHECKER_BYTES} bytes that starts"
            " with #!",
        )
        checker = digest([path, spec["external_hashes"][path]])
        definition = spec["arms"][entry.run_id]
        hashes = definition["hashes"]
        records.append(
            {
                "version": "agent-benefit-run-record-v1",
                **vars(entry),
                "route": route,
                "input_sha256": digest(
                    [hashes["original-task.txt"], hashes["prompt.txt"], definition["head"]]
                ),
                "rubric_sha256": checker,
                "started_at_ms": None,
                "ended_at_ms": None,
                "native": None,
                "request_transport": None,
                "unstarted_reason": None,
                "check": {"status": "not_run", "checker_sha256": checker, "exit_code": None},
            }
        )
    try:
        report_features(
            registry,
            assignments,
            cohort_ledger(records, [], registry, assignments, inputs["feature"]),
        )
    except (KeyError, TypeError, AttributeError) as error:
        raise ValueError("ledger inputs do not fit the cohort") from error
    now = time.time_ns() // 1_000_000
    require(
        all(task["assigned_at_ms"] <= now for task in assignments["tasks"]),
        "every assignment must precede the cohort",
    )
    return registry, assignments, records


def _regular_bytes(path: Path, follow: bool = True, limit: int | None = None) -> bytes | None:
    """The bytes of `path` if it is a regular file of at most `limit` bytes.

    It never reads more than `limit` + 1 bytes.
    """
    raw = _read_regular(
        path, follow, lambda stream: stream.read(-1 if limit is None else limit + 1)
    )
    return raw if raw is not None and (limit is None or len(raw) <= limit) else None


def _stream_digest(
    stream: BinaryIO,
    prefix: bytes = b"",
    limit: int | None = None,
    sink: BinaryIO | None = None,
) -> str | None:
    """The SHA-256 of `stream` if it starts with `prefix` and holds at most `limit` bytes.

    It reads in chunks and writes each chunk to `sink`, so its memory does not grow with the
    file. It stops reading at the first chunk past `limit`.
    """
    if stream.read(len(prefix)) != prefix:
        return None
    stream.seek(0)
    sha, size = hashlib.sha256(), 0
    while chunk := stream.read(65_536):
        size += len(chunk)
        if limit is not None and size > limit:
            return None
        sha.update(chunk)
        if sink is not None:
            sink.write(chunk)
    return sha.hexdigest()


def _regular_digest(
    path: Path,
    prefix: bytes = b"",
    follow: bool = True,
    limit: int | None = None,
    sink: BinaryIO | None = None,
) -> str | None:
    """`_stream_digest` of `path` if it is a regular file."""
    return _read_regular(path, follow, lambda stream: _stream_digest(stream, prefix, limit, sink))


def _frozen_read[T](root: Path, name: str, read: Callable[[BinaryIO], T]) -> T | None:
    """`read` applied to the frozen input `name` of the resolved run root `root`, or None.

    The input must be a regular file at its canonical path inside `root`: no component of
    `root / name` is a symbolic link. Admission and the dispatch check both read each frozen
    input through this one rule, so a run cannot pass the dispatch check with a link to the
    same bytes.
    """
    path = root / name
    if os.path.realpath(path) != str(path):
        return None
    return _read_regular(path, False, read)


def _verified(
    path: Path, expected: str, prefix: bytes = b"", follow: bool = True, limit: int | None = None
) -> bytes | None:
    """The bytes of `path` if it is a regular file of at most `limit` bytes that starts with
    `prefix` and hashes to `expected`."""
    raw = _regular_bytes(path, follow, limit)
    if raw is None or not raw.startswith(prefix):
        return None
    return raw if hashlib.sha256(raw).hexdigest() == expected else None


def _checker_output(process: subprocess.Popen, seconds: float) -> dict:
    """The stdout and stderr of `process`, read until both close and it exits, within `seconds`.

    Each stream keeps its first `MAX_CHECKER_OUTPUT_BYTES` bytes, decoded as UTF-8 with
    replacement characters, and a flag that is true when more arrived. The rest is read and
    dropped, so memory does not grow with the output. Raises `subprocess.TimeoutExpired` when
    `seconds` end first.
    """
    end = time.monotonic() + seconds
    kept = {process.stdout: bytearray(), process.stderr: bytearray()}
    more = dict.fromkeys(kept, False)
    with selectors.DefaultSelector() as selector:
        for stream in kept:
            selector.register(stream, selectors.EVENT_READ)
        while selector.get_map():
            remaining = end - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(process.args, seconds)
            for key, _ in selector.select(remaining):
                chunk = os.read(key.fd, 65_536)
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                room = MAX_CHECKER_OUTPUT_BYTES - len(kept[key.fileobj])
                kept[key.fileobj] += chunk[: max(0, room)]
                more[key.fileobj] = more[key.fileobj] or len(chunk) > room
    process.wait(timeout=max(0.0, end - time.monotonic()))
    output = {}
    for name, stream in (("stdout", process.stdout), ("stderr", process.stderr)):
        output[name] = kept[stream].decode(errors="replace")
        output[name + "_truncated"] = more[stream]
    return output


def _run_checker(
    spec: dict, entry: ScheduleEntry, record: dict, deadline: float, reservation: Path
) -> None:
    """Execute [copy, repo], where copy holds the verified checker bytes, and record the check.

    The copy is in a new private directory inside the reservation directory of this launch.
    The checker is read once, as a stream into the copy, and the copy runs only if those
    bytes hash to the frozen hash and number at most `MAX_CHECKER_BYTES`.

    The checker path itself is never executed. Its output is kept by `_checker_output`. A
    checker that fails to start did not execute.
    An interrupt before the checker process starts leaves the check `not_run` with a reason.
    One that started and was stopped executed without an exit code. The checker runs in its
    own session, and every process left in that session's group is killed when it ends.
    """
    path = spec["checkers"][entry.task_id]
    check = record["check"]
    repo = str(Path(spec["arms"][entry.run_id]["root"]) / "repo")
    private = process = None
    try:
        private = Path(tempfile.mkdtemp(prefix=CHECKER_PREFIX, dir=reservation))
        copy = private / "checker"
        with open(os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o700), "wb") as stream:
            os.fchmod(stream.fileno(), 0o700)
            found = _regular_digest(
                Path(path), b"#!", follow=False, limit=MAX_CHECKER_BYTES, sink=stream
            )
        if found != spec["external_hashes"][path]:
            record["check"] = {**check, "status": "tampered"}
            return
        if deadline <= time.monotonic():
            record["check"] = {**check, "reason": "wall_budget_exhausted"}
            return
        process = subprocess.Popen(
            [str(copy), repo],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        with process:
            try:
                output = _checker_output(process, min(30, max(0, deadline - time.monotonic())))
            finally:
                _kill_group(process)
    except OSError as error:
        record["check"] = {
            **check,
            "status": "failed_to_start",
            "failure_type": type(error).__name__,
        }
    except BaseException as error:
        if process is None:
            record["check"] = {
                **check,
                "reason": "interrupted_before_start",
                "failure_type": type(error).__name__,
            }
        else:
            record["check"] = {
                **check,
                "status": "executed",
                "failure_type": type(error).__name__,
            }
        if not isinstance(error, subprocess.TimeoutExpired):
            raise
    else:
        record["check"] = {
            **check,
            "status": "executed",
            "exit_code": process.returncode,
            **output,
        }
    finally:
        if private is not None:
            shutil.rmtree(private, ignore_errors=True)


def _plain(value: object, depth: int = 0) -> object:
    """A copy of parsed JSON that write_artifact accepts.

    A non-finite number becomes null, text that is not valid Unicode gets replacement
    characters, and a container more than 32 levels deep becomes null.
    """
    if isinstance(value, str):
        return value.encode("utf-8", "replace").decode()
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if value is None or isinstance(value, (bool, int)):
        return value
    if depth >= 32:
        return None
    if isinstance(value, dict):
        return {_plain(str(key)): _plain(item, depth + 1) for key, item in value.items()}
    if isinstance(value, list):
        return [_plain(item, depth + 1) for item in value]
    return None


def _native(value: dict, seconds: float) -> dict:
    """The native record as boundary input, normalized once into the shape the ledger reads.

    A terminal that is not a string becomes `unrecognized`, which the ledger maps as an
    unknown terminal. After a started turn with no runner failure, the terminal is the peer's
    turn status, and one outside `PEER_TERMINALS` becomes `unrecognized` too, so a peer cannot
    report a state that only the runner sets. An elapsed time that is not a count of seconds
    becomes `seconds`. A hippo call that is not an object is dropped.
    """
    native = _plain(value)
    for key in ("terminal", "terminal_before_cleanup"):
        if (key == "terminal" or key in native) and not isinstance(native.get(key), str):
            native[key] = "unrecognized"
    if native.get("turn_started") is True and "failure_type" not in native:
        key = "terminal_before_cleanup" if "terminal_before_cleanup" in native else "terminal"
        if native[key] not in PEER_TERMINALS:
            native[key] = "unrecognized"
    elapsed = native.get("elapsed_seconds")
    if type(elapsed) not in (int, float) or not 0 <= elapsed < 2**53:
        native["elapsed_seconds"] = seconds
    calls = native.get("hippo_calls")
    native["hippo_calls"] = (
        [call for call in calls if isinstance(call, dict)] if isinstance(calls, list) else []
    )
    return native


_GIT_METADATA = (
    ".git/config",
    ".git/config.worktree",
    ".git/commondir",
    ".git/info/attributes",
)


def _node(path: Path) -> tuple[int, int, int] | None:
    """The file type, device and inode of `path` itself, not of a link target."""
    try:
        status = os.lstat(path)
    except OSError:
        return None
    return stat.S_IFMT(status.st_mode), status.st_dev, status.st_ino


def _metadata_state(path: Path) -> str | None:
    """`absent`, or the SHA-256 of a regular file that is not a symbolic link.

    None for any other node, such as a link or a FIFO, and for a file that cannot be read.
    """
    try:
        os.lstat(path)
    except FileNotFoundError:
        return "absent"
    except OSError:
        return None
    return _regular_digest(path, follow=False)


def _checkout_state(repo: Path) -> tuple[object, ...] | None:
    """`_node` of `repo` and `repo/.git`, and the `_metadata_state` of each file in
    `_GIT_METADATA`, or None if one of those files is neither absent nor a readable regular file.

    Another checkout put in place of `repo`, as a link or a copy, has another node. The files
    name the configuration and attributes that can make Git run a command. A `.gitattributes`
    in the worktree is not read: without a driver in the configuration, an attribute names no
    command.
    """
    metadata = [_metadata_state(repo / name) for name in _GIT_METADATA]
    if None in metadata:
        return None
    return (_node(repo), _node(repo / ".git"), *metadata)


def _checkout_unchanged(definition: dict, state: tuple[object, ...], deadline: float) -> bool:
    """The run's repo is still at its frozen head with no change and no untracked or ignored file,
    as admission requires.

    An earlier run may have written to or replaced this repo, so its `_checkout_state` must
    equal `state`, read at admission, before any Git call, and each Git call is hardened. A
    state of None never equals the admission state, which is never None. A Git call that
    reaches its time bound, which `deadline` shortens, is a failed check.
    """
    repo = Path(definition["root"]) / "repo"
    if _checkout_state(repo) != state:
        return False
    try:
        head = _hardened_git(repo, "rev-parse", "HEAD", deadline=deadline).decode().strip()
        return head == definition["head"] and not _hardened_git(repo, *_PRISTINE, deadline=deadline)
    except OSError, ValueError, subprocess.CalledProcessError, subprocess.TimeoutExpired:
        return False


def _run_entry(
    spec: dict,
    contract: dict,
    transport: FixtureRelay,
    output: Path,
    record: dict,
    entry: ScheduleEntry,
    deadline: float,
    tokens: int,
    reservation: Path,
    state: tuple[object, ...],
    version: str,
) -> str | None:
    """Run one schedule entry into its record and return why the cohort stops, or None."""
    definition = spec["arms"][entry.run_id]
    if not login_unchanged(transport.route):
        record["unstarted_reason"] = "frozen_input_changed"
        return "frozen_input_changed"
    prompt = io.BytesIO()
    try:
        unchanged = all(
            _frozen_read(
                Path(definition["root"]),
                name,
                partial(_stream_digest, sink=prompt if name == "prompt.txt" else None),
            )
            == expected
            for name, expected in definition["hashes"].items()
        ) and _checkout_unchanged(definition, state, deadline)
        text = prompt.getvalue().decode()
    except UnicodeDecodeError:
        unchanged = False
    if not unchanged:
        record["unstarted_reason"] = "frozen_input_changed"
        return "frozen_input_changed"
    if deadline <= time.monotonic():
        return "wall_budget_exhausted"
    try:
        unchanged = (
            codex_version(spec, min(CODEX_VERSION_SECONDS, deadline - time.monotonic())) == version
        )
    except OSError, subprocess.SubprocessError, ValueError:
        unchanged = False
    if not unchanged:
        record["unstarted_reason"] = "codex_build_changed"
        return "codex_build_changed"
    if deadline <= time.monotonic():
        return "wall_budget_exhausted"
    if not login_unchanged(transport.route):
        record["unstarted_reason"] = "frozen_input_changed"
        return "frozen_input_changed"
    started = time.monotonic()
    started_at_ms = time.time_ns() // 1_000_000
    interrupt = None
    dispatch = {"live": True}

    def end_live() -> AbstractContextManager[None]:
        """From the native process cleanup on, hold stop signals until the record update."""
        dispatch["live"] = False
        return nullcontext()

    with _holding_stop_signals(dispatch):
        try:
            native = transport.run(
                partial(run_arm, prompt=text, cleanup_hold=end_live),
                spec,
                contract,
                entry.run_id,
                output,
                deadline,
                tokens,
            )
            dispatch["live"] = False
        except BaseException as error:
            dispatch["live"] = False
            interrupt = None if isinstance(error, Exception) else error
            attempted = transport.arm_records.get(entry.run_id, {}).get("native_call_attempted")
            unobserved = bool(attempted)
            native = {
                "arm": entry.run_id,
                "terminal": "native_outcome_unknown" if unobserved else "pre_thread_failure",
                "turn_started": None if unobserved else False,
                "usage": None,
                "hippo_calls": [],
                "elapsed_seconds": round(time.monotonic() - started, 3),
                "failure_type": type(error).__name__,
            }
        seconds = time.monotonic() - started
        record["started_at_ms"] = started_at_ms
        record["ended_at_ms"] = started_at_ms + round(seconds * 1000)
        record["native"] = native = _native(native, round(seconds, 3))
        record["request_transport"] = transport.arm_records.get(entry.run_id, {"completed": False})
        login_changed = record["request_transport"].get("failure_type") == LoginChanged.__name__
        if login_changed:
            record.update(native=None, started_at_ms=None, ended_at_ms=None)
            record["unstarted_reason"] = "frozen_input_changed"
    if interrupt is not None:
        raise interrupt
    if login_changed:
        return "frozen_input_changed"
    if native["terminal"] != "pre_thread_failure" and native.get("cleanup_verified") is True:
        _run_checker(spec, entry, record, deadline, reservation)
    if entry.phase == "canary":
        return None if completed(record) and record["check"]["exit_code"] == 0 else "canary_failed"
    if not completed(record):
        return "run_did_not_complete"
    return "checker_tampered" if record["check"]["status"] == "tampered" else None


def _count(value: object) -> bool:
    """A token count that the budget and the reporter accept."""
    return type(value) is int and 0 <= value <= MAX_INTEGER


def _journal_entry(entry: object) -> bool:
    """A request journal record of this version with the fields of its event that the ledger reads.

    A settlement needs input, output and total counts the reporter accepts, a total equal to
    input plus output as `receipt_usage` requires, and a cached count that is null or a count
    within the input count, so a settlement that fails counts as missing.
    """
    if not isinstance(entry, dict) or entry.get("version") != JOURNAL_VERSION:
        return False
    event = entry.get("event")
    if event == "request_reserved":
        return type(entry.get("request")) is int and isinstance(entry.get("run_id"), str)
    if event == "request_settled":
        usage = entry.get("usage")
        return (
            type(entry.get("request")) is int
            and isinstance(usage, dict)
            and all(
                _count(usage.get(name))
                for name in ("input_tokens", "output_tokens", "total_tokens")
            )
            and usage["total_tokens"] == usage["input_tokens"] + usage["output_tokens"]
            and "cached_tokens" in usage
            and (
                usage["cached_tokens"] is None
                or _count(usage["cached_tokens"])
                and usage["cached_tokens"] <= usage["input_tokens"]
            )
        )
    return isinstance(event, str)


def _journal(folder: Path) -> tuple[list[dict], int]:
    """The well-formed request journal records in `folder`, and the number of other files.

    A file larger than `MAX_INPUT_BYTES` is not parsed and counts as another file.
    """
    journal, ignored = [], 0
    for path in sorted(folder.glob("*.json")):
        try:
            entry = json.loads(_regular_bytes(path, follow=False, limit=MAX_INPUT_BYTES))
        except TypeError, ValueError, RecursionError:
            entry = None
        if _journal_entry(entry):
            journal.append(entry)
        else:
            ignored += 1
    return journal, ignored


def _write(path: Path, value: object) -> Exception | None:
    try:
        write_artifact(path, value)
    except Exception as error:
        return error
    return None


def _defer(signum: int, frame: object) -> None:
    """Ignore a stop signal with a handler, which exec resets in a child, never with SIG_IGN."""


@contextmanager
def _holding_stop_signals(dispatch: dict | None = None) -> Iterator[None]:
    """In the main thread, record each stop signal instead of acting on it, then pass the first
    one to the handler that it had before.

    While `dispatch["live"]` is true, a stop signal goes to that handler at once instead, so a
    dispatch in progress stops as it would without the hold. A dispatch and its record update
    run in here, so a signal that arrives after the dispatch returns cannot leave the record
    half done. A replaced handler is restored only while this hold's handler is still in place,
    so a handler that ran and replaced the handlers itself keeps its replacements.
    """
    previous, held = {}, []

    def receive(signum: int, frame: object) -> None:
        if dispatch is not None and dispatch["live"] and callable(previous[signum]):
            previous[signum](signum, frame)
        else:
            held.append(signum)

    if threading.current_thread() is threading.main_thread():
        for number in STOP_SIGNALS:
            previous[number] = signal.signal(number, receive)
    try:
        yield
    finally:
        for number, handler in previous.items():
            if signal.getsignal(number) is receive:
                signal.signal(number, handler)
    if held and callable(previous[held[0]]):
        previous[held[0]](held[0], None)


def _relay_stop(relay: dict) -> str | None:
    """Why the relay, once shut down, stops the cohort, by the final checks of `run_pair`."""
    state = relay["state"]
    if not relay["listener_cleanup_verified"]:
        return "request_transport_cleanup_failed"
    if (
        relay["failure_type"] is not None
        or state is None
        or state["closed"] is not True
        or state["reason"] != "closed"
        or state["transport_failure"] is not None
        or state["unsettled_reserved_tokens"] != 0
        or state["provider_bound_violated"]
    ):
        return "request_transport_failed"
    return None


def _stop(signum: int, frame: object) -> None:
    """Raise for the first stop signal and ignore every later one until the final writes end."""
    for number in STOP_SIGNALS:
        signal.signal(number, _defer)
    if signum == signal.SIGINT:
        raise KeyboardInterrupt
    raise SystemExit(128 + signum)


def run_cohort(spec: dict, contract: dict, cohorts: dict, output: Path) -> dict:
    """Run an admitted cohort once, in schedule order, and write its run records and ledger.

    Canaries run first. The first entry that fails ends the cohort, and each later entry
    keeps an unstarted record. There is no resume and no retry. Every step that can fail
    without a model request comes before the reservation. A run record is written when its
    entry ends. The final step writes the other records and the ledger, each write on its
    own, and in the main thread it ignores SIGINT, SIGTERM and SIGHUP.
    """
    started = time.monotonic()
    version, route = _admit(spec, contract, cohorts)
    with refusing(login_identities(route.login_state)):
        return _run_admitted(spec, contract, cohorts, output, started, version, route)


def _run_admitted(
    spec: dict,
    contract: dict,
    cohorts: dict,
    output: Path,
    started: float,
    version: str,
    route: FixtureRoute,
) -> dict:
    """`run_cohort` after admission. Every input read here refuses the OAuth login."""
    spec_hash = digest(spec)
    checkouts = {
        run_id: _checkout_state(Path(definition["root"]) / "repo")
        for run_id, definition in spec["arms"].items()
    }
    require(
        None not in checkouts.values(),
        "Git metadata of a cohort repo must be absent or a regular file",
    )
    cohort = cohort_budget(cohorts, contract, spec["kind"])
    entries = cohort_schedule(spec["schedule"], cohort, frozenset(AA_CALIBRATION.slots))
    registry, assignments, records = _cohort_ledger_inputs(spec, contract, entries)
    output = external_path(output)
    bench = hippo_bench_root()
    bench.mkdir(mode=0o700, parents=True, exist_ok=True)
    require(
        _identity(bench) not in {_identity(path) for path in (output, *output.parents)},
        "a cohort output must be outside the bench root",
    )
    output = create_directory(output)
    previous, held = {}, []
    try:
        if threading.current_thread() is threading.main_thread():
            for number in STOP_SIGNALS:
                previous[number] = signal.signal(number, lambda signum, _: held.append(signum))
        try:
            require(login_unchanged(route), "the OAuth login changed after admission")
            reservation = create_directory(cohort_reservation(cohort))
        except BaseException:
            output.rmdir()
            raise
        deadline = started + cohort.total_seconds
        stop_reason = None
        written = set()
        try:
            write_artifact(
                reservation / "reservation.json",
                {
                    "spec_hash": spec_hash,
                    "output": str(output),
                    "runs_reserved": cohort.max_runs,
                    "codex_version": version,
                },
            )
            for number in previous:
                signal.signal(number, _stop)
            if held:
                _stop(held[0], None)
            with FixtureRelay(route, output, deadline, backend_sink=True) as transport:
                for entry, record in zip(entries, records, strict=True):
                    run_deadline = min(deadline, time.monotonic() + cohort.per_run_seconds)
                    if stop_reason is None and run_deadline <= time.monotonic():
                        stop_reason = "wall_budget_exhausted"
                    if stop_reason is None:
                        stop_reason = _run_entry(
                            spec,
                            contract,
                            transport,
                            output,
                            record,
                            entry,
                            run_deadline,
                            cohort.per_run_tokens,
                            reservation,
                            checkouts[entry.run_id],
                            version,
                        )
                        write_artifact(output / (entry.run_id + ".run.json"), record)
                        written.add(entry.run_id)
            relay = transport.snapshot()
            stop_reason = stop_reason or _relay_stop(relay)
        finally:
            try:
                for number in previous:
                    signal.signal(number, _defer)
            finally:
                failures = [
                    _write(output / (entry.run_id + ".run.json"), record)
                    for entry, record in zip(entries, records, strict=True)
                    if entry.run_id not in written
                ]
                journal, ignored = _journal(output / "request-budget")
                ledger = cohort_ledger(
                    records, journal, registry, assignments, spec["ledger"]["feature"]
                )
                failures.append(_write(output / "ledger.json", ledger))
    finally:
        for number, handler in previous.items():
            signal.signal(number, signal.SIG_DFL if handler is None else handler)
    for failure in failures:
        if failure is not None:
            raise failure
    return {
        "spec_hash": spec_hash,
        "codex_version": version,
        "stop_reason": stop_reason,
        "runs_started": sum(record["native"] is not None for record in records),
        "ledger_sha256": digest(ledger),
        "journal_files_ignored": ignored,
        "request_transport": relay,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("spec", type=Path, help="private frozen diagnostic specification")
    parser.add_argument("--contract", type=Path, default=Path("config/agent-benefit-v2.json"))
    parser.add_argument(
        "--cohorts", type=Path, default=Path("config/agent-benefit-cohorts-v1.json")
    )
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    spec, contract = read_json(args.spec), load_contract(args.contract)
    if args.out and _declares_kind(spec):
        print(
            json.dumps(run_cohort(spec, contract, load_cohorts(args.cohorts), args.out), indent=2)
        )
    elif args.out:
        result = run_pair(spec, contract, args.out)
        print(json.dumps({k: v for k, v in result.items() if k != "rows"}, indent=2))
    else:
        verify(spec, contract, load_cohorts(args.cohorts) if _declares_kind(spec) else None)
        print(json.dumps({"spec_hash": digest(spec), "verified_inputs": True, "agent_runs": 0}))


if __name__ == "__main__":
    main()
