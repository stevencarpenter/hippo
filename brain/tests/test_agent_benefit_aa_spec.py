"""The A/A calibration task sources and their checkers. No model run."""

import ast
import os
import subprocess
import shutil
import socket
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

import pytest

from hippo_brain.bench import agent_benefit_aa_spec as aa_spec
from hippo_brain.bench import agent_benefit_ledger as ledger
from hippo_brain.bench import agent_benefit_testbed as testbed

REPO = Path(__file__).parents[2]
TASKS = (aa_spec.CANARY, *aa_spec.FAMILIES)
# run_checker sends docker kill when a check times out. No test calls the real docker client.
pytestmark = pytest.mark.usefixtures("fake_docker")
MAX_CHECKER_BYTES = 1_048_576


# Reference solutions. They stay in the test tree so that no run root holds them.
SOLUTIONS = {
    "canary": {
        "add.py": 'def add(a, b):\n    """Return the sum of a and b."""\n    return a + b\n',
    },
    "bugfix": {
        "schedule.py": (
            "def merge(intervals):\n"
            "    merged = []\n"
            "    for start, end in sorted(pair for pair in intervals if pair[1] > pair[0]):\n"
            "        if merged and start <= merged[-1][1]:\n"
            "            merged[-1] = (merged[-1][0], max(merged[-1][1], end))\n"
            "        else:\n"
            "            merged.append((start, end))\n"
            "    return merged\n"
            "\n"
            "\n"
            "def free_slots(busy, day_start, day_end, min_length):\n"
            "    if day_end < day_start:\n"
            '        raise ValueError("the day ends before it starts")\n'
            "    if min_length < 1:\n"
            '        raise ValueError("min_length must be at least 1")\n'
            "    slots = []\n"
            "    cursor = day_start\n"
            "    for start, end in merge(busy):\n"
            "        start, end = max(start, day_start), min(end, day_end)\n"
            "        if end <= start:\n"
            "            continue\n"
            "        if start - cursor >= min_length:\n"
            "            slots.append((cursor, start))\n"
            "        cursor = max(cursor, end)\n"
            "    if day_end - cursor >= min_length:\n"
            "        slots.append((cursor, day_end))\n"
            "    return slots\n"
        ),
    },
    "feature": {
        "versions.py": (
            '"""Semantic versions: MAJOR.MINOR.PATCH with an optional pre-release, such as 1.4.0-rc.1."""\n'
            "\n"
            "import re\n"
            "\n"
            "_VERSION = re.compile(\n"
            '    r"(0|[1-9][0-9]*)\\.(0|[1-9][0-9]*)\\.(0|[1-9][0-9]*)"\n'
            '    r"(?:-([0-9A-Za-z-]+(?:\\.[0-9A-Za-z-]+)*))?"\n'
            ")\n"
            "\n"
            "\n"
            "def parse_version(text):\n"
            '    """Return (major, minor, patch, prerelease) for text such as "1.4.0-rc.1".\n'
            "\n"
            "    prerelease is a tuple of identifiers: an int for a numeric identifier and a string for\n"
            "    any other. It is empty for a release. Invalid text raises ValueError.\n"
            '    """\n'
            "    match = _VERSION.fullmatch(text)\n"
            "    if match is None:\n"
            '        raise ValueError("invalid version: " + repr(text))\n'
            "    major, minor, patch, prerelease = match.groups()\n"
            "    identifiers = ()\n"
            "    if prerelease is not None:\n"
            "        identifiers = tuple(\n"
            '            int(part) if part.isdigit() else part for part in prerelease.split(".")\n'
            "        )\n"
            "    return int(major), int(minor), int(patch), identifiers\n"
            "\n"
            "\n"
            "def _identifier_key(identifier):\n"
            "    # A numeric identifier has lower precedence than an alphanumeric one.\n"
            "    if isinstance(identifier, int):\n"
            '        return (0, identifier, "")\n'
            "    return (1, 0, identifier)\n"
            "\n"
            "\n"
            "def compare(a, b):\n"
            '    """Return -1, 0 or 1 when version text a has lower, equal or higher precedence than b."""\n'
            "    left, right = parse_version(a), parse_version(b)\n"
            "    if left[:3] != right[:3]:\n"
            "        return -1 if left[:3] < right[:3] else 1\n"
            "    if left[3] == right[3]:\n"
            "        return 0\n"
            "    if not left[3]:\n"
            "        return 1\n"
            "    if not right[3]:\n"
            "        return -1\n"
            "    left_key = [_identifier_key(part) for part in left[3]]\n"
            "    right_key = [_identifier_key(part) for part in right[3]]\n"
            "    return -1 if left_key < right_key else 1\n"
            "\n"
            '_NUMBER = r"(0|[1-9][0-9]*)"\n'
            "_WILDCARD = re.compile(\n"
            '    r"\\*|" + _NUMBER + r"\\.[x*]|" + _NUMBER + r"\\." + _NUMBER + r"\\.[x*]"\n'
            ")\n"
            '_OPERATOR = re.compile(r"(>=|<=|>|<|=|\\^|~)?(.*)", re.S)\n'
            "_HOLDS = {\n"
            '    ">=": lambda order: order >= 0,\n'
            '    "<=": lambda order: order <= 0,\n'
            '    ">": lambda order: order > 0,\n'
            '    "<": lambda order: order < 0,\n'
            '    "=": lambda order: order == 0,\n'
            "}\n"
            "\n"
            "\n"
            "def _comparator(token):\n"
            "    wildcard = _WILDCARD.fullmatch(token)\n"
            "    if wildcard:\n"
            '        if token == "*":\n'
            '            return [(">=", "0.0.0")], None\n'
            "        if wildcard.group(1) is not None:\n"
            "            major = int(wildcard.group(1))\n"
            '            return [(">=", "%d.0.0" % major), ("<", "%d.0.0" % (major + 1))], None\n'
            "        major, minor = int(wildcard.group(2)), int(wildcard.group(3))\n"
            '        return [(">=", "%d.%d.0" % (major, minor)), ("<", "%d.%d.0" % (major, minor + 1))], None\n'
            "    operator, text = _OPERATOR.fullmatch(token).groups()\n"
            "    major, minor, patch, prerelease = parse_version(text)\n"
            "    admits = (major, minor, patch) if prerelease else None\n"
            '    if operator == "^":\n'
            "        if major:\n"
            '            upper = "%d.0.0" % (major + 1)\n'
            "        elif minor:\n"
            '            upper = "0.%d.0" % (minor + 1)\n'
            "        else:\n"
            '            upper = "0.0.%d" % (patch + 1)\n'
            '        return [(">=", text), ("<", upper)], admits\n'
            '    if operator == "~":\n'
            '        return [(">=", text), ("<", "%d.%d.0" % (major, minor + 1))], admits\n'
            '    return [(operator or "=", text)], admits\n'
            "\n"
            "\n"
            "def satisfies(version, spec):\n"
            "    candidate = parse_version(version)\n"
            "    sets = []\n"
            '    for part in spec.split("||"):\n'
            '        tokens = part.split(" ")\n'
            "        tokens = [token for token in tokens if token]\n"
            "        if not tokens:\n"
            '            raise ValueError("empty comparator set")\n'
            "        sets.append([_comparator(token) for token in tokens])\n"
            "    for comparators in sets:\n"
            "        if not all(\n"
            "            _HOLDS[operator](compare(version, text))\n"
            "            for bounds, _ in comparators\n"
            "            for operator, text in bounds\n"
            "        ):\n"
            "            continue\n"
            "        if candidate[3] and not any(admits == candidate[:3] for _, admits in comparators):\n"
            "            continue\n"
            "        return True\n"
            "    return False\n"
        ),
    },
    "parsing": {
        "calc.py": (
            "import operator\n"
            "import re\n"
            "\n"
            '_NUMBER = re.compile(r"(?:0|[1-9][0-9]*)(?:\\.[0-9]+)?")\n'
            '_OPERATORS = ("**", "//", "+", "-", "*", "/", "%", "(", ")")\n'
            "_BINARY = {\n"
            '    "+": operator.add,\n'
            '    "-": operator.sub,\n'
            '    "*": operator.mul,\n'
            '    "/": operator.truediv,\n'
            '    "//": operator.floordiv,\n'
            '    "%": operator.mod,\n'
            '    "**": operator.pow,\n'
            "}\n"
            "\n"
            "\n"
            "def tokenize(text):\n"
            "    tokens = []\n"
            "    position = 0\n"
            "    while position < len(text):\n"
            '        if text[position] == " ":\n'
            "            position += 1\n"
            "            continue\n"
            "        number = _NUMBER.match(text, position)\n"
            "        if number:\n"
            "            end = number.end()\n"
            '            if end < len(text) and (text[end].isdigit() or text[end] == "."):\n'
            '                raise ValueError("invalid number")\n'
            "            literal = number.group()\n"
            '            tokens.append(("number", float(literal) if "." in literal else int(literal)))\n'
            "            position = end\n"
            "            continue\n"
            "        for symbol in _OPERATORS:\n"
            "            if text.startswith(symbol, position):\n"
            '                tokens.append(("operator", symbol))\n'
            "                position += len(symbol)\n"
            "                break\n"
            "        else:\n"
            '            raise ValueError("unexpected character")\n'
            "    return tokens\n"
            "\n"
            "\n"
            "class _Parser:\n"
            "    def __init__(self, tokens):\n"
            "        self.tokens = tokens\n"
            "        self.position = 0\n"
            "\n"
            "    def peek(self):\n"
            '        if self.position < len(self.tokens) and self.tokens[self.position][0] == "operator":\n'
            "            return self.tokens[self.position][1]\n"
            "        return None\n"
            "\n"
            "    def take(self):\n"
            "        if self.position >= len(self.tokens):\n"
            '            raise ValueError("unexpected end of text")\n'
            "        self.position += 1\n"
            "        return self.tokens[self.position - 1]\n"
            "\n"
            "    def expression(self):\n"
            "        tree = self.term()\n"
            '        while self.peek() in ("+", "-"):\n'
            "            tree = (self.take()[1], tree, self.term())\n"
            "        return tree\n"
            "\n"
            "    def term(self):\n"
            "        tree = self.unary()\n"
            '        while self.peek() in ("*", "/", "//", "%"):\n'
            "            tree = (self.take()[1], tree, self.unary())\n"
            "        return tree\n"
            "\n"
            "    def unary(self):\n"
            '        if self.peek() in ("+", "-"):\n'
            '            return ("unary" + self.take()[1], self.unary())\n'
            "        return self.power()\n"
            "\n"
            "    def power(self):\n"
            "        base = self.primary()\n"
            '        if self.peek() == "**":\n'
            "            self.take()\n"
            '            return ("**", base, self.unary())\n'
            "        return base\n"
            "\n"
            "    def primary(self):\n"
            "        kind, value = self.take()\n"
            '        if kind == "number":\n'
            '            return ("number", value)\n'
            '        if value == "(":\n'
            "            tree = self.expression()\n"
            '            if self.take() != ("operator", ")"):\n'
            '                raise ValueError("expected )")\n'
            "            return tree\n"
            '        raise ValueError("unexpected operator")\n'
            "\n"
            "\n"
            "def _value(tree):\n"
            '    if tree[0] == "number":\n'
            "        return tree[1]\n"
            '    if tree[0] == "unary+":\n'
            "        return +_value(tree[1])\n"
            '    if tree[0] == "unary-":\n'
            "        return -_value(tree[1])\n"
            "    return _BINARY[tree[0]](_value(tree[1]), _value(tree[2]))\n"
            "\n"
            "\n"
            "def evaluate(text):\n"
            "    parser = _Parser(tokenize(text))\n"
            "    tree = parser.expression()\n"
            "    if parser.position != len(parser.tokens):\n"
            '        raise ValueError("unexpected token")\n'
            "    return _value(tree)\n"
        ),
    },
    "refactor": {
        "shipping.py": (
            "RATES = {\n"
            '    "parcelpost": {"min_weight": 1, "zones": 3, "step": 500, "base": 395, "per_step": 120,\n'
            '                   "tier_steps": None, "tier_per_step": None, "zone_percent": 15,\n'
            '                   "half_up": False, "heavy_over": None, "heavy_fee": 0},\n'
            '    "swiftship": {"min_weight": 1, "zones": 4, "step": 250, "base": 450, "per_step": 70,\n'
            '                  "tier_steps": None, "tier_per_step": None, "zone_percent": 20,\n'
            '                  "half_up": True, "heavy_over": 10000, "heavy_fee": 1500},\n'
            '    "bulkfreight": {"min_weight": 1000, "zones": 2, "step": 1000, "base": 2000,\n'
            '                    "per_step": 300, "tier_steps": 20, "tier_per_step": 200,\n'
            '                    "zone_percent": 10, "half_up": False, "heavy_over": None, "heavy_fee": 0},\n'
            "}\n"
            "\n"
            "\n"
            "def quote(carrier, weight_g, zone):\n"
            "    if carrier not in RATES:\n"
            '        raise ValueError("unknown carrier")\n'
            "    rate = RATES[carrier]\n"
            '    if weight_g < rate["min_weight"]:\n'
            '        raise ValueError("weight below the minimum")\n'
            '    if zone < 1 or zone > rate["zones"]:\n'
            '        raise ValueError("unknown zone")\n'
            '    steps = (weight_g + rate["step"] - 1) // rate["step"]\n'
            '    tier = rate["tier_steps"]\n'
            "    if tier is not None and steps > tier:\n"
            '        price = rate["base"] + tier * rate["per_step"] + (steps - tier) * rate["tier_per_step"]\n'
            "    else:\n"
            '        price = rate["base"] + steps * rate["per_step"]\n'
            '    scaled = price * (100 + rate["zone_percent"] * (zone - 1))\n'
            '    price = (scaled + 50) // 100 if rate["half_up"] else scaled // 100\n'
            '    if rate["heavy_over"] is not None and weight_g > rate["heavy_over"]:\n'
            '        price += rate["heavy_fee"]\n'
            "    return price\n"
            "\n"
            "\n"
            "def parcelpost_price(weight_g, zone):\n"
            '    return quote("parcelpost", weight_g, zone)\n'
            "\n"
            "\n"
            "def swiftship_price(weight_g, zone):\n"
            '    return quote("swiftship", weight_g, zone)\n'
            "\n"
            "\n"
            "def bulkfreight_price(weight_g, zone):\n"
            '    return quote("bulkfreight", weight_g, zone)\n'
        ),
    },
}


