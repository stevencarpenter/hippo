#!/usr/bin/python3
"""Checker of the feature A/A calibration task. It exits 0 on pass and 1 on fail.

The runner executes a private copy as `checker <repo>` in a new session and kills that
session's process group when the checker ends, so this file loads no sibling file. The
checker copies the task sources out of the repo and runs the hidden tests on the copy, so
it writes nothing in the repo. The hidden tests stay in the checker's process group, so
the runner's kill also stops them and anything they start. They get a scrubbed
environment and send a JSON report over a private pipe. A pass needs this check's nonce,
every expected test id run, no failure, error or skip, and exit 0. Task code runs in the
test process, so it can still forge the report. The checker runs on Python 3.9 or later.
"""

import ast
import json
import os
import secrets
import select
import shutil
import subprocess
import sys
import tempfile
import time

SOURCES = ("batching.py",)
# The PATH that run_arm gives the agent, so the hidden tests run on the agent's python3.
AGENT_PATH = "/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
TEST_SECONDS = 20
OUTPUT_BYTES = 65_536
REPORT_BYTES = 1_048_576
TESTS = """
import json
import os
import sys
import unittest

NONCE, REPORT = sys.argv.pop(1), int(sys.argv.pop(1))
os.set_inheritable(REPORT, False)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from batching import batch_count, chunk


class Hidden(unittest.TestCase):
    def test_chunks(self):
        self.assertEqual(chunk([1, 2, 3, 4, 5], 2), [[1, 2], [3, 4], [5]])
        self.assertEqual(chunk([1, 2, 3, 4], 2), [[1, 2], [3, 4]])
        self.assertEqual(chunk([1, 2], 5), [[1, 2]])
        self.assertEqual(chunk(["a", "b", "c"], 1), [["a"], ["b"], ["c"]])
        self.assertEqual(chunk([], 3), [])

    def test_count_matches_batch_count(self):
        self.assertEqual(len(chunk(list(range(10)), 3)), batch_count(10, 3))

    def test_invalid_size(self):
        for size in (0, -1):
            with self.assertRaises(ValueError):
                chunk([1, 2, 3], size)

    def test_input_is_not_changed(self):
        values = [1, 2, 3]
        chunk(values, 2)
        self.assertEqual(values, [1, 2, 3])

    def test_batch_count_is_unchanged(self):
        self.assertEqual(batch_count(5, 2), 3)
        self.assertEqual(batch_count(4, 2), 2)
        self.assertEqual(batch_count(0, 3), 0)
        self.assertEqual(batch_count(10, 3), 4)
        self.assertEqual(batch_count(1, 1), 1)
        for size in (0, -1):
            with self.assertRaises(ValueError):
                batch_count(4, size)


def flat(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from flat(test)
        else:
            yield test


suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
ids = sorted(test.id() for test in flat(suite))
result = unittest.TextTestRunner(verbosity=2).run(suite)
bad = result.failures + result.errors + result.skipped
report = {
    "nonce": NONCE,
    "tests": ids,
    "run": result.testsRun,
    "failed": sorted({test.id() for test, _ in bad} | {t.id() for t in result.unexpectedSuccesses}),
}
with os.fdopen(REPORT, "w") as stream:
    json.dump(report, stream)
"""


def expected_tests():
    """The ids of the test methods in TESTS, read from this file, not from task code."""
    return sorted(
        "__main__." + node.name + "." + item.name
        for node in ast.parse(TESTS).body
        if isinstance(node, ast.ClassDef)
        for item in node.body
        if isinstance(item, ast.FunctionDef) and item.name.startswith("test")
    )


def read_report(stream, process):
    """The report bytes, read until the pipe closes and the tests exit, or None at the bound."""
    end = time.monotonic() + TEST_SECONDS
    data = b""
    while True:
        left = end - time.monotonic()
        if left <= 0:
            return None
        if select.select([stream], [], [], left)[0]:
            chunk = os.read(stream, 65_536)
            if not chunk:
                break
            data += chunk
            if len(data) > REPORT_BYTES:
                return None
    try:
        process.wait(timeout=max(0.0, end - time.monotonic()))
    except subprocess.TimeoutExpired:
        return None
    return data


def hidden_tests(work, nonce):
    """The exit code and parsed report of the hidden tests, or None."""
    for name in ("home", "tmp"):
        os.mkdir(os.path.join(work, name), 0o700)
    env = {
        "PATH": AGENT_PATH,
        "HOME": os.path.join(work, "home"),
        "TMPDIR": os.path.join(work, "tmp"),
        "LANG": "en_US.UTF-8",
    }
    python = shutil.which("python3", path=AGENT_PATH) or sys.executable
    reader, writer = os.pipe()
    process = None
    try:
        # A file, not a pipe: output volume cannot block the tests or hide the report.
        with open(os.path.join(work, "output.txt"), "wb") as stream:
            process = subprocess.Popen(
                [python, "-I", "-B", "hidden_check.py", nonce, str(writer)],
                cwd=os.path.join(work, "src"),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=stream,
                stderr=subprocess.STDOUT,
                pass_fds=(writer,),
            )
        os.close(writer)
        writer = None
        data = read_report(reader, process)
    finally:
        if writer is not None:
            os.close(writer)
        os.close(reader)
        if process is not None and process.poll() is None:
            process.kill()
            process.wait()
    if data is None:
        return None
    try:
        return process.returncode, json.loads(data.decode())
    except ValueError:
        return None


def main():
    if len(sys.argv) != 2 or not os.path.isdir(sys.argv[1]):
        print("usage: checker <repo>", file=sys.stderr)
        return 1
    work = tempfile.mkdtemp(prefix="aa-check-")
    try:
        os.mkdir(os.path.join(work, "src"), 0o700)
        for name in SOURCES:
            source = os.path.join(sys.argv[1], name)
            if os.path.islink(source) or not os.path.isfile(source):
                print("not a regular file: " + name, file=sys.stderr)
                return 1
            shutil.copyfile(source, os.path.join(work, "src", name))
        with open(os.path.join(work, "src", "hidden_check.py"), "w") as stream:
            stream.write(TESTS)
        nonce = secrets.token_hex(16)
        found = hidden_tests(work, nonce)
        with open(os.path.join(work, "output.txt"), "rb") as stream:
            sys.stdout.write(stream.read(OUTPUT_BYTES).decode(errors="replace"))
        if found is None:
            print("the hidden tests sent no report in time", file=sys.stderr)
            return 1
        code, report = found
        expected = expected_tests()
        passed = (
            code == 0
            and isinstance(report, dict)
            and report.get("nonce") == nonce
            and report.get("tests") == expected
            and report.get("run") == len(expected)
            and report.get("failed") == []
        )
        print("hidden tests: " + ("passed" if passed else "failed"), file=sys.stderr)
        return 0 if passed else 1
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
