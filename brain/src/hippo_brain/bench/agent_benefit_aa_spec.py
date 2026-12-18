"""The A/A calibration tasks: the schedule, the task sources and the starting commits.

The task sources are in `aa_calibration/<task_id>/`: `original-task.txt`, the starting
`repo/` and `checker.py`. `agent_benefit_testbed_cohort` runs the schedule on the pi
container test bed.
"""

from __future__ import annotations

import ast
import hashlib
import os
import subprocess
from pathlib import Path

from hippo_brain.bench.agent_benefit_study import (
    require,
)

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