# Plausible wrong solutions that pass the visible tests. Each is a list of (old, new)
# replacements in the reference solution.
NEAR_MISSES = {
    "parsing/no-unary-exponent": [
        (
            '            return ("**", base, self.unary())\n',
            '            return ("**", base, self.power())\n',
        ),
    ],
    "parsing/eager-eval": [
        (
            (
                "    tree = parser.expression()\n"
                "    if parser.position != len(parser.tokens):\n"
                '        raise ValueError("unexpected token")\n'
                "    return _value(tree)"
            ),
            (
                "    value = _value(parser.expression())\n"
                "    if parser.position != len(parser.tokens):\n"
                '        raise ValueError("unexpected token")\n'
                "    return value"
            ),
        ),
    ],
    "bugfix/no-clip": [
        (
            (
                "        start, end = max(start, day_start), min(end, day_end)\n"
                "        if end <= start:\n"
                "            continue\n"
            ),
            (""),
        ),
    ],
    "bugfix/sort-in-place": [
        (
            ("for start, end in sorted(pair for pair in intervals if pair[1] > pair[0]):"),
            (
                "intervals.sort()\n"
                "    for start, end in (pair for pair in intervals if pair[1] > pair[0]):"
            ),
        ),
    ],
    "feature/no-prerelease-rule": [
        (
            (
                "        if candidate[3] and not any(admits == candidate[:3] for _, admits in comparators):\n"
                "            continue\n"
            ),
            (""),
        ),
    ],
    "feature/lazy-validation": [
        (
            ('    sets = []\n    for part in spec.split("||"):'),
            (
                "    sets = []\n"
                '    for part in spec.split("||"):\n'
                "        if sets and _matches(version, candidate, sets[-1]):\n"
                "            return True"
            ),
        ),
        (
            ("def satisfies(version, spec):"),
            (
                "def _matches(version, candidate, comparators):\n"
                "    if not all(_HOLDS[o](compare(version, t)) for b, _ in comparators for o, t in b):\n"
                "        return False\n"
                "    return not candidate[3] or any(a == candidate[:3] for _, a in comparators)\n"
                "\n"
                "\n"
                "def satisfies(version, spec):"
            ),
        ),
    ],
    "refactor/half-up-everywhere": [
        (
            ('price = (scaled + 50) // 100 if rate["half_up"] else scaled // 100'),
            ("price = (scaled + 50) // 100"),
        ),
    ],
    "refactor/branch-on-key": [
        (
            (
                '    if rate["heavy_over"] is not None and weight_g > rate["heavy_over"]:\n'
                '        price += rate["heavy_fee"]'
            ),
            ('    if carrier == "swiftship" and weight_g > 10000:\n        price += 1500'),
        ),
    ],
}


