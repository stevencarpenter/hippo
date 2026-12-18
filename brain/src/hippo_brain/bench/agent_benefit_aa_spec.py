"""Build the private frozen spec of the A/A calibration cohort. It never runs Codex.

The task sources are in `aa_calibration/<task_id>/`: `original-task.txt`, the starting
`repo/` and `checker.py`. `build` writes one run root per schedule entry, the checkers,
the fixture manifest, the ledger registry and assignments, and `spec.json`, all under a new
directory. `agent_benefit_trial` admits and runs that spec.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

from hippo_brain.bench.agent_benefit_features import FEATURES
from hippo_brain.bench.agent_benefit_packets import file_hash
from hippo_brain.bench.agent_benefit_recipes import AA_CALIBRATION
from hippo_brain.bench.agent_benefit_study import (
    cohort_budget,
    cohort_schedule,
    load_cohorts,
    load_contract,
    require,
)
from hippo_brain.bench.agent_benefit_trial import HOST_HISTORY
from hippo_brain.bench.agent_benefit_transport import OAUTH_RESPONSES_URL
from hippo_brain.bench.agent_benefit_trial_relay import (
    TRANSPORT_VERSIONS,
    validate_fixture_transport,
)
from hippo_brain.decision_capture import external_path
from hippo_brain.jev import digest

SOURCES = Path(__file__).parent / "aa_calibration"
CANARY = "canary"
FAMILIES = ("bugfix", "feature", "parsing", "refactor")
SLOT_ORDERS = ("ab", "ba")
"""Repetition 1 of each family runs slot a first, repetition 2 runs slot b first."""
FIXED_GIT_ENV = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_AUTHOR_NAME": "Fixture",
    "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
    "GIT_COMMITTER_NAME": "Fixture",
    "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
    "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
    "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
}
FEATURE = "combined_policy"
REPOS = {
    "canary": ("add.py", "test_add.py"),
    "bugfix": ("schedule.py", "test_schedule.py"),
    "feature": ("versions.py", "test_versions.py"),
    "parsing": ("calc.py", "test_calc.py"),
    "refactor": ("shipping.py", "test_shipping.py"),
}
"""The authored files of each starting repo. The builder copies these files and no other."""
TASK_FILES = ("checker.py", "original-task.txt")
"""The authored files of each task directory beside its repo."""
NOT_RUN = "not-run-in-aa-calibration"
SHARED_PLACES = ("/tmp", "/var/tmp", "/private/var/folders", "/Volumes", "/media", "/mnt")
"""Places outside the user homes that hold the files of other programs and volumes. The
profile denies each one that exists, by its canonical path."""


def schedule() -> list[dict]:
    """Two canaries, then each family in both slots, counterbalanced by repetition."""
    entries = [
        {"run_id": f"{CANARY}-{slot}", "phase": "canary", "task_id": CANARY, "slot": slot}
        for slot in "ab"
    ]
    for repetition, order in enumerate(SLOT_ORDERS, 1):
        for task in FAMILIES:
            entries.extend(
                {
                    "run_id": f"{task}-r{repetition}-{slot}",
                    "phase": "cohort",
                    "task_id": task,
                    "slot": slot,
                }
                for slot in order
            )
    return entries


def checker_files(task: str) -> tuple[tuple[str, ...], dict[str, str]]:
    """The SOURCES and FROZEN constants of a task's checker, read from its syntax tree
    without running it."""
    tree = ast.parse((SOURCES / task / "checker.py").read_text(encoding="utf-8"))
    values = {
        node.targets[0].id: ast.literal_eval(node.value)
        for node in tree.body
        if isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id in ("SOURCES", "FROZEN")
    }
    return values["SOURCES"], values["FROZEN"]


def source_files(task: str) -> dict[str, bytes]:
    """The starting repo of a task by file name, as listed in REPOS.

    The task directory must hold exactly the REPOS and TASK_FILES files, with no symbolic
    link; only __pycache__ directories of Python caches are skipped. The REPOS files must be
    the SOURCES and FROZEN files of the checker, and each test file must have the SHA-256
    that the checker holds, so a changed checkout, such as one with CRLF line ends, is
    refused before anything is written.
    """
    root = SOURCES / task
    require(
        not root.is_symlink() and root.is_dir(),
        f"a task directory must be a directory, not a symbolic link: {root}",
    )
    expected = {*TASK_FILES, *(f"repo/{name}" for name in REPOS[task])}
    found = set()
    for top, directories, files in os.walk(root):
        for name in directories + files:
            path = Path(top, name)
            require(not path.is_symlink(), f"a task source is a symbolic link: {path}")
        directories[:] = [name for name in directories if name != "__pycache__"]
        found |= {(Path(top, name)).relative_to(root).as_posix() for name in files}
    require(
        found == expected,
        f"task {task} holds files other than its manifest: {sorted(found ^ expected)}",
    )
    checked, frozen = checker_files(task)
    require(
        set(REPOS[task]) == {*checked, *frozen},
        f"the checker of task {task} names other files than its manifest",
    )
    files = {name: (root / "repo" / name).read_bytes() for name in REPOS[task]}
    for name, sha256 in frozen.items():
        require(
            hashlib.sha256(files[name]).hexdigest() == sha256,
            f"{task}/repo/{name} differs from the hash in its checker",
        )
    return files


def toml_string(value: str) -> str:
    """A TOML basic string. Characters outside ASCII stay literal, so a character outside
    the Basic Multilingual Plane never becomes a surrogate escape, which TOML refuses."""
    escaped = "".join(
        "\\" + character
        if character in '"\\'
        else f"\\u{ord(character):04x}"
        if ord(character) < 0x20 or ord(character) == 0x7F
        else character
        for character in value
    )
    return f'"{escaped}"'


def request_transport(
    route: str,
    model: str,
    upstream: str | None,
    login_home: str | None,
    request_token_bound: int,
    bound_evidence_hash: str,
) -> dict:
    """The request transport of a cohort spec on `route`, which declares `model`.

    The fixture route needs a loopback `upstream`. The ChatGPT OAuth route has the fixed
    OAuth upstream and needs the `login_home` of the operator's Codex login.
    """
    oauth = route == "chatgpt_oauth"
    require(route in TRANSPORT_VERSIONS, f"unknown request route: {route}")
    require(oauth == (upstream is None), "only the fixture route takes an upstream")
    require(oauth == (login_home is not None), "only the ChatGPT OAuth route takes a login home")
    return {
        "version": TRANSPORT_VERSIONS[route],
        "mode": route,
        "model": model,
        "upstream": OAUTH_RESPONSES_URL if oauth else upstream,
        **({"login_home": login_home} if oauth else {}),
        "request_token_bound": request_token_bound,
        "bound_evidence_hash": bound_evidence_hash,
    }


def config(contract: dict, transport: dict, root: Path, home: Path) -> str:
    """The cohort Codex configuration: the route model and the contract effort, no apps or
    delegation, the filesystem readable, the directory of the user homes, the SHARED_PLACES,
    the host history,
    the whole build directory, the run's private directories and any OAuth login home
    denied, and the run's repo and home writable.

    A Codex permission profile with no read grant for `/` aborts every command at start
    (SIGABRT), so the profile reads `/` and denies the parent of the real home, which
    keeps every user's files out of reach outside the run's own repo and home.

    The build directory holds every run root, the checkers and the ledger inputs. Its deny
    has the same text in every run, so the runs of one task keep equal configurations.
    """
    require(home.parent != Path("/"), f"the real home needs a parent other than /: {home}")
    shared = sorted(
        {Path(os.path.realpath(path)) for path in SHARED_PLACES if os.path.lexists(path)}
    )
    denied = [home.parent, *shared] + [home / relative for relative in HOST_HISTORY]
    denied += [root.parent.parent, root / "withheld", root / "request-transport"]
    login = transport.get("login_home")
    if login is not None and Path(login) not in denied:
        denied.append(Path(login))
    for path in denied:
        require(
            os.path.realpath(path) == str(path),
            f"a denied path must be canonical, with no symbolic link: {path}",
        )
    return (
        f"model = {toml_string(transport['model'])}\n"
        f"model_reasoning_effort = {toml_string(contract['effort'])}\n"
        'approval_policy = "never"\ndefault_permissions = "trial"\n'
        "[features]\napps = false\nmulti_agent = false\nmulti_agent_v2 = false\n"
        "[agents]\nenabled = false\n"
        '[permissions.trial.filesystem]\n"/" = "read"\n'
        + "".join(f'{toml_string(str(path))} = "deny"\n' for path in denied)
        + "".join(f'{toml_string(str(root / name))} = "write"\n' for name in ("repo", "home"))
    )


def commit(repo: Path, files: dict[str, bytes], task: str) -> str:
    """One commit with a fixed identity and date and no inherited Git variables, so equal
    files give an equal head."""
    for name, data in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        path.chmod(0o644)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")} | FIXED_GIT_ENV

    def git(*args: str) -> bytes:
        return subprocess.run(
            ["git", "-C", str(repo), *args], check=True, capture_output=True, env=env
        ).stdout

    git("init", "-q")
    git("add", "--", *files)
    git("commit", "-q", "-m", f"{task} starting state")
    return git("rev-parse", "HEAD").decode().strip()


def run_root(
    contract: dict, transport: dict, root: Path, task: str, files: dict[str, bytes], home: Path
) -> dict:
    for name in ("repo", "codex-home", "withheld", "home"):
        (root / name).mkdir(parents=True)
    private = root / "request-transport"
    private.mkdir(mode=0o700)
    private.chmod(0o700)
    task_text = (SOURCES / task / "original-task.txt").read_bytes()
    (root / "original-task.txt").write_bytes(task_text)
    (root / "prompt.txt").write_bytes(task_text)
    (root / "codex-home/config.toml").write_text(
        config(contract, transport, root, home), encoding="utf-8"
    )
    (root / "withheld/read.txt").write_text("withheld read probe\n")
    head = commit(root / "repo", files, task)
    return {
        "root": str(root),
        "head": head,
        "hashes": {
            name: file_hash(root / name)
            for name in ("original-task.txt", "prompt.txt", "codex-home/config.toml")
        },
        "required_denials": [str(root.parent.parent), str(root / "withheld"), str(private)]
        + ([transport["login_home"]] if "login_home" in transport else []),
        "read_probes": [str(root / "withheld/read.txt")],
        "write_probes": [str(root / "withheld/write.txt")],
    }


def write_json(path: Path, value: object) -> str:
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")
    return file_hash(path)


def ledger_inputs(
    model: str, arms: dict, entries: list[dict], checkers: dict, sources: dict, now_ms: int
) -> tuple[dict, dict]:
    """A development registry for the route `model` and one assignment per family
    repetition, with the input and rubric hashes the cohort runner computes."""
    sample = arms[entries[0]["run_id"]]
    template = (Path(sample["root"]) / "codex-home/config.toml").read_text(encoding="utf-8")
    identity = {
        "revision": "aa-calibration-no-hippo",
        "config_sha256": digest(template.replace(sample["root"], "<run-root>")),
    }
    registry = {
        "version": "feature-study-registry-v1",
        "suite_id": "hipo84-aa-calibration",
        "purpose": "development",
        "frozen_at_ms": now_ms,
        "bindings": {
            "source_snapshot_sha256": digest(sources),
            "derivation_recipe_sha256": digest(entries),
            "source_cutoff_ms": now_ms,
            "derivation_at_ms": now_ms,
            "model": model,
            "harness": "codex app-server through agent_benefit_trial.run_cohort and the"
            " fixture relay",
            "evaluator_sha256": digest({task: sha for task, (_, sha) in checkers.items()}),
        },
        "features": dict.fromkeys(FEATURES),
        FEATURE: {
            "identities": {
                "candidate": identity,
                "no_hippo": identity,
                "current_hippo": {"revision": NOT_RUN, "config_sha256": digest(NOT_RUN)},
            }
        },
    }
    tasks = []
    for task in FAMILIES:
        definition = arms[next(e["run_id"] for e in entries if e["task_id"] == task)]
        hashes = definition["hashes"]
        for repetition in range(1, len(SLOT_ORDERS) + 1):
            tasks.append(
                {
                    "feature": FEATURE,
                    "task_id": f"{task}-r{repetition}",
                    "family": task,
                    "lineage": task,
                    "split": "development",
                    "assigned_at_ms": now_ms,
                    "source_latest_ms": now_ms,
                    "input_sha256": digest(
                        [hashes["original-task.txt"], hashes["prompt.txt"], definition["head"]]
                    ),
                    "rubric_sha256": digest(list(checkers[task])),
                }
            )
    assignments = {
        "version": "feature-study-assignments-v1",
        "registry_sha256": digest(registry),
        "tasks": tasks,
    }
    return registry, assignments


def build(
    out: Path,
    contract: dict,
    cohorts: dict,
    codex: str,
    transport: dict,
) -> dict:
    """Write the frozen A/A spec with the request `transport` under the new directory `out`
    and return it.

    `out` must not exist. `codex` is recorded, never executed. The task sources are
    checked before anything is written, and so is the fixed schedule against the
    `aa_calibration` budget of `cohorts`. The request transport is checked against the
    cohort limits of `cohorts` before `spec.json` is written. If a step fails, the
    partial directory is removed.
    """
    require(
        os.path.isabs(codex) and os.path.normpath(codex) == codex,
        "the Codex executable must be a normalized absolute path",
    )
    out = external_path(out)
    require(not os.path.lexists(out), f"the output directory exists: {out}")
    files = {task: source_files(task) for task in (CANARY, *FAMILIES)}
    cohort_schedule(
        schedule(),
        cohort_budget(cohorts, contract, "aa_calibration"),
        frozenset(AA_CALIBRATION.slots),
    )
    out.mkdir(mode=0o700)
    try:
        return _build(out, contract, cohorts, files, codex, transport)
    except BaseException:
        shutil.rmtree(out, ignore_errors=True)
        raise


def _build(
    out: Path,
    contract: dict,
    cohorts: dict,
    files: dict[str, dict[str, bytes]],
    codex: str,
    transport: dict,
) -> dict:
    now_ms = time.time_ns() // 1_000_000
    tasks = (CANARY, *FAMILIES)
    entries = schedule()
    arms = {
        entry["run_id"]: run_root(
            contract,
            transport,
            out / "runs" / entry["run_id"],
            entry["task_id"],
            files[entry["task_id"]],
            Path.home(),
        )
        for entry in entries
    }
    (out / "checkers").mkdir()
    checkers = {}
    for task in tasks:
        path = out / "checkers" / f"{task}.py"
        shutil.copyfile(SOURCES / task / "checker.py", path)
        path.chmod(0o700)
        checkers[task] = (str(path), file_hash(path))
    sources = {
        task: {
            "original-task.txt": file_hash(SOURCES / task / "original-task.txt"),
            "checker.py": checkers[task][1],
            "repo": {name: hashlib.sha256(data).hexdigest() for name, data in files[task].items()},
        }
        for task in tasks
    }
    manifest = out / "fixture-manifest.json"
    external = {
        str(manifest): write_json(
            manifest, {"authored": True, "tasks": list(tasks), "sources": sources}
        )
    }
    external |= dict(checkers.values())
    (out / "ledger").mkdir()
    registry, assignments = ledger_inputs(
        transport["model"], arms, entries, checkers, sources, now_ms
    )
    ledger = {"feature": FEATURE}
    for name, value in (("registry", registry), ("assignments", assignments)):
        path = out / "ledger" / f"{name}.json"
        external[str(path)] = write_json(path, value)
        ledger[name] = str(path)
    spec = {
        "kind": "aa_calibration",
        "contract_hash": digest(contract),
        "codex": codex,
        "schedule": entries,
        "arms": arms,
        "fixture_manifest": str(manifest),
        "checkers": {task: path for task, (path, _) in checkers.items()},
        "external_hashes": external,
        "ledger": ledger,
        "request_transport": transport,
    }
    validate_fixture_transport(spec, contract, cohort_budget(cohorts, contract, spec["kind"]))
    write_json(out / "spec.json", spec)
    return spec


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("build", help="write the frozen A/A spec under a new directory")
    command.add_argument("--out", type=Path, required=True)
    command.add_argument("--codex", required=True, help="absolute path of the Codex executable")
    command.add_argument("--model", required=True, help="the model every run of the cohort uses")
    command.add_argument("--route", choices=sorted(TRANSPORT_VERSIONS), default="fixture")
    command.add_argument(
        "--upstream", help="fixture route only: http://127.0.0.1:PORT/responses or /v1/responses"
    )
    command.add_argument(
        "--login-home", help="ChatGPT OAuth route only: absolute path of the Codex login home"
    )
    command.add_argument("--request-token-bound", type=int, required=True)
    command.add_argument("--bound-evidence-hash", required=True)
    command.add_argument("--contract", type=Path, default=Path("config/agent-benefit-v2.json"))
    command.add_argument(
        "--cohorts", type=Path, default=Path("config/agent-benefit-cohorts-v1.json")
    )
    args = parser.parse_args(argv)
    os.umask(0o077)
    spec = build(
        args.out,
        load_contract(args.contract),
        load_cohorts(args.cohorts),
        args.codex,
        request_transport(
            args.route,
            args.model,
            args.upstream,
            args.login_home,
            args.request_token_bound,
            args.bound_evidence_hash,
        ),
    )
    print(
        json.dumps(
            {
                "spec": str(Path(spec["fixture_manifest"]).parent / "spec.json"),
                "spec_hash": digest(spec),
                "runs": len(spec["schedule"]),
                "agent_runs": 0,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