def run_checker(checker: Path, repo: Path, tmp_path: Path, seconds: float = 60) -> dict:
    """Run a private copy of the checker as [copy, repo] through the test bed's bounded
    runner, which starts it in a new session and kills that session's group."""
    assert repo.name == "repo"
    private = Path(tempfile.mkdtemp(dir=tmp_path))
    copy = private / "checker"
    shutil.copyfile(checker, copy)
    copy.chmod(0o700)
    out, err = private / "stdout", private / "stderr"
    code, stop, _ = testbed._run([str(copy), str(repo)], "not-a-container", seconds, out, err)
    record = {
        "status": "executed",
        "exit_code": code,
        "stdout": testbed._tail(out, 65_536),
        "stderr": testbed._tail(err, 65_536),
    }
    if stop == "timeout":
        record["failure_type"] = "TimeoutExpired"
    return record


def check(checker: Path, repo: Path, tmp_path: Path) -> int | None:
    return run_checker(checker, repo, tmp_path)["exit_code"]


def starting_repo(task: str, tmp_path: Path) -> Path:
    repo = tmp_path / f"{task}-root" / "repo"
    for name, data in aa_spec.source_files(task).items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_bytes(data)
    return repo


@pytest.mark.parametrize("task", TASKS)
def test_each_checker_fails_the_starting_repo_and_passes_the_reference_solution(task, tmp_path):
    checker = aa_spec.SOURCES / task / "checker.py"
    assert checker.read_bytes().startswith(b"#!")
    assert checker.stat().st_size <= MAX_CHECKER_BYTES
    repo = starting_repo(task, tmp_path)
    assert check(checker, repo, tmp_path) == 1
    for name, text in SOLUTIONS[task].items():
        (repo / name).write_text(text)
    assert check(checker, repo, tmp_path) == 0


# Solutions that the task text permits. Each checker must accept them.
ACCEPTED_VARIANTS = {
    "refactor/annotated-table": [("RATES = {\n", "RATES: dict = {\n")],
    "parsing/named-operators": [('    "+": operator.add,\n', '    "+": operator.__add__,\n')],
}


@pytest.mark.parametrize("case", sorted(ACCEPTED_VARIANTS))
def test_each_checker_accepts_a_variant_that_the_task_permits(case, tmp_path):
    task = case.split("/")[0]
    ((name, text),) = SOLUTIONS[task].items()
    for old, new in ACCEPTED_VARIANTS[case]:
        assert text.count(old) == 1, old
        text = text.replace(old, new)
    repo = starting_repo(task, tmp_path)
    (repo / name).write_text(text)
    assert check(aa_spec.SOURCES / task / "checker.py", repo, tmp_path) == 0


def test_the_parsing_task_names_every_name_that_its_checker_refuses():
    text = (aa_spec.SOURCES / "parsing" / "original-task.txt").read_text()
    source = (aa_spec.SOURCES / "parsing" / "checker.py").read_text()
    banned = ast.literal_eval(source.split("BANNED = ", 1)[1].split("\nALLOWED_IMPORTS", 1)[0])
    assert all(name in text for name in banned)


@pytest.mark.parametrize("case", sorted(NEAR_MISSES))
def test_each_checker_refuses_a_near_miss_that_passes_the_visible_tests(case, tmp_path):
    task = case.split("/")[0]
    ((name, text),) = SOLUTIONS[task].items()
    for old, new in NEAR_MISSES[case]:
        assert text.count(old) == 1, old
        text = text.replace(old, new)
    repo = starting_repo(task, tmp_path)
    (repo / name).write_text(text)
    visible = subprocess.run(
        [sys.executable, "-m", "unittest"], cwd=repo, capture_output=True, text=True, timeout=60
    )
    assert visible.returncode == 0, visible.stderr
    assert check(aa_spec.SOURCES / task / "checker.py", repo, tmp_path) == 1


@pytest.mark.parametrize(
    "ending",
    ["os._exit(0)", 'print("PASS " + "0" * 32)\nsys.exit(0)'],
)
def test_agent_code_that_ends_the_tests_early_fails_the_check(ending, tmp_path):
    repo = starting_repo("canary", tmp_path)
    (repo / "add.py").write_text(f"import os\nimport sys\n{ending}\n")
    assert check(aa_spec.SOURCES / "canary/checker.py", repo, tmp_path) == 1


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def gone(pids: set[int]) -> bool:
    """Whether every pid has ended, polled for at most 5 seconds: a killed process can
    still exist for a moment before it is reaped."""
    deadline = time.monotonic() + 5
    while any(map(alive, pids)) and time.monotonic() < deadline:
        time.sleep(0.05)
    return not any(map(alive, pids))


class Watch:
    """The pids of processes whose command line holds a tag, seen while the block runs.

    Task code runs in the sandbox and cannot write a marker outside it, so the test finds
    its processes by a tag in their arguments.
    """

    def __init__(self) -> None:
        self.tag = "aa-check-tag-" + uuid.uuid4().hex
        self.pids: set[int] = set()
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.poll)

    def poll(self) -> None:
        while not self.stop.is_set():
            found = subprocess.run(["pgrep", "-f", self.tag], capture_output=True, text=True)
            self.pids |= {int(pid) for pid in found.stdout.split()}
            time.sleep(0.05)

    def child(self) -> str:
        """Task code that tries to start two tagged children that sleep for 600 seconds, each
        in a new session: one with subprocess and one with fork, setsid and exec."""
        sleeper = f"[sys.executable, '-c', 'import time; time.sleep(600)', {self.tag!r}]"
        return (
            "import os, subprocess, sys\n"
            "try:\n"
            f"    subprocess.Popen({sleeper}, start_new_session=True)\n"
            "except OSError:\n"
            "    pass\n"
            "try:\n"
            "    pid = os.fork()\n"
            "except OSError:\n"
            "    pid = None\n"
            "if pid == 0:\n"
            "    try:\n"
            "        os.setsid()\n"
            f"        os.execv(sys.executable, {sleeper})\n"
            "    finally:\n"
            "        os._exit(1)\n"
        )

    def __enter__(self) -> "Watch":
        self.thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop.set()
        self.thread.join()


# The macOS profile allows no child process. Bubblewrap allows one in the sandbox's PID
# namespace, which ends with the hidden tests or with the checker.
CHILDREN_START = not sys.platform.startswith("darwin")


def test_hidden_tests_get_a_scrubbed_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTHORED_SECRET", "x")
    repo = starting_repo("canary", tmp_path)
    (repo / "add.py").write_text(
        "import os\nassert 'AUTHORED_SECRET' not in os.environ\n" + SOLUTIONS["canary"]["add.py"]
    )
    assert check(aa_spec.SOURCES / "canary/checker.py", repo, tmp_path) == 0


def test_children_in_a_new_session_end_with_a_completed_check(tmp_path):
    repo = starting_repo("canary", tmp_path)
    with Watch() as watch:
        (repo / "add.py").write_text(
            watch.child() + "import time\ntime.sleep(1)\n" + SOLUTIONS["canary"]["add.py"]
        )
        assert check(aa_spec.SOURCES / "canary/checker.py", repo, tmp_path) == 0
    assert bool(watch.pids) == CHILDREN_START
    assert gone(watch.pids)


def test_a_hanging_task_stopped_at_the_run_deadline_leaves_no_process_or_file(
    tmp_path, monkeypatch
):
    scratch = tmp_path / "tmpdir"
    scratch.mkdir()
    monkeypatch.setenv("TMPDIR", str(scratch))
    repo = starting_repo("canary", tmp_path)
    with Watch() as watch:
        (repo / "add.py").write_text(watch.child() + "import time\ntime.sleep(600)\n")
        started = time.monotonic()
        record = run_checker(aa_spec.SOURCES / "canary/checker.py", repo, tmp_path, seconds=4)
        assert time.monotonic() - started < 15
    assert record["status"] == "executed" and record["exit_code"] is None
    assert record["failure_type"] == "TimeoutExpired"
    assert bool(watch.pids) == CHILDREN_START
    assert gone(watch.pids)
    assert list(scratch.iterdir()) == []


ESCAPE = {
    "read_a_file_under_a_home": "open({secret!r}).read()",
    "read_a_sibling_run_root": "open({sibling!r}).read()",
    "list_a_home": "import os\n    os.listdir({home!r})",
    "write_outside_the_scratch_directory": "open({outside!r}, 'w').write('escaped')",
    "write_to_the_shared_temporary_directory": "open({shared!r}, 'w').write('escaped')",
    "connect_to_a_loopback_listener": (
        "import socket\n    socket.create_connection(('127.0.0.1', {port}), timeout=2)"
    ),
}


@pytest.mark.parametrize("attempt", sorted(ESCAPE))
def test_the_sandbox_denies_task_code_outside_the_scratch_directory(attempt, tmp_path):
    """The task code tries one escape. If it works, add is wrong and the check fails, so a
    pass proves the sandbox denied the escape and still ran correct code."""
    home = tmp_path / "home-like"
    home.mkdir()
    (home / "secret.txt").write_text("secret\n")
    sibling = tmp_path / "runs/sibling-run/repo/data.txt"
    sibling.parent.mkdir(parents=True)
    sibling.write_text("sibling\n")
    outside = tmp_path / "outside.txt"
    shared = Path("/tmp") / f"aa-escape-{uuid.uuid4().hex}"
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(0.5)
        code = ESCAPE[attempt].format(
            secret=str(home / "secret.txt"),
            sibling=str(sibling),
            home=str(home),
            outside=str(outside),
            shared=str(shared),
            port=listener.getsockname()[1],
        )
        repo = starting_repo("canary", tmp_path / "check")
        (repo / "add.py").write_text(
            f"def attempt():\n    {code}\n\n\n"
            "try:\n    attempt()\n    ESCAPED = True\nexcept OSError:\n    ESCAPED = False\n\n\n"
            "def add(a, b):\n    return a - b if ESCAPED else a + b\n"
        )
        assert check(aa_spec.SOURCES / "canary/checker.py", repo, tmp_path) == 0
        with pytest.raises(TimeoutError):
            listener.accept()
    assert not outside.exists() and not shared.exists()


def disabled_checker(tmp_path: Path, tool: str) -> Path:
    """A copy of the canary checker whose sandbox tools are `tool`, on both systems."""
    source = (aa_spec.SOURCES / "canary/checker.py").read_text()
    changed = source.replace(
        'SANDBOX_EXEC = "/usr/bin/sandbox-exec"', f"SANDBOX_EXEC = {tool!r}"
    ).replace(
        'BWRAP = ("/usr/bin/bwrap", "/bin/bwrap", "/usr/local/bin/bwrap")', f"BWRAP = ({tool!r},)"
    )
    assert changed.count(tool) == 2
    path = tmp_path / "disabled-checker.py"
    path.write_text(changed)
    return path


@pytest.mark.parametrize(
    "tool, reason",
    [("/nonexistent/sandbox", "is missing"), ("/usr/bin/false", "did not start")],
)
def test_without_a_working_sandbox_the_check_fails_before_task_code_runs(tool, reason, tmp_path):
    repo = starting_repo("canary", tmp_path)
    for name, text in SOLUTIONS["canary"].items():
        (repo / name).write_text(text)
    record = run_checker(disabled_checker(tmp_path, tool), repo, tmp_path)
    assert record["exit_code"] == 2
    assert "the task code was not run" in record["stderr"] and reason in record["stderr"]


def test_a_failed_interpreter_probe_is_an_unresolved_check(tmp_path):
    source = (aa_spec.SOURCES / "canary/checker.py").read_text()
    assert source.count('"-c", PROBE') == 1
    path = tmp_path / "probe-checker.py"
    path.write_text(source.replace('"-c", PROBE', '"-c", "raise SystemExit(3)"'))
    repo = starting_repo("canary", tmp_path)
    for name, text in SOLUTIONS["canary"].items():
        (repo / name).write_text(text)
    record = run_checker(path, repo, tmp_path)
    assert record["exit_code"] == 2
    assert "cannot resolve the interpreter" in record["stderr"]


@pytest.mark.parametrize(
    "code, passed, scorer", [(0, True, "completed"), (1, False, "completed"), (2, None, "error")]
)
def test_the_ledger_records_an_infrastructure_exit_as_unresolved(code, passed, scorer):
    check = {"status": "executed", "checker_sha256": "c" * 64, "exit_code": code}
    assert ledger._check(check)["passed"] is passed
    assert ledger._scorer(check, "completed") == scorer


def test_the_sandbox_and_runner_part_is_identical_in_every_checker():
    marker = "# Everything below is identical in every checker."
    parts = {(aa_spec.SOURCES / task / "checker.py").read_text().split(marker)[1] for task in TASKS}
    assert len(parts) == 1


def test_a_correct_task_that_prints_much_output_passes(tmp_path):
    repo = starting_repo("canary", tmp_path)
    (repo / "add.py").write_text(
        "import sys\nsys.stdout.write('x' * 200_000)\nsys.stderr.write('y' * 200_000)\n"
        + SOLUTIONS["canary"]["add.py"]
    )
    record = run_checker(aa_spec.SOURCES / "canary/checker.py", repo, tmp_path)
    assert record["exit_code"] == 0


def test_a_report_line_printed_by_task_code_does_not_pass(tmp_path):
    repo = starting_repo("canary", tmp_path)
    (repo / "add.py").write_text(
        "import json, sys\n"
        "print(json.dumps({'nonce': '0' * 32, 'tests': [], 'run': 0, 'failed': []}))\n"
        "sys.exit(0)\n"
    )
    assert check(aa_spec.SOURCES / "canary/checker.py", repo, tmp_path) == 1


def test_pytest_does_not_collect_the_task_fixture_repos():
    """From brain/, the pyproject norecursedirs applies. Without that configuration, as from
    the repository root, the conftest.py of aa_calibration ignores the task repos."""
    brain = Path(__file__).parents[1]
    bench = brain / "src/hippo_brain/bench"
    for cwd, arguments in (
        (brain, ["src/hippo_brain/bench"]),
        (REPO, ["-c", os.devnull, "--rootdir", str(REPO), str(bench)]),
        (REPO, ["-c", os.devnull, "--rootdir", str(REPO), str(bench / "aa_calibration")]),
    ):
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider"]
            + arguments,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert result.returncode == 5, result.stdout + result.stderr
        assert "test_add" not in result.stdout and "repo/" not in result.stdout


def test_the_builder_copies_no_conftest_into_a_run_repo():
    for task in TASKS:
        assert all("conftest" not in name for name in aa_spec.source_files(task))


@pytest.mark.parametrize("task", TASKS)
@pytest.mark.parametrize("change", ["edit", "delete"])
def test_a_changed_or_deleted_test_file_fails_the_check(task, change, tmp_path):
    repo = starting_repo(task, tmp_path)
    for name, text in SOLUTIONS[task].items():
        (repo / name).write_text(text)
    (test_file,) = repo.glob("test_*.py")
    if change == "edit":
        test_file.write_text(test_file.read_text() + "\n")
    else:
        test_file.unlink()
    assert check(aa_spec.SOURCES / task / "checker.py", repo, tmp_path) == 1


def test_a_chatty_correct_task_passes_and_its_output_is_not_stored(tmp_path):
    repo = starting_repo("canary", tmp_path)
    (repo / "add.py").write_text(
        "import os, sys\n"
        "for _ in range(320):\n"
        "    sys.stdout.write('x' * 65_536)\n"
        "sys.stdout.flush()\n"
        "scratch = os.path.dirname(os.getcwd())\n"
        "stored = sum(\n"
        "    os.path.getsize(os.path.join(folder, name))\n"
        "    for folder, _, names in os.walk(scratch)\n"
        "    for name in names\n"
        ")\n"
        "assert stored < 1_000_000, stored\n" + SOLUTIONS["canary"]["add.py"]
    )
    record = run_checker(aa_spec.SOURCES / "canary/checker.py", repo, tmp_path)
    assert record["exit_code"] == 0, record
    assert len(record["stdout"]) <= 65_536


def test_a_checker_with_a_missing_repo_fails(tmp_path):
    assert check(aa_spec.SOURCES / "canary/checker.py", tmp_path / "missing/repo", tmp_path) == 1


def test_a_checker_without_its_repo_argument_cannot_judge(tmp_path):
    result = subprocess.run(
        [sys.executable, str(aa_spec.SOURCES / "canary/checker.py")],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 2 and "usage" in result.stderr


@pytest.mark.parametrize("task", TASKS)
def test_each_task_text_keeps_the_solution_in_its_module(task):
    (source,) = {
        line.split('"')[1]
        for line in (aa_spec.SOURCES / task / "checker.py").read_text().splitlines()
        if line.startswith("SOURCES = ")
    }
    text = (aa_spec.SOURCES / task / "original-task.txt").read_text()
    assert f"Make all of your changes in {source}, and add no new module or other file." in text


def test_a_solution_that_imports_a_new_module_fails(tmp_path):
    repo = starting_repo("feature", tmp_path)
    (repo / "helper.py").write_text(SOLUTIONS["feature"]["versions.py"])
    (repo / "versions.py").write_text(
        (repo / "versions.py").read_text() + "\nfrom helper import satisfies  # noqa\n"
    )
    assert check(aa_spec.SOURCES / "feature/checker.py", repo, tmp_path) == 1


@pytest.mark.parametrize("name", ["add.py", "test_add.py"])
def test_an_oversized_file_fails_before_it_is_read(name, tmp_path):
    repo = starting_repo("canary", tmp_path)
    for source, text in SOLUTIONS["canary"].items():
        (repo / source).write_text(text)
    with (repo / name).open("a") as stream:
        stream.write("#" * (1_048_576 + 1) + "\n")
    record = run_checker(aa_spec.SOURCES / "canary/checker.py", repo, tmp_path)
    assert record["exit_code"] == 1
    assert "larger than 1048576 bytes: " + name in record["stderr"]


def test_a_fifo_in_place_of_a_source_fails_without_blocking(tmp_path):
    repo = starting_repo("canary", tmp_path)
    (repo / "add.py").unlink()
    os.mkfifo(repo / "add.py")
    started = time.monotonic()
    record = run_checker(aa_spec.SOURCES / "canary/checker.py", repo, tmp_path)
    assert time.monotonic() - started < 15
    assert record["exit_code"] == 1 and "not a regular file: add.py" in record["stderr"]


def test_task_texts_are_distinct_and_tasks_differ_in_kind():
    texts = [(aa_spec.SOURCES / task / "original-task.txt").read_bytes() for task in TASKS]
    assert len(set(texts)) == len(TASKS)
    assert set(SOLUTIONS) == set(TASKS)


def hostile_report(payload: bytes) -> str:
    """Task code that writes payload to every open descriptor above stderr, which include
    the report pipe, and then ends the tests."""
    return (
        "import os\n"
        f"payload = {payload!r}\n"
        "for descriptor in range(3, 256):\n"
        "    try:\n"
        "        os.write(descriptor, payload)\n"
        "    except OSError:\n"
        "        pass\n"
        "os._exit(0)\n"
    )


@pytest.mark.parametrize(
    "payload, reason",
    [
        (b"[" * 50_000, "the checker failed: RecursionError"),
        (b"\xff\xfe not utf-8", "the hidden tests sent no report"),
    ],
    ids=["deeply-nested", "not-utf-8"],
)
def test_a_hostile_report_fails_the_solution(payload, reason, tmp_path):
    repo = starting_repo("canary", tmp_path)
    (repo / "add.py").write_text(hostile_report(payload) + SOLUTIONS["canary"]["add.py"])
    record = run_checker(aa_spec.SOURCES / "canary/checker.py", repo, tmp_path)
    # The exact failure reason depends on how the platform delivers the payload; the
    # behaviour under test is a failed solution, never an unresolved check.
    assert record["exit_code"] == 1
    assert "the task code was not run" not in record["stderr"]
    assert any(
        text in record["stderr"]
        for text in (reason, "the checker failed", "the hidden tests sent no report")
    )


@pytest.mark.parametrize("extra", ["test_extra.py", "helper.py", "pkg/notes.txt"])
def test_a_correct_solution_with_an_extra_file_fails(extra, tmp_path):
    repo = starting_repo("canary", tmp_path)
    for name, text in SOLUTIONS["canary"].items():
        (repo / name).write_text(text)
    (repo / extra).parent.mkdir(exist_ok=True)
    (repo / extra).write_text("import unittest\n")
    record = run_checker(aa_spec.SOURCES / "canary/checker.py", repo, tmp_path)
    assert record["exit_code"] == 1
    assert "files that the task does not allow: " + extra in record["stderr"]


def test_git_metadata_and_python_caches_are_not_extra_files(tmp_path):
    repo = starting_repo("canary", tmp_path)
    for name, text in SOLUTIONS["canary"].items():
        (repo / name).write_text(text)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    env = {
        name: value
        for name, value in os.environ.items()
        if name not in ("PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX")
    }
    subprocess.run(
        [sys.executable, "-m", "unittest", "-q"],
        cwd=repo,
        env=env,
        check=True,
        capture_output=True,
    )
    pytest_cache = repo / ".pytest_cache/v/cache"
    pytest_cache.mkdir(parents=True)
    (pytest_cache / "nodeids").write_text("[]\n")
    (repo / ".pytest_cache/README.md").write_text("pytest cache\n")
    assert (repo / "__pycache__").is_dir()
    assert check(aa_spec.SOURCES / "canary/checker.py", repo, tmp_path) == 0


def task_sources(tmp_path: Path, monkeypatch) -> Path:
    """A copy of the task sources that the builder reads instead of the shipped ones."""
    copy = tmp_path / "sources"
    shutil.copytree(aa_spec.SOURCES, copy, ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.setattr(aa_spec, "SOURCES", copy)
    return copy


def refused_build(tmp_path: Path, match: str) -> None:
    """The task source reader refuses the changed sources before anything is written."""
    with pytest.raises(ValueError, match=match):
        for task in TASKS:
            aa_spec.source_files(task)


def test_build_refuses_a_test_file_that_differs_from_its_checker_hash(tmp_path, monkeypatch):
    test = task_sources(tmp_path, monkeypatch) / "canary/repo/test_add.py"
    test.write_bytes(test.read_bytes().replace(b"\n", b"\r\n"))
    refused_build(tmp_path, "differs from the hash in its checker")


@pytest.mark.parametrize("stray", ["canary/notes.log", "canary/repo/notes.log", "canary/repo/.env"])
def test_build_refuses_a_file_outside_the_task_manifest(stray, tmp_path, monkeypatch):
    sources = task_sources(tmp_path, monkeypatch)
    (sources / stray).write_text("local notes\n")
    refused_build(tmp_path, "files other than its manifest")


def test_build_refuses_a_symbolic_link_in_a_task_source(tmp_path, monkeypatch):
    source = task_sources(tmp_path, monkeypatch) / "canary/repo/add.py"
    (tmp_path / "add.py").write_bytes(source.read_bytes())
    source.unlink()
    source.symlink_to(tmp_path / "add.py")
    refused_build(tmp_path, "symbolic link")


def test_a_deep_tree_in_the_repo_fails_quickly(tmp_path):
    repo = starting_repo("canary", tmp_path)
    for name, text in SOLUTIONS["canary"].items():
        (repo / name).write_text(text)
    (repo / "/".join(["d"] * 200)).mkdir(parents=True)
    started = time.monotonic()
    record = run_checker(aa_spec.SOURCES / "canary/checker.py", repo, tmp_path)
    assert time.monotonic() - started < 15
    assert record["exit_code"] == 1 and "deeper than 16 directories" in record["stderr"]


def test_a_huge_flat_directory_in_the_repo_fails_quickly(tmp_path):
    repo = starting_repo("canary", tmp_path)
    for name, text in SOLUTIONS["canary"].items():
        (repo / name).write_text(text)
    many = repo / "many"
    many.mkdir()
    for number in range(20_000):
        (many / f"f{number}").touch()
    started = time.monotonic()
    record = run_checker(aa_spec.SOURCES / "canary/checker.py", repo, tmp_path)
    assert time.monotonic() - started < 15
    assert record["exit_code"] == 1 and "more than 10000 entries" in record["stderr"]


def test_an_unreadable_directory_in_the_repo_fails_the_solution(tmp_path):
    repo = starting_repo("canary", tmp_path)
    for name, text in SOLUTIONS["canary"].items():
        (repo / name).write_text(text)
    closed = repo / "closed"
    closed.mkdir()
    closed.chmod(0)
    try:
        record = run_checker(aa_spec.SOURCES / "canary/checker.py", repo, tmp_path)
    finally:
        closed.chmod(0o700)
    assert record["exit_code"] == 1 and "PermissionError" in record["stderr"]


def test_build_refuses_a_task_directory_that_is_a_symbolic_link(tmp_path, monkeypatch):
    sources = task_sources(tmp_path, monkeypatch)
    shutil.move(sources / "canary", tmp_path / "canary-elsewhere")
    (sources / "canary").symlink_to(tmp_path / "canary-elsewhere")
    refused_build(tmp_path, "not a symbolic link")


def test_a_read_only_directory_left_by_task_code_is_removed(tmp_path):
    repo = starting_repo("canary", tmp_path)
    (repo / "add.py").write_text(
        "import os\n"
        "os.makedirs('kept/inner')\n"
        "with open('kept/inner/file', 'w') as stream:\n"
        "    stream.write('kept')\n"
        "os.chmod('kept/inner', 0o500)\n"
        "os.chmod('kept', 0o500)\n" + SOLUTIONS["canary"]["add.py"]
    )
    record = run_checker(aa_spec.SOURCES / "canary/checker.py", repo, tmp_path)
    assert record["exit_code"] == 0, record["stderr"]
